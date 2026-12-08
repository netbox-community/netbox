import uuid
from datetime import UTC, datetime, timedelta

from django.contrib.contenttypes.models import ContentType
from django.test import TestCase

from dcim.models import Site
from ipam.models import IPAddress
from users.models import User
from utilities.testing import BaseFilterSetTestMixin, ChangeLoggedFilterSetTestMixin

from ..choices import *
from ..filtersets import *
from ..models import *


class DataSourceTestCase(TestCase, ChangeLoggedFilterSetTestMixin):
    queryset = DataSource.objects.all()
    filterset = DataSourceFilterSet
    ignore_fields = ('ignore_rules', 'parameters')

    @classmethod
    def setUpTestData(cls):
        data_sources = (
            DataSource(
                name='Data Source 1',
                type='local',
                source_url='file:///var/tmp/source1/',
                status=DataSourceStatusChoices.NEW,
                enabled=True,
                description='foobar1',
                sync_interval=JobIntervalChoices.INTERVAL_HOURLY
            ),
            DataSource(
                name='Data Source 2',
                type='local',
                source_url='file:///var/tmp/source2/',
                status=DataSourceStatusChoices.SYNCING,
                enabled=True,
                description='foobar2',
                sync_interval=JobIntervalChoices.INTERVAL_DAILY,
                revision='abcdef0123456789abcdef0123456789abcdef01',
                revision_message='Add templates',
                revision_author='John Doe <john@example.com>',
                revision_time=datetime(2026, 1, 1, 12, 0, tzinfo=UTC),
            ),
            DataSource(
                name='Data Source 3',
                type='git',
                source_url='https://example.com/git/source3',
                status=DataSourceStatusChoices.COMPLETED,
                enabled=False,
                revision='0123456789abcdef0123456789abcdef01234567',
                revision_message='Update templates',
                revision_author='Jane Doe <jane@example.com>',
                revision_time=datetime(2026, 2, 1, 12, 0, tzinfo=UTC),
            ),
        )
        DataSource.objects.bulk_create(data_sources)

    def test_q(self):
        params = {'q': 'foobar1'}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 1)

    def test_name(self):
        params = {'name': ['Data Source 1', 'Data Source 2']}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 2)

    def test_description(self):
        params = {'description': ['foobar1', 'foobar2']}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 2)

    def test_type(self):
        params = {'type': ['local']}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 2)

    def test_enabled(self):
        params = {'enabled': 'true'}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 2)
        params = {'enabled': 'false'}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 1)

    def test_status(self):
        params = {'status': [DataSourceStatusChoices.NEW, DataSourceStatusChoices.SYNCING]}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 2)

    def test_revision(self):
        params = {'revision': ['0123456789abcdef0123456789abcdef01234567']}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 1)

    def test_revision_message(self):
        params = {'revision_message': 'Update templates'}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 1)
        params = {'revision_message__ic': 'templates'}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 2)

    def test_revision_author(self):
        params = {'revision_author': ['Jane Doe <jane@example.com>']}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 1)
        params = {'revision_author__ic': ['doe']}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 2)

    def test_revision_time(self):
        params = {'revision_time': ['2026-01-01T12:00:00Z']}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 1)
        params = {'revision_time__gte': ['2026-01-15T00:00:00Z']}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 1)
        params = {'revision_time__empty': 'true'}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 1)

    def test_sync_interval(self):
        params = {'sync_interval': [JobIntervalChoices.INTERVAL_HOURLY, JobIntervalChoices.INTERVAL_DAILY]}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 2)

        # The null choice value matches data sources without a sync interval
        for params, count in (
            ({'sync_interval': ['null']}, 1),
            ({'sync_interval__n': ['null']}, 2),
            ({'sync_interval': [JobIntervalChoices.INTERVAL_HOURLY, 'null']}, 2),
        ):
            filterset = self.filterset(params, self.queryset)
            self.assertTrue(filterset.is_valid(), msg=params)
            self.assertEqual(filterset.qs.count(), count, msg=params)

        # Reject invalid filter values
        for params in ({'sync_interval': ['None']}, {'sync_interval__n': ['None']}):
            self.assertFalse(self.filterset(params, self.queryset).is_valid(), msg=params)


