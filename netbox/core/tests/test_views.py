import json
import urllib.parse
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from django.contrib.contenttypes.models import ContentType
from django.db import connection, transaction
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from django_rq import get_queue
from django_rq.settings import get_queues_map
from django_rq.workers import get_worker
from rq.exceptions import InvalidJobOperation
from rq.executions import Execution
from rq.job import Job as RQ_Job
from rq.job import JobStatus
from rq.registry import DeferredJobRegistry, FailedJobRegistry, FinishedJobRegistry, StartedJobRegistry

from core.choices import JobAccessChoices, JobStatusChoices, ObjectChangeActionChoices
from core.models import *
from dcim.models import Site
from netbox.jobs import JobRunner
from users.models import ObjectPermission, User
from utilities.testing import TestCase, ViewTestCases, create_tags, disable_logging
from utilities.testing.mixins import RQQueueTestMixin


class TestJobRunner(JobRunner):

    def run(self, *args, **kwargs):
        pass


class DataSourceTestCase(ViewTestCases.PrimaryObjectViewTestCase):
    model = DataSource

    @classmethod
    def setUpTestData(cls):
        data_sources = (
            DataSource(name='Data Source 1', type='local', source_url='file:///var/tmp/source1/'),
            DataSource(name='Data Source 2', type='local', source_url='file:///var/tmp/source2/'),
            DataSource(name='Data Source 3', type='local', source_url='file:///var/tmp/source3/'),
        )
        DataSource.objects.bulk_create(data_sources)

        tags = create_tags('Alpha', 'Bravo', 'Charlie')

        cls.form_data = {
            'name': 'Data Source X',
            'type': 'git',
            'source_url': 'http:///exmaple/com/foo/bar/',
            'description': 'Something',
            'comments': 'Foo bar baz',
            'tags': [t.pk for t in tags],
        }

        cls.csv_data = (
            "name,type,source_url,enabled",
            "Data Source 4,local,file:///var/tmp/source4/,true",
            "Data Source 5,local,file:///var/tmp/source4/,true",
            "Data Source 6,git,http:///exmaple/com/foo/bar/,false",
        )

        cls.csv_update_data = (
            "id,name,description",
            f"{data_sources[0].pk},Data Source 7,New description7",
            f"{data_sources[1].pk},Data Source 8,New description8",
            f"{data_sources[2].pk},Data Source 9,New description9",
        )

        cls.bulk_edit_data = {
            'enabled': False,
            'description': 'New description',
        }

    def test_revision_display(self):
        """The detail view shows the abbreviated revision with the full value on hover, and the revision message."""
        self.add_permissions('core.view_datasource')
        datasource = DataSource.objects.first()
        revision = '0123456789abcdef0123456789abcdef01234567'
        DataSource.objects.filter(pk=datasource.pk).update(
            revision=revision,
            revision_message='Update files\n\nAdd more detail',
            revision_author='Jane Doe <jane@example.com>',
            revision_time=datetime(2026, 1, 1, 12, 0, tzinfo=UTC),
        )

        response = self.client.get(datasource.get_absolute_url())

        self.assertHttpStatus(response, 200)
        self.assertContains(response, f'<span class="font-monospace" title="{revision}">0123456</span>', html=True)
        self.assertContains(response, 'Update files<br><br>Add more detail')
        self.assertContains(response, 'Jane Doe &lt;jane@example.com&gt;')

        # A revision which isn't a hash is shown in full
        DataSource.objects.filter(pk=datasource.pk).update(revision='release-2026-01')
        response = self.client.get(datasource.get_absolute_url())
        self.assertContains(
            response, '<span class="font-monospace" title="release-2026-01">release-2026-01</span>', html=True
        )

    def test_sync_form_submission_guard(self):
        """The Sync form of a ready data source opts into the duplicate submission guard."""
        self.add_permissions('core.view_datasource', 'core.sync_datasource')
        datasource = DataSource.objects.first()
        url = reverse('core:datasource_sync', kwargs={'pk': datasource.pk})

        response = self.client.get(datasource.get_absolute_url())

        self.assertHttpStatus(response, 200)
        self.assertContains(response, f'<form action="{url}" method="post" data-disable-on-submit>')

    def test_sync_buttons_submission_guard(self):
        """Each ready data source's Sync button opts into the duplicate submission guard."""
        self.add_permissions('core.view_datasource', 'core.sync_datasource')
        list_url = reverse('core:datasource_list')

        response = self.client.get(list_url)

        self.assertHttpStatus(response, 200)
        for name in ('Data Source 1', 'Data Source 2', 'Data Source 3'):
            url = reverse('core:datasource_sync', kwargs={'pk': DataSource.objects.get(name=name).pk})
            self.assertContains(
                response, f'formaction="{url}?return_url={list_url}" formmethod="post" data-disable-on-submit>'
            )

    @override_settings(ALLOWED_DATA_BACKENDS=['git'])
    def test_disallowed_backend(self):
        """Only allowed backends are offered, and a source with a disallowed backend can't be synced."""
        self.add_permissions('core.add_datasource', 'core.view_datasource', 'core.sync_datasource')
        datasource = DataSource.objects.first()
        sync_url = reverse('core:datasource_sync', kwargs={'pk': datasource.pk})

        response = self.client.get(reverse('core:datasource_add'))
        self.assertContains(response, '<option value="git"')
        self.assertNotContains(response, '<option value="local"')

        response = self.client.get(datasource.get_absolute_url())
        self.assertHttpStatus(response, 200)
        self.assertNotContains(response, sync_url)

        with patch('core.views.SyncDataSourceJob') as sync_job:
            response = self.client.post(sync_url)
        self.assertHttpStatus(response, 302)
        sync_job.enqueue.assert_not_called()

    @override_settings(ALLOWED_DATA_BACKENDS=[])
    def test_edit_source_with_disallowed_backend(self):
        """An existing data source whose backend isn't allowed can still be edited."""
        self.add_permissions('core.change_datasource')
        datasource = DataSource.objects.first()

        response = self.client.post(reverse('core:datasource_edit', kwargs={'pk': datasource.pk}), {
            'name': datasource.name,
            'type': datasource.type,
            'source_url': datasource.source_url,
        })

        self.assertHttpStatus(response, 302)
        datasource.refresh_from_db()
        self.assertFalse(datasource.enabled)

    @override_settings(DATA_SOURCE_LOCAL_PATHS=[])
    def test_prohibited_local_path(self):
        """A source whose local path isn't permitted can't be synced, but can be disabled."""
        self.add_permissions('core.view_datasource', 'core.change_datasource', 'core.sync_datasource')
        datasource = DataSource.objects.first()
        sync_url = reverse('core:datasource_sync', kwargs={'pk': datasource.pk})

        response = self.client.get(datasource.get_absolute_url())
        self.assertHttpStatus(response, 200)
        self.assertNotContains(response, sync_url)

        with patch('core.views.SyncDataSourceJob') as sync_job:
            response = self.client.post(sync_url)
        self.assertHttpStatus(response, 302)
        sync_job.enqueue.assert_not_called()

        edit_url = reverse('core:datasource_edit', kwargs={'pk': datasource.pk})
        data = {'name': datasource.name, 'type': datasource.type, 'source_url': datasource.source_url}
        response = self.client.post(edit_url, {**data, 'enabled': True})
        self.assertHttpStatus(response, 200)
        self.assertContains(response, 'is not within a permitted directory')

        response = self.client.post(edit_url, data)
        self.assertHttpStatus(response, 302)
        datasource.refresh_from_db()
        self.assertFalse(datasource.enabled)


