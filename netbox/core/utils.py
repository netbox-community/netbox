import logging
import uuid
from functools import partial

from django.core.exceptions import ImproperlyConfigured, ObjectDoesNotExist
from django.db import DatabaseError, connection, router, transaction
from django.http import Http404
from django.urls import NoReverseMatch
from django.utils.translation import gettext_lazy as _
from django_rq.queues import get_queue, get_queue_by_index, get_redis_connection
from django_rq.settings import get_queues_list, get_queues_map
from django_rq.utils import get_jobs, stop_jobs
from rq import requeue_job
from rq.exceptions import NoSuchJobError
from rq.job import Job as RQ_Job
from rq.job import JobStatus as RQJobStatus
from rq.registry import (
    DeferredJobRegistry,
    FailedJobRegistry,
    FinishedJobRegistry,
    ScheduledJobRegistry,
    StartedJobRegistry,
)

from core.choices import JobStatusChoices
from netbox.registry import registry

__all__ = (
    'delete_rq_job',
    'enqueue_rq_job',
    'get_db_schema',
    'get_job_result_url',
    'get_rq_jobs',
    'get_rq_jobs_from_status',
    'register_job_result_url',
    'requeue_rq_job',
    'stop_rq_job',
)

logger = logging.getLogger('netbox.jobs')


def get_rq_jobs():
    """
    Return a list of all RQ jobs.
    """
    jobs = set()

    for queue in get_queues_list():
        queue = get_queue(queue['name'])
        jobs.update(queue.get_jobs())

    return list(jobs)


def get_rq_jobs_from_status(queue, status):
    """
    Return the RQ jobs with the given status.
    """
    jobs = []

    try:
        registry_cls = {
            RQJobStatus.STARTED: StartedJobRegistry,
            RQJobStatus.DEFERRED: DeferredJobRegistry,
            RQJobStatus.FINISHED: FinishedJobRegistry,
            RQJobStatus.FAILED: FailedJobRegistry,
            RQJobStatus.SCHEDULED: ScheduledJobRegistry,
        }[status]
    except KeyError:
        raise Http404
    registry = registry_cls(queue.name, queue.connection)

    job_ids = registry.get_job_ids()
    if status != RQJobStatus.DEFERRED:
        jobs = get_jobs(queue, job_ids, registry)
    else:
        # Deferred jobs require special handling
        for job_id in job_ids:
            try:
                jobs.append(RQ_Job.fetch(job_id, connection=queue.connection, serializer=queue.serializer))
            except NoSuchJobError:
                pass

    if jobs and status == RQJobStatus.SCHEDULED:
        for job in jobs:
            job.scheduled_at = registry.get_scheduled_time(job)

    return jobs


def delete_rq_job(job_id):
    """
    Delete the specified RQ job.
    """
    config = get_queues_list()[0]
    try:
        job = RQ_Job.fetch(job_id, connection=get_redis_connection(config['connection_config']),)
    except NoSuchJobError:
        raise Http404(_("Job {job_id} not found").format(job_id=job_id))

    queue_index = get_queues_map()[job.origin]
    queue = get_queue_by_index(queue_index)

    # Remove job id from queue and delete the actual job
    queue.connection.lrem(queue.key, 0, job.id)
    job.delete()


def _retry_rq_job(job, queue, ended, push):
    """
    Reset the matching NetBox Job so an explicitly retried RQ task can start it, then push the task.
    """
    from core.models import Job

    using = router.db_for_write(Job)
    with transaction.atomic(using=using):
        try:
            jobs = Job.objects.using(using).filter(job_id=uuid.UUID(job.id))
        except ValueError:
            # Job.job_id is a UUID, other task IDs cannot match
            jobs = Job.objects.none()
        # Lock the Job before checking the task, so no worker claims it in between
        if jobs.select_for_update().exists() and ended() and job.id not in queue.started_job_registry:
            jobs.update(
                status=JobStatusChoices.STATUS_PENDING,
                started=None,
                completed=None,
                execution_time=None,
                expires=None,
                error='',
                data=None,
                log_entries=[],
            )
        # A worker must see the reset, so push only once it commits
        transaction.on_commit(push, using=using)


def requeue_rq_job(job_id):
    """
    Requeue the specified RQ job.
    """
    config = get_queues_list()[0]
    try:
        job = RQ_Job.fetch(job_id, connection=get_redis_connection(config['connection_config']),)
    except NoSuchJobError:
        raise Http404(_("Job {id} not found.").format(id=job_id))

    queue_index = get_queues_map()[job.origin]
    queue = get_queue_by_index(queue_index)

    _retry_rq_job(
        job,
        queue,
        # requeue_job() raises for a task outside the failed registry
        ended=lambda: job.id in queue.failed_job_registry,
        push=partial(requeue_job, job_id, connection=queue.connection, serializer=queue.serializer),
    )


def enqueue_rq_job(job_id):
    """
    Enqueue the specified RQ job.
    """
    config = get_queues_list()[0]
    try:
        job = RQ_Job.fetch(job_id, connection=get_redis_connection(config['connection_config']),)
    except NoSuchJobError:
        raise Http404(_("Job {id} not found.").format(id=job_id))

    queue_index = get_queues_map()[job.origin]
    queue = get_queue_by_index(queue_index)

    _retry_rq_job(
        job,
        queue,
        ended=lambda: job.get_status() in (RQJobStatus.FINISHED, RQJobStatus.FAILED, RQJobStatus.STOPPED),
        push=partial(_push_rq_job, queue, job),
    )


