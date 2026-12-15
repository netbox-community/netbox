import uuid
from datetime import timedelta
from unittest.mock import MagicMock, patch

from django.test import override_settings
from django.utils import timezone
from rq.timeouts import JobTimeoutException

from core.choices import JobAccessChoices, JobStatusChoices, ObjectChangeActionChoices
from core.exceptions import JobFailed
from core.models import Job, ObjectChange
from dcim.models import DeviceType, Manufacturer
from ndx.jobs import (
    ImportJob,
    PeriodicSyncJob,
    SyncJob,
    get_active_sync_job,
    get_last_sync_job,
    register_sync_job,
    sync_catalog,
)
from ndx.models import ImportRecord
from netbox.registry import registry
from utilities.request import NetBoxFakeRequest
from utilities.testing import TestCase

from .utils import (
    create_import_record,
    mock_auth_response,
    mock_entry,
    mock_error_response,
    mock_manifest_response,
)


def make_runner(job_class, user=None):
    job = Job.objects.create(name=job_class.name, user=user, job_id=uuid.uuid4())
    return job_class(job)


@override_settings(NDX_API_TOKEN='token', ISOLATED_DEPLOYMENT=False)
class SyncJobTestCase(TestCase):

    @classmethod
    def setUpTestData(cls):
        manufacturer = Manufacturer.objects.create(name='Manufacturer', slug='manufacturer')
        device_types = [
            DeviceType.objects.create(manufacturer=manufacturer, model=f'Model {i}', slug=f'model-{i}')
            for i in range(1, 5)
        ]
        create_import_record(device_types[0], 'cisco/model-1', checksum='current')
        create_import_record(device_types[1], 'cisco/model-2', checksum='old')
        create_import_record(device_types[2], 'juniper/model-3', checksum='old', status='check-required')
        create_import_record(device_types[3], 'arista/model-4', checksum='old', status='check-required')

    def get_client(self, checksums):
        client = MagicMock()
        client.verify_auth.return_value = mock_auth_response('paid')
        client.get_manifest.return_value = mock_manifest_response(checksums)
        client.check_sync.return_value = {'total_count': 50000}
        return client

    @patch('ndx.jobs.get_client')
    def test_sync(self, get_client):
        get_client.return_value = self.get_client({'cisco': 'current', 'juniper': 'old'})
        runner = make_runner(SyncJob)
        runner.run()

        statuses = dict(ImportRecord.objects.values_list('ndx_id', 'status'))
        self.assertEqual(statuses, {
            'cisco/model-1': 'current',
            # The vendor's checksum has changed
            'cisco/model-2': 'check-required',
            # The checksum now matches
            'juniper/model-3': 'current',
            # The vendor is absent from the manifest
            'arista/model-4': 'unknown',
        })
        self.assertEqual(runner.job.data, {
            'tier': 'paid',
            'catalog_count': 50000,
            'imported_count': 4,
            'changed': 3,
            'current': 2,
            'check_required': 1,
            'unknown': 1,
        })

    @patch('ndx.jobs.get_client')
    def test_sync_auth_failure(self, get_client):
        client = self.get_client({'cisco': 'new'})
        client.verify_auth.return_value = mock_error_response(401)
        get_client.return_value = client

        runner = make_runner(SyncJob)
        with self.assertRaises(JobFailed):
            runner.run()
        self.assertEqual(ImportRecord.objects.filter(status='check-required').count(), 2)
        # The reason is recorded for display
        self.assertIn('HTTP 401', runner.job.data['error'])

    def test_sync_vendor(self):
        result = sync_catalog(self.get_client({'cisco': 'current', 'juniper': 'old'}), vendor='juniper')
        statuses = dict(ImportRecord.objects.values_list('ndx_id', 'status'))
        self.assertEqual(statuses, {
            'cisco/model-1': 'current',
            # Not synced
            'cisco/model-2': 'current',
            'juniper/model-3': 'current',
            'arista/model-4': 'check-required',
        })
        self.assertEqual(result['imported_count'], 1)
        self.assertEqual(result['changed'], 1)

    def test_sync_blank_checksum(self):
        # A record imported without a checksum requires a check if its vendor is listed
        ImportRecord.objects.filter(ndx_id='cisco/model-1').update(checksum='', status='unknown')
        ImportRecord.objects.filter(ndx_id='arista/model-4').update(checksum='', status='unknown')
        sync_catalog(self.get_client({'cisco': 'current', 'juniper': 'new'}))
        statuses = dict(ImportRecord.objects.values_list('ndx_id', 'status'))
        self.assertEqual(statuses['cisco/model-1'], 'check-required')
        self.assertEqual(statuses['arista/model-4'], 'unknown')

    def test_get_last_sync_job(self):
        Job.objects.create(name=SyncJob.name, status='completed', completed=timezone.now(), data=None,
                           job_id=uuid.uuid4())
        full = Job.objects.create(name=SyncJob.name, status='completed', completed=timezone.now(),
                                  data={'tier': 'free'}, job_id=uuid.uuid4())
        # A sync limited to one vendor is ignored
        Job.objects.create(name=SyncJob.name, status='completed', completed=timezone.now(),
                           data={'tier': 'free', 'vendor': 'cisco'}, job_id=uuid.uuid4())
        self.assertEqual(get_last_sync_job(), full)
        # A run which was skipped without checking the catalog is ignored
        full.delete()
        self.assertIsNone(get_last_sync_job())
        # Periodic syncs are included
        periodic = Job.objects.create(name=PeriodicSyncJob.name, status='completed', completed=timezone.now(),
                                      data={'tier': 'free'}, job_id=uuid.uuid4())
        self.assertEqual(get_last_sync_job(), periodic)

    def test_get_active_sync_job(self):
        self.assertIsNone(get_active_sync_job())
        periodic = Job.objects.create(name=PeriodicSyncJob.name, status='running', job_id=uuid.uuid4())
        self.assertEqual(get_active_sync_job(), periodic)

    def test_periodic_sync_preserves_on_demand_sync(self):
        periodic = Job.objects.create(
            name=PeriodicSyncJob.name, status='scheduled', interval=60, job_id=uuid.uuid4(),
            scheduled=timezone.now() + timedelta(minutes=30),
        )
        on_demand = Job.objects.create(name=SyncJob.name, status='pending', job_id=uuid.uuid4())

        # Registering the periodic sync (e.g. when a worker starts) leaves a queued on-demand sync alone
        self.assertEqual(PeriodicSyncJob.enqueue_once(interval=60), periodic)
        self.assertTrue(Job.objects.filter(pk=on_demand.pk).exists())

    @patch('ndx.jobs.get_client')
    def test_sync_vendor_failure(self, get_client):
        client = self.get_client({'cisco': 'new'})
        client.verify_auth.return_value = mock_error_response(401)
        get_client.return_value = client

        runner = make_runner(SyncJob)
        with self.assertRaises(JobFailed):
            runner.run(vendor='cisco')
        # The scope of a failed sync is retained, so it isn't mistaken for a sync of the entire catalog
        self.assertEqual(runner.job.data['vendor'], 'cisco')
        self.assertIn('HTTP 401', runner.job.data['error'])
        runner.job.status = JobStatusChoices.STATUS_FAILED
        runner.job.completed = timezone.now()
        runner.job.save()
        self.assertIsNone(get_last_sync_job())

    @patch('ndx.jobs.get_client')
    def test_sync_without_checksums(self, get_client):
        get_client.return_value = self.get_client({})
        with self.assertRaises(JobFailed):
            make_runner(SyncJob).run()
        # Statuses are left unchanged
        self.assertEqual(ImportRecord.objects.filter(status='check-required').count(), 2)

    @override_settings(NDX_API_TOKEN=None)
    @patch('ndx.jobs.get_client')
    def test_sync_disabled(self, get_client):
        make_runner(SyncJob).run()
        get_client.assert_not_called()

    @patch('ndx.jobs.get_client')
    def test_periodic_sync_disabled(self, get_client):
        get_client.return_value = self.get_client({'cisco': 'current'})
        runner = make_runner(PeriodicSyncJob)
        runner.job.interval = 60

        # The next run is not scheduled once periodic sync has been disabled
        with override_settings(NDX_SYNC_INTERVAL=0):
            runner.run()
        get_client.assert_not_called()
        self.assertIsNone(runner.job.interval)
        self.assertIsNone(runner.job.data)

        # A sync requested on demand still runs
        with override_settings(NDX_SYNC_INTERVAL=0):
            make_runner(SyncJob).run()
        get_client.assert_called_once()

    def test_register_sync_job(self):
        system_jobs = dict(registry['system_jobs'])
        self.addCleanup(lambda: (registry['system_jobs'].clear(), registry['system_jobs'].update(system_jobs)))
        registry['system_jobs'].pop(PeriodicSyncJob, None)

        with override_settings(NDX_SYNC_INTERVAL=0):
            register_sync_job()
        self.assertNotIn(PeriodicSyncJob, registry['system_jobs'])

        with override_settings(NDX_SYNC_INTERVAL=60):
            register_sync_job()
        self.assertEqual(registry['system_jobs'][PeriodicSyncJob], {'interval': 60})
        self.assertNotIn(SyncJob, registry['system_jobs'])


