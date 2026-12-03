import importlib
import logging
import os
import socketserver
import sys
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import timedelta
from unittest.mock import MagicMock, PropertyMock, patch

from django.core.exceptions import ImproperlyConfigured
from django.db import DatabaseError, connection, transaction
from django.test import TestCase, tag
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from django_rq import get_queue
from redis import Redis
from redis.backoff import NoBackoff
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import ReadOnlyError, WatchError
from redis.exceptions import TimeoutError as RedisTimeoutError
from redis.retry import Retry
from redis.sentinel import Sentinel
from rq.exceptions import StopRequested
from rq.executions import Execution
from rq.job import JobStatus as RQJobStatus
from rq.registry import StartedJobRegistry
from rq.results import Result
from rq.timeouts import HorseMonitorTimeoutException

from core.choices import JobNotificationChoices, JobStatusChoices
from core.models import Job
from core.signals import job_end
from netbox.jobs import JobRunner
from netbox.registry import registry
from users.models import User
from utilities.rqworker import (
    NetBoxRQWorker,
    any_workers_for_queue,
    get_all_workers,
    get_rq_connection,
    get_workers_for_queue,
)
from utilities.testing import disable_logging
from utilities.testing.mixins import RQQueueTestMixin


class TestJobRunner(JobRunner):

    def run(self, *args, **kwargs):
        pass


def _make_worker(name='worker-1', queues=('default',)):
    """
    Build a MagicMock that mimics the rq.Worker attributes consumed by
    get_workers_for_queue() / any_workers_for_queue().

    Heartbeat freshness is intentionally not modeled here: liveness is
    enforced by RQ itself (Worker.all() / find_by_key() only return workers
    whose Redis hash has not expired), so any worker reaching our code is
    already known-fresh.
    """
    worker = MagicMock()
    worker.name = name
    worker.queue_names.return_value = list(queues)
    return worker


def _make_connection():
    """
    Build a MagicMock Redis client registering one live worker on the default queue.
    """
    connection = MagicMock()
    connection.connection_pool.connection_kwargs = {'socket_timeout': 5}
    connection.smembers.return_value = {b'rq:worker:alive'}
    connection.exists.return_value = True
    connection.hgetall.return_value = {b'queues': b'default'}
    return connection


class NetBoxRQWorkerHeartbeatTestCase(TestCase):
    """
    The overridden heartbeat() must call register_birth() iff the worker is
    missing from the rq:workers registry set, and must always invoke
    super().heartbeat().
    """

    def setUp(self):
        super().setUp()
        # These tests exercise the recovery branches, which log a "re-registering" warning (and,
        # for the Redis-failure case, an exception traceback). Mute the logger so the expected
        # messages don't clutter the test runner's output.
        logger = logging.getLogger('netbox.rqworker')
        original_level = logger.level
        logger.setLevel(logging.CRITICAL)
        self.addCleanup(logger.setLevel, original_level)

    def _make_subject(self, is_member, hash_exists=False, marked_dead=False):
        worker = NetBoxRQWorker.__new__(NetBoxRQWorker)
        worker.name = 'test-worker'
        worker.connection = MagicMock()
        worker.connection.sismember.return_value = is_member
        worker.connection.exists.return_value = hash_exists
        worker.connection.hexists.return_value = marked_dead
        worker.register_birth = MagicMock()
        worker.log = MagicMock()
        return worker

    def test_heartbeat_skips_register_when_present(self):
        worker = self._make_subject(is_member=True)
        with patch('rq.Worker.heartbeat') as super_heartbeat:
            NetBoxRQWorker.heartbeat(worker)
        worker.register_birth.assert_not_called()
        super_heartbeat.assert_called_once()

    def test_heartbeat_calls_register_birth_when_hash_missing(self):
        # Full data loss: set membership and hash both gone.
        worker = self._make_subject(is_member=False, hash_exists=False)
        with patch('rq.Worker.heartbeat') as super_heartbeat, \
                patch('utilities.rqworker.register_worker') as register_set:
            NetBoxRQWorker.heartbeat(worker)
        worker.register_birth.assert_called_once()
        register_set.assert_not_called()
        super_heartbeat.assert_called_once()

    def test_heartbeat_readds_to_set_when_hash_survives(self):
        # Partial data loss: hash present (and not dead), set membership gone.
        # register_birth() would raise here; we must re-add to the set instead.
        worker = self._make_subject(is_member=False, hash_exists=True, marked_dead=False)
        with patch('rq.Worker.heartbeat') as super_heartbeat, \
                patch('utilities.rqworker.register_worker') as register_set:
            NetBoxRQWorker.heartbeat(worker)
        worker.register_birth.assert_not_called()
        register_set.assert_called_once_with(worker, worker.connection)
        # Liveness is gated on the 'death' hash field specifically; pin the
        # field name so a typo can't silently fall through to register_birth().
        worker.connection.hexists.assert_called_with(worker.key, 'death')
        super_heartbeat.assert_called_once()

    def test_heartbeat_calls_register_birth_when_hash_marked_dead(self):
        # Hash exists but is marked dead -- treat as full recreate.
        worker = self._make_subject(is_member=False, hash_exists=True, marked_dead=True)
        with patch('rq.Worker.heartbeat') as super_heartbeat, \
                patch('utilities.rqworker.register_worker') as register_set:
            NetBoxRQWorker.heartbeat(worker)
        worker.register_birth.assert_called_once()
        register_set.assert_not_called()
        super_heartbeat.assert_called_once()

    def test_registration_check_exception_still_delegates_to_super_heartbeat(self):
        # A Redis failure in the registration-check branch (sismember) must
        # not abort the heartbeat; the parent heartbeat must still be invoked
        # (whether it then succeeds against a degraded Redis is rq's concern,
        # not ours -- we patch it out here to isolate our wrapper's behavior).
        worker = self._make_subject(is_member=False)
        worker.connection.sismember.side_effect = RuntimeError('redis down')
        with patch('rq.Worker.heartbeat') as super_heartbeat:
            # Must not raise
            NetBoxRQWorker.heartbeat(worker)
        worker.register_birth.assert_not_called()
        super_heartbeat.assert_called_once()