class DataFileTestCase(
    ViewTestCases.GetObjectViewTestCase,
    ViewTestCases.DeleteObjectViewTestCase,
    ViewTestCases.ListObjectsViewTestCase,
    ViewTestCases.BulkDeleteObjectsViewTestCase,
):
    model = DataFile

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

    def test_content_is_not_cacheable(self):
        """
        The detail view renders file content inline, which may include plaintext secrets, so the
        response must instruct the browser not to persist it to its local cache.
        """
        datafile = DataFile.objects.first()
        datafile.data = b'super-secret-password'
        datafile.save()

        self.add_permissions('core.view_datafile')
        response = self.client.get(datafile.get_absolute_url())
        self.assertHttpStatus(response, 200)

        # Confirm the content is in fact rendered in the response
        self.assertIn('super-secret-password', str(response.content))

        # Confirm the response is not cacheable
        self.assertNotCacheable(response)


class JobTestCase(
    ViewTestCases.GetObjectViewTestCase,
    ViewTestCases.ListObjectsViewTestCase,
    ViewTestCases.DeleteObjectViewTestCase,
    ViewTestCases.BulkDeleteObjectsViewTestCase,
):
    model = Job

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
                    object_type=ct,
                    object_id=datasource.pk,
                    status='pending',
                    queue_name='default',
                    job_id=uuid.uuid4(),
                ),
                Job(
                    name='Job 2',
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
                    lifetime=1440,
                    expires=datetime(2026, 1, 1, tzinfo=UTC),
                ),
            ]
        )
        Job.objects.filter(name__in=['Job 1', 'Job 3']).update(parent=Job.objects.get(name='Job 2'))

    def test_parent_lists_children(self):
        """A job's page lists its children, with a count per status."""
        self.add_permissions('core.view_job')
        parent = Job.objects.get(name='Job 2')

        response = self.client.get(reverse('core:job', args=[parent.pk]))
        self.assertHttpStatus(response, 200)
        content = response.content.decode()
        self.assertIn('Child jobs', content)
        self.assertIn('1 Pending', content)
        self.assertIn('1 Completed', content)
        self.assertNotIn('Errored', content)
        self.assertIn(f'parent_id={parent.pk}&amp;status=completed', content)

    def test_child_links_to_parent(self):
        """A child job's page links to its parent, and lists no children."""
        self.add_permissions('core.view_job')
        parent = Job.objects.get(name='Job 2')
        child = Job.objects.get(name='Job 1')

        response = self.client.get(reverse('core:job', args=[child.pk]))
        self.assertHttpStatus(response, 200)
        content = response.content.decode()
        self.assertIn(reverse('core:job', args=[parent.pk]), content)
        self.assertNotIn('Child jobs', content)

    def test_unviewable_parent_omitted(self):
        """A parent job which the user isn't permitted to view isn't shown or linked."""
        self.add_permissions('core.view_job')
        parent = Job.objects.get(name='Job 2')
        Job.objects.filter(pk=parent.pk).update(access=JobAccessChoices.ACCESS_REQUESTER)
        child = Job.objects.get(name='Job 1')
        parent_url = reverse('core:job', args=[parent.pk])

        child_list_url = f"{reverse('core:job_list')}?id={child.pk}&include_columns=name,parent"

        response = self.client.get(reverse('core:job', args=[child.pk]))
        self.assertHttpStatus(response, 200)
        self.assertNotIn(parent_url, response.content.decode())
        self.assertNotIn('Job 2', response.content.decode())

        response = self.client.get(child_list_url)
        self.assertHttpStatus(response, 200)
        self.assertNotIn(parent_url, response.content.decode())
        self.assertNotIn('Job 2', response.content.decode())

        # The filter form doesn't display the parent when it's selected
        response = self.client.get(f"{reverse('core:job_list')}?parent_id={parent.pk}")
        self.assertHttpStatus(response, 200)
        self.assertNotIn('Job 2', response.content.decode())

        # The parent is shown once the user may view it (the list holds only the child)
        Job.objects.filter(pk=parent.pk).update(access=JobAccessChoices.ACCESS_SHARED)
        response = self.client.get(child_list_url)
        self.assertHttpStatus(response, 200)
        self.assertIn(parent_url, response.content.decode())

    def test_child_counts_respect_permissions(self):
        """Child counts include only the jobs the user may view."""
        obj_perm = ObjectPermission(
            name='View some jobs',
            constraints={'status__in': [JobStatusChoices.STATUS_RUNNING, JobStatusChoices.STATUS_COMPLETED]},
            actions=['view'],
        )
        obj_perm.save()
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(Job))

        response = self.client.get(reverse('core:job', args=[Job.objects.get(name='Job 2').pk]))
        self.assertHttpStatus(response, 200)
        content = response.content.decode()
        self.assertIn('1 Completed', content)
        self.assertNotIn('1 Pending', content)

    def test_source_and_is_system(self):
        """A job's page shows its source and system classification."""
        self.add_permissions('core.view_job')
        job = Job.objects.get(name='Job 1')
        Job.objects.filter(pk=job.pk).update(source='removed_plugin', is_system=False)

        response = self.client.get(reverse('core:job', args=[job.pk]))
        self.assertHttpStatus(response, 200)
        content = response.content.decode()
        self.assertIn('removed_plugin', content)
        self.assertIn('System job', content)
        self.assertIn('mdi-close-thick', content)

    def test_list_source_choices_respect_access(self):
        """The source filter offers only the sources of jobs the user may view."""
        self.add_permissions('core.view_job')
        other_user = User.objects.create_user(username='otheruser')
        Job.objects.bulk_create((
            Job(name='Shared job', source='shared_plugin', job_id=uuid.uuid4()),
            Job(name='Private job', source='private_plugin', job_id=uuid.uuid4(), user=other_user, access='requester'),
        ))

        response = self.client.get(reverse('core:job_list'))
        self.assertHttpStatus(response, 200)
        content = response.content.decode()
        self.assertIn('value="shared_plugin"', content)
        self.assertNotIn('private_plugin', content)


