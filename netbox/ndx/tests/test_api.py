from unittest.mock import MagicMock, patch

from django.contrib.contenttypes.models import ContentType
from django.test import override_settings
from django.urls import reverse
from rest_framework import status

from core.models import Job, ObjectChange, ObjectType
from dcim.models import DeviceType, Manufacturer
from ndx.constants import IMPORT_BACKGROUND_THRESHOLD
from ndx.models import Enrichment, ImportRecord, ManufacturerMapping, Provenance
from users.models import ObjectPermission
from utilities.exceptions import AbortRequest
from utilities.testing import APITestCase, APIViewTestCases, disable_warnings

from .utils import (
    create_import_record,
    create_local_device_type,
    create_tracked_device_type,
    mock_entry,
    mock_error_response,
    mock_manifest_response,
    mock_search_response,
)


class AppTest(APITestCase):

    def test_root(self):
        response = self.client.get(reverse('ndx-api:api-root'), **self.header)
        self.assertEqual(response.status_code, 200)


def create_test_records():
    manufacturer = Manufacturer.objects.create(name='Manufacturer', slug='manufacturer')
    records = [
        create_import_record(
            DeviceType.objects.create(manufacturer=manufacturer, model=f'Model {i}', slug=f'model-{i}'),
            f'acme/model-{i}',
        )
        for i in range(1, 4)
    ]
    for record in records:
        Enrichment.objects.create(import_record=record, nos='Acme OS', has_platform=True)
    return records


