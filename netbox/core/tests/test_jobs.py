import uuid
from datetime import timedelta
from unittest.mock import MagicMock, patch

import requests
from django.conf import settings
from django.db import connection
from django.test import TestCase, override_settings, tag
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from django_rq import get_queue
from social_django.models import Nonce

from core.choices import DataSourceStatusChoices, JobIntervalChoices, JobStatusChoices
from core.events import JOB_COMPLETED
from core.jobs import HourlyCleanupJob, SyncDataSourceJob, SystemHousekeepingJob
from core.models import DataFile, DataSource, Job, ObjectType
from core.signals import job_end
from extras.models import Notification
from netbox.registry import registry
from users.models import User
from utilities.testing.mixins import RQQueueTestMixin


def _make_runner(cls, **job_attrs):
    """
    Build a JobRunner without going through ``__init__``.

    ``JobRunner.__init__`` attaches a ``JobLogHandler`` to a module-level
    singleton logger, so calling it once per test would accumulate handlers
    across the suite. Bypass it and stub the logger directly.
    """
    runner = cls.__new__(cls)
    runner.job = MagicMock(**job_attrs)
    runner.logger = MagicMock()
    return runner


class HousekeepingRunnerMixin:
    """Provides a `_runner()` helper that builds a SystemHousekeepingJob with a mock job."""

    @staticmethod
    def _runner():
        return _make_runner(SystemHousekeepingJob)