class NetBoxRQWorkerBootstrapTestCase(TestCase):
    """
    The overridden bootstrap() must load the URLconf and then close any
    database connections before invoking super().bootstrap(), so that forked
    work horses inherit the URLconf but no open connections.
    """

    def _make_resolver(self, side_effect=None):
        resolver = MagicMock()
        url_patterns = PropertyMock(side_effect=side_effect)
        type(resolver).url_patterns = url_patterns
        return resolver, url_patterns

    def test_bootstrap_loads_urlconf_and_resets_connections_before_super(self):
        worker = NetBoxRQWorker.__new__(NetBoxRQWorker)
        calls = []
        resolver, _ = self._make_resolver(side_effect=lambda: calls.append('load_urlconf'))
        with patch('utilities.rqworker.get_resolver', return_value=resolver), \
                patch('utilities.rqworker.reset_db_connections') as reset_db_connections, \
                patch('rq.Worker.bootstrap') as super_bootstrap:
            reset_db_connections.side_effect = lambda: calls.append('reset_db_connections')
            super_bootstrap.side_effect = lambda *args, **kwargs: calls.append('super_bootstrap')
            NetBoxRQWorker.bootstrap(worker, 'DEBUG', date_format='%H')
        self.assertEqual(calls, ['load_urlconf', 'reset_db_connections', 'super_bootstrap'])
        super_bootstrap.assert_called_once_with('DEBUG', date_format='%H')

    def test_bootstrap_urlconf_error_aborts_before_registration(self):
        worker = NetBoxRQWorker.__new__(NetBoxRQWorker)
        resolver, _ = self._make_resolver(side_effect=ImproperlyConfigured('broken schema'))
        with patch('utilities.rqworker.get_resolver', return_value=resolver), \
                patch('utilities.rqworker.reset_db_connections'), \
                patch('rq.Worker.bootstrap') as super_bootstrap:
            with self.assertRaises(ImproperlyConfigured):
                NetBoxRQWorker.bootstrap(worker)
        super_bootstrap.assert_not_called()