class ImportRecordTestCase(
    APIViewTestCases.GetObjectViewTestCase,
    APIViewTestCases.ListObjectsViewTestCase,
    APIViewTestCases.DeleteObjectViewTestCase,
    APIViewTestCases.GraphQLTestCase,
):
    model = ImportRecord
    brief_fields = ['display', 'id', 'ndx_id', 'object_id', 'object_type', 'status', 'url']

    @classmethod
    def setUpTestData(cls):
        create_test_records()

    def test_create_not_allowed(self):
        self.user.is_superuser = True
        self.user.save()
        list_url = reverse('ndx-api:importrecord-list')

        self.assertHttpStatus(
            self.client.post(list_url, {'ndx_id': 'acme/new'}, format='json', **self.header),
            status.HTTP_405_METHOD_NOT_ALLOWED,
        )

    def test_update_read_only_fields(self):
        self.user.is_superuser = True
        self.user.save()
        record = ImportRecord.objects.first()
        detail_url = reverse('ndx-api:importrecord-detail', kwargs={'pk': record.pk})

        response = self.client.patch(detail_url, {'ndx_id': 'acme/changed'}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        record.refresh_from_db()
        self.assertNotEqual(record.ndx_id, 'acme/changed')


class ManufacturerMappingTestCase(APIViewTestCases.APIViewTestCase):
    model = ManufacturerMapping
    brief_fields = ['display', 'id', 'name', 'url']
    user_permissions = ('dcim.view_manufacturer',)

    @classmethod
    def setUpTestData(cls):
        manufacturers = (
            Manufacturer(name='Manufacturer 1', slug='manufacturer-1'),
            Manufacturer(name='Manufacturer 2', slug='manufacturer-2'),
        )
        Manufacturer.objects.bulk_create(manufacturers)
        ManufacturerMapping.objects.bulk_create((
            ManufacturerMapping(name='Mapping 1', manufacturer=manufacturers[0]),
            ManufacturerMapping(name='Mapping 2', manufacturer=manufacturers[0]),
            ManufacturerMapping(name='Mapping 3', manufacturer=manufacturers[0]),
        ))
        cls.create_data = [
            {'name': 'Mapping 4', 'manufacturer': manufacturers[0].pk},
            {'name': 'Mapping 5', 'manufacturer': manufacturers[1].pk},
            {'name': 'Mapping 6', 'manufacturer': manufacturers[1].pk},
        ]
        cls.bulk_update_data = {
            'manufacturer': manufacturers[1].pk,
        }

    def test_duplicate_name(self):
        self.add_permissions('ndx.add_manufacturermapping', 'dcim.view_manufacturer')
        data = {**self.create_data[0], 'name': 'mapping 1'}
        response = self.client.post(self._get_list_url(), data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertIn('already exists', str(response.data))


class ImportRecordPinnedFieldsTestCase(APITestCase):
    model = ImportRecord

    def setUp(self):
        super().setUp()
        self.device_type, self.record = create_tracked_device_type()
        self.url = reverse('ndx-api:importrecord-detail', kwargs={'pk': self.record.pk})

    def patch(self, data, **kwargs):
        return self.client.patch(self.url, data, format='json', **kwargs, **self.header)

    def test_without_permission(self):
        with disable_warnings('django.request'):
            self.assertHttpStatus(self.patch({'pinned_fields': ['u_height']}), status.HTTP_403_FORBIDDEN)
        self.add_permissions('ndx.view_importrecord')
        with disable_warnings('django.request'):
            self.assertHttpStatus(self.patch({'pinned_fields': ['u_height']}), status.HTTP_403_FORBIDDEN)

    def test_pin_and_unpin(self):
        self.add_permissions('ndx.view_importrecord', 'ndx.change_importrecord')
        self.assertEqual(self.record.conflicts, ['u_height'])

        # Pinning a field resolves its conflict
        response = self.patch({'pinned_fields': ['u_height']})
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(response.data['pinned_fields'], ['u_height'])
        self.assertEqual(response.data['conflicts'], [])
        self.record.refresh_from_db()
        self.assertEqual((self.record.pinned_fields, self.record.conflicts), (['u_height'], []))

        # Unpinning it restores the conflict
        response = self.patch({'pinned_fields': []})
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(response.data['conflicts'], ['u_height'])
        self.record.refresh_from_db()
        self.assertEqual((self.record.pinned_fields, self.record.conflicts), ([], ['u_height']))

    def test_pinned_fields_sorted_and_deduplicated(self):
        self.add_permissions('ndx.view_importrecord', 'ndx.change_importrecord')
        response = self.patch({'pinned_fields': ['u_height', 'airflow', 'u_height']})
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(response.data['pinned_fields'], ['airflow', 'u_height'])

    def test_pin_model(self):
        self.add_permissions('ndx.view_importrecord', 'ndx.change_importrecord')
        response = self.patch({'pinned_fields': ['model']})
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(response.data['pinned_fields'], ['model'])

    def test_retain_pin_without_catalog_value(self):
        # A field may remain pinned after the catalog has stopped supplying its value
        self.add_permissions('ndx.view_importrecord', 'ndx.change_importrecord')
        self.record.pinned_fields = ['end_of_life']
        self.record.save()
        response = self.patch({'pinned_fields': ['end_of_life', 'u_height']})
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(response.data['pinned_fields'], ['end_of_life', 'u_height'])

    def test_invalid_field(self):
        self.add_permissions('ndx.view_importrecord', 'ndx.change_importrecord')
        # Only fields for which catalog values have been imported (or the model name) may be pinned
        for fields in (['bogus'], ['u_height', 'bogus'], ['slug']):
            with self.subTest(fields=fields):
                response = self.patch({'pinned_fields': fields})
                self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
                self.assertIn('pinned_fields', response.data)
        self.record.refresh_from_db()
        self.assertEqual(self.record.pinned_fields, [])

    def test_invalid_type(self):
        self.add_permissions('ndx.view_importrecord', 'ndx.change_importrecord')
        self.assertHttpStatus(self.patch({'pinned_fields': 'u_height'}), status.HTTP_400_BAD_REQUEST)
        self.assertHttpStatus(self.patch({'pinned_fields': [1]}), status.HTTP_400_BAD_REQUEST)

    def test_put(self):
        self.add_permissions('ndx.view_importrecord', 'ndx.change_importrecord')
        response = self.client.put(self.url, {'pinned_fields': ['airflow']}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.record.refresh_from_db()
        self.assertEqual(self.record.pinned_fields, ['airflow'])
        self.assertEqual(self.record.ndx_id, 'cisco/model-1')

    def test_changelog(self):
        self.add_permissions('ndx.view_importrecord', 'ndx.change_importrecord')
        self.patch({'pinned_fields': ['u_height']})
        change = ObjectChange.objects.get(
            changed_object_type=ContentType.objects.get_for_model(ImportRecord), changed_object_id=self.record.pk
        )
        self.assertEqual(change.action, 'update')
        self.assertIn('u_height', change.postchange_data['pinned_fields'])
        self.assertNotIn('u_height', change.prechange_data['pinned_fields'])

    def test_object_permission_constraints(self):
        _, other = create_tracked_device_type('Model 2', 'cisco/model-2')
        obj_perm = ObjectPermission.objects.create(
            name='Change', actions=['view', 'change'], constraints={'ndx_id': 'cisco/model-2'}
        )
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(ImportRecord))

        self.assertHttpStatus(self.patch({'pinned_fields': ['u_height']}), status.HTTP_404_NOT_FOUND)
        url = reverse('ndx-api:importrecord-detail', kwargs={'pk': other.pk})
        response = self.client.patch(url, {'pinned_fields': ['u_height']}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)


class ApplyCatalogValuesTestCase(APITestCase):

    def setUp(self):
        super().setUp()
        self.device_type, self.record = create_tracked_device_type(pinned_fields=['u_height'])
        self.url = reverse('ndx-api:importrecord-apply-catalog-values', kwargs={'pk': self.record.pk})
        self.add_permissions(
            'ndx.view_importrecord', 'ndx.change_importrecord', 'dcim.view_devicetype', 'dcim.change_devicetype'
        )

    def post(self, data=None):
        return self.client.post(self.url, data or {}, format='json', **self.header)

    def test_invalid_id(self):
        url = self.url.replace(f'/{self.record.pk}/', '/invalid/')
        with disable_warnings('django.request'):
            self.assertHttpStatus(
                self.client.post(url, {}, format='json', **self.header), status.HTTP_404_NOT_FOUND
            )

    def test_apply_fields(self):
        response = self.post({'fields': ['u_height']})
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(response.data['pinned_fields'], [])
        self.assertEqual(response.data['conflicts'], [])

        # The catalog's value is written and the field is unpinned
        self.device_type.refresh_from_db()
        self.assertEqual(self.device_type.u_height, 2)
        self.record.refresh_from_db()
        self.assertEqual((self.record.pinned_fields, self.record.conflicts), ([], []))
        self.assertTrue(ObjectChange.objects.filter(
            changed_object_type=ContentType.objects.get_for_model(DeviceType),
            changed_object_id=self.device_type.pk,
            action='update',
        ).exists())

    def test_apply_all_differing_fields(self):
        DeviceType.objects.filter(pk=self.device_type.pk).update(airflow='rear-to-front')
        response = self.post()
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.device_type.refresh_from_db()
        self.assertEqual((self.device_type.u_height, self.device_type.airflow), (2, 'front-to-rear'))
        # Fields which equal the catalog are unchanged
        self.assertEqual(self.device_type.comments, 'Local comments')

    def test_apply_equal_field_unpins_only(self):
        # A field which already equals the catalog's value may be unpinned without permission to change the object
        self.record.pinned_fields = ['airflow']
        self.record.save()
        self.remove_permissions('dcim.change_devicetype')
        response = self.post({'fields': ['airflow']})
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.record.refresh_from_db()
        self.assertEqual(self.record.pinned_fields, [])

    def test_unknown_field(self):
        response = self.post({'fields': ['u_height', 'bogus']})
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertIn('bogus', str(response.data['fields']))
        # The model name is not a managed field
        self.assertHttpStatus(self.post({'fields': ['model']}), status.HTTP_400_BAD_REQUEST)
        self.device_type.refresh_from_db()
        self.assertEqual(self.device_type.u_height, 1)

    def test_unknown_parameter(self):
        # A misspelled parameter isn't mistaken for a request to apply all fields
        response = self.post({'field': ['comments']})
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data['field'], ['Unknown parameter.'])
        self.device_type.refresh_from_db()
        self.assertEqual(self.device_type.u_height, 1)
        self.record.refresh_from_db()
        self.assertEqual(self.record.pinned_fields, ['u_height'])

    def test_requires_change_permission_on_record(self):
        self.remove_permissions('ndx.change_importrecord')
        with disable_warnings('django.request'):
            self.assertHttpStatus(self.post({'fields': ['u_height']}), status.HTTP_403_FORBIDDEN)
        self.device_type.refresh_from_db()
        self.assertEqual(self.device_type.u_height, 1)

    def test_requires_change_permission_on_type(self):
        self.remove_permissions('dcim.change_devicetype')
        with disable_warnings('django.request'):
            self.assertHttpStatus(self.post({'fields': ['u_height']}), status.HTTP_403_FORBIDDEN)
        self.device_type.refresh_from_db()
        self.assertEqual(self.device_type.u_height, 1)
        self.record.refresh_from_db()
        self.assertEqual(self.record.pinned_fields, ['u_height'])

    def test_object_permission_constraints(self):
        # An object-level constraint on the type prevents the change from being saved
        self.remove_permissions('dcim.change_devicetype')
        obj_perm = ObjectPermission.objects.create(
            name='Change', actions=['change'], constraints={'model': 'Other model'}
        )
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(DeviceType))
        with disable_warnings('django.request'):
            self.assertHttpStatus(self.post({'fields': ['u_height']}), status.HTTP_403_FORBIDDEN)
        self.device_type.refresh_from_db()
        self.assertEqual(self.device_type.u_height, 1)

        # An object-level constraint on the record hides it
        self.remove_permissions('ndx.change_importrecord')
        obj_perm = ObjectPermission.objects.create(name='Change', actions=['change'], constraints={'ndx_id': 'x/y'})
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(ImportRecord))
        self.assertHttpStatus(self.post({'fields': ['u_height']}), status.HTTP_404_NOT_FOUND)

    def test_invalid_catalog_value(self):
        self.record.catalog_values = {**self.record.catalog_values, 'u_height': 'tall'}
        self.record.save()
        response = self.post({'fields': ['u_height']})
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.record.refresh_from_db()
        self.assertEqual(self.record.pinned_fields, ['u_height'])

    def test_object_not_viewable(self):
        self.remove_permissions('dcim.view_devicetype')
        response = self.post({'fields': ['u_height']})
        self.assertHttpStatus(response, status.HTTP_403_FORBIDDEN)
        self.assertNotIn(self.device_type.model, str(response.data))

    def test_aborted(self):
        with patch('ndx.api.views.apply_catalog_values', side_effect=AbortRequest('Aborted by a signal receiver')):
            response = self.post({'fields': ['u_height']})
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data['detail'], 'Aborted by a signal receiver')

    def test_object_missing(self):
        record = create_import_record(DeviceType(pk=999999), 'cisco/orphan')
        url = reverse('ndx-api:importrecord-apply-catalog-values', kwargs={'pk': record.pk})
        response = self.client.post(url, {}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_409_CONFLICT)

    def test_read_only_token(self):
        self.token.write_enabled = False
        self.token.save()
        with disable_warnings('django.request'):
            self.assertHttpStatus(self.post({'fields': ['u_height']}), status.HTTP_403_FORBIDDEN)