class ImportJobTestCase(TestCase):

    def setUp(self):
        super().setUp()
        self.user.is_superuser = True
        self.user.save()

    @patch('ndx.importers.workflow.get_client')
    def test_import_job(self, get_client):
        client = MagicMock()
        client.get_manifest.return_value = mock_manifest_response({'cisco': 'abc123'})
        client.get_entry.side_effect = [mock_entry(), mock_error_response(404)]
        client.get_image.return_value = None
        get_client.return_value = client

        request = NetBoxFakeRequest({
            'META': {}, 'COOKIES': {}, 'POST': {}, 'GET': {}, 'FILES': {}, 'user': self.user, 'method': 'POST',
            'path': '/ndx/catalog/import/', 'id': '11111111-1111-1111-1111-111111111111',
        })
        runner = make_runner(ImportJob, user=self.user)
        runner.run(ndx_ids=['cisco/catalyst-9300', 'cisco/missing'], request=request)

        # Results are saved as each entry completes
        runner.job.refresh_from_db()
        results = runner.job.data['results']
        self.assertEqual(results[0]['status'], 'created')
        self.assertEqual(results[0]['object_type'], 'dcim.devicetype')
        self.assertEqual(results[1]['status'], 'failed')

        # Changes are logged and attributed to the requesting user
        device_type = DeviceType.objects.get()
        objectchange = ObjectChange.objects.get(changed_object_type__model='devicetype')
        self.assertEqual(objectchange.changed_object_id, device_type.pk)
        self.assertEqual(objectchange.action, ObjectChangeActionChoices.ACTION_CREATE)
        self.assertEqual(objectchange.user, self.user)
        self.assertTrue(ObjectChange.objects.filter(changed_object_type__model='importrecord').exists())

    @patch('ndx.importers.workflow.get_client')
    def test_import_job_all_failed(self, get_client):
        client = MagicMock()
        client.get_manifest.return_value = mock_manifest_response({'cisco': 'abc123'})
        client.get_entry.return_value = mock_error_response(404)
        get_client.return_value = client

        request = NetBoxFakeRequest({
            'META': {}, 'COOKIES': {}, 'POST': {}, 'GET': {}, 'FILES': {}, 'user': self.user, 'method': 'POST',
            'path': '/ndx/catalog/import/', 'id': '11111111-1111-1111-1111-111111111111',
        })
        runner = make_runner(ImportJob, user=self.user)
        with self.assertRaises(JobFailed):
            runner.run(ndx_ids=['cisco/a', 'cisco/b'], request=request)
        self.assertEqual([result['status'] for result in runner.job.data['results']], ['failed', 'failed'])

    def get_request(self):
        return NetBoxFakeRequest({
            'META': {}, 'COOKIES': {}, 'POST': {}, 'GET': {}, 'FILES': {}, 'user': self.user, 'method': 'POST',
            'path': '/ndx/catalog/import/', 'id': uuid.uuid4(),
        })

    @patch('ndx.jobs.flush_events')
    @patch('ndx.importers.workflow.get_client')
    def test_import_job_timeout(self, get_client, flush_events):
        client = MagicMock()
        client.get_manifest.return_value = mock_manifest_response({'cisco': 'abc123'})
        client.get_entry.side_effect = [mock_entry(), JobTimeoutException()]
        client.get_image.return_value = None
        get_client.return_value = client

        runner = make_runner(ImportJob, user=self.user)
        with self.assertRaises(JobTimeoutException):
            runner.run(ndx_ids=['cisco/catalyst-9300', 'cisco/catalyst-9500'], request=self.get_request())

        # The result and events of the entry committed before the timeout are retained
        runner.job.refresh_from_db()
        self.assertEqual([result['status'] for result in runner.job.data['results']], ['created'])
        events = flush_events.call_args.args[0]
        self.assertIn(
            DeviceType.objects.get().pk, [e['object_id'] for e in events if e['object_type'].model == 'devicetype']
        )

    @override_settings(NDX_IMPORT_IMAGES=True)
    @patch('ndx.importers.dcim.import_images', side_effect=JobTimeoutException())
    @patch('ndx.jobs.flush_events')
    @patch('ndx.importers.workflow.get_client')
    def test_import_job_post_import_timeout(self, get_client, flush_events, import_images):
        client = MagicMock()
        client.get_manifest.return_value = mock_manifest_response({'cisco': 'abc123'})
        client.get_entry.return_value = mock_entry()
        get_client.return_value = client

        runner = make_runner(ImportJob, user=self.user)
        with self.assertRaises(JobTimeoutException):
            runner.run(ndx_ids=['cisco/catalyst-9300'], request=self.get_request())

        # The committed entry is reported as interrupted, and its events are dispatched
        runner.job.refresh_from_db()
        result = runner.job.data['results'][0]
        self.assertEqual(result['status'], 'created')
        self.assertEqual(result['warnings'], ['Post-import processing was interrupted.'])
        flush_events.assert_called_once()

    def test_access(self):
        # Import results are visible only to the requesting user
        self.assertEqual(ImportJob.Meta.access, JobAccessChoices.ACCESS_REQUESTER)

    @override_settings(RQ_DEFAULT_TIMEOUT=300)
    @patch('ndx.jobs.ImportJob.enqueue')
    def test_enqueue_timeout(self, enqueue):
        request = MagicMock(user=self.user)
        with patch('ndx.jobs.copy_safe_request'):
            ImportJob.enqueue_for(request, ['cisco/a'])
            self.assertEqual(enqueue.call_args.kwargs['job_timeout'], 300)
            ImportJob.enqueue_for(request, [f'cisco/{i}' for i in range(10)])
            # Each entry is allowed time to wait for rate limits to reset
            self.assertEqual(enqueue.call_args.kwargs['job_timeout'], 2400)

    def test_import_job_inactive_user(self):
        self.user.is_active = False
        self.user.save()
        runner = make_runner(ImportJob, user=self.user)
        with self.assertRaises(JobFailed):
            runner.run(ndx_ids=['cisco/catalyst-9300'], request=MagicMock())
        self.assertEqual(runner.job.status, JobStatusChoices.STATUS_PENDING)