class NetBoxRQWorkerRecoveryTestCase(RQQueueTestMixin, TestCase):
    """
    recover_dead_jobs() must end a running job whose RQ task failed or was stopped as errored, restore a recurring
    schedule once, and leave every other job alone. Both worker hooks must run it in a child after RQ's record.
    """

    def setUp(self):
        super().setUp()
        self.queue = get_queue('default')
        self.worker = NetBoxRQWorker([self.queue], connection=self.queue.connection)

    def _running_job(self, interval=None, rq_status=RQJobStatus.FAILED, result=True, queue_name='default', **kwargs):
        # A claimed job whose task a dead work horse left with the given status and RQ's failure record
        with self.captureOnCommitCallbacks(execute=True):
            job = TestJobRunner.enqueue(interval=interval, queue_name=queue_name, **kwargs)
        self.assertTrue(job.start())
        task = self._task(job)
        get_queue(queue_name).remove(task)
        task.set_status(rq_status)
        if result:
            Result.create_failure(task, ttl=3600, exc_string='Simulated work horse error')
        return job

    def _task(self, job):
        return get_queue(job.queue_name).fetch_job(str(job.job_id))

    @tag('regression')  # Ref: #23581
    def test_recover_dead_jobs(self):
        """A job whose task failed or was stopped ends errored with RQ's reason and gets one successor."""
        user = User.objects.create_user(username='job-owner')
        for rq_status in (RQJobStatus.FAILED, RQJobStatus.STOPPED):
            with self.subTest(rq_status=rq_status):
                job = self._running_job(
                    interval=5, rq_status=rq_status, name=f'Dead job {rq_status.value}', user=user,
                    notifications=JobNotificationChoices.NOTIFICATION_ON_FAILURE, data={'site': 1}, commit=True,
                )

                with (
                    self.captureOnCommitCallbacks(execute=True),
                    patch.object(job_end, 'send', wraps=job_end.send) as send_end,
                ):
                    self.worker.recover_dead_jobs()
                    self.worker.recover_dead_jobs()

                job.refresh_from_db()
                self.assertEqual(
                    (job.status, job.error), (JobStatusChoices.STATUS_ERRORED, 'Simulated work horse error')
                )
                self.assertIsNotNone(job.completed)
                self.assertIsNotNone(job.execution_time)
                send_end.assert_called_once()
                successor = Job.objects.filter(name=job.name).exclude(pk=job.pk).get()
                self.assertEqual(
                    (successor.status, successor.interval, successor.user, successor.notifications),
                    (JobStatusChoices.STATUS_SCHEDULED, 5, user, JobNotificationChoices.NOTIFICATION_ON_FAILURE),
                )
                self.assertEqual(successor.scheduled, job.started + timedelta(minutes=5))
                task = self._task(successor)
                self.assertEqual(
                    (task.kwargs['job'].pk, task.kwargs['data'], task.kwargs['commit']),
                    (successor.pk, {'site': 1}, True),
                )

    def test_recover_dead_jobs_leaves_other_tasks(self):
        """A job whose task has another status, or is missing from Redis, keeps running."""
        for rq_status in (
            RQJobStatus.STARTED, RQJobStatus.QUEUED, RQJobStatus.SCHEDULED, RQJobStatus.DEFERRED,
            RQJobStatus.FINISHED, RQJobStatus.CANCELED, None,
        ):
            with self.subTest(rq_status=rq_status):
                job = self._running_job(interval=5, rq_status=rq_status or RQJobStatus.FAILED)
                if rq_status is None:
                    self._task(job).delete()

                with patch.object(TestJobRunner, '_reschedule') as reschedule:
                    self.worker.recover_dead_jobs(job_id=job.job_id)

                job.refresh_from_db()
                self.assertEqual((job.status, job.completed), (JobStatusChoices.STATUS_RUNNING, None))
                reschedule.assert_not_called()

    def test_recover_dead_jobs_keeps_job_with_live_execution(self):
        """A failed task keeps its job running while an execution heartbeats, and not once that expired."""
        for expired in (False, True):
            with self.subTest(expired=expired):
                job = self._running_job(interval=5, name=f'Executing job {expired}')
                with self.queue.connection.pipeline() as pipeline:
                    execution = Execution.create(self._task(job), ttl=60, pipeline=pipeline)
                    pipeline.execute()
                if expired:
                    # Abandoned-job cleanup leaves the registry entry, which outlives the execution's hash
                    self.queue.connection.delete(execution.key)

                self.worker.recover_dead_jobs(job_id=job.job_id)

                job.refresh_from_db()
                expected = JobStatusChoices.STATUS_ERRORED if expired else JobStatusChoices.STATUS_RUNNING
                self.assertEqual(job.status, expected)

    def test_recover_dead_jobs_on_own_queues_only(self):
        """Only jobs on the worker's queues are recovered, a legacy job through its model's queue."""
        for mapped_queue in ('default', 'high'):
            with self.subTest(mapped_queue=mapped_queue):
                legacy = self._running_job(name=f'Legacy job {mapped_queue}')
                other = self._running_job(queue_name='high', name=f'Other job {mapped_queue}')
                Job.objects.filter(pk=legacy.pk).update(queue_name='')

                with patch('utilities.rqworker.get_queue_for_model', return_value=mapped_queue):
                    self.worker.recover_dead_jobs()

                legacy.refresh_from_db()
                other.refresh_from_db()
                served = mapped_queue == 'default'
                expected = JobStatusChoices.STATUS_ERRORED if served else JobStatusChoices.STATUS_RUNNING
                self.assertEqual(legacy.status, expected)
                self.assertEqual(other.status, JobStatusChoices.STATUS_RUNNING)

    def test_recover_dead_jobs_keeps_parallel_schedules(self):
        """Two recurring jobs of the same runner each get their own successor."""
        first = self._running_job(interval=5, data={'site': 1})
        second = self._running_job(interval=5, data={'site': 2})

        with self.captureOnCommitCallbacks(execute=True):
            self.worker.recover_dead_jobs()
            self.worker.recover_dead_jobs()

        successors = Job.objects.exclude(pk__in=(first.pk, second.pk))
        self.assertEqual(sorted(self._task(job).kwargs['data']['site'] for job in successors), [1, 2])

    def test_recover_dead_jobs_skips_changed_job(self):
        """A job retried or restarted after the query is not recovered."""
        for changes in (
            {'status': JobStatusChoices.STATUS_PENDING, 'started': None},
            {'started': timezone.now() + timedelta(minutes=1)},
        ):
            with self.subTest(changes=changes):
                job = self._running_job(interval=5)
                fetch_job = self.queue.fetch_job

                def change_before_lock(job_id):
                    Job.objects.filter(pk=job.pk).update(**changes)
                    return fetch_job(job_id)

                with patch.object(self.queue, 'fetch_job', side_effect=change_before_lock):
                    self.worker.recover_dead_jobs(job_id=job.job_id)

                job.refresh_from_db()
                self.assertIsNone(job.completed)
                self.assertFalse(Job.objects.filter(status=JobStatusChoices.STATUS_SCHEDULED).exists())

    def test_recover_dead_jobs_rechecks_task_under_lock(self):
        """The task is fetched again under the row lock, so a retry pushed meanwhile keeps the job running."""
        job = self._running_job(interval=5)
        task = self._task(job)
        fetch_job = self.queue.fetch_job
        checks = []

        def retry_after_first_check(job_id):
            checks.append(len(queries))
            if len(checks) == 2:
                task.set_status(RQJobStatus.QUEUED)
            return fetch_job(job_id)

        with (
            CaptureQueriesContext(connection) as queries,
            patch.object(self.queue, 'fetch_job', side_effect=retry_after_first_check),
        ):
            self.worker.recover_dead_jobs()

        locks = [i for i, query in enumerate(queries.captured_queries) if 'FOR UPDATE SKIP LOCKED' in query['sql']]
        self.assertEqual((len(locks), len(checks)), (1, 2))
        self.assertLess(checks[0], locks[0])
        self.assertLess(locks[0], checks[1])
        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_RUNNING)

    def test_recover_dead_jobs_rolls_back_failed_termination(self):
        """A failed terminal save rolls back the successor, sends nothing and leaves the job to the next run."""
        job = self._running_job(interval=5)

        with (
            patch.object(Job, 'terminate', side_effect=DatabaseError('Simulated database error')),
            patch.object(job_end, 'send') as send_end,
            self.captureOnCommitCallbacks() as callbacks,
            disable_logging(),
        ):
            self.worker.recover_dead_jobs()

        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_RUNNING)
        self.assertEqual(Job.objects.count(), 1)
        self.assertEqual(callbacks, [])
        send_end.assert_not_called()

        with self.captureOnCommitCallbacks(execute=True):
            self.worker.recover_dead_jobs()
        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_ERRORED)
        self.assertEqual(Job.objects.count(), 2)

    def test_recover_dead_jobs_interrupted_before_commit(self):
        """An interruption before the commit rolls the recovery back and sends nothing."""
        job = self._running_job(interval=5)
        atomic = transaction.atomic
        outer = True

        @contextmanager
        def interrupt_before_commit(*args, **kwargs):
            nonlocal outer
            interrupt, outer = outer, False
            with atomic(*args, **kwargs):
                yield
                if interrupt:
                    raise SystemExit

        with (
            patch('utilities.rqworker.transaction.atomic', side_effect=interrupt_before_commit),
            patch.object(job_end, 'send') as send_end,
            self.captureOnCommitCallbacks() as callbacks,
            self.assertRaises(SystemExit),
        ):
            self.worker.recover_dead_jobs()

        job.refresh_from_db()
        self.assertEqual((job.status, job.completed), (JobStatusChoices.STATUS_RUNNING, None))
        self.assertEqual(Job.objects.count(), 1)
        self.assertEqual(callbacks, [])
        send_end.assert_not_called()

    def test_recover_dead_jobs_ends_job_when_reschedule_fails(self):
        """A failed reschedule is logged on the job, which still ends errored and sends job_end once."""
        def duplicate_job_id(job, **kwargs):
            Job.objects.create(name=job.name, job_id=job.job_id)

        for index, error in enumerate((RuntimeError('Simulated enqueue error'), duplicate_job_id)):
            with self.subTest(error=error):
                job = self._running_job(interval=5, name=f'Unrescheduled job {index}')

                with (
                    patch.object(TestJobRunner, '_reschedule', side_effect=error),
                    patch.object(job_end, 'send', wraps=job_end.send) as send_end,
                    disable_logging(),
                ):
                    self.worker.recover_dead_jobs(job_id=job.job_id)

                job.refresh_from_db()
                self.assertEqual(job.status, JobStatusChoices.STATUS_ERRORED)
                self.assertIn('Recurring job not rescheduled', job.log_entries[-1]['message'])
                self.assertFalse(Job.objects.filter(name=job.name).exclude(pk=job.pk).exists())
                send_end.assert_called_once()

    def test_recover_dead_jobs_without_runner(self):
        """A task whose data cannot be loaded ends its job errored, without a successor for a recurring one."""
        for interval in (None, 5):
            with self.subTest(interval=interval):
                job = self._running_job(interval=interval, name=f'Undecodable job {interval}')
                self.queue.connection.hset(self._task(job).key, 'data', b'Simulated corrupt task data')

                with disable_logging():
                    self.worker.recover_dead_jobs(job_id=job.job_id)

                job.refresh_from_db()
                self.assertEqual(
                    (job.status, job.error), (JobStatusChoices.STATUS_ERRORED, 'Simulated work horse error')
                )
                self.assertFalse(Job.objects.filter(name=job.name).exclude(pk=job.pk).exists())
                if interval:
                    self.assertIn('could not be found', job.log_entries[-1]['message'])

    def test_recover_dead_jobs_locks_schedule_before_row(self):
        """A system job is recovered under the schedule lock, taken before the row lock and freed after the save."""
        self._running_job(interval=5)
        with (
            patch.dict(registry['system_jobs'], {TestJobRunner: {'interval': 5}}),
            CaptureQueriesContext(connection) as queries,
        ):
            self.worker.recover_dead_jobs()

        sql = [query['sql'] for query in queries.captured_queries]
        lock = next(i for i, query in enumerate(sql) if 'pg_try_advisory_lock(' in query)
        row = next(i for i, query in enumerate(sql) if 'FOR UPDATE SKIP LOCKED' in query)
        saved = next(i for i, query in enumerate(sql) if query.startswith('UPDATE "core_job"'))
        unlock = next(i for i, query in enumerate(sql) if 'pg_advisory_unlock(' in query)
        self.assertLess(lock, row)
        self.assertLess(row, saved)
        self.assertLess(saved, unlock)

    def test_recover_dead_jobs_sends_job_end_after_commit(self):
        """job_end is sent after the outcome and the successor commit."""
        job = self._running_job(interval=5)
        depth = len(connection.savepoint_ids)
        events = []

        def record_end(sender, **kwargs):
            events.append((
                len(connection.savepoint_ids),
                Job.objects.get(pk=job.pk).status,
                Job.objects.filter(status=JobStatusChoices.STATUS_SCHEDULED).count(),
            ))

        with patch.object(job_end, 'send', side_effect=record_end):
            self.worker.recover_dead_jobs()

        self.assertEqual(events, [(depth, JobStatusChoices.STATUS_ERRORED, 1)])

    @tag('regression')  # Ref: #23581
    def test_handle_job_failure_recovers_job(self):
        """A work horse failure recorded by a surviving worker ends its job at once, from RQ's own record."""
        job = self._running_job(interval=5, rq_status=RQJobStatus.STARTED, result=False)

        with (
            patch.object(self.worker, 'run_recovery', side_effect=self.worker.recover_dead_jobs) as run_recovery,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.worker.handle_job_failure(self._task(job), self.queue, exc_string='Simulated work horse error')

        run_recovery.assert_called_once_with(job_id=str(job.job_id))
        job.refresh_from_db()
        self.assertEqual((job.status, job.error), (JobStatusChoices.STATUS_ERRORED, 'Simulated work horse error'))
        self.assertEqual(Job.objects.count(), 2)

    @tag('regression')  # Ref: #23581
    def test_run_maintenance_tasks_recovers_after_cleanup(self):
        """Recovery runs after RQ's registry cleanup, which marks the tasks of lost workers failed."""
        calls = []
        with (
            patch('rq.Worker.run_maintenance_tasks', side_effect=lambda: calls.append('cleanup')),
            patch.object(self.worker, 'run_recovery', side_effect=lambda: calls.append('recovery')),
        ):
            self.worker.run_maintenance_tasks()

        self.assertEqual(calls, ['cleanup', 'recovery'])

    def test_recover_dead_jobs_ignores_other_task_ids(self):
        """A task ID that is not a UUID cannot belong to a job and costs no query."""
        with self.assertNumQueries(0):
            self.worker.recover_dead_jobs(job_id='custom-task-id')

    def test_recover_dead_jobs_defers_system_job_while_schedule_is_locked(self):
        """A system job is left to the next sweep while another process holds the schedule lock."""
        job = self._running_job(interval=5)

        @contextmanager
        def busy_lock(*args, **kwargs):
            yield False

        with (
            patch.dict(registry['system_jobs'], {TestJobRunner: {'interval': 5}}),
            patch('utilities.rqworker.advisory_lock', side_effect=busy_lock),
        ):
            self.worker.recover_dead_jobs()

        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_RUNNING)
        self.assertEqual(Job.objects.count(), 1)

    @tag('regression')  # Ref: #23581
    def test_recover_dead_jobs_restores_only_recent_schedules(self):
        """A user's schedule is restored after a failure within its interval or a day, a system job's always."""
        cases = (
            # Interval, system job, RQ failure record, days since the failure, schedule restored
            (5, False, True, 0, True),
            (5, False, True, 2, False),
            (5, False, False, 0, False),
            (10080, False, True, 2, True),
            (5, True, True, 2, True),
        )
        for interval, system, result, days, restored in cases:
            with self.subTest(interval=interval, system=system, result=result, days=days):
                job = self._running_job(
                    interval=interval, result=result, name=f'Schedule {interval} {system} {result} {days}'
                )
                with (
                    patch.dict(registry['system_jobs'], {TestJobRunner: {'interval': interval}} if system else {}),
                    patch('django.utils.timezone.now', return_value=timezone.now() + timedelta(days=days)),
                    disable_logging(),
                ):
                    self.worker.recover_dead_jobs(job_id=job.job_id)

                job.refresh_from_db()
                self.assertEqual((job.status, job.interval), (JobStatusChoices.STATUS_ERRORED, interval))
                self.assertEqual(Job.objects.filter(name=job.name).exclude(pk=job.pk).exists(), restored)
                if not restored:
                    self.assertIn('Recurring job not rescheduled', job.log_entries[-1]['message'])

    def test_run_recovery_keeps_job_code_out_of_the_worker(self):
        """Recovery runs in a child process, so a module it imports never stays loaded in the worker."""
        name = f'recovery_probe_{uuid.uuid4().hex}'
        with tempfile.TemporaryDirectory() as path:
            module = os.path.join(path, f'{name}.py')
            seen = os.path.join(path, 'seen')

            def recover(job_id=None):
                # Stands in for loading a script, without touching the database this test holds
                with open(seen, 'a') as f:
                    f.write(f'{importlib.import_module(name).VERSION}\n')

            sys.path.insert(0, path)
            self.addCleanup(sys.path.remove, path)
            with patch.object(self.worker, 'recover_dead_jobs', side_effect=recover):
                for version in ('first', 'edited'):
                    with open(module, 'w') as f:
                        f.write(f'VERSION = {version!r}\n')
                    importlib.invalidate_caches()
                    self.worker.run_recovery()

            with open(seen) as f:
                self.assertEqual(f.read().split(), ['first', 'edited'])
        self.assertNotIn(name, sys.modules)

    def test_run_recovery_kills_child_after_timeout(self):
        """A child that outlives the timeout is killed and reaped, and the worker heartbeats while it waits."""
        self.worker.recovery_timeout = 1
        self.worker.job_monitoring_interval = 1
        with (
            patch.object(self.worker, 'recover_dead_jobs', side_effect=lambda job_id=None: time.sleep(60)),
            patch.object(self.worker, 'heartbeat') as heartbeat,
            patch('utilities.rqworker.os.waitpid', wraps=os.waitpid) as waitpid,
            self.assertLogs('netbox.rqworker', 'ERROR'),
        ):
            self.worker.run_recovery()

        heartbeat.assert_called()
        with self.assertRaises(ChildProcessError):
            os.waitpid(waitpid.call_args.args[0], os.WNOHANG)

    def test_run_recovery_logs_failures(self):
        """A failed fork or a failing child is logged, and recovery never falls back to the worker process."""
        with (
            patch('utilities.rqworker.os.fork', side_effect=OSError('Simulated fork error')),
            patch.object(self.worker, 'recover_dead_jobs') as recover_dead_jobs,
            self.assertLogs('netbox.rqworker', 'ERROR'),
        ):
            self.worker.run_recovery()
        recover_dead_jobs.assert_not_called()

        with (
            patch.object(self.worker, 'recover_dead_jobs', side_effect=RuntimeError('Simulated recovery error')),
            self.assertLogs('netbox.rqworker', 'ERROR') as logs,
        ):
            self.worker.run_recovery()
        self.assertIn('exited with code 1', logs.output[-1])

    def test_run_recovery_stops_child_on_shutdown(self):
        """A stop request while waiting kills and reaps the child, then propagates."""
        self.worker.job_monitoring_interval = 1
        with (
            patch.object(self.worker, 'recover_dead_jobs', side_effect=lambda job_id=None: time.sleep(60)),
            patch.object(self.worker, 'heartbeat', side_effect=StopRequested()),
            patch('utilities.rqworker.os.waitpid', wraps=os.waitpid) as waitpid,
            self.assertRaises(StopRequested),
        ):
            self.worker.run_recovery()

        with self.assertRaises(ChildProcessError):
            os.waitpid(waitpid.call_args.args[0], os.WNOHANG)

    def test_run_recovery_tolerates_child_reaped_before_alarm(self):
        """An alarm that fires just after the child was reaped neither raises nor signals the stale pid."""
        alarms = []

        @contextmanager
        def late_alarm(*args, **kwargs):
            yield
            if not alarms:
                alarms.append(True)
                raise HorseMonitorTimeoutException()

        with (
            patch.object(self.worker, 'recover_dead_jobs'),
            patch.object(self.worker, 'death_penalty_class', side_effect=late_alarm),
            patch.object(self.worker, 'heartbeat'),
            patch('utilities.rqworker.os.kill') as kill,
        ):
            self.worker.run_recovery()

        kill.assert_not_called()

    def test_handle_job_failure_in_work_horse_leaves_job_to_the_sweep(self):
        """A failure handled inside a work horse starts no recovery, which the next sweep covers."""
        job = self._running_job(interval=5, rq_status=RQJobStatus.STARTED, result=False)

        with (
            patch.object(NetBoxRQWorker, 'is_horse', new_callable=PropertyMock, return_value=True),
            patch.object(self.worker, 'run_recovery') as run_recovery,
        ):
            self.worker.handle_job_failure(self._task(job), self.queue, exc_string='Simulated work horse error')

        run_recovery.assert_not_called()
        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_RUNNING)

    @tag('regression')  # Ref: #23581
    def test_recover_dead_jobs_after_abandoned_cleanup(self):
        """A job whose worker vanished ends errored with RQ's abandoned record once its execution expired."""
        job = self._running_job(interval=5, rq_status=RQJobStatus.STARTED, result=False)
        with self.queue.connection.pipeline() as pipeline:
            execution = Execution.create(self._task(job), ttl=60, pipeline=pipeline)
            pipeline.execute()
        # The lost worker stopped heartbeating, so RQ's cleanup marks the task failed and the execution hash expires
        StartedJobRegistry(queue=self.queue).cleanup(timestamp=time.time() + 3600)
        self.queue.connection.delete(execution.key)

        with self.captureOnCommitCallbacks(execute=True):
            self.worker.recover_dead_jobs()

        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_ERRORED)
        self.assertIn('AbandonedJobError', job.error)
        self.assertEqual(Job.objects.exclude(pk=job.pk).get().status, JobStatusChoices.STATUS_SCHEDULED)