class ObjectJobsViewTestCase(TestCase):
    """
    The Jobs tab of an object must list only the Jobs which the user is permitted to view.
    """
    user_permissions = (
        'core.view_datasource',
    )

    @classmethod
    def setUpTestData(cls):
        cls.datasource = DataSource.objects.create(
            name='Data Source 1',
            type='local',
            source_url='file:///var/tmp/source1/',
        )
        cls.other_user = User.objects.create_user(username='otheruser')
        cls.other_job = cls._create_job('other-job', user=cls.other_user)
        cls.system_job = cls._create_job('system-job', user=None)

    @classmethod
    def _create_job(cls, name, user):
        return Job.objects.create(
            name=name,
            object_type=ContentType.objects.get_for_model(DataSource),
            object_id=cls.datasource.pk,
            status='completed',
            job_id=uuid.uuid4(),
            user=user,
        )

    def setUp(self):
        super().setUp()
        self.own_job = self._create_job('own-job', user=self.user)
        self.url = reverse('core:datasource_jobs', kwargs={'pk': self.datasource.pk})

    def _grant_view_job(self, constraints=None):
        obj_perm = ObjectPermission(name='View jobs', constraints=constraints, actions=['view'])
        obj_perm.save()
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(Job))

    def _get_listed_jobs(self):
        response = self.client.get(self.url)
        self.assertHttpStatus(response, 200)
        return {row.record for row in response.context['table'].rows}

    def test_unconstrained_permission_lists_all_jobs(self):
        self._grant_view_job()
        self.assertEqual(self._get_listed_jobs(), {self.own_job, self.other_job, self.system_job})

    def test_user_constrained_permission_lists_own_jobs_only(self):
        self._grant_view_job(constraints={'user': '$user'})
        self.assertEqual(self._get_listed_jobs(), {self.own_job})

    def test_without_view_job_permission_lists_no_jobs(self):
        self.assertEqual(self._get_listed_jobs(), set())

    def _get_tab_badge(self):
        response = self.client.get(self.url)
        self.assertHttpStatus(response, 200)
        return next(tab['badge'] for tab in response.context['tabs'] if tab['name'] == 'jobs')

    def test_tab_badge_counts_unconstrained_permission(self):
        self._grant_view_job()
        self.assertEqual(self._get_tab_badge(), 3)

    def test_tab_badge_counts_permitted_jobs_only(self):
        self._grant_view_job(constraints={'user': '$user'})
        self.assertEqual(self._get_tab_badge(), 1)


