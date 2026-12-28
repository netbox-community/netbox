from django.conf import settings
from django.contrib.auth import get_user_model
from django.db.models import Count, Q
from django.utils.translation import gettext_lazy as _

from core.choices import JobAccessChoices, JobStatusChoices
from core.exceptions import JobFailed
from extras.events import flush_events
from netbox.context import events_queue
from netbox.jobs import JobRunner, system_job
from netbox.settings_utils import parse_job_timeout
from utilities.request import apply_request_processors, copy_safe_request

from .client import error_of, get_client, retry_on_rate_limit
from .constants import IMPORT_JOB_TIMEOUT_PER_ENTRY, RATE_LIMIT_BUDGET
from .utils import is_enabled

__all__ = (
    'ImportJob',
    'PeriodicSyncJob',
    'SyncFailed',
    'SyncJob',
    'format_sync_summary',
    'get_active_sync_job',
    'get_last_sync_job',
    'register_sync_job',
    'sync_catalog',
)


class SyncFailed(Exception):
    """
    Raised when the NDX catalog cannot be checked for changes.
    """


def sync_catalog(client, vendor=None, logger=None):
    """
    Check the NDX catalog for changes to imported entries (optionally limited to a single vendor), updating the status
    of each import record. Returns a summary of the sync. Raises SyncFailed if the catalog cannot be checked.
    """
    from .choices import ImportRecordStatusChoices
    from .models import ImportRecord

    # Verify the configured token
    auth = client.verify_auth()
    if error := error_of(auth):
        raise SyncFailed(error.message)
    tier = auth.get('tier', '')
    if logger:
        logger.info(f"Authenticated to the NDX API (tier: {tier or 'unknown'})")

    # Retrieve per-vendor checksums from the catalog manifest
    manifest = client.get_manifest()
    if error := error_of(manifest):
        raise SyncFailed(error.message)
    checksums = {
        slug: checksum for slug, checksum in (manifest.get('vendor_checksums') or {}).items() if checksum
    }
    if not checksums:
        # Without checksums, every record would compare as current
        raise SyncFailed(_("The NDX API returned no vendor checksums; import record statuses were left unchanged."))

    catalog_count = client.check_sync().get('total_count')

    # A record is current if its checksum matches its vendor's. Otherwise, a check is required if its vendor is listed
    # (including when no checksum was recorded at import, e.g. while the manifest was rate-limited), and its status is
    # unknown if its vendor no longer appears in the manifest. Queryset updates are used intentionally: statuses are
    # catalog metadata and are not change-logged.
    current = Q()
    for vendor_slug, checksum in checksums.items():
        current |= Q(vendor_slug=vendor_slug, checksum=checksum)
    listed = Q(vendor_slug__in=list(checksums))
    statuses = {
        ImportRecordStatusChoices.STATUS_CURRENT: current,
        ImportRecordStatusChoices.STATUS_CHECK_REQUIRED: listed & ~current,
        ImportRecordStatusChoices.STATUS_UNKNOWN: ~listed,
    }
    records = ImportRecord.objects.all()
    if vendor:
        records = records.filter(vendor_slug=vendor)
    changed = sum(
        records.filter(condition).exclude(status=status).update(status=status)
        for status, condition in statuses.items()
    )
    counts = dict(records.order_by().values_list('status').annotate(count=Count('pk')))

    return {
        'tier': tier,
        'catalog_count': catalog_count,
        'imported_count': records.count(),
        'changed': changed,
        **{
            status.replace('-', '_'): counts.get(status, 0)
            for status in ImportRecordStatusChoices.values()
        },
    }


class SyncJob(JobRunner):
    """
    Check the NDX catalog for changes to imported entries. Updates are never applied automatically.
    """
    class Meta:
        name = 'NDX Catalog Sync'

    def run(self, *args, vendor=None, **kwargs):
        # A periodic run (leaving its data empty) no longer applies once the integration or periodic sync is disabled
        if self.job.interval and not (is_enabled() and settings.NDX_SYNC_INTERVAL):
            self.logger.info("Periodic catalog sync is disabled; skipping sync and cancelling future runs.")
            self.job.interval = None
            return
        if not is_enabled():
            self.logger.info("The NDX integration is disabled; skipping catalog sync.")
            return

        # Record the scope of the sync first, so that it is retained if the sync fails
        scope = {'vendor': vendor} if vendor else {}
        self.job.data = scope
        try:
            with retry_on_rate_limit():
                sync = sync_catalog(get_client(), vendor=vendor, logger=self.logger)
            self.job.data = {**sync, **scope}
        except SyncFailed as e:
            # Record the reason for display on the sync status page
            self.job.data = {**scope, 'error': str(e)}
            self.logger.error(str(e))
            raise JobFailed(str(e))

        self.logger.info(f"Catalog sync complete: {format_sync_summary(self.job.data)}")


