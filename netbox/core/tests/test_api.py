import uuid
from unittest.mock import patch

from django.contrib.contenttypes.models import ContentType
from django.test import override_settings, tag
from django.urls import reverse
from django.utils import timezone
from django_rq import get_queue
from django_rq.workers import get_worker
from rest_framework import status
from rq.job import Job as RQ_Job
from rq.job import JobStatus
from rq.registry import FailedJobRegistry, StartedJobRegistry

from core.api.serializers import DataSourceSerializer, JobSerializer
from core.choices import JobAccessChoices
from dcim.choices import PortTypeChoices
from dcim.models import FrontPort, PortMapping, RearPort, Site
from users.constants import TOKEN_PREFIX
from users.models import ObjectPermission, Token, User
from utilities.testing import APITestCase, APIViewTestCases, GraphQLQueryTest, TestCase, create_tags, create_test_device
from utilities.testing.mixins import RQQueueTestMixin
from utilities.testing.utils import disable_logging

from ..models import *


class AppTestCase(APITestCase):

    def test_root(self):
        url = reverse('core-api:api-root')
        response = self.client.get('{}?format=api'.format(url), **self.header)

        self.assertEqual(response.status_code, 200)


class DataSourceTestCase(APIViewTestCases.APIViewTestCase):
    model = DataSource
    brief_fields = ['description', 'display', 'id', 'name', 'url']
    bulk_update_data = {
        'enabled': False,
        'description': 'foo bar baz',
    }
    bulk_update_invalid_data = {
        'owner': 99999,
    }

    @classmethod
    def setUpTestData(cls):
        data_sources = (
            DataSource(
                name='Data Source 1', type='local', source_url='file:///var/tmp/source1/',
                parameters={
                    'sync_date': '2024-01-01',
                    'sync_datetime': '2024-01-01T12:30:00+00:00',
                    'sync_time': '12:30:00',
                },
            ),
            DataSource(name='Data Source 2', type='local', source_url='file:///var/tmp/source2/'),
            DataSource(name='Data Source 3', type='local', source_url='file:///var/tmp/source3/'),
        )
        DataSource.objects.bulk_create(data_sources)

        cls.graphql_query_tests = (
            GraphQLQueryTest(
                name='parameters_json_date_lookup',
                query=(
                    '{ data_source_list(filters: {parameters: '
                    '{path: "sync_date", lookup: {date_lookup: {exact: "2024-01-01"}}}}) '
                    '{ id } }'
                ),
                assert_result=cls.assert_only_source_1,
            ),
            GraphQLQueryTest(
                name='parameters_json_datetime_lookup',
                query=(
                    '{ data_source_list(filters: {parameters: '
                    '{path: "sync_datetime", lookup: {datetime_lookup: {exact: "2024-01-01T12:30:00+00:00"}}}}) '
                    '{ id } }'
                ),
                assert_result=cls.assert_only_source_1,
            ),
            GraphQLQueryTest(
                name='parameters_json_time_lookup',
                query=(
                    '{ data_source_list(filters: {parameters: '
                    '{path: "sync_time", lookup: {time_lookup: {exact: "12:30:00"}}}}) '
                    '{ id } }'
                ),
                assert_result=cls.assert_only_source_1,
            ),
        )

        cls.create_data = [
            {
                'name': 'Data Source 4',
                'type': 'git',
                'source_url': 'https://example.com/git/source4'
            },
            {
                'name': 'Data Source 5',
                'type': 'git',
                'source_url': 'https://example.com/git/source5'
            },
            {
                'name': 'Data Source 6',
                'type': 'git',
                'source_url': 'https://example.com/git/source6'
            },
        ]

    def test_tags_in_representation(self):
        """Assigned tags are rendered in the detail representation."""
        data_source = DataSource.objects.first()
        data_source.tags.set(create_tags('Alpha'))
        self.add_permissions('core.view_datasource')

        response = self.client.get(self._get_detail_url(data_source), **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertIn('tags', response.data)
        self.assertEqual([tag['slug'] for tag in response.data['tags']], ['alpha'])

    def test_create_with_tags(self):
        """Tags supplied on creation are assigned to the new data source."""
        create_tags('Alpha')
        self.add_permissions('core.add_datasource', 'extras.view_tag')

        data = {
            'name': 'Data Source 7',
            'type': 'git',
            'source_url': 'https://example.com/git/source7',
            'tags': [{'slug': 'alpha'}],
        }
        response = self.client.post(self._get_list_url(), data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_201_CREATED)

        data_source = DataSource.objects.get(pk=response.data['id'])
        self.assertEqual(list(data_source.tags.values_list('slug', flat=True)), ['alpha'])

    @override_settings(ALLOWED_DATA_BACKENDS=['local'])
    def test_disallowed_backend(self):
        """A data source can't be created or synced using a backend excluded by ALLOWED_DATA_BACKENDS."""
        self.add_permissions('core.add_datasource', 'core.sync_datasource')
        data_source = DataSource.objects.create(name='Data Source 7', type='git', source_url='https://example.com/git')

        data = {'name': 'Data Source 8', 'type': 'git', 'source_url': 'https://example.com/git/source8'}
        response = self.client.post(self._get_list_url(), data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertIn('type', response.data)

        url = reverse('core-api:datasource-sync', kwargs={'pk': data_source.pk})
        with patch('core.api.views.SyncDataSourceJob') as sync_job:
            response = self.client.post(url, **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        sync_job.enqueue.assert_not_called()

    @override_settings(DATA_SOURCE_LOCAL_PATHS=[])
    def test_prohibited_local_path(self):
        """A data source whose local path isn't permitted can't be synced or enabled, but can be disabled."""
        self.add_permissions('core.change_datasource', 'core.sync_datasource')
        data_source = DataSource.objects.first()
        url = reverse('core-api:datasource-detail', kwargs={'pk': data_source.pk})

        response = self.client.patch(url, {'description': 'Changed'}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertIn('source_url', response.data)

        response = self.client.patch(url, {'enabled': False}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)

        sync_url = reverse('core-api:datasource-sync', kwargs={'pk': data_source.pk})
        with patch('core.api.views.SyncDataSourceJob') as sync_job:
            response = self.client.post(sync_url, **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        sync_job.enqueue.assert_not_called()

    def test_update_tags(self):
        """Tags supplied on update replace the existing assignment."""
        data_source = DataSource.objects.first()
        tags = create_tags('Alpha', 'Bravo')
        data_source.tags.set([tags[0]])
        self.add_permissions('core.change_datasource', 'extras.view_tag')

        data = {'tags': [{'slug': 'bravo'}]}
        response = self.client.patch(self._get_detail_url(data_source), data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(list(data_source.tags.values_list('slug', flat=True)), ['bravo'])

    def test_clear_tags(self):
        """An empty tag list clears the existing assignment."""
        data_source = DataSource.objects.first()
        data_source.tags.set(create_tags('Alpha'))
        self.add_permissions('core.change_datasource')

        data = {'tags': []}
        response = self.client.patch(self._get_detail_url(data_source), data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(list(data_source.tags.values_list('slug', flat=True)), [])

    def test_revision_fields_read_only(self):
        """The revision fields are reported but cannot be set via the API."""
        data_source = DataSource.objects.first()
        DataSource.objects.filter(pk=data_source.pk).update(revision='abc123', revision_author='Jane Doe')
        self.add_permissions('core.change_datasource')

        data = {'revision': 'def456', 'revision_author': 'John Doe', 'revision_message': 'Changed'}
        response = self.client.patch(self._get_detail_url(data_source), data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(response.data['revision'], 'abc123')
        self.assertEqual(response.data['revision_author'], 'Jane Doe')
        self.assertIsNone(response.data['revision_message'])

    @override_settings(EXEMPT_VIEW_PERMISSIONS=[])
    def test_sync(self):
        """
        The sync action is governed by the sync permission. The full representation is returned only if the user
        may view the data source.
        """
        data_source = DataSource.objects.create(
            name='Data Source 5',
            type='git',
            source_url='https://example.invalid/repo.git',
            parameters={'username': 'sync-test', 'password': 'dummy-password'},
        )
        forbidden = DataSource.objects.get(name='Data Source 2')
        url = reverse('core-api:datasource-sync', kwargs={'pk': data_source.pk})
        url_forbidden = reverse('core-api:datasource-sync', kwargs={'pk': forbidden.pk})

        # Attempt to sync without permission
        with patch('core.api.views.SyncDataSourceJob') as sync_job:
            response = self.client.post(url, **self.header)
        self.assertHttpStatus(response, status.HTTP_403_FORBIDDEN)
        sync_job.enqueue.assert_not_called()

        # Grant a constrained sync permission. Neither add nor view is granted.
        obj_perm = ObjectPermission(name='Sync permission', constraints={'name': 'Data Source 5'}, actions=['sync'])
        obj_perm.save()
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(DataSource))

        # Attempt to sync a non-permitted data source
        with patch('core.api.views.SyncDataSourceJob') as sync_job:
            response = self.client.post(url_forbidden, **self.header)
        self.assertHttpStatus(response, status.HTTP_403_FORBIDDEN)
        sync_job.enqueue.assert_not_called()

        # Sync a permitted data source
        with patch('core.api.views.SyncDataSourceJob') as sync_job:
            response = self.client.post(url, **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        sync_job.enqueue.assert_called_once()
        self.assertEqual(sorted(response.data), self.brief_fields)

        # With view permission, the full representation is returned
        self.add_permissions('core.view_datasource')
        with patch('core.api.views.SyncDataSourceJob') as sync_job:
            response = self.client.post(url, **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        sync_job.enqueue.assert_called_once()
        self.assertEqual(response.data['parameters'], data_source.parameters)

        # A read-only token cannot sync
        self.token.write_enabled = False
        self.token.save()
        with patch('core.api.views.SyncDataSourceJob') as sync_job:
            response = self.client.post(url, **self.header)
        self.assertHttpStatus(response, status.HTTP_403_FORBIDDEN)
        sync_job.enqueue.assert_not_called()

    def assert_only_source_1(self, data):
        """The JSON lookup returns exactly the source carrying the matching value."""
        ids = sorted(result['id'] for result in data['data_source_list'])
        self.assertEqual(ids, [str(DataSource.objects.get(name='Data Source 1').pk)])


class DataFileTestCase(
    APIViewTestCases.GetObjectViewTestCase,
    APIViewTestCases.ListObjectsViewTestCase,
    APIViewTestCases.GraphQLTestCase
):
    model = DataFile
    brief_fields = ['display', 'id', 'path', 'url']
    user_permissions = ('core.view_datasource', )

    @classmethod
    def setUpTestData(cls):
        datasource = DataSource.objects.create(
            name='Data Source 1',
            type='local',
            source_url='file:///var/tmp/source1/'
        )

        data_files = (
            DataFile(
                source=datasource,
                path='dir1/file1.txt',
                last_updated=timezone.now(),
                size=1000,
                hash='442da078f0111cbdf42f21903724f6597c692535f55bdfbbea758a1ae99ad9e1'
            ),
            DataFile(
                source=datasource,
                path='dir1/file2.txt',
                last_updated=timezone.now(),
                size=2000,
                hash='a78168c7c97115bafd96450ed03ea43acec495094c5caa28f0d02e20e3a76cc2'
            ),
            DataFile(
                source=datasource,
                path='dir1/file3.txt',
                last_updated=timezone.now(),
                size=3000,
                hash='12b8827a14c4d5a2f30b6c6e2b7983063988612391c6cbe8ee7493b59054827a'
            ),
        )
        DataFile.objects.bulk_create(data_files)


class ObjectTypeTestCase(APITestCase):
    model = ObjectType

    def test_list_objects(self):
        object_type_count = ObjectType.objects.count()

        response = self.client.get(reverse('core-api:objecttype-list'), **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(response.data['count'], object_type_count)

    def test_get_object(self):
        object_type = ObjectType.objects.first()

        url = reverse('core-api:objecttype-detail', kwargs={'pk': object_type.pk})
        self.assertHttpStatus(self.client.get(url, **self.header), status.HTTP_200_OK)


class JobTestCase(
    APIViewTestCases.GetObjectViewTestCase,
    APIViewTestCases.ListObjectsViewTestCase,
):
    model = Job
    brief_fields = ['completed', 'created', 'display', 'id', 'name', 'status', 'url', 'user']

    @classmethod
    def setUpTestData(cls):
        datasource = DataSource.objects.create(
            name='Data Source 1',
            type='local',
            source_url='file:///var/tmp/source1/',
        )
        ct = ContentType.objects.get_for_model(DataSource)
        Job.objects.bulk_create(
            [
                Job(
                    name='Job 1',
                    source='removed_plugin',
                    is_system=False,
                    object_type=ct,
                    object_id=datasource.pk,
                    status='pending',
                    queue_name='default',
                    job_id=uuid.uuid4(),
                ),
                Job(
                    name='Job 2',
                    source='netbox',
                    is_system=True,
                    object_type=ct,
                    object_id=datasource.pk,
                    status='running',
                    queue_name='default',
                    job_id=uuid.uuid4(),
                ),
                Job(
                    name='Job 3',
                    object_type=ct,
                    object_id=datasource.pk,
                    status='completed',
                    queue_name='default',
                    job_id=uuid.uuid4(),
                    execution_time=timezone.timedelta(seconds=90),
                ),
            ]
        )

    def test_job_access(self):
        """Jobs are limited to those permitted by their access class."""
        other_user = User.objects.create_user(username='otheruser')
        own_job, other_job, object_job = Job.objects.bulk_create([
            Job(name='Own job', job_id=uuid.uuid4(), user=self.user, access='requester'),
            Job(name='Other job', job_id=uuid.uuid4(), user=other_user, access='requester'),
            Job(
                name='Object job', job_id=uuid.uuid4(), access='object',
                object_type=ContentType.objects.get_for_model(DataSource), object_id=DataSource.objects.first().pk,
            ),
        ])
        self.add_permissions('core.view_job')
        url = reverse('core-api:job-list')

        # Another user's requester job isn't listed, and can't be retrieved
        response = self.client.get(url, **self.header)
        listed = {job['id'] for job in response.data['results']}
        self.assertIn(own_job.pk, listed)
        self.assertNotIn(other_job.pk, listed)
        self.assertNotIn(object_job.pk, listed)
        response = self.client.get(self._get_detail_url(other_job), **self.header)
        self.assertHttpStatus(response, status.HTTP_404_NOT_FOUND)

        # An object job requires permission to view its assigned object
        self.add_permissions('core.view_datasource')
        response = self.client.get(self._get_detail_url(object_job), **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)

    def test_list_objects_by_execution_time(self):
        """The Job list endpoint supports filtering and ordering by execution_time."""
        self.add_permissions('core.view_job')
        url = reverse('core-api:job-list')

        # Filter: only the completed job has a (90s) execution_time
        response = self.client.get(f'{url}?execution_time__gte=60', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(response.data['count'], 1)

        # Ordering by execution_time should be accepted (NULLs sort to one end)
        response = self.client.get(f'{url}?ordering=execution_time', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(response.data['count'], 3)

    def test_parent_and_child_count(self):
        """Jobs expose their parent and a count of their children, and can be filtered by parent."""
        self.add_permissions('core.view_job')
        parent = Job.objects.get(name='Job 1')
        Job.objects.filter(name__in=['Job 2', 'Job 3']).update(parent=parent)
        url = reverse('core-api:job-list')

        response = self.client.get(url, **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        jobs = {job['name']: job for job in response.data['results']}
        self.assertIsNone(jobs['Job 1']['parent'])
        self.assertEqual(jobs['Job 1']['child_count'], 2)
        self.assertEqual(jobs['Job 2']['parent']['id'], parent.pk)
        self.assertEqual(jobs['Job 2']['parent']['name'], 'Job 1')
        self.assertEqual(jobs['Job 2']['child_count'], 0)

        response = self.client.get(f'{url}?parent_id={parent.pk}', **self.header)
        self.assertEqual({job['name'] for job in response.data['results']}, {'Job 2', 'Job 3'})
        response = self.client.get(f'{url}?has_parent=false', **self.header)
        self.assertEqual({job['name'] for job in response.data['results']}, {'Job 1'})

        # Serialized without the viewset's annotation (e.g. as a script's result), the count is queried
        data = JobSerializer(parent, context={'request': response.wsgi_request}).data
        self.assertEqual(data['child_count'], 2)

    def test_unviewable_parent_omitted(self):
        """A parent job which the user isn't permitted to view is omitted."""
        parent = Job.objects.get(name='Job 1')
        child = Job.objects.get(name='Job 2')
        Job.objects.filter(pk=child.pk).update(parent=parent)

        # The parent has no requester, its data source isn't viewable, or a constraint excludes it
        cases = (
            ('requester', JobAccessChoices.ACCESS_REQUESTER, None),
            ('object', JobAccessChoices.ACCESS_OBJECT, None),
            ('constraint', JobAccessChoices.ACCESS_SHARED, {'name__in': ['Job 2', 'Job 3']}),
        )
        for case, access, constraints in cases:
            with self.cleanupSubTest(case=case):
                Job.objects.filter(pk=parent.pk).update(access=access)
                obj_perm = ObjectPermission.objects.create(name='Job', actions=['view'], constraints=constraints)
                obj_perm.users.add(self.user)
                obj_perm.object_types.add(ObjectType.objects.get_for_model(Job))

                response = self.client.get(reverse('core-api:job-list'), **self.header)
                self.assertHttpStatus(response, status.HTTP_200_OK)
                jobs = {job['name']: job for job in response.data['results']}
                self.assertNotIn('Job 1', jobs)
                self.assertIsNone(jobs['Job 2']['parent'])

                response = self.client.get(reverse('core-api:job-detail', args=[child.pk]), **self.header)
                self.assertHttpStatus(response, status.HTTP_200_OK)
                self.assertIsNone(response.data['parent'])

                # Serialized without the viewset's annotation, the parent's visibility is queried
                child = Job.objects.get(pk=child.pk)
                self.assertIsNone(JobSerializer(child, context={'request': response.wsgi_request}).data['parent'])

    def test_source_and_is_system(self):
        """Jobs expose their source and system classification, and can be filtered by both."""
        self.add_permissions('core.view_job')
        url = reverse('core-api:job-list')

        response = self.client.get(url, **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        jobs = {job['name']: (job['source'], job['is_system']) for job in response.data['results']}
        self.assertEqual(jobs, {
            'Job 1': ('removed_plugin', False),
            'Job 2': ('netbox', True),
            'Job 3': ('', None),
        })

        response = self.client.get(f'{url}?source=netbox&source=removed_plugin', **self.header)
        self.assertEqual({job['name'] for job in response.data['results']}, {'Job 1', 'Job 2'})
        response = self.client.get(f'{url}?is_system=false', **self.header)
        self.assertEqual({job['name'] for job in response.data['results']}, {'Job 1', 'Job 3'})
        response = self.client.get(f'{url}?source=removed_plugin&is_system=false', **self.header)
        self.assertEqual({job['name'] for job in response.data['results']}, {'Job 1'})

    def test_list_objects_reuse_object_serializer(self):
        """Jobs share one nested serializer per object type per request."""
        self.add_permissions('core.view_job')
        datasource = DataSource.objects.create(
            name='Data Source 2', type='local', source_url='file:///var/tmp/source2/'
        )
        Job.objects.filter(name='Job 3').update(object_id=datasource.pk)
        site = Site.objects.create(name='Site 1', slug='site-1')
        Job.objects.create(
            name='Job 4', object_type=ContentType.objects.get_for_model(Site), object_id=site.pk, status='completed',
            queue_name='default', job_id=uuid.uuid4(),
        )
        url = reverse('core-api:job-list')

        def get(params, host):
            with patch.object(
                DataSourceSerializer, '__init__', autospec=True, side_effect=DataSourceSerializer.__init__
            ) as init:
                response = self.client.get(url, {'fields': 'name,object', **params}, HTTP_HOST=host, **self.header)
            self.assertHttpStatus(response, status.HTTP_200_OK)
            return init.call_count, {job['name']: job['object'] for job in response.data['results']}

        one, _ = get({'id': Job.objects.get(name='Job 1').pk}, 'a.example.com')
        four, objects = get({}, 'b.example.com')
        self.assertEqual(one, four)
        self.assertEqual(
            {name: obj['name'] for name, obj in objects.items()},
            {'Job 1': 'Data Source 1', 'Job 2': 'Data Source 1', 'Job 3': 'Data Source 2', 'Job 4': 'Site 1'},
        )
        self.assertTrue(objects['Job 3']['url'].startswith('http://b.example.com/'))
        # Only the site serializer's brief fields carry a slug
        self.assertEqual({name for name, obj in objects.items() if 'slug' in obj}, {'Job 4'})
        for obj in objects.values():
            self.assertNotIn('custom_fields', obj)

    @tag('regression')  # Ref: #23310
    def test_list_objects_without_serializer(self):
        """Jobs whose object has no REST API serializer, or that have no object, list a null object."""
        self.add_permissions('core.view_job')
        device = create_test_device('Device 1')
        front_port = FrontPort.objects.create(device=device, name='Front Port 1', type=PortTypeChoices.TYPE_8P8C)
        rear_port = RearPort.objects.create(device=device, name='Rear Port 1', type=PortTypeChoices.TYPE_8P8C)
        port_mapping = PortMapping.objects.create(device=device, front_port=front_port, rear_port=rear_port)
        Job.objects.create(
            name='Job 4', object=port_mapping, status='completed', queue_name='default', job_id=uuid.uuid4()
        )
        Job.objects.create(name='Job 5', status='completed', queue_name='default', job_id=uuid.uuid4())

        response = self.client.get(reverse('core-api:job-list'), **self.header)

        self.assertHttpStatus(response, status.HTTP_200_OK)
        objects = {job['name']: job['object'] for job in response.data['results']}
        self.assertIsNone(objects['Job 4'])
        self.assertIsNone(objects['Job 5'])
        self.assertEqual(objects['Job 1']['name'], 'Data Source 1')


class BackgroundTaskTestCase(RQQueueTestMixin, TestCase):
    user_permissions = ()

    @staticmethod
    def dummy_job_default():
        return "Job finished"

    @staticmethod
    def dummy_job_failing():
        raise Exception("Job failed")

    def setUp(self):
        super().setUp()

        # The base TestCase creates self.user; make it active and create a token for API calls.
        self.user.is_active = True
        self.user.save()
        self.token = Token.objects.create(user=self.user)
        self.header = {'HTTP_AUTHORIZATION': f'Bearer {TOKEN_PREFIX}{self.token.key}.{self.token.token}'}

    def test_background_queue_list(self):
        url = reverse('core-api:rqqueue-list')

        # Attempt to load view without permission
        response = self.client.get(url, **self.header)
        self.assertEqual(response.status_code, 403)

        # Load view with permission
        self.user.is_superuser = True
        self.user.save()
        response = self.client.get(url, **self.header)
        self.assertEqual(response.status_code, 200)
        self.assertIn('default', str(response.content))
        self.assertIn('high', str(response.content))
        self.assertIn('low', str(response.content))

    def test_background_queue(self):
        url = reverse('core-api:rqqueue-detail', args=['default'])

        # Attempt to load view without permission
        response = self.client.get(url, **self.header)
        self.assertEqual(response.status_code, 403)

        # Load view with permission
        self.user.is_superuser = True
        self.user.save()
        response = self.client.get(url, **self.header)
        self.assertEqual(response.status_code, 200)
        self.assertIn('default', str(response.content))
        self.assertIn('oldest_job_timestamp', str(response.content))
        self.assertIn('scheduled_jobs', str(response.content))

    def test_background_task_list(self):
        queue = get_queue('default')
        queue.enqueue(self.dummy_job_default)
        url = reverse('core-api:rqtask-list')

        # Attempt to load view without permission
        response = self.client.get(url, **self.header)
        self.assertEqual(response.status_code, 403)

        # Load view with permission
        self.user.is_superuser = True
        self.user.save()
        response = self.client.get(url, **self.header)
        self.assertEqual(response.status_code, 200)
        self.assertIn('origin', str(response.content))
        self.assertIn('core.tests.test_api.BackgroundTaskTestCase.dummy_job_default()', str(response.content))

    def test_background_task(self):
        queue = get_queue('default')
        job = queue.enqueue(self.dummy_job_default)
        url = reverse('core-api:rqtask-detail', args=[job.id])

        # Attempt to load view without permission
        response = self.client.get(url, **self.header)
        self.assertEqual(response.status_code, 403)

        # Load view with permission
        self.user.is_superuser = True
        self.user.save()
        response = self.client.get(url, **self.header)
        self.assertEqual(response.status_code, 200)
        self.assertIn(str(job.id), str(response.content))
        self.assertIn('origin', str(response.content))
        self.assertIn('meta', str(response.content))
        self.assertIn('kwargs', str(response.content))

    def test_background_task_delete(self):
        queue = get_queue('default')
        job = queue.enqueue(self.dummy_job_default)
        url = reverse('core-api:rqtask-delete', args=[job.id])

        # Attempt to load view without permission
        response = self.client.get(url, **self.header)
        self.assertEqual(response.status_code, 403)

        # Load view with permission
        self.user.is_superuser = True
        self.user.save()
        response = self.client.post(url, **self.header)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(RQ_Job.exists(job.id, connection=queue.connection))
        queue = get_queue('default')
        self.assertNotIn(job.id, queue.job_ids)

    def test_background_task_requeue(self):
        # Enqueue & run a job that will fail
        queue = get_queue('default')
        job = queue.enqueue(self.dummy_job_failing)
        with disable_logging():
            self.run_rq_jobs('default')
        self.assertTrue(job.is_failed)
        url = reverse('core-api:rqtask-requeue', args=[job.id])

        # Attempt to requeue the job without permission
        response = self.client.post(url, **self.header)
        self.assertEqual(response.status_code, 403)

        # Re-enqueue the failed job and check that its status has been reset
        self.user.is_superuser = True
        self.user.save()
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(url, **self.header)
        self.assertEqual(response.status_code, 200)
        job = RQ_Job.fetch(job.id, queue.connection)
        self.assertFalse(job.is_failed)

    def test_background_task_enqueue(self):
        # Enqueue some jobs that each depends on its predecessor
        queue = get_queue('default')
        job = previous_job = None
        for _ in range(0, 3):
            job = queue.enqueue(self.dummy_job_default, depends_on=previous_job)
            previous_job = job
        url = reverse('core-api:rqtask-enqueue', args=[job.id])

        # Check that the last job to be enqueued has a status of deferred
        self.assertIsNotNone(job)
        self.assertEqual(job.get_status(), JobStatus.DEFERRED)
        self.assertIsNone(job.enqueued_at)

        # Attempt to force-enqueue the job without permission
        response = self.client.post(url, **self.header)
        self.assertEqual(response.status_code, 403)

        # Force-enqueue the deferred job
        self.user.is_superuser = True
        self.user.save()
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(url, **self.header)
        self.assertEqual(response.status_code, 200)

        # Check that job's status is updated correctly
        job = queue.fetch_job(job.id)
        self.assertEqual(job.get_status(), JobStatus.QUEUED)
        self.assertIsNotNone(job.enqueued_at)

    def test_background_task_stop(self):
        queue = get_queue('default')
        worker = get_worker('default')
        job = queue.enqueue(self.dummy_job_default)
        # prepare_job_execution() invokes the worker heartbeat, which logs a "re-registering"
        # warning for this freshly-created (unregistered) worker; suppress the expected noise.
        with disable_logging():
            worker.prepare_job_execution(job)
            execution = worker.prepare_execution(job)
        url = reverse('core-api:rqtask-stop', args=[job.id])
        self.assertEqual(job.get_status(), JobStatus.STARTED)

        # Attempt to stop the task without permission
        response = self.client.post(url, **self.header)
        self.assertEqual(response.status_code, 403)

        # Stop the task
        self.user.is_superuser = True
        self.user.save()
        response = self.client.post(url, **self.header)
        self.assertEqual(response.status_code, 200)
        with disable_logging():
            worker.monitor_work_horse(job, queue, execution)  # Sets the job as Failed and removes from Started
        started_job_registry = StartedJobRegistry(queue.name, connection=queue.connection)
        self.assertEqual(len(started_job_registry), 0)

        # Verify that the task was cancelled
        canceled_job_registry = FailedJobRegistry(queue.name, connection=queue.connection)
        self.assertEqual(len(canceled_job_registry), 1)
        self.assertIn(job.id, canceled_job_registry)

    def test_worker_list(self):
        worker1 = get_worker('default', name=uuid.uuid4().hex)
        worker1.register_birth()
        worker2 = get_worker('high')
        worker2.register_birth()
        url = reverse('core-api:rqworker-list')

        # Attempt to fetch the worker list without permission
        response = self.client.get(url, **self.header)
        self.assertEqual(response.status_code, 403)

        # Fetch the worker list
        self.user.is_superuser = True
        self.user.save()
        response = self.client.get(url, **self.header)
        self.assertEqual(response.status_code, 200)
        self.assertIn(str(worker1.name), str(response.content))

    def test_worker(self):
        worker1 = get_worker('default', name=uuid.uuid4().hex)
        worker1.register_birth()
        url = reverse('core-api:rqworker-detail', args=[worker1.name])

        # Attempt to fetch a worker without permission
        response = self.client.get(url, **self.header)
        self.assertEqual(response.status_code, 403)

        # Fetch the worker
        self.user.is_superuser = True
        self.user.save()
        response = self.client.get(url, **self.header)
        self.assertEqual(response.status_code, 200)
        self.assertIn(str(worker1.name), str(response.content))
        self.assertIn('birth_date', str(response.content))
        self.assertIn('total_working_time', str(response.content))
