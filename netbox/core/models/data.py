import hashlib
import logging
import os
import re
from fnmatch import fnmatchcase
from pathlib import Path
from urllib.parse import urlparse

import yaml
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import RegexValidator
from django.db import connections, models, router, transaction
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from netbox.constants import ADVISORY_LOCK_KEYS, CENSOR_TOKEN, CENSOR_TOKEN_CHANGED
from netbox.data_backends import data_backend_is_allowed
from netbox.models import PrimaryModel
from netbox.models.features import JobsMixin
from netbox.registry import registry
from utilities.fields import RestrictedGenericForeignKey
from utilities.querysets import RestrictedQuerySet

from ..choices import *
from ..exceptions import LocalPathNotPermitted, SyncError

__all__ = (
    'AutoSyncRecord',
    'DataFile',
    'DataSource',
)

logger = logging.getLogger('netbox.core.data')


def resolve_local_path_roots():
    """
    Return the directories listed in DATA_SOURCE_LOCAL_PATHS with any symbolic links resolved.
    """
    return [os.path.realpath(root) for root in settings.DATA_SOURCE_LOCAL_PATHS]


def local_path_is_permitted(path, roots=None):
    """
    Return True if the local path resolves to a location under a root listed in DATA_SOURCE_LOCAL_PATHS (if set).
    Pass the roots from resolve_local_path_roots() when checking many paths.
    """
    if settings.DATA_SOURCE_LOCAL_PATHS is None:
        return True
    if roots is None:
        roots = resolve_local_path_roots()
    path = Path(os.path.realpath(path))
    return any(path.is_relative_to(root) for root in roots)


