import inspect
import json
import logging
import os
import traceback
import warnings
from abc import ABC, abstractmethod
from contextlib import ExitStack, contextmanager
from datetime import timedelta
from io import BytesIO
from pathlib import Path

from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.exceptions import ImproperlyConfigured, PermissionDenied, ValidationError
from django.core.handlers.wsgi import WSGIRequest
from django.db import router, transaction
from django.db.models import ProtectedError, RestrictedError
from django.http import Http404, QueryDict
from django.utils import timezone
from django.utils.functional import classproperty
from django.utils.module_loading import import_string
from django.utils.translation import gettext_lazy as _
from django_pg_utils import advisory_lock
from rest_framework.exceptions import APIException
from rq.timeouts import JobTimeoutException

from core.choices import JobAccessChoices, JobIntervalChoices, JobStatusChoices
from core.exceptions import JobFailed
from core.models import Job, ObjectType
from netbox.constants import ADVISORY_LOCK_KEYS, CORE_APPS
from netbox.registry import registry
from utilities.exceptions import AbortRequest
from utilities.request import apply_request_processors

__all__ = (
    'AsyncAPIJob',
    'AsyncViewJob',
    'JobRunner',
    'system_job',
)

# The installation root, e.g. "/opt/netbox/". Used to strip absolute path
# prefixes from traceback file paths before recording them in the job log.
# jobs.py lives at <root>/netbox/netbox/jobs.py, so parents[2] is the root.
_INSTALL_ROOT = str(Path(__file__).resolve().parents[2]) + os.sep

# Keyword arguments which RQ consumes when a job is enqueued, so they don't reach JobRunner.run() when it runs in the
# background. Passing args or kwargs also switches RQ to explicit arguments, dropping those NetBox passes.
# (from rq.Queue.parse_args() as of rq 3.0.1; test_rq_enqueue_kwargs_match_rq flags any drift)
RQ_ENQUEUE_KWARGS = frozenset({
    'args', 'at_front', 'depends_on', 'description', 'failure_ttl', 'job_id', 'job_timeout', 'kwargs', 'meta',
    'on_failure', 'on_stopped', 'on_success', 'pipeline', 'rate_limit', 'repeat', 'result_ttl', 'retry', 'ttl',
    'unique', 'webhooks',
})


def system_job(interval):
    """
    Decorator for registering a `JobRunner` class as system background job.
    """
    if type(interval) is not int:
        raise ImproperlyConfigured("System job interval must be an integer (minutes).")

    def _wrapper(cls):
        registry['system_jobs'][cls] = {
            'interval': interval
        }
        return cls

    return _wrapper