class GetWorkersForQueueTestCase(TestCase):
    """
    get_workers_for_queue() must:
      * count workers servicing the queue (RQ filters by liveness for us)
      * exclude workers not listening on the requested queue
      * return 0 when no workers exist
    """

    def _patch_worker_all(self, workers):
        return patch('utilities.rqworker.Worker.all', return_value=workers)

    def _patch_get_connection(self):
        return patch('utilities.rqworker.get_rq_connection', return_value=MagicMock())

    def test_returns_worker_for_queue(self):
        workers = [_make_worker(name='alive')]
        with self._patch_get_connection(), self._patch_worker_all(workers):
            result = get_workers_for_queue('default')
        self.assertEqual(result, 1)

    def test_excludes_worker_for_other_queue(self):
        workers = [_make_worker(name='other', queues=('high',))]
        with self._patch_get_connection(), self._patch_worker_all(workers):
            result = get_workers_for_queue('default')
        self.assertEqual(result, 0)

    def test_returns_zero_when_no_workers(self):
        with self._patch_get_connection(), self._patch_worker_all([]):
            result = get_workers_for_queue('default')
        self.assertEqual(result, 0)

    def test_includes_worker_listening_on_multiple_queues(self):
        workers = [_make_worker(name='multi', queues=('high', 'default', 'low'))]
        with self._patch_get_connection(), self._patch_worker_all(workers):
            result = get_workers_for_queue('default')
        self.assertEqual(result, 1)

    def test_includes_worker_with_custom_ttl(self):
        # A worker started with --worker-ttl != default is reconstructed by RQ with the default TTL (RQ does not persist
        # worker_ttl in the worker hash). The fact that Worker.all() returned the worker at all is RQ's confirmation
        # that the hash hasn't expired -- so we must include it regardless of how stale its heartbeat would look
        # measured against the default TTL.
        worker = _make_worker(name='long-ttl')
        worker.worker_ttl = 420  # rq's DEFAULT_WORKER_TTL, what find_by_key would produce
        worker.last_heartbeat = None  # heartbeat-derived freshness must not gate inclusion
        with self._patch_get_connection(), self._patch_worker_all([worker]):
            result = get_workers_for_queue('default')
        self.assertEqual(result, 1)

    def test_filters_to_queue_in_mixed_set(self):
        workers = [
            _make_worker(name='default-worker'),
            _make_worker(name='high-worker', queues=('high',)),
        ]
        with self._patch_get_connection(), self._patch_worker_all(workers):
            result = get_workers_for_queue('default')
        self.assertEqual(result, 1)

    def test_keeps_connection_timeout(self):
        connection = _make_connection()
        with patch('utilities.rqworker.get_rq_connection', return_value=connection):
            self.assertEqual(get_workers_for_queue('default'), 1)
        # Worker() would raise the shared pool's timeout to rq's worker connection timeout
        self.assertEqual(connection.connection_pool.connection_kwargs['socket_timeout'], 5)