class DataSource(JobsMixin, PrimaryModel):
    """
    A remote source, such as a git repository, from which DataFiles are synchronized.
    """
    name = models.CharField(
        verbose_name=_('name'),
        max_length=100,
        unique=True
    )
    type = models.CharField(
        verbose_name=_('type'),
        max_length=50
    )
    source_url = models.CharField(
        max_length=200,
        verbose_name=_('URL')
    )
    status = models.CharField(
        verbose_name=_('status'),
        max_length=50,
        choices=DataSourceStatusChoices,
        default=DataSourceStatusChoices.NEW,
        editable=False
    )
    enabled = models.BooleanField(
        verbose_name=_('enabled'),
        default=True
    )
    sync_interval = models.PositiveSmallIntegerField(
        verbose_name=_('sync interval'),
        choices=JobIntervalChoices,
        blank=True,
        null=True
    )
    ignore_rules = models.TextField(
        verbose_name=_('ignore rules'),
        blank=True,
        help_text=_("Patterns (one per line) matching files or paths to ignore when syncing")
    )
    parameters = models.JSONField(
        verbose_name=_('parameters'),
        blank=True,
        null=True
    )
    last_synced = models.DateTimeField(
        verbose_name=_('last synced'),
        blank=True,
        null=True,
        editable=False
    )
    revision = models.CharField(
        verbose_name=_('revision'),
        max_length=64,
        blank=True,
        null=True,
        editable=False,
        help_text=_("Identifier of the revision most recently synchronized (e.g. a git commit hash)")
    )
    revision_message = models.TextField(
        verbose_name=_('revision message'),
        blank=True,
        null=True,
        editable=False
    )
    revision_author = models.CharField(
        verbose_name=_('revision author'),
        max_length=200,
        blank=True,
        null=True,
        editable=False
    )
    revision_time = models.DateTimeField(
        verbose_name=_('revision time'),
        blank=True,
        null=True,
        editable=False
    )

    class Meta:
        ordering = ('name',)
        verbose_name = _('data source')
        verbose_name_plural = _('data sources')
        permissions = [
            ('sync', 'Synchronize data from remote source'),
        ]

    def __str__(self):
        return f'{self.name}'

    @property
    def docs_url(self):
        return f'{settings.STATIC_URL}docs/models/{self._meta.app_label}/{self._meta.model_name}/'

    def get_type_display(self):
        if backend := registry['data_backends'].get(self.type):
            return backend.label
        return None

    def get_status_color(self):
        return DataSourceStatusChoices.colors.get(self.status)

    @property
    def url_scheme(self):
        return urlparse(self.source_url).scheme.lower()

    @property
    def backend_class(self):
        return registry['data_backends'].get(self.type)

    @property
    def short_revision(self):
        """
        Return the revision abbreviated to seven characters if it's a hash, otherwise unchanged.
        """
        if self.revision and re.fullmatch(r'[0-9a-f]{40,64}', self.revision):
            return self.revision[:7]
        return self.revision

    @property
    def backend_allowed(self):
        return data_backend_is_allowed(self.type)

    @property
    def local_path_allowed(self):
        return self._get_prohibited_local_path() is None

    @property
    def ready_for_sync(self):
        return self.enabled and self.backend_allowed and self.local_path_allowed and self.status not in (
            DataSourceStatusChoices.QUEUED,
            DataSourceStatusChoices.SYNCING
        )

    def clean(self):
        super().clean()

        # Validate data backend type
        if self.type and self.type not in registry['data_backends']:
            raise ValidationError({
                'type': _("Unknown backend type: {type}".format(type=self.type))
            })
        # Allow edits that keep an existing source's disallowed backend
        if self.type and not self.backend_allowed and self._type_changed():
            raise ValidationError({
                'type': _("The {type} backend is not enabled.").format(type=self.type)
            })

        # Ensure URL scheme matches selected type
        if self.backend_class.is_local and self.url_scheme not in ('file', ''):
            raise ValidationError({
                'source_url': _("URLs for local sources must start with {scheme} (or specify no scheme)").format(
                    scheme='file://'
                )
            })

        # Ensure that any local path falls under a permitted root, unless the source is disabled (so that an existing
        # source whose path is no longer permitted can still be disabled)
        if self.enabled and (source_path := self._get_prohibited_local_path()) is not None:
            raise ValidationError({
                'source_url': _(
                    "Local path {path} is not within a permitted directory. Change the path or disable this source."
                ).format(path=source_path)
            })

    def _get_prohibited_local_path(self):
        """
        Return the local path from which this source reads if it's outside DATA_SOURCE_LOCAL_PATHS, otherwise None.
        """
        if settings.DATA_SOURCE_LOCAL_PATHS is None or not self.source_url or not self.backend_class:
            return None
        try:
            source_path = self.backend_class.get_local_path(self.source_url)
        except ValueError:
            # Leave invalid URLs to other validation (syncing re-checks the path and fails)
            return None
        if source_path is not None and not local_path_is_permitted(source_path):
            return source_path
        return None

    def _type_changed(self):
        if self._state.adding:
            return True
        return not DataSource.objects.filter(pk=self.pk, type=self.type).exists()

    def save(self, *args, **kwargs):

        # If recurring sync is disabled for an existing DataSource, clear any pending sync jobs for it and reset its
        # "queued" status
        if not self._state.adding and not self.sync_interval:
            self.jobs.filter(status=JobStatusChoices.STATUS_PENDING).delete()
            if self.status == DataSourceStatusChoices.QUEUED and self.last_synced:
                self.status = DataSourceStatusChoices.COMPLETED
            elif self.status == DataSourceStatusChoices.QUEUED:
                self.status = DataSourceStatusChoices.NEW

        super().save(*args, **kwargs)

    def to_objectchange(self, action):
        objectchange = super().to_objectchange(action)

        # Censor any backend parameters marked as sensitive in the serialized data
        pre_change_params = {}
        post_change_params = {}
        if objectchange.prechange_data:
            pre_change_params = objectchange.prechange_data.get('parameters') or {}  # parameters may be None
        if objectchange.postchange_data:
            post_change_params = objectchange.postchange_data.get('parameters') or {}
        for param in self.backend_class.sensitive_parameters:
            if post_change_params.get(param):
                if post_change_params[param] != pre_change_params.get(param):
                    # Set the "changed" token if the parameter's value has been modified
                    post_change_params[param] = CENSOR_TOKEN_CHANGED
                else:
                    post_change_params[param] = CENSOR_TOKEN
            if pre_change_params.get(param):
                pre_change_params[param] = CENSOR_TOKEN

        return objectchange

    def get_backend(self):
        backend_params = self.parameters or {}
        return self.backend_class(self.source_url, **backend_params)

    def sync(self):
        """
        Create/update/delete child DataFiles as necessary to synchronize with the remote source.
        """
        from core.signals import post_sync, pre_sync

        using = router.db_for_write(self.__class__, instance=self)

        if not self.backend_allowed:
            raise SyncError(_("Cannot initiate sync; the {type} backend is not enabled.").format(type=self.type))
        if self.status == DataSourceStatusChoices.SYNCING:
            raise SyncError(_("Cannot initiate sync; syncing already in progress."))

        # Refuse to read from a local path which isn't permitted (e.g. if DATA_SOURCE_LOCAL_PATHS has changed)
        if settings.DATA_SOURCE_LOCAL_PATHS is not None:
            try:
                source_path = self.backend_class.get_local_path(self.source_url)
            except ValueError as e:
                raise SyncError(_("Invalid source URL: {error}").format(error=e))
            if source_path is not None and not local_path_is_permitted(source_path):
                raise SyncError(_("Local path {path} is not within a permitted directory.").format(path=source_path))

        # Emit the pre_sync signal
        pre_sync.send(sender=self.__class__, instance=self)

        self.status = DataSourceStatusChoices.SYNCING
        DataSource.objects.using(using).filter(pk=self.pk).update(status=self.status)

        # Replicate source data locally
        try:
            backend = self.get_backend()
        except ModuleNotFoundError as e:
            raise SyncError(
                _("There was an error initializing the backend. A dependency needs to be installed: ") + str(e)
            )

        # The backend's cleanup runs inside the transaction, so its failure rolls back the import too
        with transaction.atomic(using=using), backend.fetch() as local_path:

            # Serialize syncs of this source without locking its row, which edits and status updates still write
            with connections[using].cursor() as cursor:
                cursor.execute(
                    'SELECT pg_advisory_xact_lock(%s, %s)', (ADVISORY_LOCK_KEYS['data-source-sync'], self.pk)
                )

            logger.debug(f'Syncing files from source root {local_path}')
            data_files = DataFile.objects.using(using).filter(source=self)
            known_paths = {df.path for df in data_files}
            logger.debug(f'Starting with {len(known_paths)} known files')

            # Files read in place must resolve under a permitted root, so symlinks can't point elsewhere
            permitted_roots = None
            if backend.is_local and settings.DATA_SOURCE_LOCAL_PATHS is not None:
                permitted_roots = resolve_local_path_roots()

            # Check for any updated/deleted files
            follow_symlinks = settings.DATA_SOURCE_FOLLOW_SYMLINKS
            updated_files = []
            deleted_file_ids = []
            for datafile in data_files:

                # A file reached through a symbolic link is treated as removed when symlinks aren't followed
                if not follow_symlinks and self._is_symlink(local_path, datafile.path):
                    deleted_file_ids.append(datafile.pk)
                    continue

                try:
                    if datafile.refresh_from_disk(source_root=local_path, permitted_roots=permitted_roots):
                        updated_files.append(datafile)
                except FileNotFoundError:
                    # File no longer exists
                    deleted_file_ids.append(datafile.pk)
                    continue
                except LocalPathNotPermitted:
                    # Treat a file which now resolves outside the permitted roots as removed
                    logger.warning(f'Removing {datafile.path}: it resolves outside the permitted local paths')
                    deleted_file_ids.append(datafile.pk)
                    continue

            # Bulk update modified files
            updated_count = DataFile.objects.using(using).bulk_update(
                updated_files, ('last_updated', 'size', 'hash', 'data'), batch_size=settings.BULK_UPDATE_CHUNK_SIZE
            )
            logger.debug(f"Updated {updated_count} files")

            # Bulk delete deleted files
            deleted_count, __ = DataFile.objects.using(using).filter(pk__in=deleted_file_ids).delete()
            logger.debug(f"Deleted {deleted_count} files")

            # Walk the local replication to find new files
            new_paths = self._walk(local_path) - known_paths

            # Bulk create new files
            new_datafiles = []
            skipped_count = 0
            for path in new_paths:
                datafile = DataFile(source=self, path=path)
                try:
                    datafile.refresh_from_disk(source_root=local_path, permitted_roots=permitted_roots)
                except LocalPathNotPermitted:
                    logger.debug(f'Skipping {path}: it resolves outside the permitted local paths')
                    skipped_count += 1
                    continue
                datafile.full_clean()
                new_datafiles.append(datafile)
            if skipped_count:
                logger.info(f'Skipped {skipped_count} files which resolve outside the permitted local paths')
            created_count = len(DataFile.objects.using(using).bulk_create(new_datafiles, batch_size=100))
            logger.debug(f"Created {created_count} data files")

            # Update status, last_synced time & revision
            last_synced = timezone.now()
            revision = self._get_revision(backend, local_path)
            DataSource.objects.using(using).filter(pk=self.pk).update(
                status=DataSourceStatusChoices.COMPLETED, last_synced=last_synced, **revision
            )

        self.status = DataSourceStatusChoices.COMPLETED
        self.last_synced = last_synced
        for attr, value in revision.items():
            setattr(self, attr, value)

        # Emit the post_sync signal
        post_sync.send(sender=self.__class__, instance=self)
    sync.alters_data = True

    def _get_revision(self, backend, local_path):
        """
        Return the revision field values for the data fetched to local_path, or empty values if it can't be determined.
        """
        fields = {
            'revision': 'revision',
            'revision_message': 'message',
            'revision_author': 'author',
            'revision_time': 'time',
        }
        try:
            revision = backend.get_revision(local_path) or {}
            values = {}
            for field_name, key in fields.items():
                field = self._meta.get_field(field_name)
                value = field.to_python(revision.get(key))
                if isinstance(value, str):
                    # Strip NUL characters (which PostgreSQL can't store) and truncate to the field's maximum length
                    value = value.replace('\x00', '')[:field.max_length]
                values[field_name] = value
        except Exception as e:
            logger.warning(f"Unable to determine the revision of data source {self}: {e}")
            return dict.fromkeys(fields)

        return values

    def _walk(self, root):
        """
        Return a set of all non-excluded files within the root path.
        """
        logger.debug(f"Walking {root}...")
        paths = set()

        follow_symlinks = settings.DATA_SOURCE_FOLLOW_SYMLINKS

        # Symbolic links to directories are never descended into
        for dir_path, dir_names, file_names in os.walk(root):
            path = dir_path.removeprefix(root).lstrip('/')  # Strip root path
            if path.startswith('.'):
                continue
            for file_name in file_names:
                if not follow_symlinks and os.path.islink(os.path.join(dir_path, file_name)):
                    continue
                file_path = os.path.join(path, file_name)
                if not self._ignore(file_path):
                    paths.add(file_path)

        logger.debug(f"Found {len(paths)} files")
        return paths

    @staticmethod
    def _is_symlink(root, path):
        """
        Return True if the file at the given path relative to root, or any directory between them, is a symbolic link.
        """
        file_path = root
        for part in path.split('/'):
            file_path = os.path.join(file_path, part)
            if os.path.islink(file_path):
                return True
        return False

    def _ignore(self, file_path):
        """
        Returns a boolean indicating whether the file should be ignored per the DataSource's configured
        ignore rules. file_path is the full relative path (e.g. "subdir/file.txt").
        """
        if os.path.basename(file_path).startswith('.'):
            return True
        for rule in self.ignore_rules.splitlines():
            if fnmatchcase(file_path, rule) or fnmatchcase(os.path.basename(file_path), rule):
                return True
        return False