class PeriodicSyncJob(SyncJob):
    """
    The periodic catalog sync. It is named separately so that registering it as a system job never replaces an
    on-demand sync.
    """
    class Meta:
        name = 'NDX Periodic Catalog Sync'


class ImportJob(JobRunner):
    """
    Import entries from the NDX catalog in the background.
    """
    class Meta:
        name = 'NDX Import'
        access = JobAccessChoices.ACCESS_REQUESTER

    @classmethod
    def enqueue_for(cls, request, ndx_ids):
        """
        Queue a job to import the given catalog entries on behalf of the request's user. The job's timeout is raised
        from the default in proportion to the number of entries.
        """
        kwargs = {}
        default_timeout = parse_job_timeout(settings.RQ_DEFAULT_TIMEOUT)
        if default_timeout is not None:
            kwargs['job_timeout'] = max(
                default_timeout, (IMPORT_JOB_TIMEOUT_PER_ENTRY + RATE_LIMIT_BUDGET) * len(ndx_ids)
            )
        return cls.enqueue(
            name=_('NDX import ({count} entries)').format(count=len(ndx_ids)),
            user=request.user,
            ndx_ids=ndx_ids,
            request=copy_safe_request(request, include_files=False),
            **kwargs,
        )

    def run(self, ndx_ids, request, *args, **kwargs):
        from .importers import ImportAborted, import_entries

        # Attribute changes to the current user record rather than the copy which was pickled at enqueue time
        user = get_user_model().objects.filter(pk=self.job.user_id, is_active=True).first()
        if user is None:
            raise JobFailed(_("The requesting user no longer exists or is inactive."))
        request.user = user
        request.job = self

        # Record each result as it completes, so that the outcome of each entry survives an interrupted job
        self.job.data = {'results': []}

        def record_result(result):
            if not (result.success or result.skipped):
                log = self.logger.error
            elif result.component_errors:
                log = self.logger.warning
            else:
                log = self.logger.info
            log(f"{result.ndx_id}: {result.message or '; '.join(map(str, result.errors))}")
            for msg in [*result.warnings, *result.component_errors, *result.image_errors]:
                self.logger.warning(f"{result.ndx_id}: {msg}")
            self.job.data['results'].append(result.serialize())
            self.job.save(update_fields=['data', 'log_entries'])

            # Dispatch the entry's events now, so that they aren't lost if the job is later interrupted
            queue = events_queue.get()
            if events := list(queue.values()):
                flush_events(events)
                queue.clear()

        # Apply request processors (e.g. change logging) as for the original request, and wait out any rate limits
        with apply_request_processors(request), retry_on_rate_limit():
            try:
                results = import_entries(ndx_ids, user, callback=record_result)
            except ImportAborted as e:
                self.logger.error(str(e))
                raise JobFailed(str(e))

        statuses = [result.status for result in results]
        summary = (
            f"{statuses.count('created')} created, {statuses.count('updated')} updated, "
            f"{statuses.count('skipped')} skipped, {statuses.count('failed')} failed"
        )
        # The job fails only if every entry failed; the results of any committed entries are retained
        if statuses and statuses.count('failed') == len(statuses):
            self.logger.error(f"Import failed: {summary}")
            raise JobFailed(_("All entries failed to import."))
        self.logger.info(f"Import complete: {summary}")


def format_sync_summary(data):
    """
    Return a description of the outcome of a catalog sync from its summary.
    """
    return (
        f"{data['changed']} status change(s); {data['current']} current, {data['check_required']} check(s) "
        f"required, {data['unknown']} unknown"
    )


def register_sync_job():
    """
    Register the periodic catalog sync as a system job, if the integration is enabled.
    """
    if is_enabled() and settings.NDX_SYNC_INTERVAL:
        system_job(interval=settings.NDX_SYNC_INTERVAL)(PeriodicSyncJob)


def get_active_sync_job():
    """
    Return the catalog sync job which is pending or running, if any.
    """
    from core.models import Job

    return Job.objects.filter(
        name__in=(SyncJob.name, PeriodicSyncJob.name),
        status__in=(JobStatusChoices.STATUS_PENDING, JobStatusChoices.STATUS_RUNNING),
    ).first()


def get_last_sync_job():
    """
    Return the most recent completed (or failed) catalog sync job of the entire catalog, if any.
    """
    from core.models import Job

    return Job.objects.filter(
        name__in=(SyncJob.name, PeriodicSyncJob.name),
        status__in=JobStatusChoices.TERMINAL_STATE_CHOICES,
    ).exclude(
        # Ignore syncs limited to a single vendor
        data__has_key='vendor'
    ).exclude(
        # Ignore runs which were skipped without checking the catalog
        data__isnull=True
    ).order_by('-completed').first()