class DataFileTestCase(TestCase, ChangeLoggedFilterSetTestMixin):
    queryset = DataFile.objects.all()
    filterset = DataFileFilterSet
    ignore_fields = ('data',)

    @classmethod
    def setUpTestData(cls):
        data_sources = (
            DataSource(name='Data Source 1', type='local', source_url='file:///var/tmp/source1/'),
            DataSource(name='Data Source 2', type='local', source_url='file:///var/tmp/source2/'),
            DataSource(name='Data Source 3', type='local', source_url='file:///var/tmp/source3/'),
        )
        DataSource.objects.bulk_create(data_sources)

        data_files = (
            DataFile(
                source=data_sources[0],
                path='dir1/file1.txt',
                last_updated=datetime(2023, 1, 1, 0, 0, 0, tzinfo=UTC),
                size=1000,
                hash='442da078f0111cbdf42f21903724f6597c692535f55bdfbbea758a1ae99ad9e1'
            ),
            DataFile(
                source=data_sources[1],
                path='dir1/file2.txt',
                last_updated=datetime(2023, 1, 2, 0, 0, 0, tzinfo=UTC),
                size=2000,
                hash='a78168c7c97115bafd96450ed03ea43acec495094c5caa28f0d02e20e3a76cc2'
            ),
            DataFile(
                source=data_sources[2],
                path='dir1/file3.txt',
                last_updated=datetime(2023, 1, 3, 0, 0, 0, tzinfo=UTC),
                size=3000,
                hash='12b8827a14c4d5a2f30b6c6e2b7983063988612391c6cbe8ee7493b59054827a'
            ),
        )
        DataFile.objects.bulk_create(data_files)

    def test_q(self):
        params = {'q': 'file1.txt'}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 1)

    def test_source(self):
        sources = DataSource.objects.all()
        params = {'source_id': [sources[0].pk, sources[1].pk]}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 2)
        params = {'source': [sources[0].name, sources[1].name]}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 2)

    def test_path(self):
        params = {'path': ['dir1/file1.txt', 'dir1/file2.txt']}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 2)

    def test_size(self):
        params = {'size': [1000, 2000]}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 2)

    def test_hash(self):
        params = {'hash': [
            '442da078f0111cbdf42f21903724f6597c692535f55bdfbbea758a1ae99ad9e1',
            'a78168c7c97115bafd96450ed03ea43acec495094c5caa28f0d02e20e3a76cc2',
        ]}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 2)