class JobLogViewTestCase(TestCase):
    user_permissions = (
        'core.view_job',
    )

    @classmethod
    def setUpTestData(cls):
        cls.job = Job.objects.create(
            name='Test Job',
            job_id=uuid.uuid4(),
        )
        cls.job.log_entries = [
            {
                'level': 'info',
                'message': f'log line {i}',
                'timestamp': datetime(2026, 1, 1, tzinfo=UTC),
            }
            for i in range(120)
        ]
        cls.job.save()

    def setUp(self):
        super().setUp()
        # Pin per_page so page-boundary assertions don't depend on PAGINATE_COUNT.
        self.user.config.data = {'pagination': {'per_page': 50}}
        self.user.config.save()

    def test_log_page_renders_table_inline(self):
        """The full page renders the first log page inside an HTMX container."""
        url = reverse('core:job_log', kwargs={'pk': self.job.pk})
        response = self.client.get(url)
        self.assertHttpStatus(response, 200)
        self.assertContains(response, 'htmx-container')
        self.assertContains(response, 'log line 0')
        self.assertContains(response, 'Showing 1-50 of 120')

    def test_log_page_table_is_embedded(self):
        """The embedded table never pushes page/per_page into the browser URL."""
        url = reverse('core:job_log', kwargs={'pk': self.job.pk})
        response = self.client.get(url)
        self.assertHttpStatus(response, 200)
        self.assertNotContains(response, 'hx-push-url="true"')

    def test_log_table_htmx_renders_partial(self):
        """An HTMX request returns the paginated table partial."""
        url = reverse('core:job_log', kwargs={'pk': self.job.pk})
        response = self.client.get(url, headers={'hx-request': 'true'})
        self.assertHttpStatus(response, 200)
        self.assertContains(response, 'log line 0')
        self.assertContains(response, 'Showing 1-50 of 120')
        self.assertContains(response, 'Per Page')

    def test_log_table_htmx_page_navigation(self):
        """`?page=2` advances the embedded table to the second page."""
        url = reverse('core:job_log', kwargs={'pk': self.job.pk})
        response = self.client.get(f'{url}?page=2', headers={'hx-request': 'true'})
        self.assertHttpStatus(response, 200)
        self.assertContains(response, 'log line 50')
        self.assertNotContains(response, 'log line 49')

    def test_log_table_htmx_per_page(self):
        """`?per_page=100` widens the embedded table page size."""
        url = reverse('core:job_log', kwargs={'pk': self.job.pk})
        response = self.client.get(f'{url}?per_page=100', headers={'hx-request': 'true'})
        self.assertHttpStatus(response, 200)
        self.assertContains(response, 'log line 99')
        self.assertNotContains(response, 'log line 100')


# TODO: Convert to StandardTestCases.Views
class ObjectChangeTestCase(TestCase):
    user_permissions = (
        'core.view_objectchange',
    )

    @classmethod
    def setUpTestData(cls):

        site = Site(name='Site 1', slug='site-1')
        site.save()

        # Create three ObjectChanges
        user = User.objects.create_user(username='testuser2')
        for i in range(1, 4):
            oc = site.to_objectchange(action=ObjectChangeActionChoices.ACTION_UPDATE)
            oc.user = user
            oc.request_id = uuid.uuid4()
            oc.save()

    def test_objectchange_list(self):

        url = reverse('core:objectchange_list')
        params = {
            "user": User.objects.first().pk,
        }

        response = self.client.get('{}?{}'.format(url, urllib.parse.urlencode(params)))
        self.assertHttpStatus(response, 200)

    def test_objectchange_list_filter_by_object_id(self):
        """Filter the change log by the ID of a deleted object."""
        site = Site.objects.get(slug='site-1')
        site_pk = site.pk
        site.delete()
        url = reverse('core:objectchange_list')

        response = self.client.get(url, {'changed_object_id': site_pk})
        self.assertHttpStatus(response, 200)
        self.assertContains(response, f'Object ID: {site_pk}')
        self.assertEqual(len(response.context['table'].rows), 3)

        response = self.client.get(url, {'changed_object_id': site_pk + 1})
        self.assertHttpStatus(response, 200)
        self.assertEqual(len(response.context['table'].rows), 0)

    def test_objectchange(self):

        objectchange = ObjectChange.objects.first()
        response = self.client.get(objectchange.get_absolute_url())
        self.assertHttpStatus(response, 200)


