import tempfile
import uuid
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import requests
from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.test import RequestFactory, TestCase, override_settings, tag
from django.utils import timezone
from django_rq import get_queue
from rq.timeouts import JobTimeoutException

from core.choices import DataSourceStatusChoices, JobStatusChoices
from core.events import OBJECT_UPDATED
from core.exceptions import JobFailed, SyncError
from core.jobs import SyncDataSourceJob, SystemHousekeepingJob
from core.models import DataFile, DataSource, Job, ObjectChange, ObjectType
from core.signals import job_end, post_sync
from extras.choices import EventRuleActionChoices
from extras.models import ConfigContext, EventRule, Webhook
from users.models import User
from utilities.exceptions import AbortRequest
from utilities.request import copy_safe_request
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

    def _create_auto_synced_config_context(self):
        """Create a local DataSource backing an auto-synced ConfigContext, and return the context and its file path."""
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        path = Path(temp_dir.name) / 'context.json'
        path.write_text('{"foo": 1}')

        datasource = DataSource.objects.create(name='Auto Sync Source', type='local', source_url=temp_dir.name)
        datasource.sync()
        config_context = ConfigContext(
            name='Auto Sync Context',
            data_file=datasource.datafiles.get(path='context.json'),
            auto_sync_enabled=True,
        )
        config_context.clean()
        config_context.save()

        return config_context, path

    @staticmethod
    def _sync_request(user):
        """Return the request a data source sync view passes to SyncDataSourceJob.enqueue()."""
        request = RequestFactory().post('/core/data-sources/1/sync/')
        request.user = user
        request.id = uuid.uuid4()
        return copy_safe_request(request)

    @tag('regression')  # Ref: #24038
    def test_run_logs_auto_synced_changes_for_requesting_user(self):
        """Without a request, plugins cannot see the user's permissions and no change record is written."""
        config_context, path = self._create_auto_synced_config_context()
        path.write_text('{"foo": 2}')
        user = User.objects.create_user(username='testuser')
        request = self._sync_request(user)
        runner = _make_runner(SyncDataSourceJob, object_id=config_context.data_source.pk, user=user)

        runner.run(request=request)

        config_context.refresh_from_db()
        self.assertEqual(config_context.data, {'foo': 2})
        change = ObjectChange.objects.get(
            changed_object_type=ContentType.objects.get_for_model(ConfigContext),
            changed_object_id=config_context.pk,
        )
        self.assertEqual(change.user, user)
        self.assertEqual(change.request_id, request.id)
        self.assertEqual(change.prechange_data['data'], {'foo': 1})
        self.assertEqual(change.postchange_data['data'], {'foo': 2})

    def test_run_without_request_writes_no_change_record(self):
        """A scheduled sync has no request, so there is no user to attribute a change to. Ref: #24038"""
        config_context, path = self._create_auto_synced_config_context()
        path.write_text('{"foo": 2}')
        runner = _make_runner(SyncDataSourceJob, object_id=config_context.data_source.pk, user=None)

        runner.run()

        config_context.refresh_from_db()
        self.assertEqual(config_context.data, {'foo': 2})
        self.assertFalse(ObjectChange.objects.filter(
            changed_object_type=ContentType.objects.get_for_model(ConfigContext),
            changed_object_id=config_context.pk,
        ).exists())

    @tag('regression')  # Ref: #24038
    def test_run_applies_request_processors_to_original_request(self):
        """Request processors, such as a plugin selecting the active branch, see the request as received."""
        request = self._sync_request(User.objects.create_user(username='testuser'))
        seen = []

        @contextmanager
        def recording_processor(request):
            seen.append(request)
            yield

        runner = _make_runner(SyncDataSourceJob, object_id=self.datasource.pk)
        with (
            patch('utilities.request.registry', {'request_processors': [recording_processor]}),
            patch('core.models.DataSource.sync'),
            patch('core.jobs.search_backend.cache'),
        ):
            runner.run(request=request)

        self.assertEqual(seen, [request])

    @tag('regression')  # Ref: #24038
    def test_run_logs_reason_when_request_processor_refuses(self):
        """JobFailed carries no message, so the reason must come from job.error."""
        request = self._sync_request(User.objects.create_user(username='testuser'))

        @contextmanager
        def refusing_processor(request):
            raise AbortRequest('Refused')
            yield

        runner = _make_runner(SyncDataSourceJob, object_id=self.datasource.pk)
        with (
            patch('utilities.request.registry', {'request_processors': [refusing_processor]}),
            patch('core.models.DataSource.sync') as sync,
        ):
            with self.assertRaises(JobFailed):
                runner.run(request=request)

        sync.assert_not_called()
        runner.logger.error.assert_called_once_with('Data source sync refused: Refused')
        self.datasource.refresh_from_db()
        self.assertEqual(self.datasource.status, DataSourceStatusChoices.FAILED)

    @tag('regression')  # Ref: #24038
    def test_run_enqueues_webhooks_for_synced_objects_when_another_fails(self):
        """event_tracking drops queued events when its block raises, but the objects that synced stay committed."""
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        good, bad = Path(temp_dir.name) / 'good.json', Path(temp_dir.name) / 'bad.json'
        good.write_text('{"foo": 1}')
        bad.write_text('{"foo": 1}')
        datasource = DataSource.objects.create(name='Partial Source', type='local', source_url=temp_dir.name)
        datasource.sync()
        for name in ('good.json', 'bad.json'):
            config_context = ConfigContext(
                name=name, data_file=datasource.datafiles.get(path=name), auto_sync_enabled=True
            )
            config_context.clean()
            config_context.save()
        good.write_text('{"foo": 2}')
        bad.write_text('{not json')
        webhook = Webhook.objects.create(name='Webhook 1', payload_url='http://localhost:9000/')
        event_rule = EventRule.objects.create(
            name='Event Rule 1',
            event_types=[OBJECT_UPDATED],
            action_type=EventRuleActionChoices.WEBHOOK,
            action_object_type=ObjectType.objects.get_for_model(Webhook),
            action_object_id=webhook.pk,
        )
        event_rule.object_types.set([ObjectType.objects.get_for_model(ConfigContext)])
        user = User.objects.create_user(username='testuser')
        runner = _make_runner(SyncDataSourceJob, object_id=datasource.pk, user=user)

        with patch('extras.event_rules.get_queue') as get_queue:
            with self.assertRaises(SyncError):
                runner.run(request=self._sync_request(user))

        self.assertEqual(ConfigContext.objects.get(name='good.json').data, {'foo': 2})
        get_queue.return_value.enqueue.assert_called_once()
        datasource.refresh_from_db()
        self.assertEqual(datasource.status, DataSourceStatusChoices.FAILED)

    @tag('regression')  # Ref: #24038
    def test_run_enqueues_webhooks_for_synced_objects_when_sync_times_out(self):
        """auto_sync re-raises a job timeout partway through, but the objects that synced stay committed."""
        config_context, path = self._create_auto_synced_config_context()
        path.write_text('{"foo": 2}')
        webhook = Webhook.objects.create(name='Webhook 1', payload_url='http://localhost:9000/')
        event_rule = EventRule.objects.create(
            name='Event Rule 1',
            event_types=[OBJECT_UPDATED],
            action_type=EventRuleActionChoices.WEBHOOK,
            action_object_type=ObjectType.objects.get_for_model(Webhook),
            action_object_id=webhook.pk,
        )
        event_rule.object_types.set([ObjectType.objects.get_for_model(ConfigContext)])
        user = User.objects.create_user(username='testuser')
        runner = _make_runner(SyncDataSourceJob, object_id=config_context.data_source.pk, user=user)

        def time_out(**kwargs):
            raise JobTimeoutException('Job exceeded maximum timeout value')

        # Connected after auto_sync, so it runs once the config context has synced
        post_sync.connect(time_out)
        self.addCleanup(post_sync.disconnect, time_out)

        with patch('extras.event_rules.get_queue') as get_queue:
            with self.assertRaises(JobTimeoutException):
                runner.run(request=self._sync_request(user))

        config_context.refresh_from_db()
        self.assertEqual(config_context.data, {'foo': 2})
        get_queue.return_value.enqueue.assert_called_once()

    @tag('regression')  # Ref: #24038
    def test_run_enqueues_webhook_for_auto_synced_changes(self):
        """Event rules carry the request that started the sync."""
        config_context, path = self._create_auto_synced_config_context()
        path.write_text('{"foo": 2}')
        webhook = Webhook.objects.create(name='Webhook 1', payload_url='http://localhost:9000/')
        event_rule = EventRule.objects.create(
            name='Event Rule 1',
            event_types=[OBJECT_UPDATED],
            action_type=EventRuleActionChoices.WEBHOOK,
            action_object_type=ObjectType.objects.get_for_model(Webhook),
            action_object_id=webhook.pk,
        )
        event_rule.object_types.set([ObjectType.objects.get_for_model(ConfigContext)])
        user = User.objects.create_user(username='testuser')
        runner = _make_runner(SyncDataSourceJob, object_id=config_context.data_source.pk, user=user)

        with patch('extras.event_rules.get_queue') as get_queue:
            runner.run(request=self._sync_request(user))

        get_queue.return_value.enqueue.assert_called_once()
        self.assertEqual(get_queue.return_value.enqueue.call_args.kwargs['request'].user, user)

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