def _push_rq_job(queue, job):
    """
    Enqueue the RQ job regardless of its dependencies.
    """
    try:
        # _enqueue_job is new in RQ 1.14, this is used to enqueue
        # job regardless of its dependencies
        queue._enqueue_job(job)
    except AttributeError:
        queue.enqueue_job(job)

    # Remove job from correct registry if needed
    if job.get_status() == RQJobStatus.DEFERRED:
        registry = DeferredJobRegistry(queue.name, queue.connection)
        registry.remove(job)
    elif job.get_status() == RQJobStatus.FINISHED:
        registry = FinishedJobRegistry(queue.name, queue.connection)
        registry.remove(job)
    elif job.get_status() == RQJobStatus.SCHEDULED:
        registry = ScheduledJobRegistry(queue.name, queue.connection)
        registry.remove(job)


def stop_rq_job(job_id):
    """
    Stop the specified RQ job.
    """
    config = get_queues_list()[0]
    try:
        job = RQ_Job.fetch(job_id, connection=get_redis_connection(config['connection_config']),)
    except NoSuchJobError:
        raise Http404(_("Job {job_id} not found").format(job_id=job_id))

    queue_index = get_queues_map()[job.origin]
    queue = get_queue_by_index(queue_index)

    return stop_jobs(queue, job_id)[0]


def get_db_schema():
    """
    Query the current PostgreSQL schema and return a list of tables, each with its columns and
    indexes. Returns an empty list if the database is not accessible.
    """
    db_schema = []
    try:
        with connection.cursor() as cursor:
            cursor.execute("""
                SELECT table_name, column_name, data_type, is_nullable, column_default
                FROM information_schema.columns
                WHERE table_schema = current_schema()
                ORDER BY table_name, ordinal_position
            """)
            columns_by_table = {}
            for table_name, column_name, data_type, is_nullable, column_default in cursor.fetchall():
                columns_by_table.setdefault(table_name, []).append({
                    'name': column_name,
                    'type': data_type,
                    'nullable': is_nullable == 'YES',
                    'default': column_default,
                })

            cursor.execute("""
                SELECT tablename, indexname, indexdef
                FROM pg_indexes
                WHERE schemaname = current_schema()
                ORDER BY tablename, indexname
            """)
            indexes_by_table = {}
            for table_name, index_name, index_def in cursor.fetchall():
                indexes_by_table.setdefault(table_name, []).append({
                    'name': index_name,
                    'definition': index_def,
                })

        for table_name in sorted(columns_by_table.keys()):
            db_schema.append({
                'name': table_name,
                'columns': columns_by_table[table_name],
                'indexes': indexes_by_table.get(table_name, []),
            })
    except DatabaseError:
        pass
    return db_schema


def register_job_result_url(model, job_name=None, *, raise_exceptions=False):
    """
    Decorator for registering a function which returns the URL of the results page for background jobs associated
    with objects of the given model (and optionally, having the given name). The model may be passed as a class or as
    a string in the form "<app_label>.<model_name>".

    The function must accept a Job instance and return either a URL, or None to defer to the next applicable function
    (and ultimately to the generic job view). A function registered for a specific job name takes precedence over one
    registered for the model alone.

        @register_job_result_url(MyModel, job_name='My Job')
        def my_job_result_url(job):
            return reverse('plugins:myplugin:mymodel_results', args=[job.object_id])

    If raise_exceptions is True, exceptions raised by the function propagate instead of being logged. NetBox's own
    registrations set it, so that core bugs aren't masked.
    """
    if isinstance(model, str):
        if len(parts := model.split('.')) != 2 or not all(parts):
            raise ImproperlyConfigured(f"Invalid model label {model!r}: must be in the form <app_label>.<model_name>.")
        label = model.lower()
    else:
        label = model._meta.label_lower
    key = (label, job_name)

    def _wrapper(func):
        if key in registry['job_result_urls']:
            raise ImproperlyConfigured(
                f"A job result URL function is already registered for model {label} and job name {job_name!r}."
            )
        registry['job_result_urls'][key] = (func, raise_exceptions)
        return func

    return _wrapper


def get_job_result_url(job):
    """
    Return the URL provided by the first applicable job result URL function registered for the given Job, if any.
    """
    if not job.object_type:
        return None
    model = f'{job.object_type.app_label}.{job.object_type.model}'
    for key in ((model, job.name), (model, None)):
        if not (registration := registry['job_result_urls'].get(key)):
            continue
        func, raise_exceptions = registration
        try:
            if url := func(job):
                return url
        except Exception as e:
            # A failing function must not break the rendering of jobs lists or notifications.
            if raise_exceptions:
                raise
            if isinstance(e, (NoReverseMatch, ObjectDoesNotExist)):
                logger.warning(
                    "Failed to resolve the result URL for job %s using %r: %s", job.pk, func, e,
                    exc_info=logger.isEnabledFor(logging.DEBUG)
                )
            else:
                logger.exception("Error resolving the result URL for job %s using %r", job.pk, func)
    return None