class AnyWorkersForQueueTestCase(TestCase):
    """
    any_workers_for_queue() must apply the same queue filter as
    get_workers_for_queue(), but short-circuit on the first live match.
    """

    def _patch_keys_and_lookup(self, workers):
        keys = [f'rq:worker:{w.name}' for w in workers]
        by_key = dict(zip(keys, workers))
        return (
            patch('utilities.rqworker.Worker.all_keys', return_value=keys),
            patch('utilities.rqworker.Worker.find_by_key', side_effect=lambda key, connection=None: by_key.get(key)),
        )

    def _patch_get_connection(self):
        return patch('utilities.rqworker.get_rq_connection', return_value=MagicMock())

    def test_returns_true_when_worker_present(self):
        workers = [_make_worker(name='alive')]
        keys_patch, find_patch = self._patch_keys_and_lookup(workers)
        with self._patch_get_connection(), keys_patch, find_patch:
            self.assertTrue(any_workers_for_queue('default'))

    def test_returns_false_when_no_workers(self):
        keys_patch, find_patch = self._patch_keys_and_lookup([])
        with self._patch_get_connection(), keys_patch, find_patch:
            self.assertFalse(any_workers_for_queue('default'))

    def test_returns_false_when_only_other_queue(self):
        workers = [_make_worker(name='other', queues=('high',))]
        keys_patch, find_patch = self._patch_keys_and_lookup(workers)
        with self._patch_get_connection(), keys_patch, find_patch:
            self.assertFalse(any_workers_for_queue('default'))

    def test_short_circuits_on_first_live_worker(self):
        # The first key resolves to a live worker; subsequent keys must not
        # be fetched.
        workers = [
            _make_worker(name='alive'),
            _make_worker(name='other'),
        ]
        keys = [f'rq:worker:{w.name}' for w in workers]
        by_key = dict(zip(keys, workers))
        find = MagicMock(side_effect=lambda key, connection=None: by_key.get(key))
        with self._patch_get_connection(), \
                patch('utilities.rqworker.Worker.all_keys', return_value=keys), \
                patch('utilities.rqworker.Worker.find_by_key', find):
            self.assertTrue(any_workers_for_queue('default'))
        self.assertEqual(find.call_count, 1)

    def test_skips_missing_workers(self):
        # find_by_key returning None (stale registry entry pointing to a
        # vanished hash) must not raise; iteration continues to the next key.
        live = _make_worker(name='alive')
        keys = ['rq:worker:ghost', 'rq:worker:alive']
        find = MagicMock(side_effect=[None, live])
        with self._patch_get_connection(), \
                patch('utilities.rqworker.Worker.all_keys', return_value=keys), \
                patch('utilities.rqworker.Worker.find_by_key', find):
            self.assertTrue(any_workers_for_queue('default'))

    def test_keeps_connection_timeout(self):
        connection = _make_connection()
        with patch('utilities.rqworker.get_rq_connection', return_value=connection):
            self.assertTrue(any_workers_for_queue('default'))
        # Worker() would raise the shared pool's timeout to rq's worker connection timeout
        self.assertEqual(connection.connection_pool.connection_kwargs['socket_timeout'], 5)


