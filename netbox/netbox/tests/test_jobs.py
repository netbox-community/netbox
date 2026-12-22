import inspect
import re
import uuid
import warnings
from contextlib import contextmanager
from datetime import timedelta
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.db import DEFAULT_DB_ALIAS, DatabaseError, OperationalError, connection, connections, transaction
from django.db.models.signals import post_save, pre_delete
from django.test import RequestFactory, SimpleTestCase, TestCase, tag
from django.urls import reverse
from django.utils import timezone
from django_pg_utils import advisory_lock
from django_rq import get_queue
from redis.exceptions import ConnectionError as RedisConnectionError
from rq import Queue
from rq.intermediate_queue import IntermediateQueue
from rq.job import JobStatus

from core.choices import JobAccessChoices, JobIntervalChoices, JobStatusChoices
from core.events import JOB_COMPLETED, JOB_FAILED
from core.exceptions import JobFailed
from core.jobs import SyncDataSourceJob, SystemHousekeepingJob
from core.models import DataSource, Job
from core.signals import job_end, job_start
from dcim.models import Site
from dcim.views import SiteBulkEditView
from extras.jobs import ScriptJob
from extras.models import Notification
from netbox.tests.dummy_plugin.jobs import DummySystemJob
from users.models import User
from utilities.exceptions import AbortRequest
from utilities.request import copy_safe_request
from utilities.testing import disable_logging, disable_warnings, simulate_autocommit
from utilities.testing.mixins import RQQueueTestMixin

from ..jobs import *
from ..jobs import _INSTALL_ROOT, RQ_ENQUEUE_KWARGS


def _noop():
    """A no-op callable used to register a real RQ job in tests."""
    pass


class TestJobRunner(JobRunner):

    def run(self, *args, **kwargs):
        if kwargs.get('make_fail', False):
            raise JobFailed()
        self.logger.debug("Debug message")
        self.logger.info("Info message")
        self.logger.warning("Warning message")
        self.logger.error("Error message")


@system_job(interval=60)
class TestSystemJobRunner(JobRunner):

    def run(self, *args, **kwargs):
        pass


ROUTED_ALIAS = 'routed'


class JobRouter:
    """
    Route Job queries to a second connection, as a plugin's router may.
    """
    def db_for_read(self, model, **hints):
        return ROUTED_ALIAS if model is Job else None

    db_for_write = db_for_read


class SameDatabaseJobRouter(JobRouter):
    """
    Route jobs through a second connection to the same database.
    """
    def allow_relation(self, obj1, obj2, **hints):
        return True


class ReplicaJobRouter:
    """
    Read Job rows from a second connection, as a router to a lagging replica may.
    """
    def db_for_read(self, model, **hints):
        return ROUTED_ALIAS if model is Job else None


class ReservedKwargsTestCase(SimpleTestCase):

    def test_run_accepting_reserved_kwargs_warns(self):
        with self.assertWarnsMessage(
            UserWarning, 'accepts the reserved keyword arguments job_data, rate_limit, source'
        ):
            class ReservedJobRunner(JobRunner):
                def run(self, data, source=None, rate_limit=None, job_data=None, **kwargs):
                    pass

    def test_run_accepting_explicit_rq_arguments_warns(self):
        # Either name switches RQ to explicit arguments
        with self.assertWarnsMessage(UserWarning, 'accepts the reserved keyword arguments kwargs'):
            class KwargsJobRunner(JobRunner):
                def run(self, data, kwargs=None):
                    pass

    def test_warning_points_at_class_definition(self):
        with self.assertWarns(UserWarning) as cm:
            class ReservedJobRunner(JobRunner):
                def run(self, data, source=None, **kwargs):
                    pass
        self.assertEqual(cm.filename, __file__)

    def test_subclass_inheriting_run_does_not_warn(self):
        with self.assertWarns(UserWarning):
            class ReservedJobRunner(JobRunner):
                def run(self, data, source=None, **kwargs):
                    pass
        with warnings.catch_warnings():
            warnings.simplefilter('error')

            class ChildJobRunner(ReservedJobRunner):
                pass

    def test_rq_enqueue_kwargs_match_rq(self):
        source = inspect.getsource(Queue.parse_args)
        consumed = set(re.findall(r"kwargs\.pop\('(\w+)'", source))
        self.assertEqual(RQ_ENQUEUE_KWARGS, consumed)

    def test_run_without_reserved_kwargs_does_not_warn(self):
        with warnings.catch_warnings():
            warnings.simplefilter('error')

            class PlainJobRunner(JobRunner):
                def run(self, data, commit=True, *args, **kwargs):
                    pass


class BaseJobRunnerTestCase(RQQueueTestMixin, TestCase):

    @staticmethod
    def get_schedule_at(offset=1):
        # Schedule jobs a week in advance to avoid accidentally running jobs on worker nodes used for testing.
        return timezone.now() + timedelta(weeks=offset)