class JobLogHandler(logging.Handler):
    """
    A logging handler which records entries on a Job.
    """
    def __init__(self, job, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.job = job

    def emit(self, record):
        # Enter the record in the log of the associated Job
        self.job.log(record)


class JobRunner(ABC):
    """
    Background Job helper class.

    This class handles the execution of a background job. It is responsible for maintaining its state, reporting errors,
    and scheduling recurring jobs.
    """

    class Meta:
        pass

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        # Skip subclasses which inherit run(), so that only the defining class warns
        if 'run' not in cls.__dict__:
            return
        # Only named parameters (not *args or **kwargs) can collide
        params = {
            name for name, param in inspect.signature(cls.run).parameters.items()
            if param.kind in (param.POSITIONAL_OR_KEYWORD, param.KEYWORD_ONLY)
        }
        if reserved := sorted(params & cls.reserved_kwargs()):
            warnings.warn(
                f"{cls.__module__}.{cls.__qualname__}.run() accepts the reserved keyword arguments "
                f"{', '.join(reserved)}. enqueue() and RQ consume these, so run() doesn't receive them when the job "
                f"runs in the background.",
                stacklevel=3,  # Skip ABCMeta.__new__ to point at the class statement
            )

    @staticmethod
    def reserved_kwargs():
        """
        Return the names of keyword arguments which enqueue() and RQ consume, and which therefore don't reach run() when
        the job runs in the background.
        """
        params = set(inspect.signature(Job.enqueue).parameters) - {'kwargs'}
        return params | {'job'} | RQ_ENQUEUE_KWARGS

    def __init__(self, job):
        """
        Args:
            job: The specific `Job` this `JobRunner` is executing.
        """
        self.job = job

        # Initiate the system logger
        self.logger = logging.getLogger(f"netbox.jobs.{self.__class__.__name__}")
        self.logger.setLevel(logging.DEBUG)
        self.logger.addHandler(JobLogHandler(job))

    @classproperty
    def name(cls):
        return getattr(cls.Meta, 'name', cls.__name__)

    @classproperty
    def source(cls):
        if (source := getattr(cls.Meta, 'source', None)) is not None:
            return source
        if app_config := apps.get_containing_app_config(cls.__module__):
            return 'netbox' if app_config.name in CORE_APPS else app_config.label
        # The netbox package itself is not an installed Django application.
        if cls.__module__.partition('.')[0] == 'netbox':
            return 'netbox'
        return ''

    @contextmanager
    def _fail_on_refusal(self):
        """
        Mark the job as failed (rather than errored) if a request processor entered within raises AbortRequest.
        """
        try:
            yield
        except AbortRequest as e:
            self.job.error = str(e.message)
            raise JobFailed()

    @abstractmethod
    def run(self, *args, **kwargs):
        """
        Run the job.

        A `JobRunner` class needs to implement this method to execute all commands of the job.
        """
        pass

    @classmethod
    def handle(cls, job, *args, **kwargs):
        """
        Handle the execution of a `Job`.

        This method is called by the Job Scheduler to handle the execution of all job commands. It will maintain the
        job's metadata and handle errors. For periodic jobs, a new job is automatically scheduled using its `interval`.
        """
        logger = logging.getLogger('netbox.jobs')
        skipped = False
        status = None
        error = None
        queued_user_id = job.user_id

        try:
            if not job.start():
                skipped = True
                logger.warning(f"Skipping job {job} (PK: {job.pk}): it could not be claimed for execution")
                return
            cls(job).run(*args, **kwargs)
            status = JobStatusChoices.STATUS_COMPLETED

        except JobFailed:
            status = JobStatusChoices.STATUS_FAILED
            logger.warning(f"Job {job} failed")

        except Exception as e:
            status = JobStatusChoices.STATUS_ERRORED
            error = repr(e)
            tb_str = traceback.format_exc().replace(_INSTALL_ROOT, '')
            tb_record = logging.makeLogRecord({
                'levelno': logging.ERROR,
                'levelname': 'ERROR',
                'msg': tb_str,
            })
            job.log(tb_record)
            if type(e) is JobTimeoutException:
                logger.error(e)

        # Keep the current job running until the rescheduling attempt finishes (see #23535)
        finally:
            terminated = False
            try:
                with ExitStack() as stack:
                    try:
                        if job.interval and job.started and not skipped:
                            if cls in registry['system_jobs']:
                                # Held through the terminal save, so overlapping runs cannot both skip rescheduling
                                stack.enter_context(advisory_lock(ADVISORY_LOCK_KEYS['job-schedules']))
                            cls._reschedule(job, queued_user_id, **kwargs)
                    finally:
                        if status is not None:
                            # Prevent recreation of a job deleted while running without aborting an outer transaction
                            using = router.db_for_write(job.__class__, instance=job)
                            try:
                                with transaction.atomic(using=using):
                                    job.terminate(status=status, error=error, dispatch=False)
                            except Job.NotUpdated:
                                logger.warning(f"Not saving job {job} (PK: {job.pk}): it was deleted while running")
                            else:
                                terminated = True
            finally:
                # Outside the schedule lock, so slow job_end receivers cannot delay enqueue_once() callers
                if terminated:
                    job._dispatch_termination()

    @classmethod
    def _reschedule(cls, job, queued_user_id, /, **kwargs):
        """
        Schedule the next occurrence of a periodic job. For a system job, the caller must hold the schedule lock.
        """
        logger = logging.getLogger('netbox.jobs')

        # Keep the user from being deleted until the next occurrence is saved
        with transaction.atomic(using=router.db_for_write(job.__class__, instance=job)):
            # A refresh during the run turns a deleted user into None
            if (queued_user_id is not None and job.user_id is None) or job._user_was_deleted(lock=True):
                message = _('Recurring job not rescheduled because the requesting user no longer exists.')
                logger.warning(f"Job {job}: {message}")
                job.log(logging.makeLogRecord({
                    'levelno': logging.WARNING,
                    'levelname': 'WARNING',
                    'msg': message,
                }))
                cls._save_log_entries(job)
                return

            # Determine the new scheduled time. Cannot be earlier than one minute in the future.
            new_scheduled_time = max(
                (job.scheduled or job.started) + timedelta(minutes=job.interval),
                timezone.now() + timedelta(minutes=1)
            )
            if job.object and getattr(job.object, 'python_class', None):
                kwargs['job_timeout'] = job.object.python_class.job_timeout

            try:
                # Only system jobs are deduplicated, as scheduled scripts may run parallel schedules (see #22232)
                if cls in registry['system_jobs']:
                    successor_exists = Job.objects.filter(
                        name=cls.name,
                        object_id__isnull=True,
                        status__in=JobStatusChoices.ENQUEUED_STATE_CHOICES,
                        interval=job.interval,
                    ).exclude(pk=job.pk).exists()
                    if successor_exists:
                        return
                cls.enqueue(
                    instance=job.object,
                    name=job.name,
                    user=job.user,
                    schedule_at=new_scheduled_time,
                    interval=job.interval,
                    notifications=job.notifications,
                    access=job.access,
                    lifetime=job.lifetime,
                    parent=Job.objects.filter(pk=job.parent_id).first() if job.parent_id else None,
                    source=job.source,
                    is_system=job.is_system,
                    **kwargs,
                )
            except (ValidationError, ValueError) as e:
                # Keep the run's outcome when invalid configuration blocks the reschedule (see #22872). A ValueError is
                # raised for an object job whose assigned object no longer exists.
                message = _("Recurring job not rescheduled due to invalid configuration: {error}").format(
                    error='; '.join(e.messages) if isinstance(e, ValidationError) else str(e)
                )
                logger.error(f"Job {job}: {message}")
                job.log(logging.makeLogRecord({
                    'levelno': logging.ERROR,
                    'levelname': 'ERROR',
                    'msg': message,
                }))
                cls._save_log_entries(job)

    @staticmethod
    def _save_log_entries(job):
        """
        Persist log entries in case execution is interrupted before termination.
        """
        using = router.db_for_write(job.__class__, instance=job)
        Job.objects.using(using).filter(pk=job.pk).update(log_entries=job.log_entries)

    @classmethod
    def get_jobs(cls, instance=None):
        """
        Get all jobs of this `JobRunner` related to a specific instance.
        """
        jobs = Job.objects.filter(name=cls.name)

        if instance:
            object_type = ObjectType.objects.get_for_model(instance, for_concrete_model=False)
            jobs = jobs.filter(
                object_type=object_type,
                object_id=instance.pk,
            )

        return jobs

    @classmethod
    def enqueue(cls, *args, **kwargs):
        """
        Enqueue a new `Job`.

        This method is a wrapper of `Job.enqueue()` using `handle()` as function callback. See its documentation for
        parameters.
        """
        name = kwargs.pop('name', None) or cls.name
        access = kwargs.pop('access', None) or getattr(cls.Meta, 'access', JobAccessChoices.ACCESS_SHARED)
        # An explicit lifetime of None disables the runner's default
        lifetime = kwargs.pop('lifetime', getattr(cls.Meta, 'lifetime', None))
        source = kwargs.pop('source', None) or cls.source
        is_system = kwargs.pop('is_system', None)
        if is_system is None:
            is_system = cls in registry['system_jobs']
        return Job.enqueue(
            cls.handle, name=name, access=access, lifetime=lifetime, source=source, is_system=is_system, *args, **kwargs
        )

    @classmethod
    @advisory_lock(ADVISORY_LOCK_KEYS['job-schedules'])
    def enqueue_once(cls, instance=None, schedule_at=None, interval=None, *args, **kwargs):
        """
        Enqueue a new `Job` once, i.e. skip duplicate jobs.

        Like `enqueue()`, this method adds a new `Job` to the job queue. However, if there's already a job of this
        class scheduled for `instance`, the existing job will be updated if necessary. This ensures that a particular
        schedule is only set up once at any given time, i.e. multiple calls to this method are idempotent.
        When an existing job is reused, `job_data` is ignored.
        If validation fails or the replacement transaction rolls back, the existing job and its RQ task are preserved.

        Note that this does not forbid running additional jobs with the `enqueue()` method, e.g. to schedule an
        immediate synchronization job in addition to a periodic synchronization schedule.

        Overdue scheduled jobs are replaced if their RQ tasks can no longer run. Pending system jobs are checked only
        in autocommit mode, as their enqueue callbacks may otherwise still be awaiting transaction commit.

        Replacements use the arguments supplied to this call. A job may be replaced before its enqueue callback runs.

        For additional parameters see `enqueue()`.

        Args:
            instance: The NetBox object to which this job pertains (optional)
            schedule_at: Schedule the job to be executed at the passed date and time
            interval: Recurrence interval (in minutes)
        """
        is_system_job = cls in registry['system_jobs']
        using = router.db_for_write(Job)
        # Enqueue callbacks may be pending on either the default or the Job write connection.
        can_recover_pending = (
            is_system_job and
            transaction.get_autocommit() and
            transaction.get_autocommit(using=using)
        )

        # A lagging replica can hide an existing schedule or show an obsolete one.
        jobs = cls.get_jobs(instance).using(using).filter(status__in=JobStatusChoices.ENQUEUED_STATE_CHOICES)
        job = jobs.first()
        # Recover jobs that are due but no longer have a runnable RQ task.
        is_stale = (
            job is not None and (
                (job.status == JobStatusChoices.STATUS_SCHEDULED and job.scheduled <= timezone.now()) or
                (job.status == JobStatusChoices.STATUS_PENDING and can_recover_pending)
            ) and not job._rq_job_is_live()
        )
        immediate_runs = []
        with ExitStack() as stack:
            if is_stale:
                # Lock only after the RQ lookup, and keep the job if a worker has claimed it since.
                stack.enter_context(transaction.atomic(using=using))
                previous_interval = job.interval
                job = Job.objects.using(using).select_for_update().filter(
                    pk=job.pk, status__in=JobStatusChoices.ENQUEUED_STATE_CHOICES
                ).first()
                if job is None:
                    # The worker may have finished and scheduled its successor.
                    if previous_interval:
                        jobs = jobs.filter(interval__isnull=False)
                    job = jobs.first()
                elif job.status != JobStatusChoices.STATUS_RUNNING:
                    # Skip cancellation because the RQ task is missing or inactive
                    Job.objects.using(using).filter(pk=job.pk).delete()
                    if job.status == JobStatusChoices.STATUS_SCHEDULED:
                        # Defer RQ cleanup so a rollback preserves the original task.
                        transaction.on_commit(job._delete_scheduled_rq_job, using=using, robust=True)
                    job = None

            if job:
                if (not schedule_at or job.scheduled == schedule_at) and (job.interval == interval):
                    return job
                if not is_stale:
                    # Preserve the existing job if its replacement fails
                    stack.enter_context(transaction.atomic(using=using))
                job.delete(using=using)

            if kwargs.get('immediate') and (is_stale or job is not None):
                # Keep execution synchronous without waiting for the caller's transaction to commit.
                kwargs['_immediate_runs'] = immediate_runs
            job = cls.enqueue(instance=instance, schedule_at=schedule_at, interval=interval, *args, **kwargs)

        for run in immediate_runs:
            run()
        return job


class AsyncViewJob(JobRunner):
    """
    Execute a view as a background job.
    """
    class Meta:
        name = 'Async View'
        access = JobAccessChoices.ACCESS_REQUESTER

    def run(self, view_cls, request, **kwargs):
        view = view_cls.as_view()
        request.job = self

        # Apply all registered request processors (e.g. event_tracking)
        with ExitStack() as stack:
            with self._fail_on_refusal():
                stack.enter_context(apply_request_processors(request, propagate_abort=True))
            view(request)

        if self.job.error:
            raise JobFailed()


class AsyncAPIJob(JobRunner):
    """
    Execute a REST API bulk write (create/update/delete) as a background job.

    The viewset's action method is re-invoked inside the worker against a reconstructed
    request, so the synchronous and background code paths are identical (validation,
    transaction semantics, object permissions, and change logging all behave the same).
    The action's serialized Response is captured into the job's data.
    """
    class Meta:
        name = 'Async API Request'
        access = JobAccessChoices.ACCESS_REQUESTER
        lifetime = JobIntervalChoices.INTERVAL_DAILY

    @staticmethod
    def _build_request(request_copy, payload, scheme):
        """
        Reconstruct a real WSGIRequest from a copy_safe_request() snapshot, injecting the JSON
        payload as the request body. DRF's Request wrapper requires a real HttpRequest to parse
        the body, and the snapshot's host metadata (already correctly separated into
        SERVER_NAME/SERVER_PORT/HTTP_HOST by the original WSGI layer) is carried verbatim so that
        absolute URLs in the captured result (serializer hyperlink fields) point at the real
        server. The original headers and query string are carried as well. The scheme is applied
        separately, as copy_safe_request() does not capture it.
        """
        body = json.dumps(payload).encode('utf-8')
        environ = {
            'REQUEST_METHOD': request_copy.method,
            'PATH_INFO': getattr(request_copy, 'path', '/') or '/',
            'CONTENT_TYPE': 'application/json',
            'CONTENT_LENGTH': str(len(body)),
            'wsgi.input': BytesIO(body),
            'wsgi.url_scheme': scheme,
            'SERVER_PROTOCOL': 'HTTP/1.1',
            # Sensible defaults (a real WSGI layer always sets these); overridden below by the
            # snapshot's host metadata when present.
            'SERVER_NAME': 'localhost',
            'SERVER_PORT': '443' if scheme == 'https' else '80',
        }
        # Carry the host metadata from the safe request copy (no host:port parsing needed: these
        # were already split correctly when the original request was received).
        for key in ('SERVER_NAME', 'SERVER_PORT'):
            if value := request_copy.META.get(key):
                environ[key] = value
        # Carry the original headers (copy_safe_request() has already dropped sensitive ones) so that
        # request processors (e.g. a plugin selecting the active branch) see the request as received.
        for key, value in request_copy.META.items():
            if key.startswith('HTTP_'):
                environ[key] = value
        # Carry the query string, less the background flag so the worker executes the action
        # rather than enqueuing another job.
        query = QueryDict(request_copy.META.get('QUERY_STRING', ''), mutable=True)
        query.pop('background', None)
        environ['QUERY_STRING'] = query.urlencode()

        request = WSGIRequest(environ)
        request.id = getattr(request_copy, 'id', None)
        return request

    def run(
        self, viewset_class, action, payload, user_pk, request,
        action_kwargs=None, scheme='http', **kwargs
    ):
        # Imported here to avoid a circular import (netbox.api.viewsets imports from this module).
        from netbox.api.viewsets import HTTP_ACTIONS

        action_kwargs = action_kwargs or {}
        method = request.method
        request_id = getattr(request, 'id', '') or ''
        viewset_class = import_string(viewset_class)

        # Re-fetch the requesting user. If the user no longer exists or is inactive, fail
        # the job rather than running with stale identity (execution-time identity check).
        User = get_user_model()
        try:
            user = User.objects.get(pk=user_pk)
        except User.DoesNotExist:
            self.job.error = "The requesting user no longer exists."
            raise JobFailed()
        if not user.is_active:
            self.job.error = "The requesting user is no longer active."
            raise JobFailed()

        django_request = self._build_request(request, payload, scheme)

        # Instantiate the viewset and apply the minimal scaffolding that DRF's as_view()
        # normally sets, so initialize_request() can wire up parsers, etc.
        viewset = viewset_class()
        viewset.action_map = {method.lower(): action}
        viewset.kwargs = {}
        viewset.args = ()
        viewset.action = action
        viewset.format_kwarg = None

        drf_request = viewset.initialize_request(django_request)
        # Carry the authenticated user forward; we do not re-authenticate in the worker.
        # Setting .user populates the request's user cache, so DRF never lazily invokes
        # authentication (and nothing on the action path reads the authenticator/auth).
        drf_request.user = user
        drf_request.id = request_id
        viewset.request = drf_request

        # Re-apply object-level permission restriction exactly as BaseViewSet.initial() does.
        if perm_action := HTTP_ACTIONS[method.upper()]:
            viewset.queryset = viewset.queryset.restrict(user, perm_action)

        # Execute the action method within the registered request processors so change
        # logging and event rules fire (and are attributed to the original request_id).
        #
        # The synchronous path relies on NetBoxModelViewSet.dispatch() and DRF's
        # handle_exception() to translate exceptions into HTTP responses. Because we invoke
        # the action method directly (bypassing dispatch), we reproduce that translation here
        # so the captured result matches what the synchronous API would have returned:
        #   - APIException (incl. ValidationError, PermissionDenied, Http404) -> handle_exception()
        #   - AbortRequest / ProtectedError / RestrictedError -> exception_to_response()
        with ExitStack() as stack:
            with self._fail_on_refusal():
                stack.enter_context(apply_request_processors(drf_request, propagate_abort=True))
            try:
                # A job queued before the endpoint opted out carries no query parameter to catch.
                # Optional because run() accepts any importable viewset, not only mixin subclasses.
                if check_background := getattr(viewset, 'check_background_enabled', None):
                    check_background()
                response = getattr(viewset, action)(drf_request, **action_kwargs)
            except (APIException, Http404, PermissionDenied) as e:
                response = viewset.handle_exception(e)
            except (AbortRequest, ProtectedError, RestrictedError) as e:
                response = viewset.exception_to_response(e)
                if response is None:
                    raise

        # Capture the action's result for the polling client, in the same shape for both
        # success and failure.
        self.job.data = {
            'status_code': response.status_code,
            'data': response.data,
        }

        if response.status_code >= 400:
            # A handled rejection (4xx), not a worker crash: record a concise summary and
            # mark the job failed (JobRunner.handle reserves "errored" for unhandled crashes).
            detail = response.data.get('detail') if isinstance(response.data, dict) else None
            self.job.error = str(detail) if detail else f"Request failed with status {response.status_code}."
            raise JobFailed()