class GetAllWorkersTestCase(TestCase):
    """
    get_all_workers() must return all live workers regardless of which queue
    they service. This preserves the queue-agnostic semantics of the
    dashboard / status API counters that previously used
    Worker.count(get_connection('default')).
    """

    def _patch_worker_all(self, workers):
        return patch('utilities.rqworker.Worker.all', return_value=workers)

    def _patch_get_connection(self):
        return patch('utilities.rqworker.get_rq_connection', return_value=MagicMock())

    def test_returns_workers_across_all_queues(self):
        # Workers on non-default queues must still be counted -- the prior
        # contract (Worker.count(connection)) was queue-agnostic.
        workers = [
            _make_worker(name='default-worker'),
            _make_worker(name='high-worker', queues=('high',)),
            _make_worker(name='low-worker', queues=('low',)),
        ]
        with self._patch_get_connection(), self._patch_worker_all(workers):
            result = get_all_workers()
        self.assertEqual(result, {'default-worker', 'high-worker', 'low-worker'})

    def test_returns_empty_when_no_workers(self):
        with self._patch_get_connection(), self._patch_worker_all([]):
            result = get_all_workers()
        self.assertEqual(result, set())

    def test_keeps_connection_timeout(self):
        connection = _make_connection()
        with patch('utilities.rqworker.get_rq_connection', return_value=connection):
            self.assertEqual(get_all_workers(), {'alive'})
        # Worker() would raise the shared pool's timeout to rq's worker connection timeout
        self.assertEqual(connection.connection_pool.connection_kwargs['socket_timeout'], 5)


