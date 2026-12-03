import logging
import os
import time
import uuid
from contextlib import ExitStack, suppress
from datetime import timedelta
from functools import cache
from signal import SIGKILL

from django.db import DatabaseError, router, transaction
from django.db.models import Q
from django.urls import get_resolver
from django.utils import timezone
from django.utils.translation import gettext as _
from django_pg_utils import advisory_lock
from django_rq.queues import get_connection
from django_rq.utils import reset_db_connections
from redis.backoff import NoBackoff
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import ReadOnlyError
from redis.retry import Retry as RedisRetry
from redis.sentinel import SentinelConnectionPool, SentinelManagedConnection
from rq import Retry, Worker
from rq.exceptions import DeserializationError
from rq.executions import Execution
from rq.job import JobStatus as RQJobStatus
from rq.results import Result
from rq.timeouts import HorseMonitorTimeoutException
from rq.worker_registration import REDIS_WORKER_KEYS
from rq.worker_registration import register as register_worker

from core.choices import JobStatusChoices
from netbox.config import get_config
from netbox.constants import ADVISORY_LOCK_KEYS, RQ_QUEUE_DEFAULT
from netbox.registry import registry

__all__ = (
    'NetBoxRQWorker',
    'any_workers_for_queue',
    'get_all_workers',
    'get_queue_for_model',
    'get_rq_connection',
    'get_rq_retry',
    'get_workers_for_queue',
)

logger = logging.getLogger('netbox.rqworker')