class JobRunnerTestCase(BaseJobRunnerTestCase):
    """
    Test the internal logic of `JobRunner`.
    """

    def test_name_default(self):
        self.assertEqual(TestJobRunner.name, TestJobRunner.__name__)

    def test_name_set(self):
        class NamedJobRunner(TestJobRunner):
            class Meta:
                name = 'TestName'

        self.assertEqual(NamedJobRunner.name, 'TestName')

    def test_source(self):
        """A runner's source is the application providing it, resolved without database queries."""
        class PluginJobRunner(TestJobRunner):
            __module__ = DummySystemJob.__module__

        class ExternalJobRunner(TestJobRunner):
            __module__ = 'unregistered_app.jobs'

        expected = {
            TestJobRunner: 'netbox',
            AsyncAPIJob: 'netbox',
            ScriptJob: 'netbox',
            SyncDataSourceJob: 'netbox',
            DummySystemJob: 'dummy_plugin',
            PluginJobRunner: 'dummy_plugin',
            ExternalJobRunner: '',
        }
        with self.assertNumQueries(0):
            for runner, source in expected.items():
                with self.subTest(runner=runner.__name__):
                    self.assertEqual(runner.source, source)

    def test_handle(self):
        job = TestJobRunner.enqueue(immediate=True)
        job.refresh_from_db()

        # Check job status
        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)

        # Check logging
        self.assertEqual(len(job.log_entries), 4)
        self.assertEqual(job.log_entries[0]['message'], "Debug message")
        self.assertEqual(job.log_entries[1]['message'], "Info message")
        self.assertEqual(job.log_entries[2]['message'], "Warning message")
        self.assertEqual(job.log_entries[3]['message'], "Error message")

    def test_handle_failed(self):
        with disable_warnings('netbox.jobs'):
            job = TestJobRunner.enqueue(immediate=True, make_fail=True)

        self.assertEqual(job.status, JobStatusChoices.STATUS_FAILED)

    def test_handle_refused(self):
        """AbortRequest raised by a request processor fails the job."""
        class RefusedJobRunner(TestJobRunner):
            def run(self, *args, **kwargs):
                with self._fail_on_refusal():
                    raise AbortRequest('Refused')

        with disable_warnings('netbox.jobs'):
            job = RefusedJobRunner.enqueue(immediate=True)

        self.assertEqual(job.status, JobStatusChoices.STATUS_FAILED)
        self.assertEqual(job.error, 'Refused')

    def test_handle_abort_request_outside_processors(self):
        """AbortRequest raised by the job itself still errors the job."""
        class AbortingJobRunner(TestJobRunner):
            def run(self, *args, **kwargs):
                raise AbortRequest('Refused')

        job = AbortingJobRunner.enqueue(immediate=True)

        self.assertEqual(job.status, JobStatusChoices.STATUS_ERRORED)
        self.assertIn('Traceback', job.log_entries[0]['message'])

    def test_handle_existing_notification(self):
        """A Job whose owner already has a notification for it completes."""
        user = User.objects.create_user(username='job-existing-notification')
        job = Job.objects.create(name=TestJobRunner.name, job_id=uuid.uuid4(), user=user)
        notification = Notification.objects.create(user=user, object=job, event_type=JOB_FAILED)

        TestJobRunner.handle(job)

        job.refresh_from_db()
        notification.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)
        self.assertEqual(job.error, '')
        self.assertEqual(notification.event_type, JOB_COMPLETED)

    def test_handle_errored(self):
        class ErroredJobRunner(TestJobRunner):
            EXP = Exception('Test error')

            def run(self, *args, **kwargs):
                raise self.EXP

        job = ErroredJobRunner.enqueue(immediate=True)

        self.assertEqual(job.status, JobStatusChoices.STATUS_ERRORED)
        self.assertEqual(job.error, repr(ErroredJobRunner.EXP))
        self.assertEqual(len(job.log_entries), 1)
        self.assertEqual(job.log_entries[0]['level'], 'error')
        tb_message = job.log_entries[0]['message']
        self.assertIn('Traceback', tb_message)
        self.assertIn('Test error', tb_message)
        self.assertNotIn(_INSTALL_ROOT, tb_message)

    def test_handle_deleted_job(self):
        """A Job deleted after its task was queued neither runs nor reschedules."""
        job = Job.objects.create(name=TestJobRunner.name, job_id=uuid.uuid4(), interval=60)
        stale_job = Job.objects.get(pk=job.pk)
        job.delete()

        with (
            patch.object(TestJobRunner, 'run') as run,
            patch.object(TestJobRunner, 'enqueue') as enqueue,
            patch('core.models.jobs.job_start') as job_start,
            patch('core.models.jobs.job_end') as job_end,
            self.assertLogs('netbox.jobs', 'WARNING'),
        ):
            TestJobRunner.handle(stale_job)

        run.assert_not_called()
        enqueue.assert_not_called()
        job_start.send.assert_not_called()
        job_end.send.assert_not_called()
        self.assertFalse(Job.objects.filter(pk=stale_job.pk).exists())

    @tag('regression')  # Ref: #23844
    def test_handle_job_deleted_during_run(self):
        """A Job deleted while running is not re-created and keeps its schedule."""
        for interval in (None, 60):
            with self.subTest(interval=interval):
                job = Job.objects.create(name=f'Deleted job {interval}', job_id=uuid.uuid4(), interval=interval)

                def delete_job():
                    Job.objects.get(pk=job.pk).delete()

                with (
                    patch.object(TestJobRunner, 'run', side_effect=delete_job),
                    patch.object(job, '_dispatch_termination') as dispatch,
                    self.assertLogs('netbox.jobs', 'WARNING'),
                ):
                    TestJobRunner.handle(job)

                self.assertFalse(Job.objects.filter(pk=job.pk).exists())
                dispatch.assert_not_called()
                successors = Job.objects.filter(name=job.name).values_list('status', 'interval')
                self.assertEqual(list(successors), [(JobStatusChoices.STATUS_SCHEDULED, 60)] if interval else [])

    @tag('regression')  # Ref: #23981
    def test_handle_deleted_user(self):
        """A Job whose user was deleted before or during its run ends without a successor or notification."""
        for interval in (None, 60):
            for when in ('before', 'during'):
                with self.subTest(interval=interval, when=when):
                    user = User.objects.create_user(username='job-owner')
                    with self.captureOnCommitCallbacks(execute=True):
                        job = TestJobRunner.enqueue(user=user, interval=interval)

                    # The queued task keeps a copy of the Job with its original user
                    with patch.object(TestJobRunner, 'run') as run, disable_logging():
                        if when == 'before':
                            user.delete()
                        else:
                            run.side_effect = user.delete
                        self.run_rq_jobs()

                    job.refresh_from_db()
                    self.assertTrue(get_queue(job.queue_name).fetch_job(str(job.job_id)).is_finished)
                    self.assertIsNone(job.user_id)
                    self.assertIsNotNone(job.completed)
                    if when == 'before':
                        run.assert_not_called()
                        self.assertEqual(job.status, JobStatusChoices.STATUS_FAILED)
                        self.assertIn('no longer exists', job.error)
                    else:
                        run.assert_called_once()
                        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)
                    if interval:
                        self.assertIn('no longer exists', job.log_entries[-1]['message'])
                    active = TestJobRunner.get_jobs().filter(status__in=JobStatusChoices.ENQUEUED_STATE_CHOICES)
                    self.assertFalse(active.exists())
                    self.assertFalse(Notification.objects.filter(object_id=job.pk).exists())

    @tag('regression')  # Ref: #23981
    def test_handle_deleted_user_skips_job_start(self):
        """A Job loaded before its user was deleted fails without sending job_start."""
        user = User.objects.create_user(username='job-owner')
        job = Job.objects.create(name=TestJobRunner.name, job_id=uuid.uuid4(), user=user)
        stale_job = Job.objects.get(pk=job.pk)
        User.objects.filter(pk=user.pk).delete()

        with (
            patch.object(TestJobRunner, 'run') as run,
            patch.object(job_start, 'send', wraps=job_start.send) as send_start,
            disable_warnings('netbox.jobs'),
        ):
            TestJobRunner.handle(stale_job)

        run.assert_not_called()
        send_start.assert_not_called()
        stale_job.refresh_from_db()
        self.assertEqual(stale_job.status, JobStatusChoices.STATUS_FAILED)
        self.assertIn('no longer exists', stale_job.error)

    @tag('regression')  # Ref: #23981
    def test_handle_deleted_user_refreshed_during_run(self):
        """Refreshing a job after its user is deleted does not allow it to be rescheduled."""
        user = User.objects.create_user(username='job-owner')
        job = TestJobRunner.enqueue(interval=60, user=user)
        saved_users = []

        def delete_user_and_refresh():
            User.objects.filter(pk=user.pk).delete()
            job.refresh_from_db(fields=['user'])

        def record_user(sender, instance, **kwargs):
            saved_users.append(instance.user)

        post_save.connect(record_user, sender=Job)
        try:
            with patch.object(TestJobRunner, 'run', side_effect=delete_user_and_refresh), disable_logging():
                TestJobRunner.handle(job)
        finally:
            post_save.disconnect(record_user, sender=Job)

        self.assertEqual(saved_users, [None])
        self.assertFalse(TestJobRunner.get_jobs().exclude(pk=job.pk).exists())
        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)
        self.assertIn('no longer exists', job.log_entries[-1]['message'])

    def test_handle_non_waiting_job(self):
        """A running or terminated Job neither runs nor reschedules and keeps its row."""
        for status in (JobStatusChoices.STATUS_RUNNING, *JobStatusChoices.TERMINAL_STATE_CHOICES):
            with self.subTest(status=status):
                job = Job.objects.create(name=TestJobRunner.name, job_id=uuid.uuid4(), interval=60)
                Job.objects.filter(pk=job.pk).update(status=status)
                original = Job.objects.filter(pk=job.pk).values().get()

                with (
                    patch.object(TestJobRunner, 'run') as run,
                    patch.object(TestJobRunner, 'enqueue') as enqueue,
                    patch('core.models.jobs.job_start') as job_start,
                    patch('core.models.jobs.job_end') as job_end,
                    self.assertLogs('netbox.jobs', 'WARNING'),
                ):
                    TestJobRunner.handle(job)

                run.assert_not_called()
                enqueue.assert_not_called()
                job_start.send.assert_not_called()
                job_end.send.assert_not_called()
                self.assertEqual(Job.objects.filter(pk=job.pk).values().get(), original)

    def test_handle_finished_job(self):
        """A finished Job handed to handle() again neither runs nor reschedules."""
        job = Job.objects.create(
            name=TestJobRunner.name,
            job_id=uuid.uuid4(),
            interval=60,
            status=JobStatusChoices.STATUS_COMPLETED,
            started=timezone.now(),
            completed=timezone.now(),
        )

        with (
            patch.object(TestJobRunner, 'run') as run,
            patch.object(TestJobRunner, 'enqueue') as enqueue,
            self.assertLogs('netbox.jobs', 'WARNING'),
        ):
            TestJobRunner.handle(job)

        run.assert_not_called()
        enqueue.assert_not_called()

    def test_handle_same_job_twice(self):
        """A second copy of a Job's task does not run it again."""
        job = Job.objects.create(name=TestJobRunner.name, job_id=uuid.uuid4(), interval=60)
        stale_job = Job.objects.get(pk=job.pk)

        with (
            patch.object(TestJobRunner, 'run') as run,
            patch.object(TestJobRunner, 'enqueue') as enqueue,
        ):
            TestJobRunner.handle(job)
            with self.assertLogs('netbox.jobs', 'WARNING'):
                TestJobRunner.handle(stale_job)

        run.assert_called_once_with()
        enqueue.assert_called_once()
        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)

    def test_handle_start_signal_error(self):
        """A failing job_start receiver ends the Job errored and keeps its schedule."""
        job = Job.objects.create(name=TestJobRunner.name, job_id=uuid.uuid4(), interval=60)
        error = RuntimeError('Simulated receiver error')

        with (
            patch('core.models.jobs.job_start.send', side_effect=error),
            patch.object(TestJobRunner, 'run') as run,
            patch.object(TestJobRunner, 'enqueue') as enqueue,
        ):
            TestJobRunner.handle(job)

        run.assert_not_called()
        enqueue.assert_called_once()
        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_ERRORED)
        self.assertEqual(job.error, repr(error))

    def test_handle_claim_error(self):
        """A Job whose claim raises ends errored and schedules no successor."""
        job = Job.objects.create(name=TestJobRunner.name, job_id=uuid.uuid4(), interval=60)
        error = DatabaseError('Simulated database error')

        with (
            patch.object(Job, 'start', side_effect=error),
            patch.object(TestJobRunner, 'run') as run,
            patch.object(TestJobRunner, 'enqueue') as enqueue,
        ):
            TestJobRunner.handle(job)

        run.assert_not_called()
        enqueue.assert_not_called()
        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_ERRORED)
        self.assertEqual(job.error, repr(error))

    @tag('regression')  # Ref: #23535
    def test_handle_reschedules_before_terminating(self):
        """A periodic job's successor exists when job_end is sent."""
        outcomes = (
            (None, JobStatusChoices.STATUS_COMPLETED),
            (JobFailed(), JobStatusChoices.STATUS_FAILED),
            (RuntimeError('Simulated run error'), JobStatusChoices.STATUS_ERRORED),
        )
        for run_error, status in outcomes:
            with self.subTest(status=status):
                instance = DataSource.objects.create(name=f'Source {status}', type='local')
                job = TestJobRunner.enqueue(instance, interval=60, schedule_at=self.get_schedule_at())
                observed = []

                def record_end(sender, **kwargs):
                    waiting = TestJobRunner.get_jobs(instance).filter(
                        status__in=JobStatusChoices.ENQUEUED_STATE_CHOICES,
                    )
                    observed.append((Job.objects.get(pk=sender.pk).status, list(waiting.values_list('pk', flat=True))))

                job_end.connect(record_end, sender=job)
                try:
                    with patch.object(TestJobRunner, 'run', side_effect=run_error), disable_warnings('netbox.jobs'):
                        TestJobRunner.handle(job)
                finally:
                    job_end.disconnect(record_end, sender=job)

                successor = TestJobRunner.get_jobs(instance).exclude(pk=job.pk).get()
                self.assertEqual(observed, [(status, [successor.pk])])
                self.assertEqual((successor.status, successor.interval), (JobStatusChoices.STATUS_SCHEDULED, 60))

    def test_handle_reschedules_with_parent(self):
        """A recurring job's successor keeps its parent, unless the parent has been deleted."""
        parent = Job.objects.create(name='Parent', job_id=uuid.uuid4())
        for delete_parent in (False, True):
            with self.subTest(delete_parent=delete_parent):
                # Assigned by ID, as in an enqueued job's RQ payload
                job = Job.objects.create(
                    name=TestJobRunner.name, interval=60, job_id=uuid.uuid4(), parent_id=parent.pk
                )
                if delete_parent:
                    with patch('core.models.jobs.django_rq.get_queue'):
                        parent.delete()

                with patch.object(TestJobRunner, 'run'):
                    TestJobRunner.handle(job)

                successor = Job.objects.filter(
                    name=TestJobRunner.name, status=JobStatusChoices.STATUS_SCHEDULED
                ).exclude(pk=job.pk).latest('created')
                self.assertEqual(successor.parent_id, None if delete_parent else parent.pk)
                successor.delete()

    def test_handle_reschedule_keeps_access(self):
        """A periodic job's successor has the same access class."""
        instance = DataSource.objects.create(name='Data Source 1', type='local')
        job = TestJobRunner.enqueue(
            instance, interval=60, schedule_at=self.get_schedule_at(), access=JobAccessChoices.ACCESS_REQUESTER
        )
        TestJobRunner.handle(job)

        successor = TestJobRunner.get_jobs(instance).exclude(pk=job.pk).get()
        self.assertEqual(successor.access, JobAccessChoices.ACCESS_REQUESTER)

    def test_handle_sets_expiration(self):
        """A job with a lifetime expires that long after it finishes."""
        job = TestJobRunner.enqueue(immediate=True, lifetime=60)
        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)
        self.assertEqual(job.expires, job.completed + timedelta(minutes=60))

    def test_handle_reschedule_keeps_lifetime(self):
        """A periodic job's successor has the same lifetime, and doesn't expire until it finishes."""
        instance = DataSource.objects.create(name='Data Source 1', type='local')
        job = TestJobRunner.enqueue(instance, interval=60, schedule_at=self.get_schedule_at(), lifetime=30)
        TestJobRunner.handle(job)

        successor = TestJobRunner.get_jobs(instance).exclude(pk=job.pk).get()
        self.assertEqual(successor.lifetime, 30)
        self.assertIsNone(successor.expires)

    def test_handle_reschedule_keeps_classification(self):
        """A recurring job's successor keeps its source and system classification."""
        for runner, is_system in ((TestJobRunner, True), (TestSystemJobRunner, False)):
            with self.subTest(runner=runner.__name__):
                job = runner.enqueue(
                    interval=60, schedule_at=self.get_schedule_at(), source='retired_plugin', is_system=is_system
                )

                runner.handle(job)

                successor = runner.get_jobs().exclude(pk=job.pk).get()
                self.assertEqual(successor.source, 'retired_plugin')
                self.assertIs(successor.is_system, is_system)

    def test_handle_reschedule_classifies_legacy_job(self):
        """An unclassified job's successor is classified, and the job itself stays unclassified."""
        for runner, source, is_system in ((TestJobRunner, 'netbox', False), (DummySystemJob, 'dummy_plugin', True)):
            with self.subTest(runner=runner.__name__):
                Job.objects.create(name=runner.name, job_id=uuid.uuid4(), interval=60)
                # As unpickled from an RQ payload created before the fields existed
                job = Job.objects.defer('source', 'is_system').get(name=runner.name)

                runner.handle(job)

                successor = runner.get_jobs().exclude(pk=job.pk).get()
                self.assertEqual(successor.source, source)
                self.assertIs(successor.is_system, is_system)
                job.refresh_from_db()
                self.assertEqual(job.source, '')
                self.assertIsNone(job.is_system)

    def test_handle_reschedule_omits_job_data(self):
        """A periodic job's successor starts without the job's data."""
        job = TestJobRunner.enqueue(interval=60, schedule_at=self.get_schedule_at(), job_data={'revision': 1})
        TestJobRunner.handle(job)

        successor = TestJobRunner.get_jobs().exclude(pk=job.pk).get()
        self.assertEqual(job.data, {'revision': 1})
        self.assertIsNone(successor.data)

    def test_handle_object_job_without_object_is_not_rescheduled(self):
        """A periodic object job whose assigned object is gone completes without being rescheduled."""
        instance = DataSource.objects.create(name='Data Source 1', type='local')
        job = TestJobRunner.enqueue(
            instance, interval=60, schedule_at=self.get_schedule_at(), access=JobAccessChoices.ACCESS_OBJECT
        )
        # Point the job at an object which doesn't exist
        Job.objects.filter(pk=job.pk).update(object_id=instance.pk + 1000)
        job = Job.objects.get(pk=job.pk)

        with disable_logging():
            TestJobRunner.handle(job)

        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)
        self.assertIn('not rescheduled', job.log_entries[-1]['message'])
        self.assertEqual(Job.objects.count(), 1)

    def test_handle_keeps_run_outcome_when_reschedule_is_invalid(self):
        """A reschedule rejected as invalid keeps the run's outcome and ends the job once."""
        user = User.objects.create_user(username='job-owner')
        outcomes = (
            (None, JobStatusChoices.STATUS_COMPLETED),
            (JobFailed(), JobStatusChoices.STATUS_FAILED),
            (RuntimeError('Simulated run error'), JobStatusChoices.STATUS_ERRORED),
        )
        for run_error, status in outcomes:
            with self.subTest(status=status):
                instance = DataSource.objects.create(name=f'Source {status}', type='local')
                job = TestJobRunner.enqueue(instance, interval=60, user=user)

                with (
                    patch.object(TestJobRunner, 'run', side_effect=run_error),
                    patch.object(TestJobRunner, 'enqueue', side_effect=ValidationError('Simulated validation error')),
                    patch.object(job_end, 'send', wraps=job_end.send) as send_end,
                    disable_logging(),
                ):
                    TestJobRunner.handle(job)

                job.refresh_from_db()
                self.assertEqual(job.status, status)
                self.assertEqual(job.error, repr(run_error) if status == JobStatusChoices.STATUS_ERRORED else '')
                self.assertEqual(job.log_entries[-1]['level'], 'error')
                self.assertIn('Simulated validation error', job.log_entries[-1]['message'])
                self.assertEqual(TestJobRunner.get_jobs(instance).count(), 1)
                send_end.assert_called_once_with(job)
                self.assertEqual(Notification.objects.filter(user=user, object_id=job.pk).count(), 1)

    @tag('regression')  # Ref: #23844
    def test_handle_deleted_job_with_invalid_reschedule(self):
        """A reschedule rejected as invalid does not re-create a Job deleted while running."""
        job = Job.objects.create(name=TestJobRunner.name, job_id=uuid.uuid4(), interval=60)

        def delete_job():
            Job.objects.get(pk=job.pk).delete()

        with (
            patch.object(TestJobRunner, 'run', side_effect=delete_job),
            patch.object(TestJobRunner, 'enqueue', side_effect=ValidationError('Simulated validation error')),
            patch.object(job, '_dispatch_termination') as dispatch,
            disable_logging(),
        ):
            TestJobRunner.handle(job)

        self.assertIn('Simulated validation error', job.log_entries[-1]['message'])
        self.assertFalse(Job.objects.filter(pk=job.pk).exists())
        dispatch.assert_not_called()

    @tag('regression')  # Ref: #23981
    def test_handle_user_deleted_during_rejected_reschedule(self):
        """A rejected reschedule does not restore a user deleted during rescheduling."""
        user = User.objects.create_user(username='job-owner')
        job = TestJobRunner.enqueue(interval=60, user=user)

        def delete_user_and_reject(*args, **kwargs):
            User.objects.filter(pk=user.pk).delete()
            raise ValidationError('Simulated validation error')

        with (
            patch.object(TestJobRunner, 'run'),
            patch.object(TestJobRunner, 'enqueue', side_effect=delete_user_and_reject),
            disable_logging(),
        ):
            TestJobRunner.handle(job)

        job.refresh_from_db()
        self.assertIsNone(job.user_id)

    def test_handle_terminates_job_when_reschedule_fails(self):
        """An unexpected reschedule failure still ends the job once, then propagates."""
        user = User.objects.create_user(username='job-owner')
        job = TestJobRunner.enqueue(interval=60, user=user)

        with (
            patch.object(TestJobRunner, 'run'),
            patch.object(TestJobRunner, 'enqueue', side_effect=RuntimeError('Simulated queue error')),
            patch.object(job_end, 'send', wraps=job_end.send) as send_end,
            self.assertRaisesMessage(RuntimeError, 'Simulated queue error'),
        ):
            TestJobRunner.handle(job)

        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)
        self.assertIsNotNone(job.completed)
        send_end.assert_called_once_with(job)
        self.assertEqual(Notification.objects.filter(user=user, object_id=job.pk).count(), 1)

    def test_handle_deleted_job_with_reschedule_error(self):
        """An unexpected reschedule failure still propagates for a Job deleted while running."""
        job = Job.objects.create(name=TestJobRunner.name, job_id=uuid.uuid4(), interval=60)

        def delete_job():
            Job.objects.get(pk=job.pk).delete()

        with (
            patch.object(TestJobRunner, 'run', side_effect=delete_job),
            patch.object(TestJobRunner, 'enqueue', side_effect=RuntimeError('Simulated queue error')),
            patch.object(job, '_dispatch_termination') as dispatch,
            disable_warnings('netbox.jobs'),
            self.assertRaisesMessage(RuntimeError, 'Simulated queue error'),
        ):
            TestJobRunner.handle(job)

        self.assertFalse(Job.objects.filter(pk=job.pk).exists())
        dispatch.assert_not_called()

    def test_handle_terminates_job_once_when_end_receiver_fails(self):
        """A failing job_end receiver after a successful run leaves the job completed and propagates."""
        user = User.objects.create_user(username='job-owner')
        job = TestJobRunner.enqueue(user=user)

        with (
            patch.object(TestJobRunner, 'run'),
            patch.object(job_end, 'send', side_effect=RuntimeError('Simulated receiver error')) as send_end,
            self.assertRaisesMessage(RuntimeError, 'Simulated receiver error'),
        ):
            TestJobRunner.handle(job)

        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)
        send_end.assert_called_once_with(job)
        self.assertEqual(Notification.objects.filter(user=user, object_id=job.pk).count(), 1)

    def test_handle_propagates_interrupt_and_reschedules(self):
        """An interrupted run propagates the interrupt, records no outcome and still schedules the successor."""
        instance = DataSource.objects.create(name='Interrupted Source', type='local')
        job = TestJobRunner.enqueue(instance, interval=60, schedule_at=self.get_schedule_at())

        with patch.object(TestJobRunner, 'run', side_effect=SystemExit), self.assertRaises(SystemExit):
            TestJobRunner.handle(job)

        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_RUNNING)
        self.assertIsNone(job.completed)
        successor = TestJobRunner.get_jobs(instance).exclude(pk=job.pk).get()
        self.assertEqual((successor.status, successor.interval), (JobStatusChoices.STATUS_SCHEDULED, 60))

    def test_handle_keeps_reschedule_error_after_interrupt(self):
        """An interrupted Job keeps the error of a rejected reschedule without recording an outcome."""
        job = Job.objects.create(name=TestJobRunner.name, job_id=uuid.uuid4(), interval=60)

        with (
            patch.object(TestJobRunner, 'run', side_effect=SystemExit),
            patch.object(TestJobRunner, 'enqueue', side_effect=ValidationError('Simulated validation error')),
            disable_logging(),
            self.assertRaises(SystemExit),
        ):
            TestJobRunner.handle(job)

        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_RUNNING)
        self.assertIsNone(job.completed)
        self.assertIn('Simulated validation error', job.log_entries[-1]['message'])

    @tag('regression')  # Ref: #23981
    def test_handle_keeps_deleted_user_reason_after_interrupt(self):
        """An interrupted job retains the reason it could not be rescheduled."""
        user = User.objects.create_user(username='job-owner')
        job = TestJobRunner.enqueue(interval=60, user=user)

        def delete_user_and_exit():
            User.objects.filter(pk=user.pk).delete()
            raise SystemExit

        with (
            patch.object(TestJobRunner, 'run', side_effect=delete_user_and_exit),
            disable_logging(),
            self.assertRaises(SystemExit),
        ):
            TestJobRunner.handle(job)

        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_RUNNING)
        self.assertIn('no longer exists', job.log_entries[-1]['message'])
        self.assertFalse(TestJobRunner.get_jobs().exclude(pk=job.pk).exists())

    def test_handle_terminal_save_error(self):
        """A failed terminal save propagates and sends no notification or job_end."""
        user = User.objects.create_user(username='job-owner')
        job = TestJobRunner.enqueue(user=user)

        with (
            patch.object(TestJobRunner, 'run'),
            patch.object(job, 'save', side_effect=DatabaseError('Simulated database error')),
            patch.object(job_end, 'send', wraps=job_end.send) as send_end,
            self.assertRaisesMessage(DatabaseError, 'Simulated database error'),
        ):
            TestJobRunner.handle(job)

        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_RUNNING)
        send_end.assert_not_called()
        self.assertFalse(Notification.objects.filter(user=user, object_id=job.pk).exists())