class GetRQConnectionTestCase(RQQueueTestMixin, TestCase):
    """
    get_rq_connection() must reuse one Redis client per queue and survive a Redis restart or failover.
    """

    def setUp(self):
        super().setUp()
        get_rq_connection.cache_clear()
        self.addCleanup(get_rq_connection.cache_clear)

    @contextmanager
    def demoted_primary(self, client):
        """
        Answer writes on the client's socket with READONLY, without sending them, until redis-py drops it.
        """
        connection = client.connection
        if connection is None:
            connection = client.connection_pool.get_connection()
            client.connection_pool.release(connection)
        state = {'demoted': True}
        send, read, disconnect = connection.send_packed_command, connection.read_response, connection.disconnect

        def send_packed_command(*args, **kwargs):
            if state['demoted']:
                return None
            return send(*args, **kwargs)

        def read_response(*args, **kwargs):
            if state['demoted']:
                raise ReadOnlyError("You can't write against a read only replica.")
            return read(*args, **kwargs)

        def drop(*args, **kwargs):
            state['demoted'] = False
            return disconnect(*args, **kwargs)

        with patch.multiple(
            connection, send_packed_command=send_packed_command, read_response=read_response, disconnect=drop
        ):
            yield state

    @contextmanager
    def lost_reply(self, client, error=RedisConnectionError):
        """
        Let Redis finish a command, then simulate losing its reply.
        """
        connection = client.connection
        if connection is None:
            connection = client.connection_pool.get_connection()
            client.connection_pool.release(connection)
        state = {'lost': False}
        send, read = connection.send_packed_command, connection.read_response

        def send_packed_command(*args, **kwargs):
            send(*args, **kwargs)
            if not state['lost']:
                # Replies arrive in order, so PONG follows every reply to the command
                send(connection.pack_command('PING'))

        def read_response(*args, **kwargs):
            if state['lost']:
                return read(*args, **kwargs)
            while read() != b'PONG':
                pass
            state['lost'] = True
            connection.disconnect()
            raise error('Simulated lost reply')

        with patch.multiple(connection, send_packed_command=send_packed_command, read_response=read_response):
            yield

    def shared_client(self, shape, sentinel_timeout=10):
        """
        Return the shared client of a URL or Sentinel configuration pointing at the tasks Redis.
        """
        kwargs = get_queue('default').connection.connection_pool.connection_kwargs
        host, port = kwargs['host'], kwargs['port']
        options = {'db': kwargs['db'], 'username': kwargs.get('username'), 'password': kwargs.get('password')}
        if shape == 'url':
            client = Redis.from_url(f'redis://{host}:{port}', **options)
        else:
            sentinel = Sentinel(
                [('localhost', 26379)], socket_timeout=None, socket_connect_timeout=sentinel_timeout, **options
            )
            client = sentinel.master_for('netbox')
            # No Sentinel runs in tests, so the master resolves to the tasks Redis
            discover = patch.object(sentinel, 'discover_master', return_value=(host, port))
            discover.start()
            self.addCleanup(discover.stop)
        get_rq_connection.cache_clear()
        with patch('utilities.rqworker.get_connection', return_value=client):
            shared = get_rq_connection('default')
        self.addCleanup(shared.close)
        return shared

    @contextmanager
    def sentinel_failover(self, client):
        """
        Pool a connection to a demoted master, then let Sentinel report the tasks Redis as the new master.
        """
        received = []

        class DemotedMaster(socketserver.StreamRequestHandler):
            # Answer the handshake like a replica and reject everything else as read-only
            replies = {
                b'HELLO': b'%1\r\n$5\r\nproto\r\n:3\r\n',
                b'PING': b'+PONG\r\n',
                b'AUTH': b'+OK\r\n',
                b'CLIENT': b'+OK\r\n',
                b'SELECT': b'+OK\r\n',
                b'MULTI': b'+OK\r\n',
            }
            readonly = b"-READONLY You can't write against a read only replica.\r\n"

            def handle(self):
                try:
                    while header := self.rfile.readline():
                        args = []
                        while len(args) < int(header[1:]):
                            size = int(self.rfile.readline()[1:])
                            args.append(self.rfile.read(size + 2)[:-2])
                        command = args[0].upper()
                        received.append(command)
                        self.wfile.write(self.replies.get(command, self.readonly))
                except OSError:
                    # redis-py drops the connection once it reads READONLY
                    pass

        server = socketserver.ThreadingTCPServer(('127.0.0.1', 0), DemotedMaster)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        pool = client.connection_pool
        kwargs = get_queue('default').connection.connection_pool.connection_kwargs
        pool.disconnect()
        with patch.object(pool.sentinel_manager, 'discover_master', return_value=server.server_address):
            client.ping()
        self.assertEqual(pool.master_address, server.server_address)
        yield received
        self.assertEqual(pool.master_address, (kwargs['host'], kwargs['port']))

    def test_reuses_client(self):
        with patch('utilities.rqworker.get_connection', side_effect=lambda name: MagicMock()) as factory:
            client = get_rq_connection('default')
            self.assertIs(get_rq_connection('default'), client)
        factory.assert_called_once_with('default')

    def test_keeps_explicit_retry_policy(self):
        with patch('utilities.rqworker.get_connection', return_value=Redis(retry=Retry(NoBackoff(), 0))):
            connection = get_rq_connection('default').connection_pool.make_connection()
        self.assertEqual(connection.retry.get_retries(), 0)

    def test_lost_reply_is_not_resent(self):
        # Host and port clients keep redis-py's default retries, which re-send by design
        for shape in ('url', 'sentinel'):
            for error in (RedisConnectionError, RedisTimeoutError):
                with self.subTest(shape=shape, error=error.__name__):
                    self.clear_rq_queues()
                    client = self.shared_client(shape)
                    client.ping()
                    with self.lost_reply(client, error), self.assertRaises(error):
                        client.incr('netbox:test:lost')
                    with self.lost_reply(client, error), self.assertRaises(error):
                        client.pipeline().incr('netbox:test:lost').execute()
                    self.assertEqual(client.get('netbox:test:lost'), b'2')

    def test_lost_reply_in_read_only_handler_is_not_resent(self):
        client = self.shared_client('url')
        client.ping()
        try:
            raise ReadOnlyError("You can't write against a read only replica.")
        except ReadOnlyError:
            # A failure while handling ReadOnlyError takes it as context, which alone must not allow a retry
            with self.lost_reply(client), self.assertRaises(RedisConnectionError):
                client.incr('netbox:test:lost')
        self.assertEqual(client.get('netbox:test:lost'), b'1')

    def test_dropped_watch_raises_watch_error(self):
        client = self.shared_client('url')
        server = get_queue('default').connection
        with client.pipeline() as pipe:
            pipe.watch('netbox:test:watched')
            self.assertEqual(server.client_kill_filter(_id=pipe.client_id()), 1)
            with self.assertRaises(WatchError):
                pipe.get('netbox:test:watched')
            self.assertFalse(pipe.watching)

    def test_sets_sentinel_socket_timeout(self):
        for socket_timeout, connect_timeout, expected in ((None, 7, 7), (None, None, None), (3, 7, 3)):
            with self.subTest(socket_timeout=socket_timeout, connect_timeout=connect_timeout):
                get_rq_connection.cache_clear()
                client = Sentinel(
                    [('localhost', 26379)], socket_timeout=socket_timeout, socket_connect_timeout=connect_timeout
                ).master_for('netbox')
                with patch('utilities.rqworker.get_connection', return_value=client):
                    connection = get_rq_connection('default').connection_pool.make_connection()
                self.assertEqual(connection.socket_timeout, expected)

    def test_sentinel_timeout_bounds_silent_connection(self):
        client = self.shared_client('sentinel', sentinel_timeout=0.5)
        client.ping()
        # The server answers this pop only after 3 s, so only the configured timeout can end it sooner
        with self.assertRaises(RedisTimeoutError):
            client.blpop(['netbox:test:silent'], timeout=3)
        self.assertTrue(client.ping())
        self.assertIs(get_rq_connection('default'), client)

    def test_keeps_configured_socket_timeout(self):
        with patch('utilities.rqworker.get_connection', return_value=Redis(socket_timeout=None)):
            connection = get_rq_connection('default').connection_pool.make_connection()
        self.assertIsNone(connection.socket_timeout)

    def test_keeps_default_socket_timeout_and_keepalive(self):
        # The timeout bounds a wait on a vanished peer, and keepalive detects one while the connection idles
        for shape in ('host', 'url'):
            with self.subTest(shape=shape):
                client = get_rq_connection('default') if shape == 'host' else self.shared_client('url')
                connection = client.connection_pool.make_connection()
                self.assertEqual(connection.socket_timeout, 5)
                self.assertTrue(connection.socket_keepalive)

    def test_recovers_from_demoted_primary(self):
        client = get_rq_connection('default')
        client.ping()
        with self.demoted_primary(client) as write:
            client.hset('netbox:test:failover', mapping={'written': '1'})
        with self.demoted_primary(client) as enqueue:
            job = get_queue('default', connection=client).enqueue('builtins.len', [1])
        self.assertFalse(write['demoted'])
        self.assertFalse(enqueue['demoted'])
        self.assertIs(get_rq_connection('default'), client)
        self.assertEqual(client.hget('netbox:test:failover', 'written'), b'1')
        self.assertEqual(get_queue('default', connection=client).job_ids, [job.id])

    def test_url_client_recovers_from_demoted_primary(self):
        client = self.shared_client('url')
        client.ping()
        with self.demoted_primary(client) as write:
            client.hset('netbox:test:failover', mapping={'written': '1'})
        with self.demoted_primary(client) as enqueue:
            job = get_queue('default', connection=client).enqueue('builtins.len', [1])
        self.assertFalse(write['demoted'])
        self.assertFalse(enqueue['demoted'])
        self.assertIs(get_rq_connection('default'), client)
        self.assertEqual(client.hget('netbox:test:failover', 'written'), b'1')
        self.assertEqual(get_queue('default', connection=client).job_ids, [job.id])

    def test_single_connection_client_recovers_from_demoted_primary(self):
        client = Redis(connection_pool=get_queue('default').connection.connection_pool, single_connection_client=True)
        self.addCleanup(client.close)
        with patch('utilities.rqworker.get_connection', return_value=client):
            get_rq_connection('default')
        with self.demoted_primary(client) as write:
            client.hset('netbox:test:failover', mapping={'written': '1'})
        self.assertFalse(write['demoted'])
        self.assertEqual(client.hget('netbox:test:failover', 'written'), b'1')

    def test_forked_child_builds_its_own_client(self):
        client = Redis(connection_pool=get_queue('default').connection.connection_pool, single_connection_client=True)
        self.addCleanup(client.close)
        with patch('utilities.rqworker.get_connection', return_value=client):
            get_rq_connection('default')
        reader, writer = os.pipe()
        pid = os.fork()
        if pid == 0:
            # Reusing the parent's client would share its held socket with the parent
            try:
                os.write(writer, b'inherited' if get_rq_connection('default') is client else b'own')
            finally:
                os._exit(0)
        os.close(writer)
        os.waitpid(pid, 0)
        with os.fdopen(reader, 'rb') as result:
            self.assertEqual(result.read(), b'own')

    def test_sentinel_client_recovers_from_failover(self):
        client = self.shared_client('sentinel')
        server = get_queue('default').connection
        with self.sentinel_failover(client) as write:
            client.hset('netbox:test:failover', mapping={'written': '1'})
        with self.sentinel_failover(client) as enqueue:
            job = get_queue('default', connection=client).enqueue('builtins.len', [1])
        # The demoted master received each first attempt
        self.assertIn(b'HSET', write)
        self.assertIn(b'MULTI', enqueue)
        self.assertIs(get_rq_connection('default'), client)
        self.assertEqual(server.hget('netbox:test:failover', 'written'), b'1')
        self.assertEqual(get_queue('default', connection=server).job_ids, [job.id])

    def test_worker_check_survives_restart(self):
        client = get_rq_connection('default')
        server = get_queue('default').connection
        timeout = client.connection_pool.connection_kwargs.get('socket_timeout')
        server.sadd('rq:workers', 'rq:worker:restarted')
        server.hset('rq:worker:restarted', mapping={'queues': 'default'})
        self.assertTrue(any_workers_for_queue('default'))

        # A restart without persistence closes the connection and loses the registrations
        server.flushdb()
        self.assertEqual(server.client_kill_filter(_id=client.client_id()), 1)
        self.assertFalse(any_workers_for_queue('default'))

        # Simulate the worker's heartbeat registering it again on its own connection
        server.sadd('rq:workers', 'rq:worker:restarted')
        server.hset('rq:worker:restarted', mapping={'queues': 'default'})
        self.assertTrue(any_workers_for_queue('default'))
        self.assertIs(get_rq_connection('default'), client)
        self.assertEqual(client.connection_pool.connection_kwargs.get('socket_timeout'), timeout)