class SyncDataSourceJobTestCase(RQQueueTestMixin, TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.datasource = DataSource.objects.create(
            name='Test Source',
            type='local',
            source_url='/tmp/test',
        )

    def handle_recurring_sync(self, **changes):
        """Handle a recurring sync, saving its data source with `changes` as the job ends, and list waiting jobs."""
        self.datasource.sync_interval = 60
        self.datasource.save()
        job = SyncDataSourceJob.get_jobs(self.datasource).get()

        def save_datasource(sender, **kwargs):
            datasource = DataSource.objects.get(pk=self.datasource.pk)
            for name, value in changes.items():
                setattr(datasource, name, value)
            datasource.save()

        job_end.connect(save_datasource, sender=job)
        try:
            with patch.object(SyncDataSourceJob, 'run'):
                SyncDataSourceJob.handle(job)
        finally:
            job_end.disconnect(save_datasource, sender=job)

        waiting = SyncDataSourceJob.get_jobs(self.datasource).filter(status__in=JobStatusChoices.ENQUEUED_STATE_CHOICES)
        return list(waiting.values_list('status', 'interval'))

    def test_enqueue_sets_datasource_status_to_queued(self):
        job = MagicMock()
        job.object = self.datasource

        with patch('core.models.Job.enqueue', return_value=job):
            result = SyncDataSourceJob.enqueue(instance=self.datasource)

        self.assertIs(result, job)
        # Verify both the in-memory assignment (`datasource.status = ...`) and the
        # persisted update (`DataSource.objects.filter(pk=...).update(...)`).
        self.assertEqual(self.datasource.status, DataSourceStatusChoices.QUEUED)
        self.datasource.refresh_from_db()
        self.assertEqual(self.datasource.status, DataSourceStatusChoices.QUEUED)

    def test_enqueue_without_object_is_noop(self):
        # Baseline: the datasource starts at NEW. (Captures setUpTestData drift.)
        self.assertEqual(self.datasource.status, DataSourceStatusChoices.NEW)

        job = MagicMock()
        job.object = None

        with (
            patch('core.models.Job.enqueue', return_value=job),
            patch(
                'core.jobs.DataSource.objects.filter',
                wraps=DataSource.objects.filter,
            ) as filter_,
        ):
            result = SyncDataSourceJob.enqueue()

        self.assertIs(result, job)
        # Intent: the `if datasource := job.object` branch was skipped, so no
        # filter().update() call was even attempted.
        filter_.assert_not_called()
        # Outcome: no side effect on any existing DataSource.
        self.datasource.refresh_from_db()
        self.assertEqual(self.datasource.status, DataSourceStatusChoices.NEW)

    def test_run_syncs_datasource_and_updates_search_cache(self):
        datafile = DataFile.objects.create(
            source=self.datasource,
            path='test.txt',
            last_updated=timezone.now(),
            size=4,
            hash='0' * 64,
            data=b'test',
        )
        runner = _make_runner(SyncDataSourceJob, object_id=self.datasource.pk)

        with (
            patch('core.models.DataSource.sync') as sync,
            patch('core.jobs.search_backend.cache') as cache,
        ):
            runner.run()

        sync.assert_called_once_with()
        cache.assert_called_once()
        # The cache argument should iterate over the datasource's data files.
        cache_arg = cache.call_args.args[0]
        self.assertEqual(list(cache_arg), [datafile])

    def test_run_marks_datasource_failed_and_reraises_on_sync_error(self):
        runner = _make_runner(SyncDataSourceJob, object_id=self.datasource.pk)

        with (
            patch('core.models.DataSource.sync', side_effect=RuntimeError('boom')),
            patch('core.jobs.search_backend.cache') as cache,
        ):
            with self.assertRaisesMessage(RuntimeError, 'boom'):
                runner.run()

        self.datasource.refresh_from_db()
        self.assertEqual(self.datasource.status, DataSourceStatusChoices.FAILED)
        cache.assert_not_called()

    @override_settings(ALLOWED_DATA_BACKENDS=[])
    def test_disallowed_backend_skips_sync(self):
        """A sync job for a data source whose backend isn't allowed neither syncs nor changes its status."""
        job = MagicMock()
        job.object = self.datasource
        with patch('core.models.Job.enqueue', return_value=job):
            SyncDataSourceJob.enqueue(instance=self.datasource)
        self.datasource.refresh_from_db()
        self.assertEqual(self.datasource.status, DataSourceStatusChoices.NEW)

        runner = _make_runner(SyncDataSourceJob, object_id=self.datasource.pk)
        with patch('core.models.DataSource.sync') as sync:
            runner.run()
        sync.assert_not_called()
        self.datasource.refresh_from_db()
        self.assertEqual(self.datasource.status, DataSourceStatusChoices.NEW)

    def test_prohibited_local_path_skips_sync(self):
        """A sync job for a data source whose local path isn't permitted neither syncs nor changes its status."""
        job = MagicMock()
        job.object = self.datasource
        with override_settings(DATA_SOURCE_LOCAL_PATHS=[]):
            with patch('core.models.Job.enqueue', return_value=job):
                SyncDataSourceJob.enqueue(instance=self.datasource)
            self.datasource.refresh_from_db()
            self.assertEqual(self.datasource.status, DataSourceStatusChoices.NEW)

            runner = _make_runner(SyncDataSourceJob, object_id=self.datasource.pk)
            with patch('core.models.DataSource.sync') as sync:
                runner.run()
        sync.assert_not_called()
        self.datasource.refresh_from_db()
        self.assertEqual(self.datasource.status, DataSourceStatusChoices.NEW)

    def test_skipped_sync_clears_queued_status(self):
        """Skipping a sync queued before its backend was disallowed leaves the data source ready to sync again."""
        job = MagicMock()
        job.object = self.datasource
        with patch('core.models.Job.enqueue', return_value=job):
            SyncDataSourceJob.enqueue(instance=self.datasource)
        self.datasource.refresh_from_db()
        self.assertEqual(self.datasource.status, DataSourceStatusChoices.QUEUED)

        runner = _make_runner(SyncDataSourceJob, object_id=self.datasource.pk)
        with override_settings(ALLOWED_DATA_BACKENDS=[]), patch('core.models.DataSource.sync') as sync:
            runner.run()
        sync.assert_not_called()
        self.datasource.refresh_from_db()
        self.assertEqual(self.datasource.status, DataSourceStatusChoices.NEW)
        self.assertTrue(self.datasource.ready_for_sync)

    def test_run_raises_when_datasource_no_longer_exists(self):
        # If the DataSource was deleted between enqueue and run, the initial lookup
        # raises DoesNotExist; the framework will surface it as a job error.
        runner = _make_runner(SyncDataSourceJob, object_id=99_999_999)

        with self.assertRaises(DataSource.DoesNotExist):
            runner.run()

    @tag('regression')  # Ref: #23535
    def test_handle_keeps_one_schedule_when_saved_on_end(self):
        """Saving the data source unchanged as its sync ends keeps one schedule."""
        self.assertEqual(self.handle_recurring_sync(), [(JobStatusChoices.STATUS_SCHEDULED, 60)])

    def test_handle_replaces_schedule_when_interval_changed_on_end(self):
        """Changing the sync interval as the sync ends replaces the schedule."""
        self.assertEqual(self.handle_recurring_sync(sync_interval=720), [(JobStatusChoices.STATUS_PENDING, 720)])

    def test_handle_removes_schedule_when_disabled_on_end(self):
        """Disabling the data source as its sync ends leaves no schedule."""
        self.assertEqual(self.handle_recurring_sync(enabled=False), [])

    @tag('regression')  # Ref: #23636
    def test_save_recovers_lost_schedule(self):
        """Saving the data source replaces an overdue sync whose RQ task was lost."""
        for delete_task in (False, True):
            with self.subTest(delete_task=delete_task):
                source = DataSource.objects.create(name=f'Source {delete_task}', type='local')
                source.sync_interval = 60
                with self.captureOnCommitCallbacks(execute=True):
                    scheduled = SyncDataSourceJob.enqueue(
                        instance=source, interval=60, schedule_at=timezone.now() - timedelta(minutes=5)
                    )
                queue = get_queue(scheduled.queue_name)
                jobs = SyncDataSourceJob.get_jobs(source)

                # An overdue sync still in the scheduled registry is kept
                source.save()
                self.assertEqual(jobs.get(), scheduled)

                # Remove only the registry entry, as in the issue, or the whole task
                task_id = str(scheduled.job_id)
                queue.scheduled_job_registry.remove(task_id, delete_job=delete_task)
                if delete_task:
                    self.assertIsNone(queue.fetch_job(task_id))
                else:
                    self.assertIsNotNone(queue.fetch_job(task_id))
                with self.captureOnCommitCallbacks(execute=True):
                    source.save()
                    replacement = jobs.get()
                    source.save()

                self.assertEqual(jobs.get(), replacement)
                self.assertNotEqual(replacement, scheduled)
                self.assertEqual(replacement.status, JobStatusChoices.STATUS_PENDING)
                self.assertEqual(replacement.interval, 60)
                self.assertIn(str(replacement.job_id), queue.job_ids)
                self.assertIsNone(queue.fetch_job(task_id))

    def test_save_keeps_sync_claimed_during_rq_lookup(self):
        """Saving the data source keeps an overdue sync that a worker claims during the RQ lookup."""
        self.datasource.sync_interval = 60
        scheduled = SyncDataSourceJob.enqueue(
            instance=self.datasource, interval=60, schedule_at=timezone.now() - timedelta(minutes=5)
        )

        def claim(job):
            self.assertTrue(Job.objects.get(pk=job.pk).start())
            return False

        with patch.object(Job, '_rq_job_is_live', autospec=True, side_effect=claim):
            self.datasource.save()

        current = SyncDataSourceJob.get_jobs(self.datasource).get()
        self.assertEqual(current, scheduled)
        self.assertEqual(current.status, JobStatusChoices.STATUS_RUNNING)

    @tag('regression')  # Ref: #23636
    def test_save_keeps_successor_created_during_rq_lookup(self):
        """A sync finishing during the RQ lookup keeps its successor and a manual sync queued after it."""
        self.datasource.sync_interval = 60
        scheduled = SyncDataSourceJob.enqueue(
            instance=self.datasource, interval=60, schedule_at=timezone.now() - timedelta(minutes=5)
        )
        manual = []

        def finish_sync(job):
            with patch.object(SyncDataSourceJob, 'run'):
                SyncDataSourceJob.handle(Job.objects.get(pk=job.pk))
            manual.append(SyncDataSourceJob.enqueue(instance=self.datasource))
            return False

        with patch.object(Job, '_rq_job_is_live', autospec=True, side_effect=finish_sync):
            self.datasource.save()

        scheduled.refresh_from_db()
        self.assertEqual(scheduled.status, JobStatusChoices.STATUS_COMPLETED)
        waiting = SyncDataSourceJob.get_jobs(self.datasource).filter(
            status__in=JobStatusChoices.ENQUEUED_STATE_CHOICES
        )
        self.assertCountEqual(
            waiting.values_list('status', 'interval'),
            [(JobStatusChoices.STATUS_SCHEDULED, 60), (JobStatusChoices.STATUS_PENDING, None)],
        )
        self.assertTrue(waiting.filter(pk=manual[0].pk).exists())


class SystemHousekeepingRunTestCase(HousekeepingRunnerMixin, TestCase):
    SUBMETHODS = (
        'send_census_report',
        'clear_expired_sessions',
        'clear_social_auth_data',
        'prune_changelog',
        'delete_expired_jobs',
        'check_for_new_releases',
    )

    @override_settings(DEBUG=True)
    def test_run_skips_when_debug_is_enabled(self):
        # DEBUG is checked before sys.argv; sys.argv is irrelevant here.
        runner = self._runner()
        patches = {name: patch.object(SystemHousekeepingJob, name) for name in self.SUBMETHODS}
        mocks = {name: p.start() for name, p in patches.items()}
        self.addCleanup(lambda: [p.stop() for p in patches.values()])

        runner.run()

        for mock in mocks.values():
            mock.assert_not_called()

    @override_settings(DEBUG=False)
    def test_run_skips_during_test_invocation(self):
        runner = self._runner()
        patches = {name: patch.object(SystemHousekeepingJob, name) for name in self.SUBMETHODS}
        mocks = {name: p.start() for name, p in patches.items()}
        self.addCleanup(lambda: [p.stop() for p in patches.values()])

        with patch('core.jobs.sys.argv', ['manage.py', 'test']):
            runner.run()

        for mock in mocks.values():
            mock.assert_not_called()

    @override_settings(DEBUG=False)
    def test_run_executes_all_housekeeping_tasks(self):
        runner = self._runner()
        patches = {name: patch.object(SystemHousekeepingJob, name) for name in self.SUBMETHODS}
        mocks = {name: p.start() for name, p in patches.items()}
        self.addCleanup(lambda: [p.stop() for p in patches.values()])

        with patch('core.jobs.sys.argv', ['netbox']):
            runner.run()

        for mock in mocks.values():
            mock.assert_called_once_with()


class SendCensusReportTestCase(HousekeepingRunnerMixin, TestCase):
    @override_settings(ISOLATED_DEPLOYMENT=True)
    def test_send_census_report_skips_when_isolated_deployment(self):
        with patch('core.jobs.requests.get') as get:
            self._runner().send_census_report()
        get.assert_not_called()

    @override_settings(ISOLATED_DEPLOYMENT=False, CENSUS_REPORTING_ENABLED=False)
    def test_send_census_report_skips_when_reporting_disabled(self):
        with patch('core.jobs.requests.get') as get:
            self._runner().send_census_report()
        get.assert_not_called()

    @override_settings(
        ISOLATED_DEPLOYMENT=False,
        CENSUS_REPORTING_ENABLED=True,
        CENSUS_URL='https://census.example/',
        DEPLOYMENT_ID='abc123',
    )
    def test_send_census_report_sends_expected_payload(self):
        with (
            patch('core.jobs.requests.get') as get,
            patch('core.jobs.resolve_proxies', return_value={'https': 'proxy'}) as resolve,
        ):
            self._runner().send_census_report()

        resolve.assert_called_once_with(url='https://census.example/')
        get.assert_called_once()
        kwargs = get.call_args.kwargs
        self.assertEqual(kwargs['url'], 'https://census.example/')
        self.assertEqual(kwargs['timeout'], 3)
        self.assertEqual(kwargs['proxies'], {'https': 'proxy'})
        self.assertEqual(kwargs['params']['deployment_id'], 'abc123')
        self.assertIn('version', kwargs['params'])
        self.assertIn('python_version', kwargs['params'])

    @override_settings(
        ISOLATED_DEPLOYMENT=False,
        CENSUS_REPORTING_ENABLED=True,
        CENSUS_URL='https://census.example/',
    )
    def test_send_census_report_swallows_request_exception(self):
        with (
            patch('core.jobs.requests.get', side_effect=requests.RequestException('down')),
            patch('core.jobs.resolve_proxies', return_value={}),
        ):
            self._runner().send_census_report()  # must not raise


class ClearExpiredSessionsTestCase(HousekeepingRunnerMixin, TestCase):
    def test_clear_expired_sessions_calls_session_store(self):
        engine = MagicMock()
        with patch('core.jobs.import_module', return_value=engine) as import_module:
            self._runner().clear_expired_sessions()

        import_module.assert_called_once_with(settings.SESSION_ENGINE)
        engine.SessionStore.clear_expired.assert_called_once_with()

    def test_clear_expired_sessions_handles_not_implemented(self):
        engine = MagicMock()
        engine.SessionStore.clear_expired.side_effect = NotImplementedError
        runner = self._runner()

        with patch('core.jobs.import_module', return_value=engine):
            runner.clear_expired_sessions()  # must not raise

        runner.logger.warning.assert_called_once()
        self.assertIn(
            'does not support',
            runner.logger.warning.call_args.args[0],
        )


class ClearSocialAuthDataTestCase(HousekeepingRunnerMixin, TestCase):
    def test_clear_social_auth_data_deletes_only_stale_nonces(self):
        # Each SSO login started leaves a nonce, which only a completed login removes (#23661).
        now = int(timezone.now().timestamp())
        Nonce.objects.create(server_url='social_core.oauth2.google-oauth2', timestamp=now - 86400 * 15, salt='old')
        Nonce.objects.create(server_url='social_core.oauth2.google-oauth2', timestamp=now, salt='recent')

        self._runner().clear_social_auth_data()

        self.assertEqual(list(Nonce.objects.values_list('salt', flat=True)), ['recent'])

    def test_clear_social_auth_data_failure_does_not_stop_housekeeping(self):
        # e.g. a non-numeric PARTIAL_PIPELINE_EXPIRED_THRESHOLD raises TypeError inside clearsocial.
        runner = self._runner()
        with patch('core.jobs.call_command', side_effect=TypeError('bad threshold')):
            runner.clear_social_auth_data()  # must not raise

        runner.logger.exception.assert_called_once()


class DeleteExpiredJobsTestCase(HousekeepingRunnerMixin, TestCase):
    def test_delete_expired_jobs_skips_when_retention_unset(self):
        old_job = Job.objects.create(name='old', job_id=uuid.uuid4())
        Job.objects.filter(pk=old_job.pk).update(created=timezone.now() - timedelta(days=365))

        with patch('core.jobs.Config') as config_cls:
            config_cls.return_value.JOB_RETENTION = 0
            self._runner().delete_expired_jobs()

        self.assertTrue(Job.objects.filter(pk=old_job.pk).exists())

    def test_delete_expired_jobs_deletes_only_jobs_older_than_retention(self):
        old_job = Job.objects.create(name='old', job_id=uuid.uuid4())
        recent_job = Job.objects.create(name='recent', job_id=uuid.uuid4())
        Job.objects.filter(pk=old_job.pk).update(created=timezone.now() - timedelta(days=30))
        Job.objects.filter(pk=recent_job.pk).update(created=timezone.now() - timedelta(hours=1))

        with patch('core.jobs.Config') as config_cls:
            config_cls.return_value.JOB_RETENTION = 7
            self._runner().delete_expired_jobs()

        self.assertFalse(Job.objects.filter(pk=old_job.pk).exists())
        self.assertTrue(Job.objects.filter(pk=recent_job.pk).exists())


class HourlyCleanupJobTestCase(TestCase):
    def test_registered_as_hourly_system_job(self):
        self.assertEqual(
            registry['system_jobs'][HourlyCleanupJob]['interval'], JobIntervalChoices.INTERVAL_HOURLY
        )

    def test_cleanup_jobs_expire(self):
        self.assertEqual(HourlyCleanupJob.Meta.lifetime, JobIntervalChoices.INTERVAL_DAILY)

    def test_run_executes_all_cleanup_tasks(self):
        with patch.object(HourlyCleanupJob, 'delete_expired_jobs') as delete_expired_jobs:
            _make_runner(HourlyCleanupJob).run()
        delete_expired_jobs.assert_called_once_with()

    def test_delete_expired_jobs_deletes_only_expired_jobs(self):
        now = timezone.now()
        Job.objects.bulk_create([
            Job(name='expired', job_id=uuid.uuid4(), expires=now - timedelta(minutes=1)),
            Job(name='unexpired', job_id=uuid.uuid4(), expires=now + timedelta(minutes=1)),
            Job(name='no expiration', job_id=uuid.uuid4()),
        ])
        # Jobs without an expiration are left to housekeeping, however old
        Job.objects.filter(name='no expiration').update(created=now - timedelta(days=365))

        _make_runner(HourlyCleanupJob).delete_expired_jobs()

        self.assertEqual(set(Job.objects.values_list('name', flat=True)), {'unexpired', 'no expiration'})

    def test_delete_expired_jobs_in_batches(self):
        expires = timezone.now() - timedelta(minutes=1)
        Job.objects.bulk_create([Job(name=f'expired {i}', job_id=uuid.uuid4(), expires=expires) for i in range(5)])

        runner = _make_runner(HourlyCleanupJob)
        with patch('core.jobs.JOB_DELETE_BATCH_SIZE', 2), CaptureQueriesContext(connection) as queries:
            runner.delete_expired_jobs()

        self.assertFalse(Job.objects.exists())
        job_queries = [q['sql'] for q in queries if '"core_job"' in q['sql']]
        self.assertEqual(sum(sql.startswith('DELETE FROM "core_job"') for sql in job_queries), 3)
        # Deletion loads only each job's PK, not its data or log entries
        self.assertFalse(any('"core_job"."data"' in sql for sql in job_queries))
        runner.logger.info.assert_called_once_with('Deleted 5 expired jobs')

    def test_delete_expired_jobs_deletes_notifications(self):
        user = User.objects.create_user(username='job-owner')
        now = timezone.now()
        expired, unexpired = Job.objects.bulk_create([
            Job(name='expired', job_id=uuid.uuid4(), user=user, expires=now - timedelta(minutes=1)),
            Job(name='unexpired', job_id=uuid.uuid4(), user=user, expires=now + timedelta(minutes=1)),
        ])
        job_type = ObjectType.objects.get_for_model(Job)
        Notification.objects.bulk_create([
            Notification(
                user=user, object_type=job_type, object_id=job.pk, object_repr=job.name, event_type=JOB_COMPLETED
            )
            for job in (expired, unexpired)
        ])

        _make_runner(HourlyCleanupJob).delete_expired_jobs()

        self.assertEqual(list(Notification.objects.values_list('object_id', flat=True)), [unexpired.pk])


class CheckForNewReleasesTestCase(HousekeepingRunnerMixin, TestCase):
    @override_settings(ISOLATED_DEPLOYMENT=True)
    def test_check_for_new_releases_skips_when_isolated(self):
        with patch('core.jobs.requests.get') as get:
            self._runner().check_for_new_releases()
        get.assert_not_called()

    @override_settings(ISOLATED_DEPLOYMENT=False, RELEASE_CHECK_URL=None)
    def test_check_for_new_releases_skips_when_url_unset(self):
        with patch('core.jobs.requests.get') as get:
            self._runner().check_for_new_releases()
        get.assert_not_called()

    @override_settings(ISOLATED_DEPLOYMENT=False, RELEASE_CHECK_URL='https://api.example/')
    def test_check_for_new_releases_handles_request_exception(self):
        with (
            patch('core.jobs.requests.get', side_effect=requests.RequestException('down')),
            patch('core.jobs.cache') as cache,
            patch('core.jobs.resolve_proxies', return_value={}),
        ):
            self._runner().check_for_new_releases()

        cache.set.assert_not_called()

    @override_settings(ISOLATED_DEPLOYMENT=False, RELEASE_CHECK_URL='https://api.example/')
    def test_check_for_new_releases_handles_no_stable_releases(self):
        # All entries are filtered out (prereleases, devreleases, or missing tag_name);
        # check_for_new_releases() must not crash on the resulting empty list.
        response = MagicMock()
        response.json.return_value = [
            {'tag_name': 'v4.7.0-rc1', 'html_url': 'https://example/rc', 'prerelease': True},
            {'tag_name': 'v4.7.0-dev', 'html_url': 'https://example/dev', 'devrelease': True},
            {'html_url': 'https://example/no-tag'},
        ]

        with (
            patch('core.jobs.requests.get', return_value=response),
            patch('core.jobs.cache.set') as cache_set,
            patch('core.jobs.resolve_proxies', return_value={}),
        ):
            self._runner().check_for_new_releases()

        cache_set.assert_not_called()

    @override_settings(ISOLATED_DEPLOYMENT=False, RELEASE_CHECK_URL='https://api.example/')
    def test_check_for_new_releases_caches_latest_stable_release(self):
        response = MagicMock()
        response.json.return_value = [
            {'tag_name': 'v4.5.0', 'html_url': 'https://example/4.5.0'},
            {'tag_name': 'v4.6.0', 'html_url': 'https://example/4.6.0'},
            {'tag_name': 'v4.7.0-rc1', 'html_url': 'https://example/rc', 'prerelease': True},
            {'tag_name': 'v4.7.0-dev', 'html_url': 'https://example/dev', 'devrelease': True},
            {'html_url': 'https://example/no-tag'},
        ]

        with (
            patch('core.jobs.requests.get', return_value=response) as get,
            patch('core.jobs.cache.set') as cache_set,
            patch('core.jobs.resolve_proxies', return_value={'http': 'proxy'}) as resolve,
        ):
            self._runner().check_for_new_releases()

        # HTTP request: URL, GitHub API Accept header, resolved proxies.
        resolve.assert_called_once_with(url='https://api.example/')
        get.assert_called_once_with(
            url='https://api.example/',
            headers={'Accept': 'application/vnd.github.v3+json'},
            proxies={'http': 'proxy'},
        )
        response.raise_for_status.assert_called_once_with()

        cache_set.assert_called_once()
        # Accept either positional or keyword form for cache.set(key, value, ttl).
        call = cache_set.call_args
        bound = {**dict(zip(('key', 'value', 'timeout'), call.args)), **call.kwargs}
        self.assertEqual(bound['key'], 'latest_release')
        self.assertIsNone(bound['timeout'])
        latest_version, latest_url = bound['value']
        self.assertEqual(str(latest_version), '4.6.0')
        self.assertEqual(latest_url, 'https://example/4.6.0')


class PruneChangelogTestCase(HousekeepingRunnerMixin, TestCase):
    def test_prune_changelog_skips_when_retention_unset(self):
        with (
            patch('core.jobs.Config') as config_cls,
            patch('core.jobs.ObjectChange') as object_change,
        ):
            config_cls.return_value.CHANGELOG_RETENTION = None
            self._runner().prune_changelog()

        object_change.objects.filter.assert_not_called()

    def test_prune_changelog_uses_strict_cutoff_filter(self):
        # Implementation pin: prune_changelog must use time__lt (strict less-than) so a
        # record exactly at the cutoff is retained. End-to-end behavior of the prune is
        # covered by ChangelogPruneRetentionTestCase in core/tests/test_changelog.py.
        with (
            patch('core.jobs.Config') as config_cls,
            patch('core.jobs.ObjectChange') as object_change,
            patch('core.jobs.timezone') as tz,
        ):
            config_cls.return_value.CHANGELOG_RETENTION = 7
            config_cls.return_value.CHANGELOG_RETAIN_CREATE_LAST_UPDATE = False
            tz.now.return_value = timezone.datetime(2026, 1, 8, tzinfo=timezone.get_current_timezone())
            object_change.objects.filter.return_value.delete.return_value = (0, {})

            self._runner().prune_changelog()

        expected_cutoff = timezone.datetime(2026, 1, 1, tzinfo=timezone.get_current_timezone())
        object_change.objects.filter.assert_called_once_with(time__lt=expected_cutoff)