class EnqueueTestCase(BaseJobRunnerTestCase):
    """
    Test enqueuing of `JobRunner`.
    """

    def route_jobs(self, router=None):
        """Route Job queries to a second connection, and delete the jobs committed there once the test ends."""
        routed = connections[DEFAULT_DB_ALIAS].copy(ROUTED_ALIAS)
        connections[ROUTED_ALIAS] = routed
        self.addCleanup(connections.__delitem__, ROUTED_ALIAS)
        self.addCleanup(routed.close)
        # Its writes commit outside this test's transaction
        self.addCleanup(Job.objects.using(ROUTED_ALIAS).filter(name=TestSystemJobRunner.name).delete)
        routing = self.settings(DATABASE_ROUTERS=[router or JobRouter()])
        routing.enable()
        self.addCleanup(routing.disable)

    def schedule_job(self, runner=TestJobRunner):
        with self.captureOnCommitCallbacks(execute=True):
            job = runner.enqueue_once(schedule_at=self.get_schedule_at(), interval=60)
        queue = get_queue(job.queue_name)
        self.assertIn(str(job.job_id), queue.scheduled_job_registry)
        return job, queue

    def test_enqueue(self):
        instance = DataSource()
        for i in range(1, 3):
            job = TestJobRunner.enqueue(instance, schedule_at=self.get_schedule_at())

            self.assertIsInstance(job, Job)
            self.assertEqual(TestJobRunner.get_jobs(instance).count(), i)

    def test_enqueue_access(self):
        class ObjectJobRunner(TestJobRunner):
            class Meta:
                access = JobAccessChoices.ACCESS_OBJECT

        # The runner's default access class
        job = TestJobRunner.enqueue(DataSource(), schedule_at=self.get_schedule_at())
        self.assertEqual(job.access, JobAccessChoices.ACCESS_SHARED)
        job = ObjectJobRunner.enqueue(DataSource(), schedule_at=self.get_schedule_at())
        self.assertEqual(job.access, JobAccessChoices.ACCESS_OBJECT)

        # Overridden for an individual job
        job = ObjectJobRunner.enqueue(
            DataSource(), schedule_at=self.get_schedule_at(), access=JobAccessChoices.ACCESS_REQUESTER
        )
        self.assertEqual(job.access, JobAccessChoices.ACCESS_REQUESTER)

    def test_enqueue_object_access_requires_instance(self):
        with self.assertRaises(ValueError):
            TestJobRunner.enqueue(schedule_at=self.get_schedule_at(), access=JobAccessChoices.ACCESS_OBJECT)
        self.assertFalse(Job.objects.exists())

    def test_enqueue_lifetime(self):
        class ShortLivedJobRunner(TestJobRunner):
            class Meta:
                lifetime = 60

        # The runner's default lifetime
        job = TestJobRunner.enqueue(schedule_at=self.get_schedule_at())
        self.assertIsNone(job.lifetime)
        job = ShortLivedJobRunner.enqueue(schedule_at=self.get_schedule_at())
        self.assertEqual(job.lifetime, 60)

        # Overridden for an individual job
        job = ShortLivedJobRunner.enqueue(schedule_at=self.get_schedule_at(), lifetime=5)
        self.assertEqual(job.lifetime, 5)

        # Disabled for an individual job
        job = ShortLivedJobRunner.enqueue(schedule_at=self.get_schedule_at(), lifetime=None)
        self.assertIsNone(job.lifetime)

        # A waiting job doesn't expire
        self.assertIsNone(job.expires)

    def test_enqueue_invalid_lifetime(self):
        with self.assertRaises(ValidationError):
            TestJobRunner.enqueue(schedule_at=self.get_schedule_at(), lifetime=0)
        self.assertFalse(Job.objects.exists())

    def test_async_api_job_lifetime(self):
        job = AsyncAPIJob.enqueue(schedule_at=self.get_schedule_at())
        self.assertEqual(job.lifetime, JobIntervalChoices.INTERVAL_DAILY)

    def test_core_job_runner_access(self):
        expected = {
            AsyncAPIJob: JobAccessChoices.ACCESS_REQUESTER,
            AsyncViewJob: JobAccessChoices.ACCESS_REQUESTER,
            ScriptJob: JobAccessChoices.ACCESS_OBJECT,
            SyncDataSourceJob: JobAccessChoices.ACCESS_OBJECT,
            SystemHousekeepingJob: JobAccessChoices.ACCESS_SHARED,
        }
        for runner, access in expected.items():
            with self.subTest(runner=runner.__name__):
                self.assertEqual(getattr(runner.Meta, 'access', JobAccessChoices.ACCESS_SHARED), access)

    def test_enqueue_classification(self):
        class PluginJobRunner(DummySystemJob):
            __module__ = DummySystemJob.__module__

        for runner, source, is_system in (
            (TestJobRunner, 'netbox', False),
            (TestSystemJobRunner, 'netbox', True),
            (DummySystemJob, 'dummy_plugin', True),
            (PluginJobRunner, 'dummy_plugin', False),
        ):
            for instance in (None, DataSource()):
                with self.subTest(runner=runner.__name__, instance=instance):
                    job = runner.enqueue(instance, schedule_at=self.get_schedule_at())
                    job.refresh_from_db()
                    self.assertEqual(job.source, source)
                    self.assertIs(job.is_system, is_system)

    def test_enqueue_source_override(self):
        class SourceJobRunner(TestJobRunner):
            class Meta:
                source = 'plugin_label'

        for kwargs, source in (
            ({}, 'plugin_label'),
            ({'source': 'other_plugin'}, 'other_plugin'),
            ({'source': ''}, 'plugin_label'),
        ):
            with self.subTest(kwargs=kwargs):
                job = SourceJobRunner.enqueue(schedule_at=self.get_schedule_at(), **kwargs)
                job.refresh_from_db()
                self.assertEqual(job.source, source)

    def test_enqueue_job_data(self):
        """Initial data is saved on the job and in its task as stored, and isn't passed to run()."""
        for schedule_at in (None, self.get_schedule_at()):
            for kwargs, data in (
                ({}, None),
                ({'job_data': {}}, {}),
                ({'job_data': {'revision': 1}}, {'revision': 1}),
                ({'job_data': {'id': uuid.UUID(int=1)}}, {'id': '00000000-0000-0000-0000-000000000001'}),
            ):
                with self.subTest(schedule_at=schedule_at, kwargs=kwargs):
                    with self.captureOnCommitCallbacks(execute=True):
                        job = TestJobRunner.enqueue(schedule_at=schedule_at, value=42, **kwargs)

                    task = get_queue(job.queue_name).fetch_job(str(job.job_id))
                    self.assertEqual(Job.objects.get(pk=job.pk).data, data)
                    self.assertIs(Job.objects.filter(pk=job.pk, data__isnull=True).exists(), data is None)
                    self.assertEqual(task.kwargs['job'].data, data)
                    self.assertEqual(set(task.kwargs), {'job', 'value'})

    def test_enqueue_job_data_immediate(self):
        """An immediate job's initial data is saved before it runs, reaches it as stored, and isn't passed to run()."""
        observed = []

        def record_data(runner, **kwargs):
            observed.append((runner.job.data, Job.objects.get(pk=runner.job.pk).data, kwargs))

        with patch.object(TestJobRunner, 'run', autospec=True, side_effect=record_data):
            job = TestJobRunner.enqueue(immediate=True, job_data={'id': uuid.UUID(int=1)}, value=42)

        data = {'id': '00000000-0000-0000-0000-000000000001'}
        self.assertEqual(observed, [(data, data, {'job_id': str(job.job_id), 'value': 42})])

    def test_enqueue_job_data_copied(self):
        """Changes to the caller's value after enqueue() don't reach the job or its task."""
        job_data = {'revisions': [1]}
        with self.captureOnCommitCallbacks(execute=True):
            job = TestJobRunner.enqueue(job_data=job_data)
            job_data['revisions'].append(2)

        task = get_queue(job.queue_name).fetch_job(str(job.job_id))
        self.assertEqual(job.data, {'revisions': [1]})
        self.assertEqual(task.kwargs['job'].data, {'revisions': [1]})

    def test_enqueue_job_data_immediate_copied(self):
        """A runner's changes to an immediate job's data don't reach the caller's value, even an empty one."""
        def add_result(runner, **kwargs):
            runner.job.data['result'] = 1

        job_data = {}
        with patch.object(TestJobRunner, 'run', autospec=True, side_effect=add_result):
            TestJobRunner.enqueue(immediate=True, job_data=job_data)

        self.assertEqual(job_data, {})

    def test_enqueue_invalid_job_data(self):
        with self.assertRaises(ValidationError):
            TestJobRunner.enqueue(schedule_at=self.get_schedule_at(), job_data={'revisions': {1, 2}})
        self.assertFalse(Job.objects.exists())

    def test_enqueue_once(self):
        job = TestJobRunner.enqueue_once(instance=DataSource(), schedule_at=self.get_schedule_at())

        self.assertIsInstance(job, Job)
        self.assertEqual(job.name, TestJobRunner.__name__)

    def test_enqueue_once_twice_same(self):
        instance = DataSource()
        schedule_at = self.get_schedule_at()
        job1 = TestJobRunner.enqueue_once(instance, schedule_at=schedule_at)
        job2 = TestJobRunner.enqueue_once(instance, schedule_at=schedule_at)

        self.assertEqual(job1, job2)
        self.assertEqual(TestJobRunner.get_jobs(instance).count(), 1)

    def test_enqueue_once_twice_same_no_schedule_at(self):
        instance = DataSource()
        schedule_at = self.get_schedule_at()
        job1 = TestJobRunner.enqueue_once(instance, schedule_at=schedule_at)
        job2 = TestJobRunner.enqueue_once(instance)

        self.assertEqual(job1, job2)
        self.assertEqual(TestJobRunner.get_jobs(instance).count(), 1)

    def test_enqueue_once_twice_different_schedule_at(self):
        instance = DataSource()
        job1 = TestJobRunner.enqueue_once(instance, schedule_at=self.get_schedule_at())
        job2 = TestJobRunner.enqueue_once(instance, schedule_at=self.get_schedule_at(2))

        self.assertNotEqual(job1, job2)
        self.assertRaises(Job.DoesNotExist, job1.refresh_from_db)
        self.assertEqual(TestJobRunner.get_jobs(instance).count(), 1)

    def test_enqueue_once_twice_different_interval(self):
        instance = DataSource()
        schedule_at = self.get_schedule_at()
        job1 = TestJobRunner.enqueue_once(instance, schedule_at=schedule_at)
        job2 = TestJobRunner.enqueue_once(instance, schedule_at=schedule_at, interval=60)

        self.assertNotEqual(job1, job2)
        self.assertEqual(job1.interval, None)
        self.assertEqual(job2.interval, 60)
        self.assertRaises(Job.DoesNotExist, job1.refresh_from_db)
        self.assertEqual(TestJobRunner.get_jobs(instance).count(), 1)

    @tag('regression')  # Ref: #23997
    def test_enqueue_once_invalid_replacement(self):
        """An invalid replacement preserves the existing job and its RQ task."""
        job, queue = self.schedule_job()
        for kwargs, exception in (
            ({'interval': 0}, ValidationError),
            ({'interval': 120, 'immediate': True}, ValueError),
        ):
            with self.subTest(**kwargs):
                with self.captureOnCommitCallbacks(execute=True) as callbacks:
                    with self.assertRaises(exception):
                        TestJobRunner.enqueue_once(schedule_at=job.scheduled, **kwargs)

                self.assertEqual(callbacks, [])
                existing = TestJobRunner.get_jobs().get()
                self.assertEqual(existing.pk, job.pk)
                self.assertEqual(existing.job_id, job.job_id)
                self.assertEqual(existing.status, JobStatusChoices.STATUS_SCHEDULED)
                self.assertEqual(existing.scheduled, job.scheduled)
                self.assertEqual(existing.interval, job.interval)
                self.assertIn(str(job.job_id), queue.scheduled_job_registry)
                self.assertEqual(queue.fetch_job(str(job.job_id)).get_status(), JobStatus.SCHEDULED)

    def test_enqueue_once_invalid_stale_replacement(self):
        """An invalid replacement preserves a stale system job."""
        stale = Job.objects.create(
            name=TestSystemJobRunner.name,
            status=JobStatusChoices.STATUS_SCHEDULED,
            interval=60,
            scheduled=timezone.now() - timedelta(days=1),
            job_id=uuid.uuid4(),
        )
        with self.assertRaises(ValidationError):
            TestSystemJobRunner.enqueue_once(interval=0)

        self.assertEqual(TestSystemJobRunner.get_jobs().get(), stale)

    def test_enqueue_once_replacement_rollback(self):
        job, queue = self.schedule_job()
        with self.captureOnCommitCallbacks(execute=True) as callbacks:
            with transaction.atomic():
                replacement = TestJobRunner.enqueue_once(schedule_at=job.scheduled, interval=120)
                transaction.set_rollback(True)

        self.assertEqual(callbacks, [])
        self.assertEqual(TestJobRunner.get_jobs().get(), job)
        self.assertIn(str(job.job_id), queue.scheduled_job_registry)
        self.assertIsNone(queue.fetch_job(str(replacement.job_id)))

    def test_enqueue_once_replacement_commit(self):
        job, queue = self.schedule_job()
        with self.captureOnCommitCallbacks(execute=True):
            replacement = TestJobRunner.enqueue_once(schedule_at=job.scheduled, interval=120)
            self.assertIn(str(job.job_id), queue.scheduled_job_registry)
            self.assertIsNone(queue.fetch_job(str(replacement.job_id)))

        self.assertEqual(TestJobRunner.get_jobs().get(), replacement)
        self.assertNotIn(str(job.job_id), queue.scheduled_job_registry)
        self.assertIn(str(replacement.job_id), queue.scheduled_job_registry)

    def test_enqueue_once_failed_cancellation_still_publishes_replacement(self):
        job, queue = self.schedule_job()
        with (
            patch.object(type(queue), 'fetch_job', side_effect=RedisConnectionError('Connection lost')) as fetch,
            self.assertLogs('netbox.jobs', level='ERROR') as logs,
            self.captureOnCommitCallbacks(execute=True),
        ):
            replacement = TestJobRunner.enqueue_once(schedule_at=job.scheduled, interval=120)

        fetch.assert_called_once_with(str(job.job_id))
        self.assertIn(str(job.job_id), logs.output[0])
        self.assertIn(queue.name, logs.output[0])
        self.assertEqual(TestJobRunner.get_jobs().get(), replacement)
        self.assertIn(str(replacement.job_id), queue.scheduled_job_registry)

    def test_enqueue_once_immediate_replacement(self):
        """An immediate replacement runs synchronously and defers cancellation until commit."""
        job, queue = self.schedule_job()
        with self.captureOnCommitCallbacks(execute=True):
            replacement = TestJobRunner.enqueue_once(immediate=True)
            self.assertEqual(replacement.status, JobStatusChoices.STATUS_COMPLETED)
            self.assertIn(str(job.job_id), queue.scheduled_job_registry)

        self.assertNotIn(str(job.job_id), queue.scheduled_job_registry)
        self.assertIsNone(queue.fetch_job(str(replacement.job_id)))

    @tag('regression')  # Ref: #23997
    def test_enqueue_once_immediate_replacement_commits_before_running(self):
        """An immediate replacement is visible while running and records database errors."""
        self.route_jobs()
        for stale in (False, True):
            with self.subTest(stale=stale):
                original = Job.objects.create(
                    name=TestSystemJobRunner.name,
                    job_id=uuid.uuid4(),
                    interval=60,
                    scheduled=self.get_schedule_at(-1 if stale else 1),
                    status=JobStatusChoices.STATUS_SCHEDULED,
                )
                observed = []

                def run(runner, **kwargs):
                    jobs = Job.objects.using(DEFAULT_DB_ALIAS)
                    observed.append(jobs.filter(pk=runner.job.pk).values_list('status', flat=True).first())
                    with connections[ROUTED_ALIAS].cursor() as cursor:
                        cursor.execute('SELECT 1 / 0')

                with patch.object(TestSystemJobRunner, 'run', autospec=True, side_effect=run):
                    replacement = TestSystemJobRunner.enqueue_once(immediate=True)

                self.assertEqual(observed, [JobStatusChoices.STATUS_RUNNING])
                self.assertFalse(Job.objects.filter(pk=original.pk).exists())
                replacement.refresh_from_db()
                self.assertEqual(replacement.status, JobStatusChoices.STATUS_ERRORED)
                self.assertIn('DataError', replacement.error)
                self.assertIn('Traceback', replacement.log_entries[-1]['message'])

    def test_enqueue_once_routed_replacement_rollback(self):
        """Rolling back a routed replacement preserves the original schedule."""
        self.route_jobs()
        job, queue = self.schedule_job(TestSystemJobRunner)
        with self.captureOnCommitCallbacks(execute=True):
            with transaction.atomic(using=ROUTED_ALIAS):
                replacement = TestSystemJobRunner.enqueue_once(schedule_at=job.scheduled, interval=120)
                transaction.set_rollback(True, using=ROUTED_ALIAS)

        self.assertEqual(TestSystemJobRunner.get_jobs().get(), job)
        self.assertIn(str(job.job_id), queue.scheduled_job_registry)
        self.assertIsNone(queue.fetch_job(str(replacement.job_id)))

    def test_enqueue_once_routed_replacement_commit(self):
        """A routed replacement is published, and the original task canceled, only once it commits."""
        self.route_jobs()
        job, queue = self.schedule_job(TestSystemJobRunner)
        with self.captureOnCommitCallbacks(execute=True):
            with transaction.atomic(using=ROUTED_ALIAS):
                replacement = TestSystemJobRunner.enqueue_once(schedule_at=job.scheduled, interval=120)
                self.assertIn(str(job.job_id), queue.scheduled_job_registry)
                self.assertIsNone(queue.fetch_job(str(replacement.job_id)))

        self.assertEqual(TestSystemJobRunner.get_jobs().get(), replacement)
        self.assertNotIn(str(job.job_id), queue.scheduled_job_registry)
        self.assertIn(str(replacement.job_id), queue.scheduled_job_registry)

    def test_enqueue_once_replaces_stale_scheduled_system_job(self):
        """
        A system job scheduled in the past whose RQ-side entry is gone will never fire and must
        be replaced (see #22714). The bare Job row below has no RQ entry, mirroring the repro.
        """
        stale = Job.objects.create(
            name=TestSystemJobRunner.name,
            status=JobStatusChoices.STATUS_SCHEDULED,
            interval=60,
            scheduled=timezone.now() - timedelta(days=1),
            job_id=uuid.uuid4(),
        )

        # Mirrors how rqworker.py calls enqueue_once() for system jobs at startup: no
        # schedule_at, only the registered interval.
        job = TestSystemJobRunner.enqueue_once(interval=60)

        self.assertNotEqual(job, stale)
        self.assertRaises(Job.DoesNotExist, stale.refresh_from_db)
        self.assertEqual(TestSystemJobRunner.get_jobs().count(), 1)

    def test_enqueue_once_replaces_stale_scheduled_system_job_at_worker_startup(self):
        """A stale scheduled system job is also replaced outside a transaction, as at worker startup."""
        stale = Job.objects.create(
            name=TestSystemJobRunner.name,
            status=JobStatusChoices.STATUS_SCHEDULED,
            interval=60,
            scheduled=timezone.now() - timedelta(days=1),
            job_id=uuid.uuid4(),
        )

        with simulate_autocommit('netbox.jobs'):
            job = TestSystemJobRunner.enqueue_once(interval=60)

        self.assertNotEqual(job, stale)
        self.assertRaises(Job.DoesNotExist, stale.refresh_from_db)
        self.assertEqual(TestSystemJobRunner.get_jobs().count(), 1)

    def test_enqueue_once_reuses_scheduled_system_job_still_in_rq(self):
        """
        An overdue system job whose RQ entry still exists is merely waiting its turn, not stale,
        so it must be reused rather than replaced.
        """
        scheduled = Job.objects.create(
            name=TestSystemJobRunner.name,
            status=JobStatusChoices.STATUS_SCHEDULED,
            interval=60,
            scheduled=timezone.now() - timedelta(days=1),
            job_id=uuid.uuid4(),
            queue_name='default',
        )
        # Register a real RQ-side scheduled entry for this job_id.
        get_queue('default').enqueue_at(
            timezone.now() + timedelta(days=1), _noop, job_id=str(scheduled.job_id)
        )

        job = TestSystemJobRunner.enqueue_once(interval=60)

        self.assertEqual(job, scheduled)
        self.assertEqual(TestSystemJobRunner.get_jobs().count(), 1)

    def test_enqueue_once_reuses_queued_system_job(self):
        """
        Once a due job is moved from the scheduled registry into its queue, it is still live and
        must be reused, not replaced, even though it is no longer in the scheduled registry.
        """
        queued = Job.objects.create(
            name=TestSystemJobRunner.name,
            status=JobStatusChoices.STATUS_SCHEDULED,
            interval=60,
            scheduled=timezone.now() - timedelta(days=1),
            job_id=uuid.uuid4(),
            queue_name='default',
        )
        # Enqueue directly onto the queue (not the scheduled registry), as RQ does once due.
        get_queue('default').enqueue(_noop, job_id=str(queued.job_id))

        job = TestSystemJobRunner.enqueue_once(interval=60)

        self.assertEqual(job, queued)
        self.assertEqual(TestSystemJobRunner.get_jobs().count(), 1)

    def test_enqueue_once_reuses_future_scheduled_system_job(self):
        """
        A system job scheduled for a future time has not come due, so it is not stale and must
        be reused regardless of its RQ state.
        """
        scheduled = Job.objects.create(
            name=TestSystemJobRunner.name,
            status=JobStatusChoices.STATUS_SCHEDULED,
            interval=60,
            scheduled=timezone.now() + timedelta(days=1),
            job_id=uuid.uuid4(),
        )

        job = TestSystemJobRunner.enqueue_once(interval=60)

        self.assertEqual(job, scheduled)
        self.assertEqual(TestSystemJobRunner.get_jobs().count(), 1)

    @tag('regression')  # Ref: #23636
    def test_enqueue_once_replaces_stale_scheduled_non_system_job(self):
        """A non-system job scheduled in the past without an RQ task is replaced."""
        stale = Job.objects.create(
            name=TestJobRunner.name,
            status=JobStatusChoices.STATUS_SCHEDULED,
            interval=60,
            scheduled=timezone.now() - timedelta(days=1),
            job_id=uuid.uuid4(),
        )

        job = TestJobRunner.enqueue_once(interval=60)

        self.assertNotEqual(job, stale)
        self.assertRaises(Job.DoesNotExist, stale.refresh_from_db)
        self.assertEqual(TestJobRunner.get_jobs().count(), 1)

    def test_enqueue_once_reuses_pending_job_with_no_schedule(self):
        """
        A pending job (not yet picked up by a worker) has no `scheduled` timestamp at all.
        That must not be mistaken for a stale schedule and must not raise when compared
        against the current time.
        """
        pending = Job.objects.create(
            name=TestJobRunner.name,
            status=JobStatusChoices.STATUS_PENDING,
            interval=60,
            scheduled=None,
            job_id=uuid.uuid4(),
        )

        job = TestJobRunner.enqueue_once(interval=60)

        self.assertEqual(job, pending)
        self.assertEqual(TestJobRunner.get_jobs().count(), 1)

    def test_enqueue_once_reuses_running_job_with_past_schedule(self):
        """
        Once a job starts, its `scheduled` timestamp is left in the past (that's normal —
        `start()` doesn't clear it) while status moves to "running". A concurrent
        enqueue_once() call (e.g. a second worker starting up mid-run) must not mistake
        that for staleness and delete an in-flight job out from under itself.
        """
        running = Job.objects.create(
            name=TestJobRunner.name,
            status=JobStatusChoices.STATUS_RUNNING,
            interval=60,
            scheduled=timezone.now() - timedelta(minutes=5),
            started=timezone.now(),
            job_id=uuid.uuid4(),
        )

        job = TestJobRunner.enqueue_once(interval=60)

        self.assertEqual(job, running)
        self.assertEqual(TestJobRunner.get_jobs().count(), 1)

    def test_enqueue_once_with_enqueue(self):
        instance = DataSource()
        job1 = TestJobRunner.enqueue_once(instance, schedule_at=self.get_schedule_at(2))
        job2 = TestJobRunner.enqueue(instance, schedule_at=self.get_schedule_at())

        self.assertNotEqual(job1, job2)
        self.assertEqual(TestJobRunner.get_jobs(instance).count(), 2)

    def test_enqueue_once_after_enqueue(self):
        instance = DataSource()
        job1 = TestJobRunner.enqueue(instance, schedule_at=self.get_schedule_at())
        job2 = TestJobRunner.enqueue_once(instance, schedule_at=self.get_schedule_at(2))

        self.assertNotEqual(job1, job2)
        self.assertRaises(Job.DoesNotExist, job1.refresh_from_db)
        self.assertEqual(TestJobRunner.get_jobs(instance).count(), 1)

    def test_enqueue_with_parent(self):
        parent = TestJobRunner.enqueue(schedule_at=self.get_schedule_at())
        child = TestJobRunner.enqueue(schedule_at=self.get_schedule_at(), parent=parent)
        once = TestJobRunner.enqueue_once(instance=DataSource(), schedule_at=self.get_schedule_at(), parent=parent)

        self.assertIsNone(parent.parent)
        self.assertEqual(child.parent, parent)
        self.assertEqual(once.parent, parent)
        self.assertEqual(set(parent.children.all()), {child, once})

    def test_enqueue_once_reuse_keeps_parent(self):
        """Reusing an existing job leaves its original parent (or lack of one) unchanged."""
        instance = DataSource.objects.create(name='Source 1', type='local')
        schedule_at = self.get_schedule_at()
        parent1 = TestJobRunner.enqueue(schedule_at=self.get_schedule_at())
        parent2 = TestJobRunner.enqueue(schedule_at=self.get_schedule_at())

        job1 = TestJobRunner.enqueue_once(instance, schedule_at=schedule_at, parent=parent1)
        for parent in (parent2, None):
            with self.subTest(parent=parent):
                job2 = TestJobRunner.enqueue_once(instance, schedule_at=schedule_at, parent=parent)
                self.assertEqual(job1, job2)
                job1.refresh_from_db()
                self.assertEqual(job1.parent, parent1)

        # Likewise for a job enqueued without a parent
        instance = DataSource.objects.create(name='Source 2', type='local')
        job1 = TestJobRunner.enqueue_once(instance, schedule_at=schedule_at)
        TestJobRunner.enqueue_once(instance, schedule_at=schedule_at, parent=parent1)
        job1.refresh_from_db()
        self.assertIsNone(job1.parent)

    def test_enqueue_once_reuse_keeps_job_data(self):
        """Reusing an existing job leaves its initial data unchanged."""
        instance = DataSource()
        schedule_at = self.get_schedule_at()
        job1 = TestJobRunner.enqueue_once(instance, schedule_at=schedule_at, job_data={'revision': 1})
        job2 = TestJobRunner.enqueue_once(instance, schedule_at=schedule_at, job_data={'revision': 2})

        self.assertEqual(job1, job2)
        job1.refresh_from_db()
        self.assertEqual(job1.data, {'revision': 1})

    @tag('regression')  # Ref: #23840
    def test_enqueue_once_replaces_pending_system_job_missing_from_rq(self):
        """A pending system job whose RQ entry was lost is replaced once, then reused."""
        with self.captureOnCommitCallbacks(execute=True):
            pending = TestSystemJobRunner.enqueue_once(interval=60)
        queue = get_queue(pending.queue_name)
        queue.fetch_job(str(pending.job_id)).delete()

        with simulate_autocommit('netbox.jobs'), self.captureOnCommitCallbacks(execute=True):
            replacement = TestSystemJobRunner.enqueue_once(interval=60)

        self.assertNotEqual(replacement, pending)
        self.assertNotEqual(replacement.job_id, pending.job_id)
        self.assertRaises(Job.DoesNotExist, pending.refresh_from_db)
        self.assertEqual(replacement.status, JobStatusChoices.STATUS_PENDING)
        self.assertEqual(replacement.interval, 60)
        self.assertIsNotNone(queue.fetch_job(str(replacement.job_id)))
        with simulate_autocommit('netbox.jobs'):
            self.assertEqual(TestSystemJobRunner.enqueue_once(interval=60), replacement)
        self.assertEqual(TestSystemJobRunner.get_jobs().count(), 1)

    def test_enqueue_once_reuses_pending_system_job_in_its_queue(self):
        """A task in its recorded queue remains live even when the caller uses the default."""
        with self.captureOnCommitCallbacks(execute=True):
            pending = TestSystemJobRunner.enqueue_once(interval=60, queue_name='low')

        with simulate_autocommit('netbox.jobs'):
            job = TestSystemJobRunner.enqueue_once(interval=60)

        self.assertEqual(job, pending)
        self.assertEqual(job.queue_name, 'low')
        self.assertIsNotNone(get_queue('low').fetch_job(str(job.job_id)))
        self.assertEqual(TestSystemJobRunner.get_jobs().count(), 1)

    def test_enqueue_once_recovers_pending_system_job_after_rq_lookup(self):
        """The RQ lookup precedes the transaction that deletes and replaces the stale job."""
        Job.objects.create(name=TestSystemJobRunner.name, interval=60, job_id=uuid.uuid4())
        queue = get_queue('default')
        fetch_job = type(queue).fetch_job
        events = []

        def savepoints():
            # A deletion's atomic block without a savepoint adds None
            return sum(1 for sid in connection.savepoint_ids if sid)

        baseline = savepoints()

        def record_lookup(queue, job_id):
            events.append(('lookup', savepoints() - baseline))
            return fetch_job(queue, job_id)

        def record_deletion(sender, **kwargs):
            events.append(('delete', savepoints() - baseline))

        def record_insertion(sender, created, **kwargs):
            if created:
                events.append(('insert', savepoints() - baseline))

        pre_delete.connect(record_deletion, sender=Job)
        post_save.connect(record_insertion, sender=Job)
        try:
            with (
                simulate_autocommit('netbox.jobs'),
                patch.object(type(queue), 'fetch_job', autospec=True, side_effect=record_lookup),
                self.captureOnCommitCallbacks(execute=True),
            ):
                TestSystemJobRunner.enqueue_once(interval=60)
        finally:
            pre_delete.disconnect(record_deletion, sender=Job)
            post_save.disconnect(record_insertion, sender=Job)

        self.assertEqual(events, [('lookup', 0), ('delete', 1), ('insert', 1)])

    def test_enqueue_once_keeps_pending_system_job_claimed_during_rq_lookup(self):
        """A claim landing between the RQ lookup and the row lock keeps the job, and no replacement is enqueued."""
        pending = Job.objects.create(name=TestSystemJobRunner.name, interval=60, job_id=uuid.uuid4())

        def claim(job):
            self.assertTrue(Job.objects.get(pk=job.pk).start())
            return False

        with (
            simulate_autocommit('netbox.jobs'),
            patch.object(Job, '_rq_job_is_live', autospec=True, side_effect=claim),
        ):
            job = TestSystemJobRunner.enqueue_once(interval=60)

        self.assertEqual(job, pending)
        self.assertEqual(job.status, JobStatusChoices.STATUS_RUNNING)
        self.assertEqual(TestSystemJobRunner.get_jobs().get(), pending)

    def test_enqueue_once_reuses_pending_system_job_awaiting_commit(self):
        """A pending system job whose enqueue callback awaits the caller's commit is not replaced."""
        queue = get_queue('default')
        with self.captureOnCommitCallbacks(execute=True):
            pending = TestSystemJobRunner.enqueue_once(interval=60)
            self.assertEqual(TestSystemJobRunner.enqueue_once(interval=60), pending)
            self.assertIsNone(queue.fetch_job(str(pending.job_id)))

        self.assertIsNotNone(queue.fetch_job(str(pending.job_id)))
        with simulate_autocommit('netbox.jobs'):
            self.assertEqual(TestSystemJobRunner.enqueue_once(interval=60), pending)
        self.assertEqual(TestSystemJobRunner.get_jobs().count(), 1)

    def test_enqueue_once_reuses_routed_pending_system_job_awaiting_commit(self):
        """Routed Job writes do not release an enqueue callback awaiting the default connection."""
        self.route_jobs()
        queue = get_queue('default')
        with self.captureOnCommitCallbacks(execute=True):
            pending = TestSystemJobRunner.enqueue_once(interval=60)
            self.assertEqual(pending._state.db, ROUTED_ALIAS)
            self.assertTrue(transaction.get_autocommit(using=ROUTED_ALIAS))
            self.assertEqual(TestSystemJobRunner.enqueue_once(interval=60), pending)
            self.assertIsNone(queue.fetch_job(str(pending.job_id)))

        self.assertIsNotNone(queue.fetch_job(str(pending.job_id)))
        self.assertEqual(TestSystemJobRunner.get_jobs().get(), pending)

    def test_enqueue_once_reuses_routed_pending_system_job_in_writer_transaction(self):
        """A pending system job is kept while the connection Job writes are routed to is in a transaction."""
        self.route_jobs()
        with self.captureOnCommitCallbacks(execute=True):
            pending = TestSystemJobRunner.enqueue_once(interval=60)
        get_queue(pending.queue_name).fetch_job(str(pending.job_id)).delete()

        with simulate_autocommit('netbox.jobs'), transaction.atomic(using=ROUTED_ALIAS):
            self.assertFalse(transaction.get_autocommit(using=ROUTED_ALIAS))
            self.assertEqual(TestSystemJobRunner.enqueue_once(interval=60), pending)

    def test_enqueue_once_replaces_routed_pending_system_job_missing_from_rq(self):
        """A routed pending system job missing from RQ is locked on its own connection, then replaced."""
        self.route_jobs()
        with self.captureOnCommitCallbacks(execute=True):
            pending = TestSystemJobRunner.enqueue_once(interval=60)
        queue = get_queue(pending.queue_name)
        queue.fetch_job(str(pending.job_id)).delete()
        locked = []

        def probe_lock(sender, instance, **kwargs):
            # A claiming worker uses another connection, where NOWAIT raises lock_not_available (55P03)
            try:
                with transaction.atomic():
                    Job.objects.using(DEFAULT_DB_ALIAS).select_for_update(nowait=True).get(pk=instance.pk)
                    transaction.set_rollback(True)
            except OperationalError as error:
                locked.append(getattr(error.__cause__, 'sqlstate', None) == '55P03')
            else:
                locked.append(False)

        pre_delete.connect(probe_lock, sender=Job)
        try:
            with simulate_autocommit('netbox.jobs'), self.captureOnCommitCallbacks(execute=True):
                replacement = TestSystemJobRunner.enqueue_once(interval=60)
        finally:
            pre_delete.disconnect(probe_lock, sender=Job)

        self.assertEqual(locked, [True])
        self.assertNotEqual(replacement, pending)
        self.assertEqual(replacement._state.db, ROUTED_ALIAS)
        self.assertRaises(Job.DoesNotExist, pending.refresh_from_db)
        self.assertIsNotNone(queue.fetch_job(str(replacement.job_id)))

    @tag('regression')  # Ref: #23981
    def test_handle_locks_user_while_saving_successor_and_notification(self):
        """The worker holds the user lock while saving the successor and notification."""
        self.route_jobs(SameDatabaseJobRouter())
        user = User.objects.db_manager(ROUTED_ALIAS).create_user(username='job-owner')
        self.addCleanup(User.objects.using(ROUTED_ALIAS).filter(pk=user.pk).delete)
        self.addCleanup(Job.objects.using(ROUTED_ALIAS).filter(name=TestJobRunner.name).delete)
        job = TestJobRunner.enqueue(user=user, interval=60)
        locks = []

        def probe_locks(sender, created=True, **kwargs):
            if not created:
                return
            # A mode that conflicts with a lock held by the worker raises lock_not_available (55P03)
            states = []
            for mode in ('SHARE', 'KEY SHARE'):
                try:
                    with transaction.atomic(), connection.cursor() as cursor:
                        cursor.execute(
                            f'SELECT 1 FROM {User._meta.db_table} WHERE id = %s FOR {mode} NOWAIT', [user.pk]
                        )
                        transaction.set_rollback(True)
                except OperationalError as error:
                    states.append(error.__cause__.sqlstate)
                else:
                    states.append(None)
            locks.append(tuple(states))

        post_save.connect(probe_locks, sender=Job)
        post_save.connect(probe_locks, sender=Notification)
        job_end.connect(probe_locks)
        try:
            with patch.object(TestJobRunner, 'run'):
                TestJobRunner.handle(job)
        finally:
            post_save.disconnect(probe_locks, sender=Job)
            post_save.disconnect(probe_locks, sender=Notification)
            job_end.disconnect(probe_locks)

        # The successor and the notification are saved under the lock, which is released before job_end
        self.assertEqual(locks, [('55P03', None), ('55P03', None), (None, None)])
        # Written on the job's connection, the notification commits with the user lock
        self.assertTrue(Notification.objects.using(ROUTED_ALIAS).filter(user_id=user.pk).exists())

    def test_enqueue_once_reuses_pending_system_job_hidden_from_read_replica(self):
        """A pending system job that a lagging read replica cannot show yet is still reused."""
        with self.captureOnCommitCallbacks(execute=True):
            pending = TestSystemJobRunner.enqueue_once(interval=60)
        self.route_jobs(ReplicaJobRouter())
        self.assertFalse(TestSystemJobRunner.get_jobs().exists())

        with simulate_autocommit('netbox.jobs'), self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(TestSystemJobRunner.enqueue_once(interval=60), pending)
        self.assertEqual(TestSystemJobRunner.get_jobs().using(DEFAULT_DB_ALIAS).count(), 1)

    def test_enqueue_once_reuses_non_system_job_hidden_from_read_replica(self):
        """A non-system job that a lagging read replica cannot show yet is still reused."""
        pending = TestJobRunner.enqueue_once(interval=60)
        self.route_jobs(ReplicaJobRouter())
        self.assertFalse(TestJobRunner.get_jobs().exists())

        self.assertEqual(TestJobRunner.enqueue_once(interval=60), pending)
        self.assertEqual(TestJobRunner.get_jobs().using(DEFAULT_DB_ALIAS).count(), 1)

    def test_enqueue_once_keeps_pending_system_job_when_rq_lookup_fails(self):
        """A failed RQ lookup propagates and keeps the pending job."""
        with self.captureOnCommitCallbacks(execute=True):
            pending = TestSystemJobRunner.enqueue_once(interval=60)
        queue = get_queue(pending.queue_name)
        error = RedisConnectionError('Simulated Redis error')

        with (
            simulate_autocommit('netbox.jobs'),
            patch.object(type(queue), 'fetch_job', side_effect=error) as fetch_job,
            self.assertRaisesMessage(RedisConnectionError, 'Simulated Redis error'),
        ):
            TestSystemJobRunner.enqueue_once(interval=60)

        fetch_job.assert_called_once()
        pending.refresh_from_db()
        self.assertEqual(pending.status, JobStatusChoices.STATUS_PENDING)
        self.assertIsNotNone(queue.fetch_job(str(pending.job_id)))
        self.assertEqual(TestSystemJobRunner.get_jobs().count(), 1)

    @tag('regression')  # Ref: #23840
    def test_enqueue_once_replaces_pending_system_job_after_failed_enqueue(self):
        """A pending job left without an RQ entry by a failed enqueue is replaced on the next call."""
        queue = get_queue('default')
        with (
            patch.object(type(queue), 'enqueue', side_effect=RedisConnectionError('Simulated Redis error')),
            self.assertRaisesMessage(RedisConnectionError, 'Simulated Redis error'),
            self.captureOnCommitCallbacks(execute=True),
        ):
            TestSystemJobRunner.enqueue_once(interval=60)

        pending = TestSystemJobRunner.get_jobs().get()
        self.assertEqual(pending.status, JobStatusChoices.STATUS_PENDING)
        self.assertIsNone(queue.fetch_job(str(pending.job_id)))

        with simulate_autocommit('netbox.jobs'), self.captureOnCommitCallbacks(execute=True):
            replacement = TestSystemJobRunner.enqueue_once(interval=60)

        self.assertNotEqual(replacement, pending)
        self.assertRaises(Job.DoesNotExist, pending.refresh_from_db)
        self.assertIsNotNone(queue.fetch_job(str(replacement.job_id)))
        self.assertEqual(TestSystemJobRunner.get_jobs().count(), 1)

    @tag('regression')  # Ref: #24037
    def test_enqueue_once_replaces_pending_system_job_dequeued_but_never_started(self):
        """A pending system job whose queued RQ job left its queue without starting is replaced."""
        with self.captureOnCommitCallbacks(execute=True):
            pending = TestSystemJobRunner.enqueue_once(interval=60)
        queue = get_queue(pending.queue_name)
        queue.connection.lpop(queue.key)
        self.assertEqual(queue.fetch_job(str(pending.job_id)).get_status(), JobStatus.QUEUED)

        with simulate_autocommit('netbox.jobs'), self.captureOnCommitCallbacks(execute=True):
            replacement = TestSystemJobRunner.enqueue_once(interval=60)

        self.assertNotEqual(replacement, pending)
        self.assertRaises(Job.DoesNotExist, pending.refresh_from_db)
        self.assertEqual(queue.job_ids, [str(replacement.job_id)])

    @tag('regression')  # Ref: #24037
    def test_enqueue_once_replaces_pending_system_job_ended_in_rq(self):
        """A pending system job whose RQ job ended without running it is replaced."""
        for rq_status in (JobStatus.FAILED, JobStatus.STOPPED, JobStatus.CANCELED, JobStatus.FINISHED):
            with self.subTest(rq_status=rq_status):
                self.clear_rq_queues()
                TestSystemJobRunner.get_jobs().delete()
                with self.captureOnCommitCallbacks(execute=True):
                    pending = TestSystemJobRunner.enqueue_once(interval=60)
                queue = get_queue(pending.queue_name)
                rq_job = queue.fetch_job(str(pending.job_id))
                queue.remove(rq_job)
                rq_job.set_status(rq_status)

                with simulate_autocommit('netbox.jobs'), self.captureOnCommitCallbacks(execute=True):
                    replacement = TestSystemJobRunner.enqueue_once(interval=60)

                self.assertNotEqual(replacement, pending)
                self.assertRaises(Job.DoesNotExist, pending.refresh_from_db)
                self.assertEqual(queue.job_ids, [str(replacement.job_id)])

    @tag('regression')  # Ref: #24037
    def test_enqueue_once_replaces_overdue_scheduled_system_job_failed_in_rq(self):
        """An overdue scheduled system job whose RQ job failed is replaced, and the failed RQ job is kept."""
        with self.captureOnCommitCallbacks(execute=True):
            scheduled = TestSystemJobRunner.enqueue_once(interval=60, schedule_at=self.get_schedule_at())
        Job.objects.filter(pk=scheduled.pk).update(scheduled=timezone.now() - timedelta(days=1))
        queue = get_queue(scheduled.queue_name)
        rq_job = queue.fetch_job(str(scheduled.job_id))
        queue.scheduled_job_registry.remove(rq_job)
        rq_job.set_status(JobStatus.FAILED)

        with self.captureOnCommitCallbacks(execute=True):
            job = TestSystemJobRunner.enqueue_once(interval=60)

        self.assertNotEqual(job, scheduled)
        self.assertRaises(Job.DoesNotExist, scheduled.refresh_from_db)
        self.assertEqual(TestSystemJobRunner.get_jobs().count(), 1)
        self.assertEqual(queue.fetch_job(str(scheduled.job_id)).get_status(), JobStatus.FAILED)

    @tag('regression')  # Ref: #23636
    def test_enqueue_once_replaces_unregistered_scheduled_system_job(self):
        """An overdue system job whose RQ task left the scheduled registry without being queued is replaced."""
        job, queue = self.schedule_job(TestSystemJobRunner)
        Job.objects.filter(pk=job.pk).update(scheduled=timezone.now() - timedelta(days=1))
        queue.scheduled_job_registry.remove(str(job.job_id))
        self.assertEqual(queue.fetch_job(str(job.job_id)).get_status(), JobStatus.SCHEDULED)

        with self.captureOnCommitCallbacks(execute=True):
            replacement = TestSystemJobRunner.enqueue_once(interval=60)

        self.assertNotEqual(replacement, job)
        self.assertRaises(Job.DoesNotExist, job.refresh_from_db)
        self.assertEqual(queue.job_ids, [str(replacement.job_id)])
        self.assertIsNone(queue.fetch_job(str(job.job_id)))

    def test_enqueue_once_reuses_system_job_queued_during_rq_lookup(self):
        """A task the scheduler queues after its status was read is still live."""
        job, queue = self.schedule_job(TestSystemJobRunner)
        Job.objects.filter(pk=job.pk).update(scheduled=timezone.now() - timedelta(days=1))
        snapshot = queue.fetch_job(str(job.job_id))
        queue.scheduled_job_registry.remove(snapshot.id)
        queue.enqueue_job(queue.fetch_job(snapshot.id))

        with (
            self.captureOnCommitCallbacks(execute=True),
            patch.object(type(queue), 'fetch_job', return_value=snapshot),
        ):
            self.assertEqual(TestSystemJobRunner.enqueue_once(interval=60), job)
        self.assertEqual(queue.job_ids, [snapshot.id])

    def test_enqueue_once_replaces_system_job_dequeued_during_rq_lookup(self):
        """A task queued by the scheduler during the lookup and taken by a worker without starting is not live."""
        job, queue = self.schedule_job(TestSystemJobRunner)
        Job.objects.filter(pk=job.pk).update(scheduled=timezone.now() - timedelta(days=1))
        snapshot = queue.fetch_job(str(job.job_id))
        queue.scheduled_job_registry.remove(snapshot.id)
        queue.enqueue_job(queue.fetch_job(snapshot.id))
        queue.connection.lpop(queue.key)

        with patch.object(type(queue), 'fetch_job', return_value=snapshot):
            replacement = TestSystemJobRunner.enqueue_once(interval=60)

        self.assertNotEqual(replacement, job)
        self.assertRaises(Job.DoesNotExist, job.refresh_from_db)

    def test_enqueue_once_replaces_scheduled_system_job_deleted_during_rq_lookup(self):
        """A scheduled task deleted after its status was read is not live."""
        job, queue = self.schedule_job(TestSystemJobRunner)
        Job.objects.filter(pk=job.pk).update(scheduled=timezone.now() - timedelta(days=1))
        snapshot = queue.fetch_job(str(job.job_id))
        queue.scheduled_job_registry.remove(snapshot.id, delete_job=True)

        with patch.object(type(queue), 'fetch_job', return_value=snapshot):
            replacement = TestSystemJobRunner.enqueue_once(interval=60)

        self.assertNotEqual(replacement, job)
        self.assertRaises(Job.DoesNotExist, job.refresh_from_db)

    def test_enqueue_once_failed_task_cleanup_still_publishes_replacement(self):
        """A failing cleanup of the replaced job's RQ task does not prevent publishing the replacement."""
        job, queue = self.schedule_job(TestSystemJobRunner)
        Job.objects.filter(pk=job.pk).update(scheduled=timezone.now() - timedelta(days=1))
        queue.scheduled_job_registry.remove(str(job.job_id))
        error = RedisConnectionError('Simulated Redis error')

        with (
            patch.object(Job, '_delete_scheduled_rq_job', autospec=True, side_effect=error) as cleanup,
            disable_logging(),
            self.captureOnCommitCallbacks(execute=True),
        ):
            replacement = TestSystemJobRunner.enqueue_once(interval=60)

        cleanup.assert_called_once_with(job)
        self.assertEqual(queue.job_ids, [str(replacement.job_id)])

    def test_enqueue_once_reuses_pending_system_job_being_started(self):
        """A pending system job whose RQ job a worker is starting or running is reused."""
        with self.captureOnCommitCallbacks(execute=True):
            pending = TestSystemJobRunner.enqueue_once(interval=60)
        queue = get_queue(pending.queue_name)
        rq_job = queue.fetch_job(str(pending.job_id))

        with self.subTest('intermediate queue'):
            # A single-queue worker moves the job to the intermediate queue before marking it started
            queue.connection.rpoplpush(queue.key, queue.intermediate_queue_key)
            with simulate_autocommit('netbox.jobs'):
                self.assertEqual(TestSystemJobRunner.enqueue_once(interval=60), pending)

        with self.subTest('started'):
            queue.connection.delete(queue.intermediate_queue_key)
            rq_job.set_status(JobStatus.STARTED)
            with simulate_autocommit('netbox.jobs'):
                self.assertEqual(TestSystemJobRunner.enqueue_once(interval=60), pending)

        self.assertEqual(TestSystemJobRunner.get_jobs().count(), 1)

    def test_enqueue_once_reuses_pending_system_job_started_during_rq_lookup(self):
        """A pending system job whose RQ job a worker starts between the queue lookups is reused."""
        with self.captureOnCommitCallbacks(execute=True):
            pending = TestSystemJobRunner.enqueue_once(interval=60)
        queue = get_queue(pending.queue_name)
        rq_job = queue.fetch_job(str(pending.job_id))
        queue.connection.rpoplpush(queue.key, queue.intermediate_queue_key)

        def start(intermediate_queue):
            # The worker marks the job started and drops it from the intermediate queue
            queue.connection.delete(queue.intermediate_queue_key)
            rq_job.set_status(JobStatus.STARTED)
            return []

        with (
            simulate_autocommit('netbox.jobs'),
            patch.object(IntermediateQueue, 'get_job_ids', autospec=True, side_effect=start),
        ):
            self.assertEqual(TestSystemJobRunner.enqueue_once(interval=60), pending)
        self.assertEqual(TestSystemJobRunner.get_jobs().count(), 1)

    def test_enqueue_once_reuses_running_system_job_missing_from_rq(self):
        """Recovery leaves a running system job in place."""
        running = Job.objects.create(
            name=TestSystemJobRunner.name,
            status=JobStatusChoices.STATUS_RUNNING,
            started=timezone.now(),
            interval=60,
            job_id=uuid.uuid4(),
        )

        with simulate_autocommit('netbox.jobs'):
            self.assertEqual(TestSystemJobRunner.enqueue_once(interval=60), running)
        self.assertEqual(TestSystemJobRunner.get_jobs().count(), 1)

    def test_enqueue_once_reuses_pending_non_system_job_missing_from_rq(self):
        """Recovery leaves pending non-system jobs in place."""
        with self.captureOnCommitCallbacks(execute=True):
            pending = TestJobRunner.enqueue_once(interval=60)
        get_queue(pending.queue_name).fetch_job(str(pending.job_id)).delete()

        with simulate_autocommit('netbox.jobs'):
            self.assertEqual(TestJobRunner.enqueue_once(interval=60), pending)
        self.assertEqual(TestJobRunner.get_jobs().count(), 1)