class EnrichmentTestCase(APIViewTestCases.GraphQLTestCase):
    """
    Enrichment data is subject to the permissions of its import record.
    """
    model = Enrichment
    graphql_permission_model = ImportRecord

    @classmethod
    def setUpTestData(cls):
        records = create_test_records()
        Provenance.objects.create(
            enrichment=records[0].enrichment, field='lifecycle.ga_date', source='https://example.com/'
        )

    def add_import_record_permission(self, constraints=None):
        permission = ObjectPermission.objects.create(name='View', actions=['view'], constraints=constraints)
        permission.users.add(self.user)
        permission.object_types.add(ObjectType.objects.get_for_model(ImportRecord))

    def test_get_object(self):
        record1, record2 = ImportRecord.objects.all()[:2]
        url = reverse('ndx-api:enrichment-detail', kwargs={'pk': record1.enrichment.pk})
        with disable_warnings('django.request'):
            self.assertHttpStatus(self.client.get(url, **self.header), status.HTTP_403_FORBIDDEN)

        self.add_import_record_permission(constraints={'pk': record1.pk})
        response = self.client.get(url, **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(response.data['provenance'][0]['field'], 'lifecycle.ga_date')

        url = reverse('ndx-api:enrichment-detail', kwargs={'pk': record2.enrichment.pk})
        self.assertHttpStatus(self.client.get(url, **self.header), status.HTTP_404_NOT_FOUND)

    def test_list_objects(self):
        url = reverse('ndx-api:enrichment-list')
        with disable_warnings('django.request'):
            self.assertHttpStatus(self.client.get(url, **self.header), status.HTTP_403_FORBIDDEN)

        record = ImportRecord.objects.first()
        self.add_import_record_permission(constraints={'pk': record.pk})
        response = self.client.get(url, **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual([item['id'] for item in response.data['results']], [record.enrichment.pk])

    @override_settings(LOGIN_REQUIRED=True)
    def test_graphql_nested_provenance(self):
        record = ImportRecord.objects.first()
        query = (
            f'{{ ndx_import_record(id: {record.pk}) {{ enrichment {{ nos provenance {{ field }} }} }} }}'
        )
        self.add_import_record_permission()
        response = self.client.post(reverse('graphql'), data={'query': query}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = response.json()
        self.assertNotIn('errors', data)
        enrichment = data['data']['ndx_import_record']['enrichment']
        self.assertEqual(enrichment['nos'], 'Acme OS')
        self.assertEqual(enrichment['provenance'], [{'field': 'lifecycle.ga_date'}])


@override_settings(NDX_API_TOKEN='token', ISOLATED_DEPLOYMENT=False)
class CatalogTestCase(APITestCase):

    def setUp(self):
        super().setUp()
        self.add_permissions('ndx.view_importrecord')
        self.mock_client = MagicMock()
        patcher = patch('ndx.api.views.get_client', return_value=self.mock_client)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_list(self):
        entries = [dict(mock_entry(slug=f'model-{i}', model=f'Model {i}')) for i in range(1, 3)]
        self.mock_client.search.return_value = mock_search_response(entries, total=120)

        url = reverse('ndx-api:catalog-list')
        response = self.client.get(f'{url}?q=model&vendor=cisco&type=device-type&limit=2&offset=2', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(response.data['count'], 120)
        self.assertIn('offset=4', response.data['next'])
        self.assertNotIn('offset', response.data['previous'])
        self.assertEqual(len(response.data['results']), 2)
        self.assertEqual(response.data['results'][0]['ndx_id'], 'cisco/model-1')
        self.assertIsNone(response.data['results'][0]['import_record_id'])
        self.mock_client.search.assert_called_once_with(
            q='model', vendor='cisco', entry_type='device-type', offset=2, limit=2,
        )

    def test_list_brief(self):
        self.mock_client.search.return_value = mock_search_response([dict(mock_entry())])
        response = self.client.get(f"{reverse('ndx-api:catalog-list')}?brief=true", **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(
            sorted(response.data['results'][0]),
            ['manufacturer', 'model', 'ndx_id', 'part_number', 'slug', 'type', 'vendor_slug'],
        )

    def test_list_limit_capped(self):
        self.mock_client.search.return_value = mock_search_response()
        self.client.get(f"{reverse('ndx-api:catalog-list')}?limit=5000", **self.header)
        self.assertEqual(self.mock_client.search.call_args.kwargs['limit'], 200)

    def test_list_error(self):
        self.mock_client.search.return_value = mock_error_response(429)
        response = self.client.get(reverse('ndx-api:catalog-list'), **self.header)
        self.assertHttpStatus(response, status.HTTP_429_TOO_MANY_REQUESTS)

        self.mock_client.search.return_value = mock_error_response(401)
        response = self.client.get(reverse('ndx-api:catalog-list'), **self.header)
        self.assertHttpStatus(response, status.HTTP_503_SERVICE_UNAVAILABLE)

    def test_retrieve(self):
        self.mock_client.get_entry.return_value = mock_entry()
        url = reverse('ndx-api:catalog-detail', kwargs={'ndx_id': 'cisco/catalyst-9300'})
        response = self.client.get(url, **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(response.data['model'], 'Catalyst 9300')
        self.assertIn('dtl', response.data)
        self.mock_client.get_entry.assert_called_once_with('cisco', 'catalyst-9300')

    def test_retrieve_not_found(self):
        self.mock_client.get_entry.return_value = mock_error_response(404)
        url = reverse('ndx-api:catalog-detail', kwargs={'ndx_id': 'cisco/missing'})
        self.assertHttpStatus(self.client.get(url, **self.header), status.HTTP_404_NOT_FOUND)

    @patch('ndx.importers.workflow.get_client')
    def test_import(self, importer_get_client):
        self.user.is_superuser = True
        self.user.save()
        importer_get_client.return_value = self.mock_client
        self.mock_client.get_manifest.return_value = mock_manifest_response({'cisco': 'abc123'})
        self.mock_client.get_entry.return_value = mock_entry()
        self.mock_client.get_image.return_value = None

        url = reverse('ndx-api:catalog-run-import')
        response = self.client.post(url, {'ndx_ids': ['cisco/catalyst-9300']}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(response.data[0]['status'], 'created')
        self.assertEqual(response.data[0]['object_type'], 'dcim.devicetype')
        self.assertTrue(ImportRecord.objects.filter(ndx_id='cisco/catalyst-9300').exists())

    def test_import_manifest_unavailable(self):
        self.add_permissions('dcim.add_devicetype')
        self.mock_client.get_manifest.return_value = mock_error_response(401)
        url = reverse('ndx-api:catalog-run-import')
        response = self.client.post(url, {'ndx_ids': ['cisco/catalyst-9300']}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_503_SERVICE_UNAVAILABLE)
        self.assertIn('HTTP 401', response.data['detail'])
        self.mock_client.get_entry.assert_not_called()

    @patch('ndx.api.views.ImportJob.enqueue')
    def test_import_permission_denied(self, enqueue):
        self.mock_client.get_manifest.return_value = mock_manifest_response({'cisco': 'abc123'})
        self.mock_client.get_entry.return_value = mock_entry()
        url = reverse('ndx-api:catalog-run-import')

        # A user who may not import any type of object is rejected, including for a background import
        for query in ('', '?background=true'):
            response = self.client.post(
                f'{url}{query}', {'ndx_ids': ['cisco/catalyst-9300']}, format='json', **self.header
            )
            self.assertHttpStatus(response, status.HTTP_403_FORBIDDEN)
        enqueue.assert_not_called()
        self.mock_client.get_entry.assert_not_called()

        # Permission for each entry's type is checked as it is imported
        self.add_permissions('dcim.add_moduletype')
        response = self.client.post(url, {'ndx_ids': ['cisco/catalyst-9300']}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(response.data[0]['status'], 'failed')
        self.assertFalse(DeviceType.objects.exists())

    @patch('ndx.api.views.ImportJob.enqueue')
    def test_import_background(self, enqueue):
        self.add_permissions('dcim.add_devicetype')
        enqueue.return_value = Job.objects.create(
            name='NDX Import', user=self.user, job_id='11111111-1111-1111-1111-111111111111'
        )
        url = reverse('ndx-api:catalog-run-import')
        response = self.client.post(
            f'{url}?background=true', {'ndx_ids': ['cisco/a', 'cisco/b']}, format='json', **self.header
        )
        self.assertHttpStatus(response, status.HTTP_202_ACCEPTED)
        self.assertEqual(enqueue.call_args.kwargs['ndx_ids'], ['cisco/a', 'cisco/b'])
        self.assertEqual(response.data['name'], 'NDX Import')

    @patch('ndx.api.views.ImportJob.enqueue')
    def test_import_over_threshold(self, enqueue):
        self.add_permissions('dcim.add_devicetype')
        enqueue.return_value = Job.objects.create(
            name='NDX Import', user=self.user, job_id='44444444-4444-4444-4444-444444444444'
        )
        ndx_ids = [f'cisco/model-{i}' for i in range(IMPORT_BACKGROUND_THRESHOLD + 1)]
        response = self.client.post(
            reverse('ndx-api:catalog-run-import'), {'ndx_ids': ndx_ids}, format='json', **self.header
        )
        self.assertHttpStatus(response, status.HTTP_202_ACCEPTED)
        self.assertEqual(enqueue.call_args.kwargs['ndx_ids'], ndx_ids)
        self.mock_client.get_entry.assert_not_called()

    def test_import_invalid_request(self):
        self.add_permissions('dcim.add_devicetype')
        url = reverse('ndx-api:catalog-run-import')
        response = self.client.post(url, {'ndx_ids': []}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        response = self.client.post(url, {'ndx_ids': ['cisco/a'], 'target': 1}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data['target'], ['Unknown parameter.'])

    @patch('ndx.api.views.ImportJob.enqueue')
    @patch('ndx.importers.workflow.get_client')
    def test_import_target_and_choices(self, importer_get_client, enqueue):
        self.user.is_superuser = True
        self.user.save()
        importer_get_client.return_value = self.mock_client
        self.mock_client.get_manifest.return_value = mock_manifest_response({'cisco': 'abc123'})
        self.mock_client.get_entry.return_value = mock_entry()
        self.mock_client.get_image.return_value = None
        device_type = create_local_device_type(u_height=2, airflow='rear-to-front')

        # The choices keep the local height and use the catalog's airflow (a target is never processed in the
        # background)
        url = f"{reverse('ndx-api:catalog-run-import')}?background=true"
        data = {
            'ndx_ids': ['cisco/catalyst-9300'],
            'target_id': device_type.pk,
            'choices': {'u_height': 'local', 'airflow': 'catalog'},
        }
        response = self.client.post(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        enqueue.assert_not_called()
        self.assertEqual(response.data[0]['status'], 'updated')
        self.assertEqual(response.data[0]['object_id'], device_type.pk)
        self.assertEqual(response.data[0]['match_method'], 'manual')
        self.assertEqual(response.data[0]['conflicts'], [])
        device_type.refresh_from_db()
        self.assertEqual((device_type.u_height, device_type.airflow), (2, 'front-to-rear'))
        # The target's name is retained
        self.assertEqual(device_type.model, 'Local Model')
        record = ImportRecord.objects.get(ndx_id='cisco/catalyst-9300')
        self.assertEqual((record.object_id, record.match_method), (device_type.pk, 'manual'))
        self.assertEqual(record.pinned_fields, ['u_height'])

    @patch('ndx.importers.workflow.get_client')
    def test_import_target_without_choices(self, importer_get_client):
        self.user.is_superuser = True
        self.user.save()
        importer_get_client.return_value = self.mock_client
        self.mock_client.get_manifest.return_value = mock_manifest_response({'cisco': 'abc123'})
        self.mock_client.get_entry.return_value = mock_entry()
        self.mock_client.get_image.return_value = None
        device_type = create_local_device_type(u_height=2)

        url = reverse('ndx-api:catalog-run-import')
        response = self.client.post(
            url, {'ndx_ids': ['cisco/catalyst-9300'], 'target_id': device_type.pk}, format='json', **self.header
        )
        self.assertHttpStatus(response, status.HTTP_200_OK)
        # Local values which differ are kept, and reported as conflicts
        self.assertEqual(response.data[0]['conflicts'], ['u_height'])
        device_type.refresh_from_db()
        self.assertEqual(device_type.u_height, 2)

    @patch('ndx.importers.workflow.get_client')
    def test_import_target_tracked_by_another_entry(self, importer_get_client):
        self.user.is_superuser = True
        self.user.save()
        importer_get_client.return_value = self.mock_client
        self.mock_client.get_manifest.return_value = mock_manifest_response({'cisco': 'abc123'})
        self.mock_client.get_entry.return_value = mock_entry()
        device_type = create_local_device_type()
        create_import_record(device_type, 'cisco/other')

        response = self.client.post(
            reverse('ndx-api:catalog-run-import'),
            {'ndx_ids': ['cisco/catalyst-9300'], 'target_id': device_type.pk},
            format='json',
            **self.header
        )
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(response.data[0]['status'], 'skipped')
        self.assertIn('already tracked by catalog entry cisco/other', response.data[0]['message'])
        self.assertFalse(ImportRecord.objects.filter(ndx_id='cisco/catalyst-9300').exists())

    def test_import_target_not_found(self):
        self.mock_client.get_entry.return_value = mock_entry()
        device_type = create_local_device_type()
        obj_perm = ObjectPermission.objects.create(
            name='Change', actions=['add', 'change'], constraints={'model': 'Other'}
        )
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(DeviceType))
        url = reverse('ndx-api:catalog-run-import')

        # A target which the user may not change is indistinguishable from one which doesn't exist
        responses = [
            self.client.post(url, {'ndx_ids': ['cisco/catalyst-9300'], 'target_id': pk}, format='json', **self.header)
            for pk in (999999, device_type.pk)
        ]
        for response in responses:
            self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
            self.assertEqual(response.data['target_id'][0], 'Object not found.')
        self.mock_client.get_manifest.assert_not_called()

    def test_import_unknown_choices(self):
        self.add_permissions('dcim.add_devicetype')
        self.mock_client.get_entry.return_value = mock_entry()
        url = reverse('ndx-api:catalog-run-import')

        # Only fields which the catalog manages may be chosen (not the model name or slug, or fields it doesn't set)
        for field in ('bogus', 'model', 'slug', 'description'):
            with self.subTest(field=field):
                response = self.client.post(
                    url, {'ndx_ids': ['cisco/catalyst-9300'], 'choices': {field: 'local'}}, format='json', **self.header
                )
                self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
                self.assertIn(field, str(response.data['choices']))
        self.mock_client.get_manifest.assert_not_called()

    @patch('ndx.importers.workflow.get_client')
    def test_import_choice_for_dropped_field(self, importer_get_client):
        # A choice reported by the match endpoint is accepted even if the catalog no longer supplies the field
        self.user.is_superuser = True
        self.user.save()
        importer_get_client.return_value = self.mock_client
        self.mock_client.get_manifest.return_value = mock_manifest_response({'cisco': 'abc123'})
        self.mock_client.get_image.return_value = None
        self.mock_client.get_entry.return_value = entry = mock_entry()
        entry['dtl'].pop('comments', None)
        device_type = create_local_device_type(comments='Local')
        create_import_record(
            device_type, 'cisco/catalyst-9300', catalog_values={'comments': 'From NDX'}, conflicts=['comments']
        )

        url = reverse('ndx-api:catalog-match', kwargs={'ndx_id': 'cisco/catalyst-9300'})
        response = self.client.get(url, **self.header)
        self.assertIn('comments', [field['name'] for field in response.data['fields'] if field['differs']])
        response = self.client.post(
            reverse('ndx-api:catalog-run-import'),
            {'ndx_ids': ['cisco/catalyst-9300'], 'choices': {'comments': 'local'}},
            format='json',
            **self.header
        )
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(response.data[0]['status'], 'updated')
        self.assertIn('comments', ImportRecord.objects.get().pinned_fields)
        device_type.refresh_from_db()
        self.assertEqual(device_type.comments, 'Local')

    def test_import_invalid_choice(self):
        self.add_permissions('dcim.add_devicetype')
        response = self.client.post(
            reverse('ndx-api:catalog-run-import'),
            {'ndx_ids': ['cisco/catalyst-9300'], 'choices': {'u_height': 'maybe'}},
            format='json',
            **self.header
        )
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertIn('choices', response.data)

    def test_import_target_and_choices_require_single_entry(self):
        self.add_permissions('dcim.add_devicetype')
        device_type = create_local_device_type()
        url = reverse('ndx-api:catalog-run-import')
        for extra in ({'target_id': device_type.pk}, {'choices': {'u_height': 'local'}}):
            with self.subTest(extra=extra):
                data = {'ndx_ids': ['cisco/a', 'cisco/b'], **extra}
                response = self.client.post(url, data, format='json', **self.header)
                self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
                self.assertIn('only for a single entry', str(response.data))
        self.mock_client.get_entry.assert_not_called()

    def test_import_target_entry_errors(self):
        self.add_permissions('dcim.add_devicetype')
        url = reverse('ndx-api:catalog-run-import')
        data = {'ndx_ids': ['cisco/catalyst-9300'], 'target_id': 1}

        self.mock_client.get_entry.return_value = mock_error_response(404)
        self.assertHttpStatus(self.client.post(url, data, format='json', **self.header), status.HTTP_404_NOT_FOUND)

        self.mock_client.get_entry.return_value = mock_entry(entry_type='unsupported')
        response = self.client.post(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertIn('cannot be imported', response.data['detail'])

    def get_match(self, ndx_id='cisco/catalyst-9300', **params):
        url = reverse('ndx-api:catalog-match', kwargs={'ndx_id': ndx_id})
        return self.client.get(url, params, **self.header)

    def test_match_retired(self):
        self.mock_client.get_entry.return_value = mock_entry(superseded_by='v2', dtl={})
        response = self.get_match()
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(response.data['outcome'], 'retired')
        self.assertEqual(response.data['superseded_by'], ['cisco/v2'])
        self.assertEqual(response.data['fields'], [])

    def test_match_create(self):
        self.add_permissions('dcim.view_devicetype')
        self.mock_client.get_entry.return_value = mock_entry()

        response = self.get_match()
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(response.data['ndx_id'], 'cisco/catalyst-9300')
        self.assertEqual(response.data['outcome'], 'create')
        self.assertEqual(response.data['object_type'], 'dcim.devicetype')
        self.assertIsNone(response.data['object'])
        self.assertIsNone(response.data['match_method'])
        self.assertEqual(response.data['candidates'], [])
        self.assertTrue(response.data['owned'])
        self.assertEqual(response.data['fields'], [])
        # Nothing is created
        self.assertFalse(DeviceType.objects.exists())
        self.assertFalse(Manufacturer.objects.exists())
        self.mock_client.get_entry.assert_called_once_with('cisco', 'catalyst-9300')

    def test_match_update(self):
        self.add_permissions('dcim.view_devicetype')
        self.mock_client.get_entry.return_value = mock_entry()
        device_type = create_local_device_type(model='Catalyst 9300', slug='local', u_height=2)

        response = self.get_match()
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(response.data['outcome'], 'update')
        self.assertEqual(response.data['match_method'], 'exact')
        self.assertEqual(response.data['object']['id'], device_type.pk)
        self.assertEqual(response.data['object']['display'], 'Catalyst 9300')
        self.assertTrue(response.data['object']['url'].endswith(device_type.get_absolute_url()))
        # An existing object is not owned by the catalog until the entry is imported to it
        self.assertFalse(response.data['owned'])
        self.assertEqual(response.data['usage'], 0)
        fields = {field['name']: field for field in response.data['fields']}
        self.assertEqual(fields['u_height']['status'], 'changed')
        self.assertTrue(fields['u_height']['differs'])
        self.assertFalse(fields['u_height']['write'])
        self.assertEqual(fields['airflow']['status'], 'empty')
        self.assertTrue(fields['airflow']['write'])
        self.assertEqual(fields['is_full_depth']['status'], 'same')
        self.assertIn('components', response.data)
        self.assertFalse(ImportRecord.objects.exists())

    def test_match_tracked_entry(self):
        self.add_permissions('dcim.view_devicetype')
        self.mock_client.get_entry.return_value = mock_entry()
        device_type = create_local_device_type(model='Renamed', slug='renamed')
        create_import_record(device_type, 'cisco/catalyst-9300', catalog_values={'u_height': 1})

        response = self.get_match()
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(response.data['outcome'], 'update')
        self.assertEqual(response.data['object']['id'], device_type.pk)
        self.assertEqual(response.data['match_method'], 'created')
        self.assertTrue(response.data['owned'])

    def test_match_ambiguous(self):
        self.add_permissions('dcim.view_devicetype')
        self.mock_client.get_entry.return_value = mock_entry()
        candidates = [
            create_local_device_type(model=f'Local {i}', slug=f'local-{i}', part_number='C9300-24T') for i in (1, 2)
        ]

        response = self.get_match()
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(response.data['outcome'], 'ambiguous')
        self.assertIsNone(response.data['object'])
        self.assertEqual(response.data['match_method'], 'part_number')
        self.assertEqual({item['id'] for item in response.data['candidates']}, {dt.pk for dt in candidates})

    def test_match_blocked(self):
        self.add_permissions('dcim.view_devicetype')
        self.mock_client.get_entry.return_value = mock_entry()
        device_type = create_local_device_type(model='Catalyst 9300', slug='local')
        create_import_record(device_type, 'cisco/other')

        response = self.get_match()
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(response.data['outcome'], 'blocked')
        self.assertIn('cisco/other', response.data['detail'])
        self.assertIsNone(response.data['object'])

    def test_match_target(self):
        self.add_permissions('dcim.view_devicetype')
        self.mock_client.get_entry.return_value = mock_entry()
        device_type = create_local_device_type(model='Local', slug='local')

        response = self.get_match(target_id=device_type.pk)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(response.data['outcome'], 'update')
        self.assertEqual(response.data['match_method'], 'manual')
        self.assertEqual(response.data['object']['id'], device_type.pk)

        # An object tracked by another entry blocks the match
        create_import_record(device_type, 'cisco/other')
        response = self.get_match(target_id=device_type.pk)
        self.assertEqual(response.data['outcome'], 'blocked')
        self.assertIn('cisco/other', response.data['detail'])

    def test_match_target_invalid(self):
        self.add_permissions('dcim.view_devicetype')
        self.mock_client.get_entry.return_value = mock_entry()
        create_local_device_type()

        response = self.get_match(target_id='abc')
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertIn('target_id', response.data)
        response = self.get_match(target_id=999999)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data['target_id'][0], 'Object not found.')

    def test_match_target_not_viewable(self):
        self.mock_client.get_entry.return_value = mock_entry()
        device_type = create_local_device_type(model='Secret', slug='secret')

        # An object which the user may not view is indistinguishable from one which doesn't exist
        missing = self.get_match(target_id=999999)
        response = self.get_match(target_id=device_type.pk)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data, missing.data)

        obj_perm = ObjectPermission.objects.create(name='View', actions=['view'], constraints={'model': 'Other'})
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(DeviceType))
        response = self.get_match(target_id=device_type.pk)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data, missing.data)

    def test_match_hidden_object_not_disclosed(self):
        self.mock_client.get_entry.return_value = mock_entry()
        device_type = create_local_device_type(model='Secret', slug='secret', part_number='C9300-24T', u_height=2)
        create_import_record(device_type, 'cisco/catalyst-9300')

        # Without permission to view device types, the object's details are omitted
        for permission in (None, {'model': 'Other'}):
            with self.subTest(constraints=permission):
                if permission:
                    obj_perm = ObjectPermission.objects.create(name='View', actions=['view'], constraints=permission)
                    obj_perm.users.add(self.user)
                    obj_perm.object_types.add(ObjectType.objects.get_for_model(DeviceType))
                response = self.get_match()
                self.assertHttpStatus(response, status.HTTP_200_OK)
                self.assertEqual(response.data['outcome'], 'update')
                self.assertIsNone(response.data['object'])
                self.assertEqual(response.data['fields'], [])
                self.assertEqual(response.data['components'], [])
                self.assertEqual(response.data['usage'], 0)
                self.assertNotIn('Secret', response.content.decode())

    def test_match_hidden_candidates_not_disclosed(self):
        self.mock_client.get_entry.return_value = mock_entry()
        visible = create_local_device_type(model='Visible', slug='visible', part_number='C9300-24T')
        create_local_device_type(model='Secret', slug='secret', part_number='C9300-24T')
        obj_perm = ObjectPermission.objects.create(name='View', actions=['view'], constraints={'model': 'Visible'})
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(DeviceType))

        response = self.get_match()
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(response.data['outcome'], 'ambiguous')
        self.assertEqual([item['id'] for item in response.data['candidates']], [visible.pk])
        self.assertNotIn('Secret', response.content.decode())

    def test_match_errors(self):
        self.mock_client.get_entry.return_value = mock_error_response(404)
        self.assertHttpStatus(self.get_match(), status.HTTP_404_NOT_FOUND)

        self.mock_client.get_entry.return_value = mock_entry(entry_type='unsupported')
        response = self.get_match()
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertIn('cannot be imported', response.data['detail'])

    def test_match_permission_required(self):
        self.remove_permissions('ndx.view_importrecord')
        self.mock_client.get_entry.return_value = mock_entry()
        with disable_warnings('django.request'):
            self.assertHttpStatus(self.get_match(), status.HTTP_403_FORBIDDEN)
        self.mock_client.get_entry.assert_not_called()

    @override_settings(NDX_API_TOKEN=None)
    def test_match_disabled(self):
        self.assertHttpStatus(self.get_match(), status.HTTP_503_SERVICE_UNAVAILABLE)
        self.mock_client.get_entry.assert_not_called()

    def test_read_only_token_cannot_import(self):
        self.token.write_enabled = False
        self.token.save()
        url = reverse('ndx-api:catalog-run-import')
        response = self.client.post(url, {'ndx_ids': ['cisco/a']}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_403_FORBIDDEN)

    def test_permission_required(self):
        self.remove_permissions('ndx.view_importrecord')
        response = self.client.get(reverse('ndx-api:catalog-list'), **self.header)
        self.assertHttpStatus(response, status.HTTP_403_FORBIDDEN)

    @override_settings(NDX_API_TOKEN=None)
    def test_disabled(self):
        response = self.client.get(reverse('ndx-api:catalog-list'), **self.header)
        self.assertHttpStatus(response, status.HTTP_503_SERVICE_UNAVAILABLE)
        self.mock_client.search.assert_not_called()


@override_settings(NDX_API_TOKEN='token', ISOLATED_DEPLOYMENT=False)
class SyncTestCase(APITestCase):

    def setUp(self):
        super().setUp()
        self.add_permissions('ndx.view_importrecord')

    def test_status(self):
        create_test_records()
        ImportRecord.objects.filter(ndx_id='acme/model-1').update(status='check-required')
        Job.objects.create(
            name='NDX Catalog Sync', status='completed', data={'tier': 'paid'},
            job_id='22222222-2222-2222-2222-222222222222',
        )

        response = self.client.get(reverse('ndx-api:sync-list'), **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertTrue(response.data['enabled'])
        self.assertEqual(response.data['imported_count'], 3)
        self.assertEqual(response.data['check_required'], 1)
        self.assertEqual(response.data['unknown'], 0)
        self.assertEqual(response.data['last_sync']['data'], {'tier': 'paid'})

    @patch('ndx.api.views.SyncJob.enqueue')
    def test_sync(self, enqueue):
        enqueue.side_effect = lambda **kwargs: Job.objects.create(
            name='NDX Catalog Sync', user=self.user, job_id='33333333-3333-3333-3333-333333333333'
        )
        response = self.client.post(reverse('ndx-api:sync-list'), **self.header)
        self.assertHttpStatus(response, status.HTTP_403_FORBIDDEN)

        self.add_permissions('ndx.sync_importrecord')
        response = self.client.post(reverse('ndx-api:sync-list'), **self.header)
        self.assertHttpStatus(response, status.HTTP_202_ACCEPTED)
        enqueue.assert_called_once()

        # The pending job is returned rather than queuing another
        job_id = response.data['id']
        response = self.client.post(reverse('ndx-api:sync-list'), **self.header)
        self.assertHttpStatus(response, status.HTTP_202_ACCEPTED)
        self.assertEqual(response.data['id'], job_id)
        enqueue.assert_called_once()

    @override_settings(NDX_API_TOKEN=None)
    def test_sync_disabled(self):
        self.add_permissions('ndx.sync_importrecord')
        response = self.client.post(reverse('ndx-api:sync-list'), **self.header)
        self.assertHttpStatus(response, status.HTTP_503_SERVICE_UNAVAILABLE)
