import logging
import os
from functools import cache

from django.urls import get_resolver
from django_rq.queues import get_connection
from django_rq.utils import reset_db_connections
from redis.backoff import NoBackoff
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import ReadOnlyError
from redis.retry import Retry as RedisRetry
from redis.sentinel import SentinelConnectionPool, SentinelManagedConnection
from rq import Retry, Worker
from rq.worker_registration import REDIS_WORKER_KEYS
from rq.worker_registration import register as register_worker

from netbox.config import get_config
from netbox.constants import RQ_QUEUE_DEFAULT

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
    """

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