class SystemJobTestCase(BaseJobRunnerTestCase):
    """
    Test that system jobs can be scheduled.

    General functionality already tested by `JobRunnerTestCase` and `EnqueueTestCase`.
    """

    def test_scheduling(self):
        # Can job be enqueued?
        job = TestJobRunner.enqueue(schedule_at=self.get_schedule_at())
        self.assertIsInstance(job, Job)
        self.assertEqual(TestJobRunner.get_jobs().count(), 1)

        # Can job be deleted again?
        job.delete()
        self.assertRaises(Job.DoesNotExist, job.refresh_from_db)
        self.assertEqual(TestJobRunner.get_jobs().count(), 0)

    def test_enqueue_once(self):
        schedule_at = self.get_schedule_at()
        job1 = TestJobRunner.enqueue_once(schedule_at=schedule_at)
        job2 = TestJobRunner.enqueue_once(schedule_at=schedule_at)

        self.assertEqual(job1, job2)
        self.assertEqual(TestJobRunner.get_jobs().count(), 1)

    def test_handle_skips_reschedule_when_successor_exists(self):
        """
        When `handle()` finishes a periodic system job, it must not create a duplicate
        scheduled job if a successor is already enqueued (issue #22232). This guards
        against a successor that another occurrence or `enqueue_once()` already created.
        """
        interval = 60

        # Simulate a successor that was already created by another worker.
        successor = Job.objects.create(
            name=TestSystemJobRunner.name,
            status=JobStatusChoices.STATUS_SCHEDULED,
            interval=interval,
            scheduled=self.get_schedule_at(),
            job_id=uuid.uuid4(),
        )

        job = Job.objects.create(
            name=TestSystemJobRunner.name,
            interval=interval,
            job_id=uuid.uuid4(),
        )

        TestSystemJobRunner.handle(job)
        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)

        # Only the original successor should remain enqueued — no duplicate should have
        # been created.
        enqueued = Job.objects.filter(
            name=TestSystemJobRunner.name,
            status__in=JobStatusChoices.ENQUEUED_STATE_CHOICES,
            interval=interval,
        )
        self.assertEqual(enqueued.count(), 1)
        self.assertEqual(enqueued.first().pk, successor.pk)

    def test_handle_skips_reschedule_when_successor_is_running(self):
        """A running occurrence of a periodic system job counts as its successor."""
        interval = 60
        successor = Job.objects.create(
            name=TestSystemJobRunner.name,
            status=JobStatusChoices.STATUS_RUNNING,
            interval=interval,
            started=timezone.now(),
            job_id=uuid.uuid4(),
        )
        job = Job.objects.create(
            name=TestSystemJobRunner.name,
            interval=interval,
            job_id=uuid.uuid4(),
        )

        TestSystemJobRunner.handle(job)
        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)

        enqueued = Job.objects.filter(
            name=TestSystemJobRunner.name,
            status__in=JobStatusChoices.ENQUEUED_STATE_CHOICES,
            interval=interval,
        )
        self.assertEqual(enqueued.count(), 1)
        self.assertEqual(enqueued.first().pk, successor.pk)

    def test_handle_reschedules_when_only_instance_bound_successor_exists(self):
        """
        For a system (object-less) job, an instance-bound job of the same JobRunner class
        must not be treated as a successor. The system job should still reschedule itself.
        """
        interval = 60
        instance = DataSource.objects.create(name='test-ds', type='local')

        # An instance-bound enqueued job of the same class and interval — must NOT be
        # treated as a successor of the object-less finished job.
        Job.objects.create(
            name=TestSystemJobRunner.name,
            object=instance,
            status=JobStatusChoices.STATUS_SCHEDULED,
            interval=interval,
            scheduled=self.get_schedule_at(),
            job_id=uuid.uuid4(),
        )

        # Object-less system job.
        job = Job.objects.create(
            name=TestSystemJobRunner.name,
            interval=interval,
            job_id=uuid.uuid4(),
        )

        TestSystemJobRunner.handle(job)
        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)

        # A new object-less successor should have been scheduled.
        enqueued = Job.objects.filter(
            name=TestSystemJobRunner.name,
            object_id__isnull=True,
            status__in=JobStatusChoices.ENQUEUED_STATE_CHOICES,
            interval=interval,
        )
        self.assertEqual(enqueued.count(), 1)

    def test_handle_reschedules_non_system_job_independently(self):
        """
        Two recurring non-system jobs (e.g. scheduled scripts) for the same runner and
        object with the same interval but distinct runtime kwargs must each reschedule
        themselves; one must not be treated as the successor of the other and skipped.
        """
        interval = 60
        instance = DataSource.objects.create(name='test-ds-script', type='local')

        # An unrelated recurring schedule for the same runner/object/interval. Stands in
        # for a second scheduled-script entry with different `data`.
        Job.objects.create(
            name=TestJobRunner.name,
            object=instance,
            status=JobStatusChoices.STATUS_SCHEDULED,
            interval=interval,
            scheduled=self.get_schedule_at(),
            job_id=uuid.uuid4(),
        )

        job = Job.objects.create(
            name=TestJobRunner.name,
            object=instance,
            interval=interval,
            job_id=uuid.uuid4(),
        )

        with patch.object(TestJobRunner, 'run'):
            TestJobRunner.handle(job)
        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)

        # Both the unrelated schedule and the finished job's successor should be enqueued.
        enqueued = Job.objects.filter(
            name=TestJobRunner.name,
            status__in=JobStatusChoices.ENQUEUED_STATE_CHOICES,
            interval=interval,
        )
        self.assertEqual(enqueued.count(), 2)

    def test_handle_keeps_one_successor_for_overlapping_jobs(self):
        """Two occurrences of a system job ending back to back leave one successor."""
        first = TestSystemJobRunner.enqueue(interval=60)
        second = TestSystemJobRunner.enqueue(interval=60)
        waiting_runs = [second]

        @contextmanager
        def end_second_after_unlock(*args, **kwargs):
            with advisory_lock(*args, **kwargs):
                yield
            # Another worker ends the second occurrence as soon as the lock is free
            while waiting_runs:
                TestSystemJobRunner.handle(waiting_runs.pop())

        with patch('netbox.jobs.advisory_lock', side_effect=end_second_after_unlock):
            TestSystemJobRunner.handle(first)

        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.status, JobStatusChoices.STATUS_COMPLETED)
        self.assertEqual(second.status, JobStatusChoices.STATUS_COMPLETED)
        waiting = TestSystemJobRunner.get_jobs().filter(status__in=JobStatusChoices.ENQUEUED_STATE_CHOICES)
        self.assertEqual(list(waiting.values_list('status', 'interval')), [(JobStatusChoices.STATUS_SCHEDULED, 60)])

    def test_handle_keeps_schedule_of_deleted_system_job(self):
        """A system job deleted while running is not re-created and leaves one successor."""
        job = TestSystemJobRunner.enqueue(interval=60)

        def delete_job():
            Job.objects.get(pk=job.pk).delete()

        with (
            patch.object(TestSystemJobRunner, 'run', side_effect=delete_job),
            patch.object(job, '_dispatch_termination') as dispatch,
            self.assertLogs('netbox.jobs', 'WARNING'),
        ):
            TestSystemJobRunner.handle(job)

        dispatch.assert_not_called()
        jobs = TestSystemJobRunner.get_jobs().values_list('status', 'interval')
        self.assertEqual(list(jobs), [(JobStatusChoices.STATUS_SCHEDULED, 60)])

    def test_handle_sends_job_end_outside_schedule_lock(self):
        """A system job is saved as ended under the schedule lock, then notifies and sends job_end outside it."""
        user = User.objects.create_user(username='job-owner')
        job = TestSystemJobRunner.enqueue(interval=60, user=user)
        held = False
        events = []

        @contextmanager
        def track_lock(*args, **kwargs):
            nonlocal held
            with advisory_lock(*args, **kwargs):
                held = True
                try:
                    yield
                finally:
                    held = False

        def record_job_save(sender, instance, **kwargs):
            if instance.pk == job.pk and instance.status in JobStatusChoices.TERMINAL_STATE_CHOICES:
                events.append(('saved', held))

        def record_notification(sender, **kwargs):
            events.append(('notified', held))

        def record_end(sender, **kwargs):
            events.append(('ended', held))

        post_save.connect(record_job_save, sender=Job)
        post_save.connect(record_notification, sender=Notification)
        job_end.connect(record_end, sender=job)
        try:
            with patch('netbox.jobs.advisory_lock', side_effect=track_lock):
                TestSystemJobRunner.handle(job)
        finally:
            post_save.disconnect(record_job_save, sender=Job)
            post_save.disconnect(record_notification, sender=Notification)
            job_end.disconnect(record_end, sender=job)

        self.assertEqual(events, [('saved', True), ('notified', False), ('ended', False)])

    def test_handle_terminates_job_when_schedule_lock_fails(self):
        """A failure to take the schedule lock still ends the job and sends job_end, then propagates."""
        job = TestSystemJobRunner.enqueue(interval=60)

        with (
            patch('netbox.jobs.advisory_lock') as lock,
            patch.object(job_end, 'send', wraps=job_end.send) as send_end,
            self.assertRaisesMessage(RuntimeError, 'Simulated lock error'),
        ):
            lock.return_value.__enter__.side_effect = RuntimeError('Simulated lock error')
            TestSystemJobRunner.handle(job)

        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)
        send_end.assert_called_once_with(job)