class ObjectChangeTestCase(TestCase, BaseFilterSetTestMixin):
    queryset = ObjectChange.objects.all()
    filterset = ObjectChangeFilterSet
    ignore_fields = ('message', 'prechange_data', 'postchange_data')

    @classmethod
    def setUpTestData(cls):
        users = (
            User(username='user1'),
            User(username='user2'),
            User(username='user3'),
        )
        User.objects.bulk_create(users)

        site = Site.objects.create(name='Test Site 1', slug='test-site-1')
        ipaddress = IPAddress.objects.create(address='192.0.2.1/24')

        object_changes = (
            ObjectChange(
                user=users[0],
                user_name=users[0].username,
                request_id=uuid.uuid4(),
                action=ObjectChangeActionChoices.ACTION_CREATE,
                changed_object=site,
                object_repr=str(site),
                postchange_data={'name': site.name, 'slug': site.slug}
            ),
            ObjectChange(
                user=users[0],
                user_name=users[0].username,
                request_id=uuid.uuid4(),
                action=ObjectChangeActionChoices.ACTION_UPDATE,
                changed_object=site,
                object_repr=str(site),
                postchange_data={'name': site.name, 'slug': site.slug}
            ),
            ObjectChange(
                user=users[1],
                user_name=users[1].username,
                request_id=uuid.uuid4(),
                action=ObjectChangeActionChoices.ACTION_DELETE,
                changed_object=site,
                object_repr=str(site),
                postchange_data={'name': site.name, 'slug': site.slug}
            ),
            ObjectChange(
                user=users[1],
                user_name=users[1].username,
                request_id=uuid.uuid4(),
                action=ObjectChangeActionChoices.ACTION_CREATE,
                changed_object=ipaddress,
                object_repr=str(ipaddress),
                postchange_data={'address': ipaddress.address, 'status': ipaddress.status}
            ),
            ObjectChange(
                user=users[2],
                user_name=users[2].username,
                request_id=uuid.uuid4(),
                action=ObjectChangeActionChoices.ACTION_UPDATE,
                changed_object=ipaddress,
                object_repr=str(ipaddress),
                postchange_data={'address': ipaddress.address, 'status': ipaddress.status}
            ),
            ObjectChange(
                user=users[2],
                user_name=users[2].username,
                request_id=uuid.uuid4(),
                action=ObjectChangeActionChoices.ACTION_DELETE,
                changed_object=ipaddress,
                object_repr=str(ipaddress),
                postchange_data={'address': ipaddress.address, 'status': ipaddress.status}
            ),
        )
        ObjectChange.objects.bulk_create(object_changes)

    def test_q(self):
        params = {'q': 'Site 1'}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 3)

    def test_user(self):
        params = {'user_id': User.objects.filter(username__in=['user1', 'user2']).values_list('pk', flat=True)}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 4)
        params = {'user': ['user1', 'user2']}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 4)

    def test_user_name(self):
        params = {'user_name': ['user1', 'user2']}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 4)

    def test_changed_object_type(self):
        params = {'changed_object_type': ['dcim.site']}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 3)
        params = {'changed_object_type_id': [ContentType.objects.get_by_natural_key('dcim', 'site').pk]}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 3)
        params = {'changed_object_type__n': ['dcim.site']}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 3)
        params = {'changed_object_type__n': ['dcim.site', 'ipam.ipaddress']}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 0)
        params = {'changed_object_type__n': ['dcim.no-such-value']}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 6)