class NetBoxRQWorker(Worker):
    """
    RQ worker subclass which self-heals its registration. If the worker's
    registration is missing from Redis (e.g. because the tasks Redis database
    was lost and rebuilt while the worker was running), the next heartbeat
    will re-register the worker so that Worker.all() / Worker.find_by_key()
    can locate it again.

    The URLconf (and with it the GraphQL schema) is loaded once on startup, so
    that forked work horses inherit it rather than each rebuilding it.

    A running job whose work horse died ends as errored, and a recurring one
    keeps its schedule, once RQ has recorded the failure: right away in a
    surviving worker, otherwise after RQ's registry cleanup at the next
    maintenance run. Recovery runs in a child process, like a job.
    """
    # Seconds a recovery child may run before it is killed
    recovery_timeout = 300

    def handle_job_failure(self, job, queue, *args, **kwargs):
        super().handle_job_failure(job, queue, *args, **kwargs)
        # A work horse exits right after this, so the next sweep covers a job its own handler failed to end
        if not self.is_horse:
            self.run_recovery(job_id=job.id)

    def run_maintenance_tasks(self, *args, **kwargs):
        super().run_maintenance_tasks(*args, **kwargs)
        self.run_recovery()

    def run_recovery(self, job_id=None):
        """
        Run recover_dead_jobs() in a forked child, as RQ runs a job in a work horse, so that this process never loads
        job code or opens a database connection. The worker heartbeats while it waits, and kills a child that outlives
        recovery_timeout.
        """
        try:
            pid = os.fork()
        except OSError:
            logger.exception("Failed to start job recovery")
            return
        if pid == 0:
            exit_code = 1
            try:
                self.setup_work_horse_signals()
                self.recover_dead_jobs(job_id=job_id)
                exit_code = 0
            except BaseException:
                logger.exception("Failed to recover dead jobs")
            finally:
                # Never return to the worker loop
                os._exit(exit_code)

        deadline = time.monotonic() + self.recovery_timeout
        status = None
        try:
            while True:
                try:
                    with self.death_penalty_class(self.job_monitoring_interval, HorseMonitorTimeoutException):
                        status = os.waitpid(pid, 0)[1]
                    break
                except HorseMonitorTimeoutException:
                    self.heartbeat()
                    if time.monotonic() > deadline:
                        logger.error(f"Killing job recovery process {pid} after {self.recovery_timeout} seconds")
                        status = _kill_child(pid)
                        break
                except ChildProcessError:
                    # An alarm can fire just after the child was reaped, as RQ's wait_for_horse() allows for
                    break
        except BaseException:
            # A shutdown request ends the recovery along with this worker
            _kill_child(pid)
            raise
        if status and (code := os.waitstatus_to_exitcode(status)):
            logger.error(f"Job recovery process {pid} exited with code {code}")

    def recover_dead_jobs(self, job_id=None):
        """
        End each running job on this worker's queues whose RQ task failed or was stopped as errored, and reschedule it
        if it recurs. With a job_id, only the job of that task is checked. Runs in run_recovery()'s child.
        """
        # Imported here to avoid a circular import (core.models imports from this module)
        from core.models import Job
        from netbox.jobs import JobRunner

        using = router.db_for_write(Job)
        queues = {queue.name: queue for queue in self.queues}
        jobs = Job.objects.using(using).filter(
            Q(queue_name__in=queues) | Q(queue_name=''),
            status=JobStatusChoices.STATUS_RUNNING,
        )
        if job_id is not None:
            try:
                jobs = jobs.filter(job_id=uuid.UUID(str(job_id)))
            except ValueError:
                # Job.job_id is a UUID, other task IDs cannot match
                return
        dead_statuses = (RQJobStatus.FAILED, RQJobStatus.STOPPED)

        for candidate in jobs:
            try:
                queue = queues.get(candidate.queue_name or get_queue_for_model(
                    candidate.object_type.model if candidate.object_type else None
                ))
                # A missing task can mean a Redis reset while the work horse still runs
                rq_job = queue.fetch_job(str(candidate.job_id)) if queue else None
                if rq_job is None or rq_job.get_status() not in dead_statuses:
                    continue

                # Read the task before changing anything, so an RQ error leaves the job running
                result = rq_job.latest_result()
                failure = result if result and result.type in (Result.Type.FAILED, Result.Type.STOPPED) else None
                error = (failure.exc_string if failure else None) or _(
                    "Job terminated unexpectedly (RQ status: {status})"
                ).format(status=rq_job.get_status(refresh=False).value)
                runner, kwargs = None, {}
                if candidate.interval:
                    try:
                        if rq_job.func_name == 'handle' and isinstance(rq_job.instance, type) and issubclass(
                            rq_job.instance, JobRunner
                        ):
                            runner = rq_job.instance
                            kwargs = {key: value for key, value in rq_job.kwargs.items() if key != 'job'}
                    except DeserializationError:
                        pass
                message = self._skip_reschedule_message(candidate, runner, failure)

                terminated = False
                try:
                    with ExitStack() as stack:
                        # A busy schedule lock leaves a system job to the next sweep rather than stall this worker
                        if runner in registry['system_jobs'] and not stack.enter_context(
                            advisory_lock(ADVISORY_LOCK_KEYS['job-schedules'], wait=False)
                        ):
                            continue
                        with transaction.atomic(using=using):
                            job = Job.objects.using(using).select_for_update(skip_locked=True).filter(
                                pk=candidate.pk,
                                job_id=candidate.job_id,
                                started=candidate.started,
                                status=JobStatusChoices.STATUS_RUNNING,
                            ).first()
                            if job is None:
                                continue
                            # A retry may have pushed the task again or started another execution
                            rq_job = queue.fetch_job(str(job.job_id))
                            if (
                                rq_job is None or
                                rq_job.get_status() not in dead_statuses or
                                _has_live_execution(rq_job)
                            ):
                                continue

                            if job.interval and message is None:
                                try:
                                    with transaction.atomic(using=using):
                                        runner._reschedule(job, **kwargs)
                                except Exception as e:
                                    message = _("Recurring job not rescheduled: {error}").format(error=repr(e))
                            if message:
                                logger.error(f"Job {job}: {message}")
                                job.log(logging.makeLogRecord({
                                    'levelno': logging.ERROR,
                                    'levelname': 'ERROR',
                                    'msg': message,
                                }))
                            job.terminate(status=JobStatusChoices.STATUS_ERRORED, error=error, dispatch=False)
                            terminated = True
                except BaseException as e:
                    # Only a commit ends the job, and an enqueue error raised after it does not undo it
                    if isinstance(e, DatabaseError) or not isinstance(e, Exception):
                        terminated = False
                    raise
                finally:
                    # After the commit and outside the schedule lock, as in JobRunner._finish()
                    if terminated:
                        job._dispatch_termination()
            except Exception:
                logger.exception(f"Failed to recover job {candidate} (PK: {candidate.pk})")

    @staticmethod
    def _skip_reschedule_message(job, runner, failure):
        """
        Return why a recurring job's schedule is not restored, or None. A user's schedule is restored only if RQ
        recorded the failure within one interval or one day, whichever is longer. A system job's always is.
        """
        if not job.interval:
            return None
        if runner is None:
            return _("Recurring job not rescheduled: its JobRunner could not be found")
        if runner in registry['system_jobs']:
            return None
        if failure is None:
            return _("Recurring job not rescheduled: RQ has no record of when it failed")
        window = max(timedelta(minutes=job.interval), timedelta(days=1))
        if failure.created_at < timezone.now() - window:
            return _("Recurring job not rescheduled: RQ recorded its failure at {time}, over {hours} hours ago").format(
                time=failure.created_at.isoformat(timespec='seconds'),
                hours=int(window.total_seconds() // 3600),
            )
        return None

    def bootstrap(self, *args, **kwargs):
        # Load the URLconf before registering the worker, so that a broken URLconf or GraphQL schema prevents the
        # worker from starting rather than failing every job.
        get_resolver().url_patterns
        # django-rq closes database connections before starting the worker, but loading the URLconf may have reopened
        # one (e.g. a plugin querying the database at import), which forked workers would then inherit.
        reset_db_connections()
        super().bootstrap(*args, **kwargs)

    def heartbeat(self, *args, **kwargs):
        try:
            if not self.connection.sismember(REDIS_WORKER_KEYS, self.key):
                logger.warning(f"Worker {self.name} not found in registry; re-registering.")
                # If the worker hash still exists (partial Redis data loss),
                # register_birth() would raise because rq treats an existing,
                # non-dead hash as an active worker. Re-add to the registry
                # sets directly in that case; the heartbeat below will refresh
                # the hash TTL.
                if self.connection.exists(self.key) and not self.connection.hexists(self.key, 'death'):
                    register_worker(self, self.connection)
                else:
                    self.register_birth()
        except Exception:
            logger.exception("Failed to verify worker registration.")
        super().heartbeat(*args, **kwargs)


class _WorkerInfo(Worker):
    """
    Inspect worker registrations without changing the connection's socket timeout.
    """

    def _set_connection(self, connection):
        # Worker() raises the pool's socket timeout for blocking dequeues, which would stick to the shared client
        return connection


class _ReadOnlyRetry(RedisRetry):
    """
    Retry a command once if Redis rejected it as read-only, never after a lost reply.
    """

    def __init__(self):
        super().__init__(NoBackoff(), 1)
        self.update_supported_errors([ReadOnlyError])

    def call_with_retry(self, do, fail, *args, **kwargs):
        def fail_unless_read_only(error, *fail_args):
            # fail() disconnects, and turns errors on a watched pipeline into WatchError
            fail(error, *fail_args)
            # Sentinel replaces a READONLY reply on a master connection with this error
            demoted_master = (
                type(error) is RedisConnectionError
                and error.args == ('The previous master is now a slave',)
                and isinstance(error.__context__, ReadOnlyError)
            )
            if not (isinstance(error, ReadOnlyError) or demoted_master):
                raise error

        return super().call_with_retry(do, fail_unless_read_only, *args, **kwargs)


class _SentinelConnection(SentinelManagedConnection):
    """
    Rediscover the master before sending on a disconnected socket, which the inherited send path skips.
    """

    def send_packed_command(self, command, check_health=True):
        if not self.is_connected:
            self.connect()
        super().send_packed_command(command, check_health=check_health)


def get_queue_for_model(model):
    """
    Return the configured queue name for jobs associated with the given model.
    """
    return get_config().QUEUE_MAPPINGS.get(model, RQ_QUEUE_DEFAULT)


@cache
def get_rq_connection(queue_name):
    """
    Return the Redis client for the given queue, shared by every caller in this process.
    """
    connection = get_connection(queue_name)
    kwargs = connection.get_connection_kwargs()
    if kwargs.get('retry') is None and not (kwargs.get('retry_on_error') or kwargs.get('retry_on_timeout')):
        # Retry rejected writes without enabling retries for transport failures
        connection.set_retry(_ReadOnlyRetry())
    else:
        # Retrying ReadOnlyError reconnects a connection left on a demoted primary
        kwargs['retry_on_error'] = [*(kwargs.get('retry_on_error') or ()), ReadOnlyError]
        if connection.connection is not None:
            # single_connection_client opened its connection before these kwargs changed
            connection.connection.retry.update_supported_errors([ReadOnlyError])
    # Extend SENTINEL_TIMEOUT, NetBox's connect timeout, to reads and writes on shared Sentinel connections
    if isinstance(connection.connection_pool, SentinelConnectionPool) and kwargs.get('socket_timeout') is None:
        kwargs['socket_timeout'] = kwargs.get('socket_connect_timeout')
    # Swap only redis-py's own class, so a retry after a failover reconnects through Sentinel
    if connection.connection_pool.connection_class is SentinelManagedConnection:
        connection.connection_pool.connection_class = _SentinelConnection
    return connection


# Forked children build their own clients, since a held single_connection_client socket skips redis-py's fork check
os.register_at_fork(after_in_child=get_rq_connection.cache_clear)


def _kill_child(pid):
    """
    Kill and reap a child process that may already have been reaped, and return its wait status if it had one.
    """
    with suppress(ProcessLookupError, ChildProcessError):
        os.kill(pid, SIGKILL)
        return os.waitpid(pid, 0)[1]
    return None


def _has_live_execution(rq_job):
    """
    Return True if an execution of the given RQ task still heartbeats. A registry entry outlives its execution's
    heartbeat by a minute, so only executions whose hash still exists count.
    """
    return any(
        rq_job.connection.exists(Execution(execution_id, rq_job.id, rq_job.connection).key)
        for execution_id in rq_job.execution_registry.get_execution_ids()
    )


def _is_live_worker(worker, queue_name):
    """
    Return True if the given Worker is currently servicing queue_name.

    Liveness itself is enforced by RQ: Worker.all() / Worker.find_by_key()
    only return workers whose Redis hash still exists, and RQ resets that
    hash's expiry to (worker_ttl + 60s) on every heartbeat. So any worker
    returned by RQ has heartbeat'd within its configured TTL -- we only need
    to confirm it's listening on the requested queue. (Reconstructing
    worker_ttl ourselves would be unsafe: RQ does not persist worker_ttl in
    the hash, so a worker started with a non-default --worker-ttl is
    reconstructed with DEFAULT_WORKER_TTL regardless of its real TTL.)
    """
    return queue_name in worker.queue_names()


def get_workers_for_queue(queue_name):
    """
    Return the number of live workers currently servicing the given queue.
    """
    connection = get_rq_connection(queue_name)
    return sum(
        1 for worker in _WorkerInfo.all(connection=connection)
        if _is_live_worker(worker, queue_name)
    )


def get_all_workers():
    """
    Return the set of worker names currently registered on the tasks Redis
    connection, regardless of which queue(s) each worker is servicing. Stale
    registrations (workers whose Redis hash has expired) are filtered out by
    RQ via Worker.all() -- see _is_live_worker() for details.

    Used for system-wide worker counts (dashboard, status API), where the
    intent is "are any RQ workers running" rather than "are workers handling
    a specific queue."
    """
    connection = get_rq_connection(RQ_QUEUE_DEFAULT)
    return {worker.name for worker in _WorkerInfo.all(connection=connection)}


def any_workers_for_queue(queue_name):
    """
    Return True if at least one live worker is currently servicing the given
    queue. Cheaper than get_workers_for_queue() when only a liveness check is
    needed: workers are fetched one at a time and iteration stops at the first
    live match.
    """
    connection = get_rq_connection(queue_name)
    for key in _WorkerInfo.all_keys(connection=connection):
        worker = _WorkerInfo.find_by_key(key, connection=connection)
        if worker is None:
            continue
        if _is_live_worker(worker, queue_name):
            return True
    return False


def get_rq_retry():
    """
    If RQ_RETRY_MAX is defined and greater than zero, instantiate and return a Retry object to be
    used when queuing a job. Otherwise, return None.
    """
    retry_max = get_config().RQ_RETRY_MAX
    retry_interval = get_config().RQ_RETRY_INTERVAL
    if retry_max:
        return Retry(max=retry_max, interval=retry_interval)
    return None