class DataFile(models.Model):
    """
    The database representation of a remote file fetched from a remote DataSource. DataFile instances should be created,
    updated, or deleted only by calling DataSource.sync().
    """
    created = models.DateTimeField(
        verbose_name=_('created'),
        auto_now_add=True
    )
    last_updated = models.DateTimeField(
        verbose_name=_('last updated'),
        editable=False
    )
    source = models.ForeignKey(
        to='core.DataSource',
        on_delete=models.CASCADE,
        related_name='datafiles',
        editable=False
    )
    path = models.CharField(
        verbose_name=_('path'),
        max_length=1000,
        editable=False,
        help_text=_("File path relative to the data source's root")
    )
    size = models.PositiveIntegerField(
        editable=False,
        verbose_name=_('size')
    )
    hash = models.CharField(
        verbose_name=_('hash'),
        max_length=64,
        editable=False,
        validators=[
            RegexValidator(regex='^[0-9a-f]{64}$', message=_("Length must be 64 hexadecimal characters."))
        ],
        help_text=_('SHA256 hash of the file data')
    )
    data = models.BinaryField()

    objects = RestrictedQuerySet.as_manager()

    class Meta:
        ordering = ('source', 'path')
        constraints = (
            models.UniqueConstraint(
                fields=('source', 'path'),
                name='%(app_label)s_%(class)s_unique_source_path'
            ),
        )
        verbose_name = _('data file')
        verbose_name_plural = _('data files')

    def __str__(self):
        return self.path

    def get_absolute_url(self):
        return reverse('core:datafile', args=[self.pk])

    @property
    def data_as_string(self):
        if not self.data:
            return None
        try:
            return self.data.decode('utf-8')
        except UnicodeDecodeError:
            return None

    def get_data(self):
        """
        Attempt to read the file data as JSON/YAML and return a native Python object. Returns None if the file
        content cannot be decoded.
        """
        # TODO: Something more robust
        if (data := self.data_as_string) is None:
            return None
        return yaml.safe_load(data)

    def refresh_from_disk(self, source_root, permitted_roots=None):
        """
        Update instance attributes from the file on disk. Returns True if any attribute
        has changed. If permitted_roots is given, raises LocalPathNotPermitted unless the
        file resolves under one of them.
        """
        file_path = os.path.join(source_root, self.path)
        if permitted_roots is not None:
            resolved_path = os.path.realpath(file_path)
            if not local_path_is_permitted(resolved_path, permitted_roots):
                raise LocalPathNotPermitted(file_path)
        with open(file_path, 'rb') as f:
            # Compare the open file with the checked path, so that a file swapped for a symlink isn't read
            if permitted_roots is not None and not os.path.samestat(os.fstat(f.fileno()), os.stat(resolved_path)):
                raise LocalPathNotPermitted(file_path)
            data = f.read()
        file_hash = hashlib.sha256(data).hexdigest()

        # Update instance file attributes & data
        if is_modified := file_hash != self.hash:
            self.last_updated = timezone.now()
            self.size = len(data)
            self.hash = file_hash
            self.data = data

        return is_modified


class AutoSyncRecord(models.Model):
    """
    Maps a DataFile to a synced object for efficient automatic updating.
    """
    datafile = models.ForeignKey(
        to=DataFile,
        on_delete=models.CASCADE,
        related_name='+'
    )
    object_type = models.ForeignKey(
        to='contenttypes.ContentType',
        on_delete=models.CASCADE,
        related_name='+'
    )
    object_id = models.PositiveBigIntegerField()
    object = RestrictedGenericForeignKey(
        ct_field='object_type',
        fk_field='object_id'
    )

    _netbox_private = True

    class Meta:
        constraints = (
            models.UniqueConstraint(
                fields=('object_type', 'object_id'),
                name='%(app_label)s_%(class)s_object'
            ),
        )
        verbose_name = _('auto sync record')
        verbose_name_plural = _('auto sync records')