class BackgroundTaskTestCase(RQQueueTestMixin, TestCase):
    user_permissions = ()

    # Dummy worker functions
    @staticmethod
    def dummy_job_default():
        return "Job finished"

    @staticmethod
    def dummy_job_high():
        return "Job finished"

    @staticmethod
    def dummy_job_failing():
        raise Exception("Job failed")

    def setUp(self):
        super().setUp()
        self.user.is_superuser = True
        self.user.is_active = True
        self.user.save()

    def test_background_queue_list(self):
        url = reverse('core:background_queue_list')

        # Attempt to load view without permission
        self.user.is_superuser = False
        self.user.save()
        response = self.client.get(url)
        self.assertEqual(response.status_code, 403)

        # Load view with permission
        self.user.is_superuser = True
        self.user.save()
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertIn('default', str(response.content))
        self.assertIn('high', str(response.content))
        self.assertIn('low', str(response.content))

    def test_background_tasks_list_default(self):
        queue = get_queue('default')
        queue.enqueue(self.dummy_job_default)
        queue_index = get_queues_map()['default']

        response = self.client.get(reverse('core:background_task_list', args=[queue_index, 'queued']))
        self.assertEqual(response.status_code, 200)
        self.assertIn('BackgroundTaskTestCase.dummy_job_default', str(response.content))

    def test_background_tasks_list_high(self):
        queue = get_queue('high')
        queue.enqueue(self.dummy_job_high)
        queue_index = get_queues_map()['high']

        response = self.client.get(reverse('core:background_task_list', args=[queue_index, 'queued']))
        self.assertEqual(response.status_code, 200)
        self.assertIn('BackgroundTaskTestCase.dummy_job_high', str(response.content))

    def test_background_tasks_list_finished(self):
        queue = get_queue('default')
        job = queue.enqueue(self.dummy_job_default)
        queue_index = get_queues_map()['default']

        registry = FinishedJobRegistry(queue.name, queue.connection)
        registry.add(job, 2)
        response = self.client.get(reverse('core:background_task_list', args=[queue_index, 'finished']))
        self.assertEqual(response.status_code, 200)
        self.assertIn('BackgroundTaskTestCase.dummy_job_default', str(response.content))

    def test_background_tasks_list_failed(self):
        queue = get_queue('default')
        job = queue.enqueue(self.dummy_job_default)
        queue_index = get_queues_map()['default']

        registry = FailedJobRegistry(queue.name, queue.connection)
        registry.add(job, 2)
        response = self.client.get(reverse('core:background_task_list', args=[queue_index, 'failed']))
        self.assertEqual(response.status_code, 200)
        self.assertIn('BackgroundTaskTestCase.dummy_job_default', str(response.content))

    def test_background_tasks_scheduled(self):
        queue = get_queue('default')
        queue.enqueue_at(datetime.now(), self.dummy_job_default)
        queue_index = get_queues_map()['default']

        response = self.client.get(reverse('core:background_task_list', args=[queue_index, 'scheduled']))
        self.assertEqual(response.status_code, 200)
        self.assertIn('BackgroundTaskTestCase.dummy_job_default', str(response.content))

    def test_background_tasks_list_deferred(self):
        queue = get_queue('default')
        job = queue.enqueue(self.dummy_job_default)
        queue_index = get_queues_map()['default']

        registry = DeferredJobRegistry(queue.name, queue.connection)
        registry.add(job, 2)
        response = self.client.get(reverse('core:background_task_list', args=[queue_index, 'deferred']))
        self.assertEqual(response.status_code, 200)
        self.assertIn('BackgroundTaskTestCase.dummy_job_default', str(response.content))

    def test_background_task(self):
        queue = get_queue('default')
        job = queue.enqueue(self.dummy_job_default)

        response = self.client.get(reverse('core:background_task', args=[job.id]))
        self.assertEqual(response.status_code, 200)
        self.assertIn('Background Tasks', str(response.content))
        self.assertIn(str(job.id), str(response.content))
        self.assertIn('Callable', str(response.content))
        self.assertIn('Meta', str(response.content))
        self.assertIn('Keyword Arguments', str(response.content))

    def test_background_task_delete(self):
        queue = get_queue('default')
        job = queue.enqueue(self.dummy_job_default)

        response = self.client.post(reverse('core:background_task_delete', args=[job.id]), {'confirm': True})
        self.assertEqual(response.status_code, 302)
        self.assertFalse(RQ_Job.exists(job.id, connection=queue.connection))
        self.assertNotIn(job.id, queue.job_ids)

    def test_background_task_requeue(self):
        queue = get_queue('default')

        # Enqueue & run a job that will fail
        job = queue.enqueue(self.dummy_job_failing)
        with disable_logging():
            self.run_rq_jobs('default')
        self.assertTrue(job.is_failed)

        # Re-enqueue the failed job and check that its status has been reset
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.get(reverse('core:background_task_requeue', args=[job.id]))
        self.assertEqual(response.status_code, 302)
        self.assertFalse(job.is_failed)

    def test_background_task_enqueue(self):
        queue = get_queue('default')

        # Enqueue some jobs that each depends on its predecessor
        job = previous_job = None
        for _ in range(0, 3):
            job = queue.enqueue(self.dummy_job_default, depends_on=previous_job)
            previous_job = job

        # Check that the last job to be enqueued has a status of deferred
        self.assertIsNotNone(job)
        self.assertEqual(job.get_status(), JobStatus.DEFERRED)
        self.assertIsNone(job.enqueued_at)

        # Force-enqueue the deferred job
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.get(reverse('core:background_task_enqueue', args=[job.id]))
        self.assertEqual(response.status_code, 302)

        # Check that job's status is updated correctly
        job = queue.fetch_job(job.id)
        self.assertEqual(job.get_status(), JobStatus.QUEUED)
        self.assertIsNotNone(job.enqueued_at)

    def test_background_task_enqueue_reruns_ended_job(self):
        """Enqueue runs the Job of a finished or stopped task again."""
        queue = get_queue('default')
        for rq_status in (JobStatus.FINISHED, JobStatus.STOPPED):
            with self.subTest(rq_status=rq_status):
                with self.captureOnCommitCallbacks(execute=True):
                    job = TestJobRunner.enqueue()
                rq_job = RQ_Job.fetch(str(job.job_id), connection=queue.connection)
                if rq_status == JobStatus.FINISHED:
                    # JobRunner records the exception as errored, while RQ marks the task finished
                    with patch.object(TestJobRunner, 'run', side_effect=Exception('Simulated job error')):
                        self.run_rq_jobs('default')
                    self.assertEqual(Job.objects.get(pk=job.pk).status, JobStatusChoices.STATUS_ERRORED)
                else:
                    # Simulate a stopped RQ task whose NetBox Job is still marked running
                    queue.remove(rq_job)
                    rq_job.set_status(JobStatus.STOPPED)
                    Job.objects.filter(pk=job.pk).update(
                        status=JobStatusChoices.STATUS_RUNNING, started=timezone.now()
                    )
                self.assertEqual(rq_job.get_status(), rq_status)

                with self.captureOnCommitCallbacks(execute=True):
                    response = self.client.get(reverse('core:background_task_enqueue', args=[rq_job.id]))
                self.assertEqual(response.status_code, 302)
                with patch.object(TestJobRunner, 'run') as run:
                    self.run_rq_jobs('default')

                run.assert_called_once()
                job.refresh_from_db()
                self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)

    def test_background_task_enqueue_clears_expiration(self):
        """A finished Job which is run again doesn't expire while waiting."""
        with self.captureOnCommitCallbacks(execute=True):
            job = TestJobRunner.enqueue(lifetime=60)
        with patch.object(TestJobRunner, 'run', side_effect=Exception('Simulated job error')):
            self.run_rq_jobs('default')
        job.refresh_from_db()
        self.assertIsNotNone(job.expires)

        with self.captureOnCommitCallbacks(execute=True):
            self.client.get(reverse('core:background_task_enqueue', args=[str(job.job_id)]))
        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_PENDING)
        self.assertIsNone(job.expires)

        # The run sets a new expiration
        with patch.object(TestJobRunner, 'run'):
            self.run_rq_jobs('default')
        job.refresh_from_db()
        self.assertEqual(job.expires, job.completed + timedelta(minutes=60))

    def test_background_task_requeue_reruns_job(self):
        """Requeue runs a Job again after its worker died."""
        queue = get_queue('default')
        with self.captureOnCommitCallbacks(execute=True):
            job = TestJobRunner.enqueue()
        rq_job = RQ_Job.fetch(str(job.job_id), connection=queue.connection)
        # A worker that dies mid-run leaves the Job running and its task failed
        queue.remove(rq_job)
        FailedJobRegistry(queue.name, queue.connection).add(rq_job)
        rq_job.set_status(JobStatus.FAILED)
        Job.objects.filter(pk=job.pk).update(status=JobStatusChoices.STATUS_RUNNING, started=timezone.now())

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.get(reverse('core:background_task_requeue', args=[rq_job.id]))
        self.assertEqual(response.status_code, 302)
        with patch.object(TestJobRunner, 'run') as run:
            self.run_rq_jobs('default')

        run.assert_called_once()
        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)

    def test_background_task_enqueue_leaves_running_job(self):
        """Enqueue of a task its worker still holds does not run the Job twice."""
        queue = get_queue('default')
        with self.captureOnCommitCallbacks(execute=True):
            job = TestJobRunner.enqueue()
        rq_job = RQ_Job.fetch(str(job.job_id), connection=queue.connection)
        # The worker holding the task has claimed the Job
        queue.remove(rq_job)
        rq_job.set_status(JobStatus.STARTED)
        started = timezone.now()
        Job.objects.filter(pk=job.pk).update(status=JobStatusChoices.STATUS_RUNNING, started=started)

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.get(reverse('core:background_task_enqueue', args=[rq_job.id]))
        self.assertEqual(response.status_code, 302)
        with patch.object(TestJobRunner, 'run') as run, self.assertLogs('netbox.jobs', 'WARNING'):
            self.run_rq_jobs('default')

        run.assert_not_called()
        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_RUNNING)
        self.assertEqual(job.started, started)

    def test_background_task_retry_keeps_claim_of_live_execution(self):
        """Requeue and Enqueue do not reset a Job that a live execution still runs."""
        queue = get_queue('default')
        for action in ('background_task_enqueue', 'background_task_requeue'):
            with self.subTest(action=action):
                with self.captureOnCommitCallbacks(execute=True):
                    job = TestJobRunner.enqueue()
                rq_job = RQ_Job.fetch(str(job.job_id), connection=queue.connection)
                # A worker still runs the task
                queue.remove(rq_job)
                with queue.connection.pipeline() as pipeline:
                    Execution.create(rq_job, ttl=60, pipeline=pipeline)
                    pipeline.execute()
                if action == 'background_task_enqueue':
                    # A refused second copy marks the shared task finished
                    rq_job.set_status(JobStatus.FINISHED)
                else:
                    # An earlier Enqueue of the failed task left it in the failed registry
                    FailedJobRegistry(queue.name, queue.connection).add(rq_job)
                    rq_job.set_status(JobStatus.STARTED)
                started = timezone.now()
                Job.objects.filter(pk=job.pk).update(status=JobStatusChoices.STATUS_RUNNING, started=started)

                with self.captureOnCommitCallbacks(execute=True):
                    response = self.client.get(reverse(f'core:{action}', args=[rq_job.id]))
                self.assertEqual(response.status_code, 302)
                with patch.object(TestJobRunner, 'run') as run, self.assertLogs('netbox.jobs', 'WARNING'):
                    self.run_rq_jobs('default')

                run.assert_not_called()
                job.refresh_from_db()
                self.assertEqual(job.status, JobStatusChoices.STATUS_RUNNING)
                self.assertEqual(job.started, started)

    def test_background_task_retry_locks_job(self):
        """Requeue and Enqueue lock the Job before checking the task, and keep it locked through the reset."""
        queue = get_queue('default')
        contains = StartedJobRegistry.__contains__
        for action in ('background_task_enqueue', 'background_task_requeue'):
            with self.subTest(action=action):
                with self.captureOnCommitCallbacks(execute=True):
                    job = TestJobRunner.enqueue()
                rq_job = RQ_Job.fetch(str(job.job_id), connection=queue.connection)
                queue.remove(rq_job)
                if action == 'background_task_enqueue':
                    rq_job.set_status(JobStatus.FINISHED)
                else:
                    FailedJobRegistry(queue.name, queue.connection).add(rq_job)
                    rq_job.set_status(JobStatus.FAILED)
                checks = []

                def check(registry, item):
                    checks.append(len(queries))
                    return contains(registry, item)

                with (
                    CaptureQueriesContext(connection) as queries,
                    patch.object(StartedJobRegistry, '__contains__', autospec=True, side_effect=check),
                    self.captureOnCommitCallbacks(execute=True),
                ):
                    self.client.get(reverse(f'core:{action}', args=[rq_job.id]))
                sql = [query['sql'] for query in queries.captured_queries]

                locks = [i for i, s in enumerate(sql) if 'FROM "core_job"' in s and s.endswith('FOR UPDATE')]
                resets = [i for i, s in enumerate(sql) if s.startswith('UPDATE "core_job"')]
                self.assertEqual((len(locks), len(checks), len(resets)), (1, 1, 1))
                # The task is checked after the lock and before the reset
                self.assertLess(locks[0], checks[0])
                self.assertLessEqual(checks[0], resets[0])
                # The helper acquires the row lock and resets the Job within one savepoint
                self.assertTrue(sql[locks[0] - 1].startswith('SAVEPOINT '))
                self.assertIn(f'RELEASE {sql[locks[0] - 1]}', sql[resets[0] + 1:])

    def test_background_task_retry_publishes_on_commit(self):
        """Requeue and Enqueue push the task only once the Job's reset commits, and not after a rollback."""
        queue = get_queue('default')
        for action in ('background_task_enqueue', 'background_task_requeue'):
            with self.subTest(action=action):
                with self.captureOnCommitCallbacks(execute=True):
                    job = TestJobRunner.enqueue()
                rq_job = RQ_Job.fetch(str(job.job_id), connection=queue.connection)
                queue.remove(rq_job)
                if action == 'background_task_enqueue':
                    rq_job.set_status(JobStatus.FINISHED)
                else:
                    FailedJobRegistry(queue.name, queue.connection).add(rq_job)
                    rq_job.set_status(JobStatus.FAILED)
                Job.objects.filter(pk=job.pk).update(status=JobStatusChoices.STATUS_ERRORED)
                url = reverse(f'core:{action}', args=[rq_job.id])

                # A retry inside an outer transaction that rolls back
                with self.captureOnCommitCallbacks() as callbacks, transaction.atomic():
                    self.client.get(url)
                    transaction.set_rollback(True)
                self.assertEqual(callbacks, [])
                self.assertNotIn(rq_job.id, queue.job_ids)
                self.assertEqual(Job.objects.get(pk=job.pk).status, JobStatusChoices.STATUS_ERRORED)

                with self.captureOnCommitCallbacks() as callbacks:
                    self.client.get(url)
                self.assertEqual(Job.objects.get(pk=job.pk).status, JobStatusChoices.STATUS_PENDING)
                self.assertNotIn(rq_job.id, queue.job_ids)
                self.assertEqual(len(callbacks), 1)
                callbacks[0]()
                self.assertIn(rq_job.id, queue.job_ids)

    def test_background_task_requeue_finished_task(self):
        """Requeue of a task outside the failed registry raises and leaves its Job untouched."""
        with self.captureOnCommitCallbacks(execute=True):
            job = TestJobRunner.enqueue()
        self.run_rq_jobs('default')
        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)

        with disable_logging(), self.assertRaises(InvalidJobOperation), self.captureOnCommitCallbacks(execute=True):
            self.client.get(reverse('core:background_task_requeue', args=[str(job.job_id)]))

        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)

    def test_background_task_requeue_custom_task_id(self):
        """Requeue accepts a task whose id is not a UUID, and pushes it only on commit."""
        queue = get_queue('default')
        job = queue.enqueue(self.dummy_job_failing, job_id='custom-task-id')
        with disable_logging():
            self.run_rq_jobs('default')
        self.assertTrue(job.is_failed)

        with self.captureOnCommitCallbacks() as callbacks:
            response = self.client.get(reverse('core:background_task_requeue', args=[job.id]))
        self.assertEqual(response.status_code, 302)
        self.assertNotIn(job.id, queue.job_ids)
        self.assertEqual(len(callbacks), 1)
        callbacks[0]()
        self.assertIn(job.id, queue.job_ids)
        self.assertFalse(job.is_failed)

    def test_background_task_stop(self):
        queue = get_queue('default')

        worker = get_worker('default')
        job = queue.enqueue(self.dummy_job_default)
        # prepare_job_execution() invokes the worker heartbeat, which logs a "re-registering"
        # warning for this freshly-created (unregistered) worker; suppress the expected noise.
        with disable_logging():
            worker.prepare_job_execution(job)
            execution = worker.prepare_execution(job)

        self.assertEqual(job.get_status(), JobStatus.STARTED)

        # Stop those jobs using the view
        started_job_registry = StartedJobRegistry(queue.name, connection=queue.connection)
        self.assertEqual(len(started_job_registry), 1)
        response = self.client.get(reverse('core:background_task_stop', args=[job.id]))
        self.assertEqual(response.status_code, 302)
        with disable_logging():
            worker.monitor_work_horse(job, queue, execution)  # Sets the job as Failed and removes from Started
        self.assertEqual(len(started_job_registry), 0)

        canceled_job_registry = FailedJobRegistry(queue.name, connection=queue.connection)
        self.assertEqual(len(canceled_job_registry), 1)
        self.assertIn(job.id, canceled_job_registry)

    def test_worker_list(self):
        worker1 = get_worker('default', name=uuid.uuid4().hex)
        worker1.register_birth()

        worker2 = get_worker('high')
        worker2.register_birth()

        queue_index = get_queues_map()['default']
        response = self.client.get(reverse('core:worker_list', args=[queue_index]))
        self.assertEqual(response.status_code, 200)
        self.assertIn(str(worker1.name), str(response.content))
        self.assertNotIn(str(worker2.name), str(response.content))

    def test_worker(self):
        worker1 = get_worker('default', name=uuid.uuid4().hex)
        worker1.register_birth()

        response = self.client.get(reverse('core:worker', args=[worker1.name]))
        self.assertEqual(response.status_code, 200)
        self.assertIn(str(worker1.name), str(response.content))
        self.assertIn('Birth', str(response.content))
        self.assertIn('Total working time', str(response.content))


class SystemTestCase(TestCase):

    def setUp(self):
        super().setUp()

        self.user.is_superuser = True
        self.user.save()

    def test_system_view_default(self):
        # Test UI render
        response = self.client.get(reverse('core:system'))
        self.assertEqual(response.status_code, 200)

        # Test export
        response = self.client.get(f"{reverse('core:system')}?export=true")
        self.assertEqual(response.status_code, 200)
        data = json.loads(response.content)
        self.assertIn('netbox_release', data)
        self.assertIn('plugins', data)
        self.assertIn('config', data)
        self.assertIn('objects', data)
        self.assertIn('db_schema', data)

    def test_system_view_with_config_revision(self):
        ConfigRevision.objects.create()

        # Test UI render
        response = self.client.get(reverse('core:system'))
        self.assertEqual(response.status_code, 200)

        # Test export
        response = self.client.get(f"{reverse('core:system')}?export=true")
        self.assertEqual(response.status_code, 200)
