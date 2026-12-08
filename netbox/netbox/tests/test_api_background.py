"""
Tests for optional background processing of REST API bulk write operations (#21992).

These exercise the ?background=true path: a bulk create/update/delete returns 202 with a
job reference, the AsyncAPIJob performs the work, and the result is recorded on the job.

To run without a live RQ worker, setUp() (a) patches AsyncAPIJob.enqueue to run the job
inline (immediate=True) and (b) reports a worker as available for the worker-liveness guard.
Individual tests that exercise those guards override this locally.
"""
import uuid
from contextlib import contextmanager
from unittest.mock import patch

from django.contrib.contenttypes.models import ContentType
from django.test import RequestFactory, tag
from rest_framework import status
from rest_framework.test import APIRequestFactory

from core.choices import JobStatusChoices
from core.models import Job, ObjectChange
from dcim.api.views import RegionViewSet
from dcim.models import DeviceType, Manufacturer, Region
from netbox.jobs import AsyncAPIJob
from netbox.registry import registry
from users.models import ObjectPermission, Owner
from utilities.exceptions import AbortRequest
from utilities.request import copy_safe_request
from utilities.testing.api import APITestCase
from utilities.testing.mixins import RQQueueTestMixin


class BackgroundBulkWriteTests(RQQueueTestMixin, APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.regions = [
            Region.objects.create(name=f'Region {i}', slug=f'region-{i}')
            for i in range(1, 4)
        ]

    def setUp(self):
        super().setUp()

        # Run enqueued jobs inline (immediate=True) so they execute within the test.
        import netbox.jobs as jobs_module
        self._orig_enqueue = jobs_module.AsyncAPIJob.enqueue.__func__

        def _immediate_enqueue(cls, *args, **kwargs):
            kwargs.setdefault('immediate', True)
            return self._orig_enqueue(cls, *args, **kwargs)

        jobs_module.AsyncAPIJob.enqueue = classmethod(_immediate_enqueue)
        self.addCleanup(
            setattr, jobs_module.AsyncAPIJob, 'enqueue', classmethod(self._orig_enqueue)
        )

        # Report a worker as available so _enqueue_bulk_job's liveness guard passes.
        worker_patcher = patch(
            'netbox.api.viewsets.mixins.any_workers_for_queue', return_value=True
        )
        worker_patcher.start()
        self.addCleanup(worker_patcher.stop)

    def grant(self, *actions, constraints=None):
        perm = ObjectPermission.objects.create(
            name='Test permission', actions=list(actions), constraints=constraints
        )
        perm.users.add(self.user)
        perm.object_types.add(ContentType.objects.get_for_model(Region))

    def _ct(self):
        return ContentType.objects.get_for_model(Region)

    def _assert_job_link(self, response):
        """Assert the 202 body + Location header reference the same job detail URL."""
        job_block = response.data['job']
        self.assertEqual(response['Location'], job_block['url'])
        self.assertTrue(
            job_block['url'].endswith(f"/api/core/jobs/{job_block['id']}/"),
            job_block['url'],
        )

    # ------------------------------------------------------------------ create

    def test_background_bulk_create(self):
        self.grant('add', 'view')
        payload = [
            {'name': 'Region A', 'slug': 'region-a'},
            {'name': 'Region B', 'slug': 'region-b'},
        ]
        response = self.client.post(
            '/api/dcim/regions/?background=true', payload, format='json', **self.header
        )
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        self._assert_job_link(response)

        job = Job.objects.get(pk=response.data['job']['id'])
        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)
        self.assertTrue(Region.objects.filter(slug='region-a').exists())
        self.assertTrue(Region.objects.filter(slug='region-b').exists())
        # Result captured on the job.
        self.assertEqual(job.data['status_code'], status.HTTP_201_CREATED)
        self.assertEqual(len(job.data['data']), 2)
        # URLs in the captured result are absolute and derived from the request host
        # (the worker carries the request's scheme/host forward), not hardcoded localhost.
        for obj in job.data['data']:
            self.assertTrue(obj['url'].startswith('http://testserver/'), obj['url'])

    def test_background_bulk_create_ip_values(self):
        """
        IP values in the result captured on the job are stored as strings, as they appear in the response.
        """
        self.add_permissions('ipam.add_ipaddress', 'ipam.view_ipaddress')
        payload = [{'address': '192.0.2.1/24'}, {'address': '192.0.2.2/24'}]
        response = self.client.post(
            '/api/ipam/ip-addresses/?background=true', payload, format='json', **self.header
        )
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        job = Job.objects.get(pk=response.data['job']['id'])
        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)
        job.refresh_from_db()
        self.assertEqual([obj['address'] for obj in job.data['data']], ['192.0.2.1/24', '192.0.2.2/24'])

    def test_background_bulk_create_invalid_deferred(self):
        # Validation is deferred to the worker: an invalid bulk create is accepted with 202 and
        # fails at execution time (capturing the 400 in job.data), rather than being rejected
        # synchronously. All-or-nothing semantics still leave nothing persisted.
        self.grant('add', 'view')
        payload = [
            {'name': 'Region A', 'slug': 'region-a'},
            {'name': 'Region B', 'slug': ''},  # invalid: blank slug
        ]
        response = self.client.post(
            '/api/dcim/regions/?background=true', payload, format='json', **self.header
        )
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        job = Job.objects.get(pk=response.data['job']['id'])
        self.assertEqual(job.status, JobStatusChoices.STATUS_FAILED)
        self.assertEqual(job.data['status_code'], status.HTTP_400_BAD_REQUEST)
        self.assertTrue(job.error)
        self.assertFalse(Region.objects.filter(slug='region-a').exists())

    def test_background_bulk_create_related_by_attributes(self):
        """
        The worker resolves attribute references with the requesting user's view permissions.
        """
        Region.objects.filter(pk=self.regions[0].pk).update(owner=Owner.objects.create(name='Owner 1'))
        self.grant('add', 'view')
        payload = [{'name': 'Region A', 'slug': 'region-a', 'parent': {'owner': {'name': 'Owner 1'}}}]

        response = self.client.post(
            '/api/dcim/regions/?background=true', payload, format='json', **self.header
        )
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        job = Job.objects.get(pk=response.data['job']['id'])
        self.assertEqual(job.status, JobStatusChoices.STATUS_FAILED)
        self.assertEqual(job.data['status_code'], status.HTTP_400_BAD_REQUEST)
        self.assertFalse(Region.objects.filter(slug='region-a').exists())

        perm = ObjectPermission.objects.create(name='View owners', actions=['view'])
        perm.users.add(self.user)
        perm.object_types.add(ContentType.objects.get_for_model(Owner))
        response = self.client.post(
            '/api/dcim/regions/?background=true', payload, format='json', **self.header
        )
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        job = Job.objects.get(pk=response.data['job']['id'])
        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)
        self.assertEqual(Region.objects.get(slug='region-a').parent, self.regions[0])

    def test_background_bulk_create_direct_invocation(self):
        """
        bulk_create() honors ?background=true itself, as bulk_update() and bulk_destroy() do, so a
        caller which reaches it without passing through NetBoxModelViewSet.create() (e.g. a custom
        viewset) still gets background processing rather than a synchronous write.
        """
        self.grant('add', 'view')
        payload = [{'name': 'Region A', 'slug': 'region-a'}]

        # Apply the same minimal scaffolding as AsyncAPIJob does when it invokes an action directly
        viewset = RegionViewSet()
        viewset.action_map = {'post': 'bulk_create'}
        viewset.kwargs = {}
        viewset.args = ()
        viewset.format_kwarg = None
        request = viewset.initialize_request(
            APIRequestFactory().post('/api/dcim/regions/?background=true', payload, format='json')
        )
        request.user = self.user
        request.id = uuid.uuid4()  # Ordinarily set by NetBox's middleware; recorded on the changelog
        viewset.request = request

        response = viewset.bulk_create(request)

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        job = Job.objects.get(pk=response.data['job']['id'])
        self.assertEqual(job.name, 'Bulk create regions')

        # The worker re-invokes this same action against a request carrying no query string, so the
        # work is performed there rather than being enqueued a second time
        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)
        self.assertEqual(job.data['status_code'], status.HTTP_201_CREATED)
        self.assertTrue(Region.objects.filter(slug='region-a').exists())
        self.assertEqual(Job.objects.count(), 1)

    # ------------------------------------------------------------------ update

    def test_background_bulk_update_patch(self):
        self.grant('change', 'view')
        payload = [{'id': r.pk, 'description': 'bg'} for r in self.regions]
        response = self.client.patch(
            '/api/dcim/regions/?background=true', payload, format='json', **self.header
        )
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        self._assert_job_link(response)
        job = Job.objects.get(pk=response.data['job']['id'])
        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)
        self.assertEqual(job.data['status_code'], status.HTTP_200_OK)
        for r in Region.objects.filter(pk__in=[x.pk for x in self.regions]):
            self.assertEqual(r.description, 'bg')

    def test_background_bulk_update_put(self):
        # PUT (full, partial=False) bulk update must enqueue and persist like PATCH. Region
        # only requires name + slug, so a full representation is straightforward.
        self.grant('change', 'view')
        payload = [
            {'id': r.pk, 'name': r.name, 'slug': r.slug, 'description': 'put-bg'}
            for r in self.regions
        ]
        response = self.client.put(
            '/api/dcim/regions/?background=true', payload, format='json', **self.header
        )
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        job = Job.objects.get(pk=response.data['job']['id'])
        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)
        for r in Region.objects.filter(pk__in=[x.pk for x in self.regions]):
            self.assertEqual(r.description, 'put-bg')

    def test_background_bulk_update_object_permission_subset(self):
        # Constrained to Region 1 only; the other two regions cannot be resolved, so the whole
        # batch is rejected rather than the permitted subset being updated silently (matching
        # synchronous behavior).
        self.grant('change', 'view', constraints={'name': 'Region 1'})
        payload = [{'id': r.pk, 'description': 'subset'} for r in self.regions]
        response = self.client.patch(
            '/api/dcim/regions/?background=true', payload, format='json', **self.header
        )
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        job = Job.objects.get(pk=response.data['job']['id'])
        self.assertEqual(job.status, JobStatusChoices.STATUS_FAILED)
        # Nothing was updated, and the unresolvable IDs are named in the captured result.
        self.assertEqual(Region.objects.filter(description='subset').count(), 0)
        self.assertEqual(job.data['status_code'], status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            [e['id'] for e in job.data['data']['errors']],
            [self.regions[1].pk, self.regions[2].pk],
        )

    def test_background_bulk_update_all_or_nothing(self):
        self.grant('change', 'view')
        payload = [
            {'id': self.regions[0].pk, 'description': 'ok'},
            {'id': self.regions[1].pk, 'slug': ''},  # invalid: blank slug
        ]
        response = self.client.patch(
            '/api/dcim/regions/?background=true', payload, format='json', **self.header
        )
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        job = Job.objects.get(pk=response.data['job']['id'])
        self.assertEqual(job.status, JobStatusChoices.STATUS_FAILED)
        # The failure detail (a 400 validation error) is captured in job.data + job.error.
        self.assertEqual(job.data['status_code'], status.HTTP_400_BAD_REQUEST)
        self.assertTrue(job.error)
        # Neither item persisted (whole batch rolled back).
        self.regions[0].refresh_from_db()
        self.assertNotEqual(self.regions[0].description, 'ok')

    # ------------------------------------------------------------------ delete

    def test_background_bulk_delete(self):
        self.grant('delete', 'view')
        payload = [{'id': r.pk} for r in self.regions]
        response = self.client.delete(
            '/api/dcim/regions/?background=true', payload, format='json', **self.header
        )
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        job = Job.objects.get(pk=response.data['job']['id'])
        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)
        self.assertEqual(job.data['status_code'], status.HTTP_204_NO_CONTENT)
        self.assertFalse(Region.objects.filter(pk__in=[r.pk for r in self.regions]).exists())

    def test_background_bulk_delete_protected_dependent(self):
        # A protected dependency makes the delete fail. The worker must capture this as the
        # same 409 the synchronous API returns (via exception_to_response), terminating the
        # job as "failed" with the dependent listed, NOT as an unexpected "errored" job.
        manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1')
        DeviceType.objects.create(manufacturer=manufacturer, model='Model 1', slug='model-1')

        perm = ObjectPermission.objects.create(name='Delete manufacturers', actions=['delete'])
        perm.users.add(self.user)
        perm.object_types.add(ContentType.objects.get_for_model(Manufacturer))

        response = self.client.delete(
            '/api/dcim/manufacturers/?background=true',
            [{'id': manufacturer.pk}], format='json', **self.header
        )
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)

        job = Job.objects.get(pk=response.data['job']['id'])
        self.assertEqual(job.status, JobStatusChoices.STATUS_FAILED)
        self.assertEqual(job.data['status_code'], status.HTTP_409_CONFLICT)
        # The protected object was not deleted.
        self.assertTrue(Manufacturer.objects.filter(pk=manufacturer.pk).exists())

    # ------------------------------------------------------------------ contract guards

    def test_invalid_payload_deferred_to_job(self):
        # Validation is deferred to the worker: a malformed payload (missing required id) is
        # accepted with 202, and the job fails at execution time capturing the 400 in job.data
        # (rather than being rejected synchronously).
        self.grant('change', 'view')
        response = self.client.patch(
            '/api/dcim/regions/?background=true',
            [{'description': 'no id'}],
            format='json', **self.header
        )
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        job = Job.objects.get(pk=response.data['job']['id'])
        self.assertEqual(job.status, JobStatusChoices.STATUS_FAILED)
        self.assertEqual(job.data['status_code'], status.HTTP_400_BAD_REQUEST)
        self.assertTrue(job.error)

    def test_if_match_with_background_rejected(self):
        self.grant('change', 'view')
        payload = [{'id': self.regions[0].pk, 'description': 'x'}]
        response = self.client.patch(
            '/api/dcim/regions/?background=true', payload, format='json',
            HTTP_IF_MATCH='W/"whatever"', **self.header
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(Job.objects.count(), 0)

    def test_no_worker_returns_503_no_job(self):
        # When no worker is servicing the queue, the request is refused (no silent 202).
        self.grant('change', 'view')
        payload = [{'id': self.regions[0].pk, 'description': 'x'}]
        with patch('netbox.api.viewsets.mixins.any_workers_for_queue', return_value=False):
            response = self.client.patch(
                '/api/dcim/regions/?background=true', payload, format='json', **self.header
            )
        self.assertEqual(response.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
        self.assertEqual(Job.objects.count(), 0)

    def test_background_disabled_rejected_before_worker_check(self):
        # The rejection precedes the worker-liveness probe, so it does not depend on a live worker.
        self.grant('add', 'change', 'delete', 'view')
        requests = (
            (self.client.post, [{'name': 'Region A', 'slug': 'region-a'}]),
            (self.client.put, [{'id': self.regions[0].pk, 'name': 'X', 'slug': 'x'}]),
            (self.client.patch, [{'id': self.regions[0].pk, 'description': 'x'}]),
            (self.client.delete, [{'id': self.regions[0].pk}]),
        )
        with patch.object(RegionViewSet, 'background_enabled', False):
            with patch(
                'netbox.api.viewsets.mixins.any_workers_for_queue', return_value=True
            ) as any_workers:
                for method, payload in requests:
                    with self.subTest(method=method.__name__):
                        response = method(
                            '/api/dcim/regions/?background=true', payload,
                            format='json', **self.header
                        )
                        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                        self.assertEqual(
                            response.data['detail'],
                            'Background processing is not supported for this endpoint.'
                        )

        any_workers.assert_not_called()
        self.assertEqual(Job.objects.count(), 0)
        self.assertEqual(Region.objects.count(), len(self.regions))
        self.regions[0].refresh_from_db()
        self.assertEqual(self.regions[0].description, '')

    def test_get_with_background_is_ignored(self):
        self.grant('view')
        response = self.client.get('/api/dcim/regions/?background=true', **self.header)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(Job.objects.count(), 0)

    def test_single_object_create_not_backgrounded(self):
        # A single-object (non-list) create with ?background=true runs synchronously (201).
        self.grant('add', 'view')
        response = self.client.post(
            '/api/dcim/regions/?background=true',
            {'name': 'Solo', 'slug': 'solo'},
            format='json', **self.header
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(Job.objects.count(), 0)

    def test_background_request_snapshot_excludes_cookies(self):
        # The request snapshot pickled into the job payload must not carry session cookies: the
        # worker bypasses authentication and never reads them, so retaining them would be a
        # needless exposure of session data in Redis.
        self.grant('change', 'view')
        self.client.cookies['sessionid'] = 'super-secret-session'

        captured = {}
        import netbox.jobs as jobs_module
        orig_enqueue = jobs_module.AsyncAPIJob.enqueue.__func__

        def _capture(cls, *args, **kwargs):
            captured.update(kwargs)
            return orig_enqueue(cls, *args, **kwargs)

        with patch.object(jobs_module.AsyncAPIJob, 'enqueue', classmethod(_capture)):
            self.client.patch(
                '/api/dcim/regions/?background=true',
                [{'id': self.regions[0].pk, 'description': 'x'}],
                format='json', **self.header,
            )

        self.assertIn('request', captured)
        self.assertEqual(captured['request'].COOKIES, {})

    # ------------------------------------------------------------------ enqueue scheduling

    def test_non_immediate_enqueue_creates_pending_job(self):
        # Without the immediate=True shortcut, enqueue must schedule a pending job (and not
        # execute inline). This confirms the real transaction.on_commit scheduling path.
        self.grant('change', 'view')
        import netbox.jobs as jobs_module
        # Restore the un-patched enqueue for this test only.
        jobs_module.AsyncAPIJob.enqueue = classmethod(self._orig_enqueue)

        payload = [{'id': self.regions[0].pk, 'description': 'queued'}]
        response = self.client.patch(
            '/api/dcim/regions/?background=true', payload, format='json', **self.header
        )
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        job = Job.objects.get(pk=response.data['job']['id'])
        self.assertEqual(job.status, JobStatusChoices.STATUS_PENDING)
        # The write has NOT happened yet (job is only queued).
        self.regions[0].refresh_from_db()
        self.assertNotEqual(self.regions[0].description, 'queued')

    # ------------------------------------------------------------------ error terminal states

    def test_inactive_user_fails_job(self):
        # Models the real timing the worker guards against: the request was accepted (the
        # user was active at enqueue), but the user is deactivated before the worker runs.
        # We drive AsyncAPIJob directly because the HTTP layer would otherwise reject an
        # inactive user's token at authentication time, never reaching the worker.
        self.grant('change', 'view')
        self.user.is_active = False
        self.user.save()

        factory = RequestFactory()
        raw_request = factory.patch('/api/dcim/regions/', data=[], content_type='application/json')
        raw_request.user = self.user
        request_copy = copy_safe_request(raw_request)

        job = Job.objects.create(name='Bulk update regions', user=self.user, job_id=uuid.uuid4())
        AsyncAPIJob.handle(
            job=job,
            viewset_class='dcim.api.views.RegionViewSet',
            action='bulk_update',
            payload=[{'id': self.regions[0].pk, 'description': 'x'}],
            user_pk=self.user.pk,
            request=request_copy,
            scheme='http',
            action_kwargs={'partial': True},
        )
        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_FAILED)
        self.assertIn('active', job.error.lower())
        self.regions[0].refresh_from_db()
        self.assertNotEqual(self.regions[0].description, 'x')

    @tag('regression')  # Ref: #23844
    def test_rejected_request_does_not_recreate_deleted_job(self):
        self.grant('add', 'view')

        factory = RequestFactory()
        raw_request = factory.post('/api/dcim/regions/', data=[], content_type='application/json')
        raw_request.user = self.user
        request_copy = copy_safe_request(raw_request)
        job = Job.objects.create(name='Bulk create regions', user=self.user, job_id=uuid.uuid4())

        # Simulate a concurrent deletion after the request is rejected
        @contextmanager
        def deleting_processor(request):
            yield
            Job.objects.get(pk=job.pk).delete()

        with (
            patch.dict(registry, {'request_processors': [deleting_processor]}),
            patch.object(RegionViewSet, 'background_enabled', False),
            patch.object(job, '_dispatch_termination') as dispatch,
        ):
            AsyncAPIJob.handle(
                job=job,
                viewset_class='dcim.api.views.RegionViewSet',
                action='bulk_create',
                payload=[{'name': 'Region A', 'slug': 'region-a'}],
                user_pk=self.user.pk,
                request=request_copy,
                scheme='http',
            )

        self.assertEqual(job.status, JobStatusChoices.STATUS_FAILED)
        self.assertFalse(Job.objects.filter(pk=job.pk).exists())
        self.assertFalse(Region.objects.filter(slug='region-a').exists())
        dispatch.assert_not_called()

    # ------------------------------------------------------------------ host parsing

    def test_background_disabled_fails_queued_job(self):
        # Models the upgrade window: enqueued while the endpoint still accepted background work.
        self.grant('add', 'view')

        factory = RequestFactory()
        raw_request = factory.post('/api/dcim/regions/', data=[], content_type='application/json')
        raw_request.user = self.user
        request_copy = copy_safe_request(raw_request)

        job = Job.objects.create(name='Bulk create regions', user=self.user, job_id=uuid.uuid4())
        with patch.object(RegionViewSet, 'background_enabled', False):
            AsyncAPIJob.handle(
                job=job,
                viewset_class='dcim.api.views.RegionViewSet',
                action='bulk_create',
                payload=[{'name': 'Region A', 'slug': 'region-a'}],
                user_pk=self.user.pk,
                request=request_copy,
                scheme='http',
            )

        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_FAILED)
        self.assertEqual(job.data['status_code'], status.HTTP_400_BAD_REQUEST)
        self.assertEqual(job.error, 'Background processing is not supported for this endpoint.')
        self.assertFalse(Region.objects.filter(slug='region-a').exists())

    def test_refused_by_request_processor(self):
        self.grant('add', 'view')

        factory = RequestFactory()
        raw_request = factory.post('/api/dcim/regions/', data=[], content_type='application/json')
        raw_request.user = self.user
        request_copy = copy_safe_request(raw_request)

        @contextmanager
        def refusing_processor(request):
            raise AbortRequest('Refused')
            yield

        job = Job.objects.create(name='Bulk create regions', user=self.user, job_id=uuid.uuid4())
        with patch.dict(registry, {'request_processors': [refusing_processor]}):
            AsyncAPIJob.handle(
                job=job,
                viewset_class='dcim.api.views.RegionViewSet',
                action='bulk_create',
                payload=[{'name': 'Region A', 'slug': 'region-a'}],
                user_pk=self.user.pk,
                request=request_copy,
                scheme='http',
            )

        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_FAILED)
        self.assertEqual(job.error, 'Refused')
        self.assertFalse(Region.objects.filter(slug='region-a').exists())

    def test_ipv6_host_builds_correct_request(self):
        # A bracketed IPv6 host:port must round-trip through the request snapshot without being
        # split on its inner colons. copy_safe_request() carries SERVER_NAME/SERVER_PORT/HTTP_HOST
        # verbatim (already separated when the original request was received), so _build_request()
        # needs no host parsing of its own.
        factory = RequestFactory()
        raw_request = factory.patch(
            '/api/dcim/regions/', data=[], content_type='application/json',
            SERVER_NAME='::1', SERVER_PORT='8443', HTTP_HOST='[::1]:8443',
        )
        raw_request.user = self.user
        request_copy = copy_safe_request(raw_request)

        request = AsyncAPIJob._build_request(request_copy, payload=[], scheme='https')
        self.assertEqual(request.get_host(), '[::1]:8443')
        self.assertEqual(request.META['SERVER_NAME'], '::1')
        self.assertEqual(request.META['SERVER_PORT'], '8443')
        self.assertEqual(request.scheme, 'https')

    # ------------------------------------------------------------------ request fidelity

    def test_build_request_carries_headers_and_query_string(self):
        # Request processors (e.g. a plugin selecting the active branch) and the action itself must
        # see the same headers and query parameters as the original request. The background flag is
        # stripped so the action executes synchronously in the worker rather than enqueuing anew.
        factory = RequestFactory()
        raw_request = factory.delete(
            '/api/dcim/regions/?background=true&_branch=abc123&omit=created&include=sites',
            data=[], content_type='application/json',
            HTTP_X_NETBOX_BRANCH='abc123', HTTP_AUTHORIZATION='Bearer secret',
        )
        raw_request.user = self.user
        request_copy = copy_safe_request(raw_request)

        request = AsyncAPIJob._build_request(request_copy, payload=[], scheme='http')
        self.assertEqual(request.headers['X-NetBox-Branch'], 'abc123')
        self.assertNotIn('Authorization', request.headers)
        self.assertEqual(request.GET.get('_branch'), 'abc123')
        self.assertEqual(request.GET.get('omit'), 'created')
        self.assertEqual(request.GET.get('include'), 'sites')
        self.assertNotIn('background', request.GET)

    def test_background_request_processors_see_original_request(self):
        self.grant('delete', 'view')
        seen = []

        @contextmanager
        def recorder(request):
            seen.append((request.headers.get('X-Custom'), request.GET.get('custom')))
            yield

        with patch.dict(registry, {'request_processors': [*registry['request_processors'], recorder]}):
            response = self.client.delete(
                '/api/dcim/regions/?background=true&custom=bar',
                [{'id': self.regions[0].pk}],
                format='json', HTTP_X_CUSTOM='foo', **self.header,
            )
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)

        job = Job.objects.get(pk=response.data['job']['id'])
        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)
        self.assertFalse(Region.objects.filter(pk=self.regions[0].pk).exists())
        # The job runs inline here, so the processors are applied to both the originating request
        # and the worker's reconstructed request.
        self.assertEqual(seen, [('foo', 'bar'), ('foo', 'bar')])

    def test_background_result_honors_query_parameters(self):
        self.grant('change', 'view')
        response = self.client.patch(
            '/api/dcim/regions/?background=true&omit=created',
            [{'id': self.regions[0].pk, 'description': 'omit'}],
            format='json', **self.header,
        )
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)

        job = Job.objects.get(pk=response.data['job']['id'])
        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)
        self.assertIn('description', job.data['data'][0])
        self.assertNotIn('created', job.data['data'][0])

        response = self.client.patch(
            '/api/dcim/regions/?background=true&fields=id&include=description',
            [{'id': self.regions[0].pk, 'description': 'include'}],
            format='json', **self.header,
        )
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)

        job = Job.objects.get(pk=response.data['job']['id'])
        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)
        self.assertEqual(sorted(job.data['data'][0]), ['description', 'id'])

    # ------------------------------------------------------------------ change logging

    def test_background_update_changelog_fidelity(self):
        self.grant('change', 'view')
        payload = [{'id': r.pk, 'description': 'logged'} for r in self.regions]
        response = self.client.patch(
            '/api/dcim/regions/?background=true', payload, format='json', **self.header
        )
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        request_id = response['X-Request-ID']

        changes = ObjectChange.objects.filter(changed_object_type=self._ct())
        self.assertEqual(changes.count(), 3)
        self.assertTrue(all(c.user_id == self.user.pk for c in changes))
        # The original request UUID is propagated to the worker so change records group correctly.
        self.assertTrue(all(str(c.request_id) == request_id for c in changes))