class JobTestCase(TestCase, BaseFilterSetTestMixin):
    queryset = Job.objects.all()
    filterset = JobFilterSet
    ignore_fields = ('data', 'error', 'log_entries')

    @classmethod
    def setUpTestData(cls):
        users = (
            User(username='user1'),
            User(username='user2'),
            User(username='user3'),
        )
        User.objects.bulk_create(users)

        jobs = (
            Job(
                name='Job 1', source='netbox', is_system=True, job_id=uuid.uuid4(), user=users[0],
                notifications=JobNotificationChoices.NOTIFICATION_ALWAYS,
                execution_time=timedelta(seconds=30),
                access=JobAccessChoices.ACCESS_REQUESTER,
                lifetime=60,
                expires=datetime(2026, 1, 1, tzinfo=UTC),
            ),
            Job(
                name='Job 2', source='removed_plugin', is_system=False, job_id=uuid.uuid4(), user=users[0],
                notifications=JobNotificationChoices.NOTIFICATION_ALWAYS,
                execution_time=timedelta(seconds=60),
                access=JobAccessChoices.ACCESS_OBJECT,
                lifetime=1440,
                expires=datetime(2026, 1, 2, tzinfo=UTC),
            ),
            Job(
                name='Job 3', source='removed_plugin', is_system=True, job_id=uuid.uuid4(), user=users[1],
                notifications=JobNotificationChoices.NOTIFICATION_ON_FAILURE,
                execution_time=timedelta(seconds=120),
            ),
            Job(
                name='Job 4', job_id=uuid.uuid4(), user=users[2],
                notifications=JobNotificationChoices.NOTIFICATION_NEVER,
            ),
        )
        Job.objects.bulk_create(jobs)
        Job.objects.filter(name__in=['Job 2', 'Job 3']).update(parent=jobs[0])

    def test_parent(self):
        """Filter Jobs by parent job (ID)."""
        parent = Job.objects.get(name='Job 1')
        params = {'parent_id': [parent.pk]}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 2)

    def test_has_parent(self):
        """Filter Jobs by whether they have a parent job."""
        params = {'has_parent': True}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 2)
        params = {'has_parent': False}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 2)

    def test_user(self):
        """Filter Jobs by user (ID and username)."""
        params = {'user_id': User.objects.filter(username__in=['user1', 'user2']).values_list('pk', flat=True)}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 3)
        params = {'user': ['user1', 'user2']}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 3)

    def test_notifications(self):
        """Filter Jobs by notification policy."""
        params = {'notifications': [
            JobNotificationChoices.NOTIFICATION_ALWAYS,
            JobNotificationChoices.NOTIFICATION_ON_FAILURE,
        ]}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 3)

    def test_access(self):
        """Filter Jobs by access class."""
        params = {'access': [JobAccessChoices.ACCESS_REQUESTER, JobAccessChoices.ACCESS_OBJECT]}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 2)

    def test_lifetime(self):
        """Filter Jobs by lifetime."""
        params = {'lifetime': [60, 1440]}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 2)

    def test_expires(self):
        """Filter Jobs by expiration time."""
        params = {'expires__after': '2026-01-02T00:00:00Z'}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 1)
        params = {'expires__before': '2026-01-02T00:00:00Z'}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 2)

    def test_execution_time(self):
        """Filter Jobs by execution time (exact value and gte/lte range)."""
        params = {'execution_time': timedelta(seconds=60)}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 1)
        params = {'execution_time__gte': timedelta(seconds=60)}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 2)
        params = {'execution_time__lte': timedelta(seconds=60)}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 2)

    def test_source(self):
        """Filter Jobs by source."""
        params = {'source': ['netbox', 'removed_plugin']}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 3)
        params = {'source__n': ['netbox']}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 3)
        params = {'source__empty': True}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 1)

    def test_is_system(self):
        """Filter Jobs by system classification, retaining unclassified Jobs when excluding system jobs."""
        params = {'is_system': True}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 2)
        params = {'is_system': False}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 2)
        params = {'source': ['removed_plugin'], 'is_system': False}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 1)


class ObjectTypeTestCase(TestCase, BaseFilterSetTestMixin):
    queryset = ObjectType.objects.all()
    filterset = ObjectTypeFilterSet
    ignore_fields = (
        'custom_fields',
        'custom_links',
        'event_rules',
        'export_templates',
        'object_permissions',
        'saved_filters',
    )

    def test_q(self):
        params = {'q': 'vrf'}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 1)

    def test_app_label(self):
        self.assertEqual(
            self.filterset({'app_label': ['dcim']}, self.queryset).qs.count(),
            ObjectType.objects.filter(app_label='dcim').count(),
        )

    def test_model(self):
        self.assertEqual(
            self.filterset({'model': ['site']}, self.queryset).qs.count(),
            ObjectType.objects.filter(model='site').count(),
        )

    def test_public(self):
        self.assertEqual(
            self.filterset({'public': True}, self.queryset).qs.count(),
            ObjectType.objects.filter(public=True).count(),
        )
        self.assertEqual(
            self.filterset({'public': False}, self.queryset).qs.count(),
            ObjectType.objects.filter(public=False).count(),
        )

    def test_feature(self):
        self.assertEqual(
            self.filterset({'features': 'tags'}, self.queryset).qs.count(),
            ObjectType.objects.filter(features__contains=['tags']).count(),
        )