class AsyncViewJobTestCase(TestCase):
    """
    Test running UI views as background jobs.
    """

    def test_bulk_edit(self):
        user = User.objects.create_superuser(username='testuser')
        sites = (
            Site(name='Site 1', slug='site-1'),
            Site(name='Site 2', slug='site-2'),
        )
        Site.objects.bulk_create(sites)
        request = RequestFactory().post(reverse('dcim:site_bulk_edit'), data={
            '_apply': True,
            'pk': [site.pk for site in sites],
            'description': 'Edited in a background job',
            'background_job': True,
        })
        request.user = user
        request.id = uuid.uuid4()
        job = Job.objects.create(name='Bulk edit', user=user, job_id=uuid.uuid4())

        # Run the view as process_request_as_job() would have it run in a worker
        AsyncViewJob(job).run(view_cls=SiteBulkEditView, request=copy_safe_request(request))

        self.assertEqual(Site.objects.filter(description='Edited in a background job').count(), len(sites))

    def test_refused_by_request_processor(self):
        """A request processor raising AbortRequest fails the job before the view runs."""
        user = User.objects.create_superuser(username='testuser')
        site = Site.objects.create(name='Site 1', slug='site-1')
        request = RequestFactory().post(reverse('dcim:site_bulk_edit'), data={
            '_apply': True,
            'pk': [site.pk],
            'description': 'Edited in a background job',
            'background_job': True,
        })
        request.user = user
        request.id = uuid.uuid4()
        job = Job.objects.create(name='Bulk edit', user=user, job_id=uuid.uuid4())

        @contextmanager
        def refusing_processor(request):
            raise AbortRequest('Refused')
            yield

        with (
            patch('utilities.request.registry', {'request_processors': [refusing_processor]}),
            disable_warnings('netbox.jobs'),
        ):
            AsyncViewJob.handle(job, view_cls=SiteBulkEditView, request=copy_safe_request(request))

        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_FAILED)
        self.assertEqual(job.error, 'Refused')
        self.assertFalse(Site.objects.filter(description='Edited in a background job').exists())
