import logging
import uuid
from dataclasses import asdict
from datetime import timedelta
from functools import cached_property, partial

import django_rq
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.postgres.fields import ArrayField
from django.core.exceptions import ValidationError
from django.core.serializers.json import DjangoJSONEncoder
from django.core.validators import MinValueValidator
from django.db import models, router, transaction
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from rq.exceptions import InvalidJobOperation
from rq.job import JobStatus

from core.choices import JobAccessChoices, JobNotificationChoices, JobStatusChoices
from core.dataclasses import JobLogEntry
from core.events import JOB_COMPLETED, JOB_ERRORED, JOB_FAILED
from core.exceptions import JobFailed
from core.models import ObjectType
from core.querysets import JobQuerySet
from core.signals import job_end, job_start
from core.utils import get_job_result_url
from extras.models import Notification
from netbox.models.features import has_feature
from utilities.json import JobLogDecoder
from utilities.rqworker import get_queue_for_model, get_rq_connection

__all__ = (
    'Job',
)


class Job(models.Model):
    """
    Tracks the lifecycle of a job which represents a background task (e.g. the execution of a custom script).
    """
    object_type = models.ForeignKey(
        to='contenttypes.ContentType',
        related_name='jobs',
        on_delete=models.CASCADE,
        blank=True,
        null=True
    )
    object_id = models.PositiveBigIntegerField(
        blank=True,
        null=True
    )
    object = GenericForeignKey(
        ct_field='object_type',
        fk_field='object_id',
        for_concrete_model=False
    )
    name = models.CharField(
        verbose_name=_('name'),
        max_length=200
    )
    source = models.CharField(
        verbose_name=_('source'),
        max_length=100,
        blank=True,
        help_text=_('Application providing the job (blank if unknown)')
    )
    is_system = models.BooleanField(
        verbose_name=_('system job'),
        blank=True,
        null=True,
        help_text=_('Whether the job runner is registered as a system job (null if unknown)')
    )
    created = models.DateTimeField(
        verbose_name=_('created'),
        auto_now_add=True
    )
    scheduled = models.DateTimeField(
        verbose_name=_('scheduled'),
        null=True,
        blank=True
    )
    interval = models.PositiveIntegerField(
        verbose_name=_('interval'),
        blank=True,
        null=True,
        validators=(
            MinValueValidator(1),
        ),
        help_text=_('Recurrence interval (in minutes)')
    )
    started = models.DateTimeField(
        verbose_name=_('started'),
        null=True,
        blank=True
    )
    completed = models.DateTimeField(
        verbose_name=_('completed'),
        null=True,
        blank=True
    )
    execution_time = models.DurationField(
        verbose_name=_('execution time'),
        null=True,
        blank=True,
        editable=False
    )
    user = models.ForeignKey(
        to=settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name='+',
        blank=True,
        null=True
    )
    status = models.CharField(
        verbose_name=_('status'),
        max_length=30,
        choices=JobStatusChoices,
        default=JobStatusChoices.STATUS_PENDING
    )
    data = models.JSONField(
        verbose_name=_('data'),
        encoder=DjangoJSONEncoder,
        null=True,
        blank=True,
    )
    error = models.TextField(
        verbose_name=_('error'),
        editable=False,
        blank=True
    )
    job_id = models.UUIDField(
        verbose_name=_('job ID'),
        unique=True
    )
    queue_name = models.CharField(
        verbose_name=_('queue name'),
        max_length=100,
        blank=True,
        help_text=_('Name of the queue in which this job was enqueued')
    )
    parent = models.ForeignKey(
        verbose_name=_('parent'),
        to='self',
        on_delete=models.SET_NULL,
        related_name='children',
        blank=True,
        null=True,
        help_text=_('The job which enqueued this job')
    )
    notifications = models.CharField(
        verbose_name=_('notifications'),
        max_length=30,
        choices=JobNotificationChoices,
        default=JobNotificationChoices.NOTIFICATION_ALWAYS
    )
    access = models.CharField(
        verbose_name=_('access'),
        max_length=30,
        choices=JobAccessChoices,
        default=JobAccessChoices.ACCESS_SHARED,
        help_text=_('Determines which users may access the job, in addition to the permissions assigned for jobs')
    )
    lifetime = models.PositiveIntegerField(
        verbose_name=_('lifetime'),
        blank=True,
        null=True,
        validators=(
            MinValueValidator(1),
        ),
        help_text=_('Time to retain the job after it finishes (in minutes)')
    )
    expires = models.DateTimeField(
        verbose_name=_('expires'),
        null=True,
        blank=True,
        editable=False
    )
    log_entries = ArrayField(
        verbose_name=_('log entries'),
        base_field=models.JSONField(
            encoder=DjangoJSONEncoder,
            decoder=JobLogDecoder,
        ),
        blank=True,
        default=list,
    )

    objects = JobQuerySet.as_manager()

    class Meta:
        ordering = ['-created']
        indexes = (
            models.Index(fields=('-created',)),  # Default ordering
            models.Index(fields=('object_type', 'object_id')),
            models.Index(fields=('expires',)),
            models.Index(fields=('source',)),
        )
        verbose_name = _('job')
        verbose_name_plural = _('jobs')

    def __str__(self):
        return self.name

    def get_absolute_url(self):
        return self._absolute_url

    def can_view_parent(self, user):
        """
        Return whether the user can view this job's parent.

        Reuse the visibility annotation when available for the same user.
        """
        if self.parent_id is None:
            return False
        if (visible := getattr(self, 'parent_is_visible', None)) is not None:
            return visible
        return Job.objects.restrict(user, 'view').filter(pk=self.parent_id).exists()

    @cached_property
    def _absolute_url(self):
        # Cached because job tables link multiple columns, and a registered result URL function may query the database
        return get_job_result_url(self) or reverse('core:job', args=[self.pk])

    def get_status_color(self):
        return JobStatusChoices.colors.get(self.status)

    def get_event_type(self):
        return {
            JobStatusChoices.STATUS_COMPLETED: JOB_COMPLETED,
            JobStatusChoices.STATUS_FAILED: JOB_FAILED,
            JobStatusChoices.STATUS_ERRORED: JOB_ERRORED,
        }.get(self.status)

    def clean(self):
        super().clean()

        # Validate the assigned object type
        if self.object_type and not has_feature(self.object_type, 'jobs'):
            raise ValidationError(
                _("Jobs cannot be assigned to this object type ({type}).").format(type=self.object_type)
            )

    def save(self, *args, **kwargs):
        # Parent is set only on creation: a worker's stale copy would otherwise overwrite SET_NULL on its deletion
        if not self._state.adding and kwargs.get('update_fields') is None:
            deferred = self.get_deferred_fields()
            kwargs['update_fields'] = [
                f.name for f in self._meta.concrete_fields
                if not f.primary_key and f.name != 'parent' and f.attname not in deferred
            ]
        super().save(*args, **kwargs)

    @property
    def lifetime_duration(self):
        if self.lifetime is None:
            return None
        return timedelta(minutes=self.lifetime)

    @property
    def duration(self):
        if not self.completed:
            return None

        start_time = self.started or self.created

        if not start_time:
            return None

        duration = self.completed - start_time
        minutes, seconds = divmod(duration.total_seconds(), 60)

        return f"{int(minutes)} minutes, {seconds:.2f} seconds"

    def _rq_job_is_live(self):
        """
        Return whether this job's RQ task may still run.

        A missing task may still be awaiting transaction commit. Callers must account for deferred enqueue callbacks.
        """
        rq_queue_name = self.queue_name or get_queue_for_model(self.object_type.model if self.object_type else None)
        queue = django_rq.get_queue(rq_queue_name)
        rq_job = queue.fetch_job(str(self.job_id))
        if rq_job is None:
            return False
        status = rq_job.get_status(refresh=False)
        if status == JobStatus.SCHEDULED and rq_job.id not in queue.scheduled_job_registry:
            # The scheduler may have queued the task since we fetched it.
            try:
                status = rq_job.get_status()
            except InvalidJobOperation:
                return False
            if status == JobStatus.SCHEDULED:
                return False
        # A single-queue worker holds the task on the intermediate queue until it marks it started
        if status == JobStatus.QUEUED and (
            queue.get_job_position(rq_job) is None and
            rq_job.id not in queue.intermediate_queue.get_job_ids()
        ):
            # A worker may have started the task since. One that has taken it but not yet started it still looks
            # lost, but Job.start() will not claim a replaced job, so the task cannot run twice.
            try:
                status = rq_job.get_status()
            except InvalidJobOperation:
                return False
            if status == JobStatus.QUEUED:
                return False
        return status not in (JobStatus.FINISHED, JobStatus.FAILED, JobStatus.STOPPED, JobStatus.CANCELED)

    def _delete_scheduled_rq_job(self):
        """
        Delete this job's RQ task if it is still scheduled.
        """
        rq_queue_name = self.queue_name or get_queue_for_model(self.object_type.model if self.object_type else None)
        rq_job = django_rq.get_queue(rq_queue_name).fetch_job(str(self.job_id))
        if rq_job and rq_job.get_status(refresh=False) == JobStatus.SCHEDULED:
            rq_job.delete(remove_from_queue=False)

    def delete(self, using=None, *args, **kwargs):
        using = using or router.db_for_write(self.__class__, instance=self)
        # Use the stored queue name, or fall back to get_queue_for_model for legacy jobs
        rq_queue_name = self.queue_name or get_queue_for_model(self.object_type.model if self.object_type else None)
        rq_job_id = str(self.job_id)

        super().delete(using, *args, **kwargs)

        # Defer cancellation until commit so a rollback preserves the task.
        # Log cancellation failures so the replacement can still be enqueued.
        transaction.on_commit(partial(self._cancel_rq_job, rq_queue_name, rq_job_id), using=using)

    @staticmethod
    def _cancel_rq_job(rq_queue_name, rq_job_id):
        """
        Cancel an RQ task if it still exists.
        """
        try:
            queue = django_rq.get_queue(rq_queue_name)
            if job := queue.fetch_job(rq_job_id):
                job.cancel()
        except InvalidJobOperation:
            # The task may have already been canceled or removed from Redis.
            pass
        except Exception:
            logging.getLogger('netbox.jobs').exception(
                "Failed to cancel RQ job %s on queue %s after deletion", rq_job_id, rq_queue_name
            )

    def _user_was_deleted(self, *, lock=False):
        """
        Return whether the job references a deleted user.

        Set lock=True to prevent deletion until the current transaction ends.
        """
        if self.user_id is None:
            return False
        # Check the write database to avoid stale results from a read replica
        using = router.db_for_write(self.__class__, instance=self)
        users = get_user_model().objects.using(using).filter(pk=self.user_id)
        if lock:
            # Allow other transactions to create foreign key references to the user
            users = users.select_for_update(no_key=True)
        return not users.exists()

    def _should_notify(self):
        """
        Return whether the job's outcome calls for a notification to its user.
        """
        return self.notifications != JobNotificationChoices.NOTIFICATION_NEVER and (
            self.notifications == JobNotificationChoices.NOTIFICATION_ALWAYS or
            self.status != JobStatusChoices.STATUS_COMPLETED
        )

    def start(self):
        """
        Claim a pending or scheduled job for execution. Return True if claimed, otherwise False.

        Raise JobFailed before sending job_start if the job's user has been deleted.
        """
        using = router.db_for_write(self.__class__, instance=self)
        started = timezone.now()
        claimed = Job.objects.using(using).filter(
            pk=self.pk,
            job_id=self.job_id,
            status__in=(JobStatusChoices.STATUS_PENDING, JobStatusChoices.STATUS_SCHEDULED),
            started__isnull=True,
        ).update(status=JobStatusChoices.STATUS_RUNNING, started=started)
        if not claimed:
            return False

        self.started = started
        self.status = JobStatusChoices.STATUS_RUNNING
        if self._user_was_deleted():
            self.error = str(_('The requesting user no longer exists.'))
            raise JobFailed()

        # Send signal
        job_start.send(self)
        return True
    start.alters_data = True

    def terminate(self, status=JobStatusChoices.STATUS_COMPLETED, error=None, *, dispatch=True):
        """
        Record the job's outcome, execution time, data and log entries.

        Set dispatch=False to defer notifications and the job_end signal.
        Raise NotUpdated if the job has been deleted.
        """
        if status not in JobStatusChoices.TERMINAL_STATE_CHOICES:
            raise ValueError(
                _("Invalid status for job termination. Choices are: {choices}").format(
                    choices=', '.join(JobStatusChoices.TERMINAL_STATE_CHOICES)
                )
            )

        # Set the job's status and completion time
        self.status = status
        if error:
            self.error = error
        self.completed = timezone.now()
        if self.started:
            self.execution_time = self.completed - self.started
        if self.lifetime:
            self.expires = self.completed + timedelta(minutes=self.lifetime)
        # Avoid restoring stale fields from the queued job (see #23981)
        update_fields = ('status', 'error', 'completed', 'execution_time', 'expires', 'data', 'log_entries')
        if dispatch and self._should_notify():
            with transaction.atomic(using=router.db_for_write(self.__class__, instance=self)):
                # Lock the user before the job, in the order a user deletion takes them
                self._user_was_deleted(lock=True)
                self.save(update_fields=update_fields)
        else:
            self.save(update_fields=update_fields)

        if dispatch:
            self._dispatch_termination()
    terminate.alters_data = True

    def _dispatch_termination(self):
        """
        Notify the owner (if any) of the job's outcome and send job_end.
        """
        notify = self._should_notify()
        using = router.db_for_write(self.__class__, instance=self)
        # Lock the user and save the notification on the same connection, so that they commit together
        with transaction.atomic(using=using):
            if self._user_was_deleted(lock=notify):
                # Prevent job_end receivers from accessing a deleted user
                self.user = None
            elif self.user and notify:
                # A Job may be terminated more than once, so update any earlier notification in place
                Notification.objects.using(using).update_or_create(
                    object_type=ObjectType.objects.get_for_model(self),
                    object_id=self.pk,
                    user=self.user,
                    defaults={
                        'event_type': self.get_event_type(),
                        'object_repr': Notification.get_object_repr(self),
                        'created': self.completed,
                        'read': None,
                    },
                )

        # Send signal
        job_end.send(self)

    def log(self, record: logging.LogRecord):
        """
        Record a LogRecord from Python's native logging in the job's log.
        """
        entry = JobLogEntry.from_logrecord(record)
        self.log_entries.append(asdict(entry))

    @classmethod
    def enqueue(
            cls,
            func,
            instance=None,
            name='',
            user=None,
            schedule_at=None,
            interval=None,
            immediate=False,
            queue_name=None,
            notifications=None,
            access=None,
            lifetime=None,
            parent=None,
            source='',
            is_system=None,
            job_data=None,
            *,
            _immediate_runs=None,
            **kwargs
    ):
        """
        Create a Job instance and enqueue a job using the given callable

        Args:
            func: The callable object to be enqueued for execution
            instance: The NetBox object to which this job pertains (optional)
            name: Name for the job (optional)
            user: The user responsible for running the job
            schedule_at: Schedule the job to be executed at the passed date and time
            interval: Recurrence interval (in minutes)
            immediate: Run the job immediately without scheduling it in the background. Should be used for interactive
                management commands only.
            notifications: Notification behavior on job completion (always, on_failure, or never)
            access: The job's access class (requester, object, or shared; defaults to shared)
            lifetime: Time to retain the job after it finishes (in minutes; optional)
            parent: The Job which is enqueuing this job (optional)
            source: Application providing the job (blank if unknown)
            is_system: Whether the runner is registered as a system job (None if unknown)
            job_data: Initial data to store on the job (optional)
        """
        if schedule_at and immediate:
            raise ValueError(_("enqueue() cannot be called with values for both schedule_at and immediate."))
        if access is None:
            access = JobAccessChoices.ACCESS_SHARED
        if access == JobAccessChoices.ACCESS_OBJECT and instance is None:
            raise ValueError(_("A job with object access must be assigned to an object."))

        if instance:
            object_type = ObjectType.objects.get_for_model(instance, for_concrete_model=False)
            object_id = instance.pk
        else:
            object_type = object_id = None
        rq_queue_name = queue_name if queue_name else get_queue_for_model(object_type.model if object_type else None)
        queue = django_rq.get_queue(rq_queue_name, connection=get_rq_connection(rq_queue_name))
        status = JobStatusChoices.STATUS_SCHEDULED if schedule_at else JobStatusChoices.STATUS_PENDING
        job = Job(
            object_type=object_type,
            object_id=object_id,
            name=name,
            source=source or '',
            is_system=is_system,
            status=status,
            scheduled=schedule_at,
            interval=interval,
            user=user,
            data=job_data,
            job_id=uuid.uuid4(),
            queue_name=rq_queue_name,
            notifications=notifications if notifications is not None else JobNotificationChoices.NOTIFICATION_ALWAYS,
            access=access,
            lifetime=lifetime,
            # Assigned by ID, so the parent instance isn't pickled into the RQ payload
            parent_id=parent.pk if parent else None,
        )
        job.full_clean()
        if job.data is not None:
            # Returned by the INSERT, so the runner gets the stored value rather than the caller's object
            job.data = models.Value(job.data, output_field=job._meta.get_field('data'))
        job.save()

        # Run synchronously, allowing enqueue_once() to finish its replacement transaction first.
        if immediate:
            run = partial(func, job_id=str(job.job_id), job=job, **kwargs)
            if _immediate_runs is None:
                run()
            else:
                _immediate_runs.append(run)

        # Schedule the job to run at a specific date & time.
        elif schedule_at:
            callback = partial(queue.enqueue_at, schedule_at, func, job_id=str(job.job_id), job=job, **kwargs)
            # Publish once the Job's write commits, which may be routed, and then the caller's default transaction
            transaction.on_commit(partial(transaction.on_commit, callback), using=job._state.db)

        # Schedule the job to run asynchronously at this first available opportunity.
        else:
            callback = partial(queue.enqueue, func, job_id=str(job.job_id), job=job, **kwargs)
            transaction.on_commit(partial(transaction.on_commit, callback), using=job._state.db)

        return job
