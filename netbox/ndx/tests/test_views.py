import json
import re
from unittest.mock import MagicMock, patch

from django.contrib.messages import get_messages
from django.test import override_settings
from django.urls import reverse

from core.models import Job, ObjectChange, ObjectType
from dcim.models import DeviceType, InterfaceTemplate, Manufacturer, ModuleType, RackType
from ndx.choices import ImportRecordMatchChoices
from ndx.constants import CATALOG_MAX_PAGE_SIZE, UPGRADE_URL
from ndx.field_tracking import KEEP_NAME_PIN
from ndx.models import Enrichment, ImportRecord, ManufacturerMapping, Provenance
from netbox.config import get_config
from users.models import ObjectPermission
from utilities.exceptions import AbortRequest
from utilities.testing import TestCase, ViewTestCases, disable_warnings

from .utils import (
    create_import_record,
    create_local_device_type,
    create_tracked_device_type,
    mock_auth_response,
    mock_entry,
    mock_error_response,
    mock_manifest_response,
    mock_search_response,
)


class ImportRecordTestCase(
    ViewTestCases.GetObjectViewTestCase,
    ViewTestCases.ListObjectsViewTestCase,
    ViewTestCases.DeleteObjectViewTestCase,
    ViewTestCases.BulkDeleteObjectsViewTestCase,
):
    model = ImportRecord

    @classmethod
    def setUpTestData(cls):
        manufacturer = Manufacturer.objects.create(name='Manufacturer', slug='manufacturer')
        records = [
            create_import_record(
                DeviceType.objects.create(manufacturer=manufacturer, model=f'Model {i}', slug=f'model-{i}'),
                f'acme/model-{i}',
            )
            for i in range(1, 4)
        ]
        enrichment = Enrichment.objects.create(
            import_record=records[0], ga_date='2020-01-01', nos='Acme OS', extensions={'gnmi': {'paths': []}}
        )
        Provenance.objects.create(enrichment=enrichment, field='lifecycle.ga_date', source='https://example.com/')

    def test_enrichment_panels(self):
        self.add_permissions('ndx.view_importrecord')
        record = ImportRecord.objects.get(ndx_id='acme/model-1')
        response = self.client.get(record.get_absolute_url())
        self.assertHttpStatus(response, 200)
        self.assertContains(response, 'Acme OS')
        self.assertContains(response, 'lifecycle.ga_date')
        self.assertContains(response, 'gnmi')

        # Enrichment panels are omitted for a record without enrichment
        record = ImportRecord.objects.get(ndx_id='acme/model-2')
        response = self.client.get(record.get_absolute_url())
        self.assertHttpStatus(response, 200)
        self.assertNotContains(response, 'Lifecycle')

    def test_conflicts_column(self):
        self.add_permissions('ndx.view_importrecord')
        ImportRecord.objects.filter(ndx_id='acme/model-1').update(
            catalog_values={'model': 'Model 1', 'comments': 'From NDX'}
        )
        ImportRecord.objects.filter(ndx_id='acme/model-2').update(
            catalog_values={'model': 'Model 2', 'comments': 'From NDX'}, conflicts=['comments']
        )
        # A record without catalog values isn't awaiting comparison unless it predates them
        self.assertNotContains(self.client.get(reverse('ndx:importrecord_list')), 'Not compared')
        ImportRecord.objects.filter(ndx_id='acme/model-3').update(match_method=ImportRecordMatchChoices.MATCH_LEGACY)
        response = self.client.get(reverse('ndx:importrecord_list'))
        # A record whose object hasn't been compared with the catalog is indicated as such
        self.assertContains(response, 'Not compared', count=1)
        self.assertContains(response, 'title="comments"')

    @override_settings(NDX_API_TOKEN='token', ISOLATED_DEPLOYMENT=False)
    def test_import_controls(self):
        record = ImportRecord.objects.get(ndx_id='acme/model-1')
        import_url = reverse('ndx:catalog_import')
        review_url = reverse('ndx:catalog_entry_review', kwargs={'vendor_slug': 'acme', 'slug': 'model-1'})
        self.add_permissions('ndx.view_importrecord', 'dcim.view_devicetype', 'dcim.add_devicetype')

        # Re-importing requires permission to change the tracked object
        response = self.client.get(record.get_absolute_url())
        self.assertContains(response, f'href="{review_url}"')
        self.assertNotContains(response, import_url)

        self.add_permissions('dcim.change_devicetype')
        response = self.client.get(record.get_absolute_url())
        self.assertContains(response, import_url)


class ManufacturerMappingTestCase(ViewTestCases.OrganizationalObjectViewTestCase):
    model = ManufacturerMapping

    @classmethod
    def setUpTestData(cls):
        manufacturers = (
            Manufacturer(name='Manufacturer 1', slug='manufacturer-1'),
            Manufacturer(name='Manufacturer 2', slug='manufacturer-2'),
            Manufacturer(name='Manufacturer 3', slug='manufacturer-3'),
        )
        Manufacturer.objects.bulk_create(manufacturers)
        ManufacturerMapping.objects.bulk_create((
            ManufacturerMapping(name='Mapping 1', manufacturer=manufacturers[0]),
            ManufacturerMapping(name='Mapping 2', manufacturer=manufacturers[0]),
            ManufacturerMapping(name='Mapping 3', manufacturer=manufacturers[0]),
        ))

        cls.form_data = {
            'name': 'Mapping X',
            'manufacturer': manufacturers[1].pk,
        }
        cls.csv_data = (
            'name,manufacturer',
            'Mapping 4,Manufacturer 1',
            'Mapping 5,Manufacturer 2',
            'Mapping 6,Manufacturer 3',
        )
        cls.csv_update_data = (
            'id,name,manufacturer',
            f'{ManufacturerMapping.objects.get(name="Mapping 1").pk},Mapping 7,Manufacturer 2',
            f'{ManufacturerMapping.objects.get(name="Mapping 2").pk},Mapping 8,Manufacturer 2',
            f'{ManufacturerMapping.objects.get(name="Mapping 3").pk},Mapping 9,Manufacturer 3',
        )
        cls.bulk_edit_data = {
            'manufacturer': manufacturers[2].pk,
        }

    def test_duplicate_name(self):
        self.add_permissions('ndx.add_manufacturermapping')
        data = {**self.form_data, 'name': 'MAPPING 1'}
        response = self.client.post(self._get_url('add'), data)
        self.assertHttpStatus(response, 200)
        self.assertContains(response, 'A mapping for this manufacturer name already exists.')
        self.assertFalse(ManufacturerMapping.objects.filter(name='MAPPING 1').exists())

    def test_add_prepopulated_name(self):
        # The review page links to the form with the catalog's manufacturer name
        self.add_permissions('ndx.add_manufacturermapping')
        response = self.client.get(f"{self._get_url('add')}?name=Acme+Inc.")
        self.assertHttpStatus(response, 200)
        self.assertContains(response, 'value="Acme Inc."')

    def test_manufacturer_related_objects(self):
        self.add_permissions('dcim.view_manufacturer', 'ndx.view_manufacturermapping')
        manufacturer = Manufacturer.objects.get(slug='manufacturer-1')
        url = reverse('dcim:manufacturer', kwargs={'pk': manufacturer.pk})
        list_url = reverse('ndx:manufacturermapping_list')

        response = self.client.get(url)
        self.assertHttpStatus(response, 200)
        self.assertContains(response, f'{list_url}?manufacturer_id={manufacturer.pk}')

        # A manufacturer without mappings does not list them
        other = Manufacturer.objects.get(slug='manufacturer-2')
        response = self.client.get(reverse('dcim:manufacturer', kwargs={'pk': other.pk}))
        self.assertNotContains(response, f'{list_url}?manufacturer_id=')

    def test_manufacturer_related_objects_permission(self):
        self.add_permissions('dcim.view_manufacturer')
        manufacturer = Manufacturer.objects.get(slug='manufacturer-1')
        response = self.client.get(reverse('dcim:manufacturer', kwargs={'pk': manufacturer.pk}))
        self.assertHttpStatus(response, 200)
        self.assertNotContains(response, f"{reverse('ndx:manufacturermapping_list')}?manufacturer_id=")


class DeviceTypePanelTestCase(TestCase):

    def test_import_record_panel(self):
        self.add_permissions('dcim.view_devicetype', 'ndx.view_importrecord')
        manufacturer = Manufacturer.objects.create(name='Manufacturer', slug='manufacturer')
        device_type = DeviceType.objects.create(manufacturer=manufacturer, model='Model', slug='model')

        response = self.client.get(device_type.get_absolute_url())
        self.assertHttpStatus(response, 200)
        self.assertNotContains(response, 'acme/model')

        record = create_import_record(device_type, 'acme/model', status='check-required')
        Enrichment.objects.create(import_record=record, last_support_date='2030-01-01')
        response = self.client.get(device_type.get_absolute_url())
        self.assertContains(response, 'acme/model')
        self.assertContains(response, '2030-01-01')
        self.assertContains(response, 'Check required')
        self.assertNotContains(response, 'free NDX tier')
        self.assertNotContains(response, 'Vendor data sheet')

        # A vendor data sheet cited by the enrichment's provenance is linked, ignoring any invalid URLs
        Provenance.objects.create(
            enrichment=record.enrichment, field='thermal.tdp_watts', type='vendor_datasheet', source='javascript:x'
        )
        Provenance.objects.create(
            enrichment=record.enrichment, field='environmental.mtbf_hours', type='vendor_datasheet',
            source='https://[example.com/datasheet.pdf'
        )
        Provenance.objects.create(
            enrichment=record.enrichment, field='lifecycle.eos_date', type='vendor_datasheet',
            source='https://example.com/datasheet.pdf'
        )
        response = self.client.get(device_type.get_absolute_url())
        self.assertContains(response, 'href="https://example.com/datasheet.pdf"')
        self.assertNotContains(response, 'javascript:x')

    @override_settings(NDX_API_TOKEN='token', ISOLATED_DEPLOYMENT=False)
    def test_import_record_panel_free_tier(self):
        self.add_permissions('dcim.view_devicetype', 'ndx.view_importrecord')
        manufacturer = Manufacturer.objects.create(name='Manufacturer', slug='manufacturer')
        device_type = DeviceType.objects.create(manufacturer=manufacturer, model='Model', slug='model')
        create_import_record(device_type, 'acme/model')
        job = Job.objects.create(
            name='NDX Catalog Sync', status='completed', data={'tier': 'paid'},
            job_id='66666666-6666-6666-6666-666666666666',
        )
        self.assertNotContains(self.client.get(device_type.get_absolute_url()), 'free NDX tier')

        job.data = {'tier': 'free'}
        job.save()
        response = self.client.get(device_type.get_absolute_url())
        self.assertContains(response, 'free NDX tier')
        self.assertContains(response, UPGRADE_URL)


@override_settings(NDX_API_TOKEN='token', ISOLATED_DEPLOYMENT=False)
class CatalogViewsTestCase(TestCase):

    def setUp(self):
        super().setUp()
        self.add_permissions('ndx.view_importrecord')
        self.mock_client = MagicMock()
        self.mock_client.api_url = 'https://netboxlabs.com/ndx/api/v1'
        self.mock_client.get_all_vendors.return_value = [{'slug': 'cisco', 'display_name': 'Cisco'}]
        for target in ('ndx.views.get_client', 'ndx.importers.workflow.get_client'):
            patcher = patch(target, return_value=self.mock_client)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_catalog(self):
        entries = [dict(mock_entry(slug=f'model-{i}', model=f'Model {i}')) for i in range(1, 3)]
        self.mock_client.search.return_value = mock_search_response(entries, total=500)

        response = self.client.get(f"{reverse('ndx:catalog')}?q=model&vendor=cisco&per_page=25")
        self.assertHttpStatus(response, 200)
        self.assertContains(response, 'Model 1')
        self.assertContains(response, 'value="cisco/model-2"')
        # The remote result count drives pagination
        self.assertContains(response, '500')
        self.assertEqual(self.mock_client.search.call_args.kwargs['vendor'], 'cisco')
        self.assertEqual(self.mock_client.search.call_args.kwargs['q'], 'model')

    def test_catalog_invalid_entry(self):
        entries = [dict(mock_entry()), dict(mock_entry(slug='', model='Broken Model'))]
        self.mock_client.search.return_value = mock_search_response(entries)
        response = self.client.get(reverse('ndx:catalog'))
        self.assertHttpStatus(response, 200)
        # An entry which can't be linked is listed without a link
        self.assertContains(response, 'href="/ndx/catalog/cisco/catalyst-9300/"')
        self.assertContains(response, 'Broken Model')

    def test_catalog_paging(self):
        entries = [dict(mock_entry(slug=f'model-{i}', model=f'Model {i}')) for i in range(1, 51)]
        self.mock_client.search.return_value = mock_search_response(entries, total=1000)
        self.client.get(f"{reverse('ndx:catalog')}?page=3&per_page=50")
        # Only the requested page is retrieved (which also provides the total count)
        self.assertEqual(
            [(call.kwargs['offset'], call.kwargs['limit']) for call in self.mock_client.search.call_args_list],
            [(100, 50)],
        )

    def test_catalog_last_page(self):
        entries = [dict(mock_entry(slug=f'model-{i}', model=f'Model {i}')) for i in range(1, 11)]
        self.mock_client.search.return_value = mock_search_response(entries, total=110)
        response = self.client.get(f"{reverse('ndx:catalog')}?page=3&per_page=50")
        self.assertContains(response, 'Model 10')
        self.assertEqual(self.mock_client.search.call_count, 1)

    def test_catalog_beyond_last_page(self):
        def search(offset, limit, **kwargs):
            entries = [
                dict(mock_entry(slug=f'model-{i}', model=f'Model {i}')) for i in range(offset, min(110, offset + limit))
            ]
            return mock_search_response(entries, total=110)
        self.mock_client.search.side_effect = search
        response = self.client.get(f"{reverse('ndx:catalog')}?page=10&per_page=50")
        # The last page is shown instead
        self.assertContains(response, 'Model 109')
        self.assertEqual(self.mock_client.search.call_args.kwargs['offset'], 100)

    def test_catalog_page_size_capped(self):
        self.mock_client.search.return_value = mock_search_response([dict(mock_entry())], total=100000)
        response = self.client.get(f"{reverse('ndx:catalog')}?per_page=20000")
        self.assertHttpStatus(response, 200)
        # A single request is made for no more than the API's maximum page size, which is also the page size used
        # for pagination
        self.assertEqual(
            [(call.kwargs['offset'], call.kwargs['limit']) for call in self.mock_client.search.call_args_list],
            [(0, CATALOG_MAX_PAGE_SIZE)],
        )
        self.assertEqual(response.context['table'].paginator.per_page, CATALOG_MAX_PAGE_SIZE)
        self.assertEqual(response.context['table'].paginator.num_pages, 500)
        self.assertNotIn(1000, response.context['table'].paginator.get_page_lengths())

    def test_catalog_invalid_page_size(self):
        self.mock_client.search.return_value = mock_search_response([dict(mock_entry())], total=100)
        for per_page in (0, -10):
            with self.subTest(per_page=per_page):
                response = self.client.get(f"{reverse('ndx:catalog')}?per_page={per_page}")
                self.assertHttpStatus(response, 200)
                # The default page size is used
                self.assertEqual(self.mock_client.search.call_args.kwargs['limit'], get_config().PAGINATE_COUNT)
                self.assertEqual(response.context['table'].paginator.per_page, get_config().PAGINATE_COUNT)

    def test_catalog_ordering_ignored(self):
        self.mock_client.search.return_value = mock_search_response([dict(mock_entry())])
        # Ordering is not supported, including once saved as a preference
        for _ in range(2):
            response = self.client.get(f"{reverse('ndx:catalog')}?sort=model")
            self.assertHttpStatus(response, 200)
        response = self.client.get(reverse('ndx:catalog'))
        self.assertHttpStatus(response, 200)

    def test_catalog_unlisted_vendor(self):
        # A vendor which isn't listed (e.g. because the vendor list is unavailable) is still applied
        self.mock_client.get_all_vendors.return_value = []
        self.mock_client.search.return_value = mock_search_response([dict(mock_entry())])
        self.client.get(f"{reverse('ndx:catalog')}?vendor=juniper")
        self.assertEqual(self.mock_client.search.call_args.kwargs['vendor'], 'juniper')

    def test_catalog_htmx(self):
        self.mock_client.search.return_value = mock_search_response([dict(mock_entry())], total=4321)
        response = self.client.get(reverse('ndx:catalog'), HTTP_HX_REQUEST='true')
        self.assertHttpStatus(response, 200)
        self.assertContains(response, 'Catalyst 9300')
        # The total number of results is reported
        self.assertContains(response, '<div hx-swap-oob="innerHTML:.total-object-count">4321</div>', html=False)
        self.assertNotContains(response, '<html')
        # The vendor list is needed only for a full page
        self.mock_client.get_all_vendors.assert_not_called()

        # The quick filters are updated to retain the current query, leaving the vendor list unchanged
        response = self.client.get(f"{reverse('ndx:catalog')}?q=model&type=module-type", HTTP_HX_REQUEST='true')
        self.assertContains(response, 'id="catalog-type-filters" hx-swap-oob="true"')
        self.assertContains(response, 'href="/ndx/catalog/?q=model&amp;type=device-type"')
        self.assertContains(response, '<input type="hidden" name="q" value="model" />')
        self.assertContains(response, 'Clear filters')
        self.assertNotContains(response, 'catalog-quick-vendor')

    def test_catalog_quick_filters(self):
        self.mock_client.search.return_value = mock_search_response([dict(mock_entry())])
        response = self.client.get(f"{reverse('ndx:catalog')}?q=model&type=module-type&page=2")
        self.assertHttpStatus(response, 200)
        # Entry type links retain other filters but reset the page
        self.assertContains(response, 'href="/ndx/catalog/?q=model&amp;type=device-type"')
        self.assertContains(response, 'href="/ndx/catalog/?q=model"')
        self.assertContains(response, '<option value="cisco">')
        # Selecting "All vendors" submits an empty value
        self.assertContains(response, '<option value="">')
        self.assertNotContains(response, 'value="None"')
        self.assertContains(response, '<input type="hidden" name="type" value="module-type" />')
        self.assertContains(response, 'Clear filters')

        self.assertContains(response, 'id="catalog-type-filters">')

        response = self.client.get(reverse('ndx:catalog'))
        self.assertNotContains(response, 'Clear filters')

    def test_catalog_error(self):
        self.mock_client.search.return_value = mock_error_response(401)
        response = self.client.get(reverse('ndx:catalog'))
        self.assertHttpStatus(response, 200)
        self.assertContains(response, 'NDX API token rejected')

        # The error is included in an HTMX response for the table
        response = self.client.get(reverse('ndx:catalog'), HTTP_HX_REQUEST='true')
        self.assertHttpStatus(response, 200)
        self.assertNotContains(response, '<html')
        self.assertContains(response, 'hx-swap-oob')
        self.assertContains(response, 'NDX API token rejected')

    def test_catalog_entry(self):
        self.mock_client.get_entry.return_value = mock_entry()
        url = reverse('ndx:catalog_entry', kwargs={'vendor_slug': 'cisco', 'slug': 'catalyst-9300'})
        response = self.client.get(url)
        self.assertHttpStatus(response, 200)
        self.assertContains(response, 'GigabitEthernet0/0/0')
        # All supported component templates are listed, including port mappings
        self.assertContains(response, 'Power Ports')
        self.assertContains(response, 'Inventory Items')
        self.assertContains(response, 'Port Mappings')
        self.assertContains(response, 'SSD-1TB')
        self.assertContains(response, 'Coverage: 0%')
        self.assertContains(response, 'Modbus')

        self.mock_client.get_entry.return_value = mock_error_response(404)
        response = self.client.get(reverse('ndx:catalog_entry', kwargs={'vendor_slug': 'cisco', 'slug': 'missing'}))
        self.assertHttpStatus(response, 404)

    def test_import_single(self):
        self.user.is_superuser = True
        self.user.save()
        self.mock_client.get_manifest.return_value = mock_manifest_response({'cisco': 'abc123'})
        self.mock_client.get_entry.return_value = mock_entry()
        self.mock_client.get_image.return_value = None

        response = self.client.post(reverse('ndx:catalog_import'), {'pk': ['cisco/catalyst-9300']})
        device_type = DeviceType.objects.get(model='Catalyst 9300')
        self.assertRedirects(response, device_type.get_absolute_url(), fetch_redirect_response=False)
        self.assertTrue(ImportRecord.objects.filter(ndx_id='cisco/catalyst-9300').exists())

    def test_import_none_selected(self):
        self.add_permissions('dcim.add_devicetype')
        # Without a return URL, the user is returned to the catalog
        response = self.client.post(reverse('ndx:catalog_import'), {})
        self.assertRedirects(response, reverse('ndx:catalog'), fetch_redirect_response=False)

    @patch('ndx.views.ImportJob.enqueue')
    def test_import_multiple(self, enqueue):
        self.add_permissions('dcim.add_devicetype')
        enqueue.return_value = Job.objects.create(name='NDX Import', job_id='11111111-1111-1111-1111-111111111111')
        response = self.client.post(reverse('ndx:catalog_import'), {'pk': ['cisco/a', 'cisco/b']})
        self.assertRedirects(response, enqueue.return_value.get_absolute_url(), fetch_redirect_response=False)
        self.assertEqual(enqueue.call_args.kwargs['ndx_ids'], ['cisco/a', 'cisco/b'])

    @patch('ndx.views.ImportJob.enqueue')
    def test_import_permission_required(self, enqueue):
        manufacturer = Manufacturer.objects.create(name='Manufacturer', slug='manufacturer')
        device_type = DeviceType.objects.create(manufacturer=manufacturer, model='Model', slug='model')
        create_import_record(device_type, 'acme/model', status='check-required')

        # Requires permission to create an importable type of object
        response = self.client.post(reverse('ndx:catalog_import'), {'pk': ['cisco/a', 'cisco/b']})
        self.assertHttpStatus(response, 403)
        response = self.client.post(reverse('ndx:apply_updates'))
        self.assertHttpStatus(response, 403)
        enqueue.assert_not_called()

    @patch('ndx.views.ImportJob.enqueue')
    def test_apply_updates_with_change_permission(self, enqueue):
        manufacturer = Manufacturer.objects.create(name='Manufacturer', slug='manufacturer')
        device_type = DeviceType.objects.create(manufacturer=manufacturer, model='Model', slug='model')
        create_import_record(device_type, 'acme/model', status='check-required')
        enqueue.return_value = Job.objects.create(name='NDX Import', job_id='11111111-1111-1111-1111-111111111111')

        # Permission to modify (but not create) an importable type of object suffices
        self.add_permissions('ndx.view_importrecord', 'dcim.change_devicetype')
        response = self.client.post(reverse('ndx:apply_updates'))
        self.assertRedirects(response, enqueue.return_value.get_absolute_url(), fetch_redirect_response=False)
        self.assertEqual(enqueue.call_args.kwargs['ndx_ids'], ['acme/model'])

    def test_sync_status_error(self):
        self.mock_client.verify_auth.return_value = mock_auth_response('paid')
        Job.objects.create(
            name='NDX Catalog Sync', status='failed', data={'error': 'Manifest unavailable'},
            job_id='55555555-5555-5555-5555-555555555555',
        )
        response = self.client.get(reverse('ndx:sync_status'))
        self.assertHttpStatus(response, 200)
        self.assertContains(response, 'Manifest unavailable')

    def test_sync_status(self):
        self.mock_client.verify_auth.return_value = mock_auth_response('paid')
        Job.objects.create(
            name='NDX Catalog Sync', status='completed', data={'catalog_count': 12345},
            job_id='22222222-2222-2222-2222-222222222222',
        )
        response = self.client.get(reverse('ndx:sync_status'))
        self.assertHttpStatus(response, 200)
        self.assertContains(response, 'paid')
        self.assertContains(response, '12345')

    @patch('ndx.views.SyncJob.enqueue')
    def test_sync(self, enqueue):
        enqueue.side_effect = lambda **kwargs: Job.objects.create(
            name='NDX Catalog Sync', job_id='33333333-3333-3333-3333-333333333333'
        )
        response = self.client.post(reverse('ndx:sync'))
        self.assertHttpStatus(response, 403)

        self.add_permissions('ndx.sync_importrecord')
        response = self.client.post(reverse('ndx:sync'))
        self.assertRedirects(response, reverse('ndx:sync_status'), fetch_redirect_response=False)
        enqueue.assert_called_once()

        # No further job is queued while one is pending
        response = self.client.post(reverse('ndx:sync'))
        self.assertRedirects(response, reverse('ndx:sync_status'), fetch_redirect_response=False)
        enqueue.assert_called_once()

    def test_permission_required(self):
        self.remove_permissions('ndx.view_importrecord')
        self.assertHttpStatus(self.client.get(reverse('ndx:catalog')), 403)

    @override_settings(NDX_API_TOKEN=None)
    def test_disabled(self):
        self.assertHttpStatus(self.client.get(reverse('ndx:catalog')), 404)
        self.assertHttpStatus(self.client.get(reverse('ndx:sync_status')), 404)


def get_message_texts(response):
    return [str(message) for message in get_messages(response.wsgi_request)]


def constrain(user, obj_type, actions, **constraints):
    """
    Grant a user object-level permission for the given model, limited by constraints.
    """
    obj_perm = ObjectPermission.objects.create(name='Constrained', actions=actions, constraints=constraints or None)
    obj_perm.users.add(user)
    obj_perm.object_types.add(ObjectType.objects.get_for_model(obj_type))
    return obj_perm


@override_settings(NDX_API_TOKEN='token', ISOLATED_DEPLOYMENT=False)
class NDXViewTestCase(TestCase):

    def setUp(self):
        super().setUp()
        self.add_permissions('ndx.view_importrecord')
        self.mock_client = MagicMock()
        self.mock_client.api_url = 'https://netboxlabs.com/ndx/api/v1'
        self.mock_client.get_manifest.return_value = mock_manifest_response({'cisco': 'abc123'})
        self.mock_client.get_entry.return_value = mock_entry()
        self.mock_client.get_image.return_value = None
        for target in ('ndx.views.get_client', 'ndx.importers.workflow.get_client'):
            patcher = patch(target, return_value=self.mock_client)
            patcher.start()
            self.addCleanup(patcher.stop)


class CatalogEntryReviewViewTestCase(NDXViewTestCase):
    url = None

    def setUp(self):
        super().setUp()
        self.url = reverse('ndx:catalog_entry_review', kwargs={'vendor_slug': 'cisco', 'slug': 'catalyst-9300'})

    def test_new_entry(self):
        self.add_permissions('dcim.add_devicetype')
        response = self.client.get(self.url)
        self.assertHttpStatus(response, 200)
        self.assertContains(response, 'Catalyst 9300')
        self.assertContains(response, '(created)')
        self.assertContains(response, 'name="action" value="import"')
        self.assertContains(response, f'name="hash" value="{response.context["preview"].hash}"')
        self.assertIsNone(response.context['match'].obj)
        self.assertFalse(DeviceType.objects.exists())

    def test_new_entry_without_import_permission(self):
        response = self.client.get(self.url)
        self.assertHttpStatus(response, 200)
        self.assertNotContains(response, 'name="action" value="import"')

    def test_new_entry_manufacturer_mapping_link(self):
        self.add_permissions('dcim.add_devicetype')
        response = self.client.get(self.url)
        self.assertNotContains(response, 'Map to an existing manufacturer')

        self.add_permissions('ndx.add_manufacturermapping')
        response = self.client.get(self.url)
        self.assertContains(response, 'Map to an existing manufacturer')
        self.assertContains(response, f"{reverse('ndx:manufacturermapping_add')}?name=Cisco")

        # The link is omitted once the manufacturer exists
        Manufacturer.objects.create(name='Cisco', slug='cisco')
        self.assertNotContains(self.client.get(self.url), 'Map to an existing manufacturer')

    def test_retired_entry(self):
        # A retired entry can't be reviewed, as importing it imports its replacement
        self.add_permissions('dcim.add_devicetype')
        self.mock_client.get_entry.return_value = mock_entry(superseded_by='catalyst-9300-v2', dtl={})
        entry_url = reverse('ndx:catalog_entry', kwargs={'vendor_slug': 'cisco', 'slug': 'catalyst-9300'})
        self.assertRedirects(self.client.get(self.url), entry_url)
        self.assertRedirects(self.client.post(self.url, {'action': 'import'}), entry_url)
        self.assertFalse(DeviceType.objects.exists())

    def test_unit_notice(self):
        self.add_permissions('dcim.view_devicetype', 'dcim.change_devicetype', 'dcim.add_devicetype')
        device_type = create_local_device_type(model='Catalyst 9300', slug='local', u_height=2)
        self.mock_client.get_entry.return_value = mock_entry(dtl={'u_height': 1, 'weight': 5, 'weight_unit': 'kg'})
        notice = 'A measurement and its unit are updated together'
        self.assertNotContains(self.client.get(self.url), notice)
        device_type.weight, device_type.weight_unit = 11, 'lb'
        device_type.save()
        self.assertContains(self.client.get(self.url), notice)

    def test_matched_entry(self):
        self.add_permissions('dcim.view_devicetype', 'dcim.change_devicetype', 'dcim.add_devicetype')
        device_type = create_local_device_type(model='Catalyst 9300', slug='local', u_height=2)

        response = self.client.get(self.url)
        self.assertHttpStatus(response, 200)
        self.assertEqual(response.context['match'].obj, device_type)
        self.assertContains(response, 'matches the existing')
        self.assertContains(response, device_type.get_absolute_url())
        self.assertContains(response, '(linked and updated; its name is retained)')
        # The height differs from the catalog's, and the user chooses which value to keep
        self.assertContains(response, 'Conflicting Fields')
        self.assertContains(response, 'name="field_u_height"')
        self.assertEqual([row['state'].name for row in response.context['decisions']], ['u_height'])
        self.assertContains(response, 'name="action" value="import"')

    def test_updated_fields_reflect_choices(self):
        self.add_permissions('dcim.view_devicetype', 'dcim.change_devicetype', 'dcim.add_devicetype')
        create_local_device_type(model='Catalyst 9300', slug='local', u_height=2)
        self.assertNotIn('Height', self.client.get(self.url).context['updated_fields'])
        response = self.client.post(self.url, {'field_u_height': 'catalog'})
        self.assertIn('Height', response.context['updated_fields'])
        # The conflicting field remains listed
        self.assertEqual([row['state'].name for row in response.context['decisions']], ['u_height'])

    def test_matched_entry_update_denied(self):
        self.add_permissions('dcim.view_devicetype', 'dcim.add_devicetype')
        create_local_device_type(model='Catalyst 9300', slug='local')
        response = self.client.get(self.url)
        self.assertHttpStatus(response, 200)
        self.assertContains(response, 'You do not have permission to modify this device type.')
        self.assertNotContains(response, 'name="action" value="import"')

    def test_tracked_entry(self):
        self.add_permissions('dcim.view_devicetype', 'dcim.change_devicetype')
        device_type, record = create_tracked_device_type(model='Catalyst 9300', ndx_id='cisco/catalyst-9300')
        response = self.client.get(self.url)
        self.assertHttpStatus(response, 200)
        self.assertContains(response, 'This entry has been imported to')
        self.assertContains(response, '(updated)')
        self.assertTrue(response.context['match'].linked)

    def test_ambiguous_candidates(self):
        self.add_permissions('dcim.view_devicetype', 'dcim.change_devicetype', 'dcim.add_devicetype')
        candidates = [
            create_local_device_type(model=f'Local {i}', slug=f'local-{i}', part_number='C9300-24T') for i in (1, 2)
        ]
        response = self.client.get(self.url)
        self.assertHttpStatus(response, 200)
        self.assertContains(response, 'Several existing objects match this entry')
        for candidate in candidates:
            self.assertContains(response, f'href="?target={candidate.pk}"')
        self.assertNotContains(response, 'name="action" value="import"')

        # Selecting one of the candidates previews the import to it
        response = self.client.get(self.url, {'target': candidates[1].pk})
        self.assertEqual(response.context['match'].obj, candidates[1])
        self.assertEqual(response.context['match'].method, ImportRecordMatchChoices.MATCH_MANUAL)
        self.assertContains(response, 'name="action" value="import"')

    def test_blocked(self):
        self.add_permissions('dcim.view_devicetype', 'dcim.add_devicetype')
        device_type = create_local_device_type(model='Catalyst 9300', slug='local')
        create_import_record(device_type, 'cisco/other')
        response = self.client.get(self.url)
        self.assertHttpStatus(response, 200)
        self.assertContains(response, 'tracked by catalog entry cisco/other')
        self.assertNotContains(response, 'name="action" value="import"')

    def test_target_not_found(self):
        self.add_permissions('dcim.view_devicetype', 'dcim.add_devicetype')
        response = self.client.get(self.url, {'target': 999999})
        self.assertHttpStatus(response, 200)
        self.assertIn('The selected device type was not found.', get_message_texts(response))
        self.assertIsNone(response.context['target'])

        response = self.client.get(self.url, {'target': 'abc'})
        self.assertHttpStatus(response, 200)
        self.assertIn('The selected device type was not found.', get_message_texts(response))

    def test_target_tracked_elsewhere(self):
        self.add_permissions('dcim.view_devicetype', 'dcim.add_devicetype')
        device_type = create_local_device_type()
        create_import_record(device_type, 'cisco/other')
        response = self.client.get(self.url, {'target': device_type.pk})
        self.assertHttpStatus(response, 200)
        self.assertContains(response, 'already tracked by catalog entry cisco/other')
        self.assertNotContains(response, 'name="action" value="import"')

    def test_hidden_match(self):
        self.add_permissions('dcim.add_devicetype')
        create_local_device_type(model='Secret', slug='secret', part_number='C9300-24T')
        response = self.client.get(self.url)
        self.assertHttpStatus(response, 200)
        self.assertContains(response, 'which you do not have permission to view')
        self.assertNotContains(response, 'Secret')
        self.assertNotContains(response, 'name="action" value="import"')

        # The user may not select an object which they cannot view
        response = self.client.get(self.url, {'target': DeviceType.objects.get().pk})
        self.assertIn('The selected device type was not found.', get_message_texts(response))
        self.assertNotContains(response, 'Secret')

    def test_catalog_errors(self):
        self.mock_client.get_entry.return_value = mock_error_response(404)
        self.assertHttpStatus(self.client.get(self.url), 404)

        self.mock_client.get_entry.return_value = mock_entry(entry_type='unsupported')
        self.assertHttpStatus(self.client.get(self.url), 404)

        self.mock_client.get_entry.return_value = mock_error_response(401)
        response = self.client.get(self.url)
        self.assertRedirects(response, reverse('ndx:catalog'), fetch_redirect_response=False)
        self.assertIn('NDX API rejected the configured token', ' '.join(get_message_texts(response)))

    def test_permission_required(self):
        self.remove_permissions('ndx.view_importrecord')
        with disable_warnings('django.request'):
            self.assertHttpStatus(self.client.get(self.url), 403)
            self.assertHttpStatus(self.client.post(self.url, {'action': 'import'}), 403)

    @override_settings(NDX_API_TOKEN=None)
    def test_disabled(self):
        self.assertHttpStatus(self.client.get(self.url), 404)

    def test_review_action_does_not_import(self):
        self.user.is_superuser = True
        self.user.save()
        device_type = create_local_device_type(model='Local', slug='local')

        response = self.client.post(self.url, {'action': 'review', 'target': device_type.pk})
        self.assertHttpStatus(response, 200)
        self.assertEqual(response.context['match'].obj, device_type)
        self.assertFalse(ImportRecord.objects.exists())
        self.mock_client.get_manifest.assert_not_called()

        # Any action other than import only previews
        response = self.client.post(self.url, {})
        self.assertHttpStatus(response, 200)
        self.assertFalse(DeviceType.objects.filter(model='Catalyst 9300').exists())

    def test_import_new_entry(self):
        self.user.is_superuser = True
        self.user.save()
        preview = self.client.get(self.url).context['preview']

        response = self.client.post(self.url, {'action': 'import', 'hash': preview.hash})
        device_type = DeviceType.objects.get(model='Catalyst 9300')
        self.assertRedirects(response, device_type.get_absolute_url(), fetch_redirect_response=False)
        record = ImportRecord.objects.get(ndx_id='cisco/catalyst-9300')
        self.assertEqual(record.match_method, ImportRecordMatchChoices.MATCH_CREATED)

    def test_import_applies_choices(self):
        self.user.is_superuser = True
        self.user.save()
        device_type = create_local_device_type(model='Catalyst 9300', slug='local', u_height=2, airflow='passive')
        preview = self.client.get(self.url).context['preview']

        data = {
            'action': 'import', 'hash': preview.hash, 'field_u_height': 'local', 'field_airflow': 'catalog',
            # Unrelated and invalid choices are ignored
            'field_slug': 'catalog', 'field_comments': 'maybe',
        }
        response = self.client.post(self.url, data)
        self.assertRedirects(response, device_type.get_absolute_url(), fetch_redirect_response=False)
        device_type.refresh_from_db()
        self.assertEqual((device_type.u_height, device_type.airflow), (2, 'front-to-rear'))
        self.assertEqual(device_type.slug, 'local')
        record = ImportRecord.objects.get(ndx_id='cisco/catalyst-9300')
        self.assertEqual(record.object, device_type)
        self.assertEqual(record.match_method, ImportRecordMatchChoices.MATCH_EXACT)
        self.assertEqual(record.pinned_fields, ['u_height'])
        self.assertEqual(record.conflicts, [])
        self.assertTrue(any('Matched to' in text for text in get_message_texts(response)))

    def test_import_without_choices(self):
        # A conflicting field for which no value is selected keeps its local value, but isn't pinned
        self.user.is_superuser = True
        self.user.save()
        device_type = create_local_device_type(model='Catalyst 9300', slug='local', u_height=2)
        response = self.client.get(self.url)
        self.assertEqual([row['choice'] for row in response.context['decisions']], [''])

        self.client.post(self.url, {'action': 'import', 'hash': response.context['preview'].hash})
        device_type.refresh_from_db()
        self.assertEqual(device_type.u_height, 2)
        record = ImportRecord.objects.get(ndx_id='cisco/catalyst-9300')
        self.assertEqual((record.pinned_fields, record.conflicts), ([], ['u_height']))

        # The local value of a pinned field is selected by default
        ImportRecord.objects.update(pinned_fields=['u_height'])
        response = self.client.get(self.url)
        self.assertEqual([row['choice'] for row in response.context['decisions']], ['local'])

    def test_import_to_target(self):
        self.user.is_superuser = True
        self.user.save()
        device_type = create_local_device_type()
        url = f'{self.url}?target={device_type.pk}'
        preview = self.client.get(url).context['preview']

        response = self.client.post(self.url, {'action': 'import', 'hash': preview.hash, 'target': device_type.pk})
        self.assertRedirects(response, device_type.get_absolute_url(), fetch_redirect_response=False)
        record = ImportRecord.objects.get(ndx_id='cisco/catalyst-9300')
        self.assertEqual((record.object, record.match_method), (device_type, ImportRecordMatchChoices.MATCH_MANUAL))
        device_type.refresh_from_db()
        self.assertEqual(device_type.model, 'Local Model')

    def test_import_stale_hash(self):
        self.user.is_superuser = True
        self.user.save()
        device_type = create_local_device_type(model='Catalyst 9300', slug='local', u_height=2)
        preview = self.client.get(self.url).context['preview']

        # The object changes after the review page was loaded
        DeviceType.objects.filter(pk=device_type.pk).update(u_height=3)
        response = self.client.post(self.url, {'action': 'import', 'hash': preview.hash, 'field_u_height': 'catalog'})
        self.assertHttpStatus(response, 200)
        self.assertIn('has changed since this page was loaded', ' '.join(get_message_texts(response)))
        device_type.refresh_from_db()
        self.assertEqual(device_type.u_height, 3)
        self.assertFalse(ImportRecord.objects.exists())
        # The page carries the current hash, with which the import may be resubmitted
        self.assertNotEqual(response.context['preview'].hash, preview.hash)

        response = self.client.post(
            self.url, {'action': 'import', 'hash': response.context['preview'].hash, 'field_u_height': 'catalog'}
        )
        self.assertHttpStatus(response, 302)
        device_type.refresh_from_db()
        self.assertEqual(device_type.u_height, 1)

        # A missing hash is also stale
        response = self.client.post(self.url, {'action': 'import'})
        self.assertHttpStatus(response, 200)

    def test_import_stale_new_entry(self):
        self.user.is_superuser = True
        self.user.save()
        preview = self.client.get(self.url).context['preview']

        # The catalog entry changes after the review page was loaded
        entry = mock_entry()
        entry['dtl']['u_height'] = 2
        self.mock_client.get_entry.return_value = entry
        response = self.client.post(self.url, {'action': 'import', 'hash': preview.hash})
        self.assertHttpStatus(response, 200)
        self.assertIn('has changed since this page was loaded', ' '.join(get_message_texts(response)))
        self.assertFalse(DeviceType.objects.exists())

    def test_import_stale_template_removal(self):
        self.user.is_superuser = True
        self.user.save()
        entry = mock_entry(dtl={'interfaces': [{'name': 'Gi{vc_position:1}/0/1', 'type': '1000base-t'}]})
        self.mock_client.get_entry.return_value = entry
        preview = self.client.get(self.url).context['preview']
        self.client.post(self.url, {'action': 'import', 'hash': preview.hash})
        device_type = DeviceType.objects.get()
        preview = self.client.get(self.url).context['preview']

        # A template which importing the entry would remove is added after the review page was loaded
        InterfaceTemplate.objects.create(device_type=device_type, name='Gi1/0/1', type='1000base-t')
        response = self.client.post(self.url, {'action': 'import', 'hash': preview.hash})
        self.assertHttpStatus(response, 200)
        self.assertEqual(response.context['preview'].components[0]['remove'], 1)
        self.assertEqual(device_type.interfacetemplates.count(), 2)

    def test_import_missing_hash(self):
        self.user.is_superuser = True
        self.user.save()
        response = self.client.post(self.url, {'action': 'import'})
        self.assertHttpStatus(response, 200)
        self.assertFalse(DeviceType.objects.exists())

    def test_import_ambiguous_or_blocked(self):
        self.user.is_superuser = True
        self.user.save()
        candidates = [
            create_local_device_type(model=f'Local {i}', slug=f'local-{i}', part_number='C9300-24T') for i in (1, 2)
        ]
        preview = self.client.get(self.url).context['preview']
        response = self.client.post(self.url, {'action': 'import', 'hash': preview.hash})
        self.assertHttpStatus(response, 200)
        self.assertIn('Select the object to which the entry is imported.', get_message_texts(response))

        create_import_record(candidates[0], 'cisco/other')
        response = self.client.post(
            self.url, {'action': 'import', 'hash': preview.hash, 'target': candidates[0].pk}
        )
        self.assertHttpStatus(response, 200)
        self.assertFalse(ImportRecord.objects.filter(ndx_id='cisco/catalyst-9300').exists())

    def test_import_permissions(self):
        self.add_permissions('dcim.view_devicetype')
        create_local_device_type(model='Catalyst 9300', slug='local')
        preview = self.client.get(self.url).context['preview']

        # Without permission to import any type of object
        with disable_warnings('django.request'):
            response = self.client.post(self.url, {'action': 'import', 'hash': preview.hash})
        self.assertHttpStatus(response, 403)

        # Without permission to modify the matched object
        self.add_permissions('dcim.add_devicetype')
        with disable_warnings('django.request'):
            response = self.client.post(self.url, {'action': 'import', 'hash': preview.hash})
        self.assertHttpStatus(response, 403)
        self.assertFalse(ImportRecord.objects.exists())

    def test_import_hidden_match_denied(self):
        self.add_permissions('dcim.change_devicetype', 'dcim.add_devicetype')
        create_local_device_type(model='Catalyst 9300', slug='local')
        with disable_warnings('django.request'):
            response = self.client.post(self.url, {'action': 'import', 'hash': ''})
        self.assertHttpStatus(response, 403)
        self.assertFalse(ImportRecord.objects.exists())

    def test_import_aborted(self):
        self.user.is_superuser = True
        self.user.save()
        preview = self.client.get(self.url).context['preview']
        self.mock_client.get_manifest.return_value = mock_error_response(401)
        response = self.client.post(self.url, {'action': 'import', 'hash': preview.hash})
        self.assertHttpStatus(response, 200)
        self.assertTrue(any('Import aborted' in text for text in get_message_texts(response)))
        self.assertFalse(DeviceType.objects.exists())


class ImportRecordFieldsViewTestCase(TestCase):

    def setUp(self):
        super().setUp()
        self.device_type, self.record = create_tracked_device_type()
        self.url = reverse('ndx:importrecord_fields', kwargs={'pk': self.record.pk})
        self.add_permissions('ndx.view_importrecord', 'ndx.change_importrecord', 'dcim.view_devicetype')

    def post(self, data):
        return self.client.post(self.url, data)

    def test_object_not_viewable(self):
        self.remove_permissions('dcim.view_devicetype')
        response = self.post({'action': 'local', 'field': 'u_height'})
        self.assertHttpStatus(response, 403)
        self.assertNotContains(response, self.device_type.model, status_code=403)
        self.record.refresh_from_db()
        self.assertEqual(self.record.pinned_fields, [])

    def test_keep_local_value(self):
        response = self.post({'action': 'local', 'field': 'u_height'})
        self.assertRedirects(response, self.record.get_absolute_url(), fetch_redirect_response=False)
        self.assertEqual(get_message_texts(response), ['Kept the local values of Height.'])
        self.record.refresh_from_db()
        self.assertEqual((self.record.pinned_fields, self.record.conflicts), (['u_height'], []))
        self.device_type.refresh_from_db()
        self.assertEqual(self.device_type.u_height, 1)

    def test_use_catalog_value(self):
        self.add_permissions('dcim.change_devicetype')
        self.record.pinned_fields = ['u_height']
        self.record.conflicts = []
        self.record.save()

        response = self.post({'action': 'catalog', 'field': 'u_height'})
        self.assertRedirects(response, self.record.get_absolute_url(), fetch_redirect_response=False)
        self.assertEqual(get_message_texts(response), ['Applied the catalog values of Height.'])
        self.device_type.refresh_from_db()
        self.assertEqual(self.device_type.u_height, 2)
        self.record.refresh_from_db()
        self.assertEqual((self.record.pinned_fields, self.record.conflicts), ([], []))

    def test_use_catalog_value_changelog(self):
        self.add_permissions('dcim.change_devicetype')
        self.assertEqual(self.record.conflicts, ['u_height'])
        self.post({'action': 'catalog', 'field': 'u_height'})

        # The record's change is logged once, from its conflicts before the change
        changes = ObjectChange.objects.filter(
            changed_object_type=ObjectType.objects.get_for_model(ImportRecord), changed_object_id=self.record.pk
        )
        self.assertEqual(changes.count(), 1)
        change = changes.get()
        # Snapshots may serialize the array as JSON
        conflicts = [
            json.loads(value) if isinstance(value, str) else value
            for value in (change.prechange_data['conflicts'], change.postchange_data['conflicts'])
        ]
        self.assertEqual(conflicts, [['u_height'], []])

    def test_use_all_catalog_values(self):
        self.add_permissions('dcim.change_devicetype')
        DeviceType.objects.filter(pk=self.device_type.pk).update(airflow='rear-to-front', comments='Changed')
        response = self.post({'action': 'catalog_all'})
        self.assertRedirects(response, self.record.get_absolute_url(), fetch_redirect_response=False)
        self.device_type.refresh_from_db()
        self.assertEqual(
            (self.device_type.u_height, self.device_type.airflow, self.device_type.comments),
            (2, 'front-to-rear', 'Local comments'),
        )
        self.record.refresh_from_db()
        self.assertEqual(self.record.conflicts, [])

    def test_return_url(self):
        url = reverse('dcim:devicetype_ndx', kwargs={'pk': self.device_type.pk})
        response = self.post({'action': 'local', 'field': 'u_height', 'return_url': url})
        self.assertRedirects(response, url, fetch_redirect_response=False)
        # An unsafe URL is ignored
        response = self.post({'action': 'local', 'field': 'u_height', 'return_url': 'https://example.com/'})
        self.assertRedirects(response, self.record.get_absolute_url(), fetch_redirect_response=False)

    def test_no_fields_selected(self):
        for data in (
            {'action': 'local'},
            {'action': 'local', 'field': 'bogus'},
            {'action': 'bogus', 'field': 'u_height'},
            {},
        ):
            with self.subTest(data=data):
                response = self.post(data)
                self.assertRedirects(response, self.record.get_absolute_url(), fetch_redirect_response=False)
                self.assertEqual(get_message_texts(response)[-1], 'No fields were selected.')
        self.record.refresh_from_db()
        self.assertEqual(self.record.pinned_fields, [])

    def test_catalog_all_without_differences(self):
        DeviceType.objects.filter(pk=self.device_type.pk).update(u_height=2)
        response = self.post({'action': 'catalog_all'})
        self.assertEqual(get_message_texts(response), ['There are no catalog values to apply.'])

    def test_catalog_requires_permission_to_change_object(self):
        response = self.post({'action': 'catalog', 'field': 'u_height'})
        self.assertRedirects(response, self.record.get_absolute_url(), fetch_redirect_response=False)
        self.assertTrue(any('You do not have permission to modify' in text for text in get_message_texts(response)))
        self.device_type.refresh_from_db()
        self.assertEqual(self.device_type.u_height, 1)
        self.record.refresh_from_db()
        self.assertEqual(self.record.pinned_fields, [])

    def test_catalog_value_constrained_by_object_permission(self):
        constrain(self.user, DeviceType, ['change'], model='Other')
        response = self.post({'action': 'catalog', 'field': 'u_height'})
        self.assertTrue(any('You do not have permission to modify' in text for text in get_message_texts(response)))
        self.device_type.refresh_from_db()
        self.assertEqual(self.device_type.u_height, 1)

    def test_invalid_catalog_value(self):
        self.add_permissions('dcim.change_devicetype')
        self.record.catalog_values = {**self.record.catalog_values, 'u_height': 'tall'}
        self.record.save()
        response = self.post({'action': 'catalog', 'field': 'u_height'})
        self.assertTrue(any('Unable to apply the catalog values' in text for text in get_message_texts(response)))
        self.device_type.refresh_from_db()
        self.assertEqual(self.device_type.u_height, 1)

    def test_object_missing(self):
        record = create_import_record(DeviceType(pk=999999), 'cisco/orphan')
        url = reverse('ndx:importrecord_fields', kwargs={'pk': record.pk})
        response = self.client.post(url, {'action': 'local', 'field': 'u_height'})
        self.assertEqual(
            get_message_texts(response), ['The object tracked by this import record no longer exists.']
        )

    def test_permission_required(self):
        self.remove_permissions('ndx.change_importrecord')
        with disable_warnings('django.request'):
            self.assertHttpStatus(self.post({'action': 'local', 'field': 'u_height'}), 403)
        self.record.refresh_from_db()
        self.assertEqual(self.record.pinned_fields, [])

    def test_record_constrained_by_object_permission(self):
        self.remove_permissions('ndx.change_importrecord')
        constrain(self.user, ImportRecord, ['view', 'change'], ndx_id='cisco/other')
        self.assertHttpStatus(self.post({'action': 'local', 'field': 'u_height'}), 404)
        self.record.refresh_from_db()
        self.assertEqual(self.record.pinned_fields, [])

    def test_get_redirects(self):
        response = self.client.get(self.url)
        self.assertRedirects(response, self.record.get_absolute_url(), fetch_redirect_response=False)


class ImportRecordRenameViewTestCase(TestCase):

    def setUp(self):
        super().setUp()
        self.device_type, self.record = create_tracked_device_type(model='Old Name')
        self.record.catalog_values = {**self.record.catalog_values, 'model': 'New Name'}
        self.record.save()
        self.url = reverse('ndx:importrecord_rename', kwargs={'pk': self.record.pk})
        self.add_permissions(
            'ndx.view_importrecord', 'ndx.change_importrecord', 'dcim.view_devicetype', 'dcim.change_devicetype'
        )

    def test_object_not_viewable(self):
        self.remove_permissions('dcim.view_devicetype')
        response = self.client.post(self.url, {'action': 'keep'})
        self.assertHttpStatus(response, 403)
        self.assertNotContains(response, 'Old Name', status_code=403)

    def test_keep_name_aborted(self):
        with patch('ndx.views.update_pinned_fields', side_effect=AbortRequest('Reload it')):
            response = self.client.post(self.url, {'action': 'keep'})
        self.assertRedirects(response, self.record.get_absolute_url(), fetch_redirect_response=False)
        self.assertEqual(get_message_texts(response), ['Reload it'])

    def test_rename(self):
        response = self.client.post(self.url, {'action': 'rename'})
        self.assertRedirects(response, self.record.get_absolute_url(), fetch_redirect_response=False)
        self.assertEqual(get_message_texts(response), ['Renamed Old Name to New Name.'])
        self.device_type.refresh_from_db()
        self.assertEqual(self.device_type.model, 'New Name')
        # The slug is unchanged
        self.assertEqual(self.device_type.slug, 'old-name')

    def test_rename_unpins_name(self):
        self.record.pinned_fields = [KEEP_NAME_PIN, 'comments']
        self.record.save()
        self.client.post(self.url, {'action': 'rename'})
        self.device_type.refresh_from_db()
        self.assertEqual(self.device_type.model, 'New Name')
        self.record.refresh_from_db()
        self.assertEqual(self.record.pinned_fields, ['comments'])

    def test_rename_legacy_record(self):
        ImportRecord.objects.filter(pk=self.record.pk).update(match_method=ImportRecordMatchChoices.MATCH_LEGACY)
        self.client.post(self.url, {'action': 'rename'})
        self.device_type.refresh_from_db()
        self.assertEqual(self.device_type.model, 'New Name')

    def test_rename_matched_object_denied(self):
        for method in (
            ImportRecordMatchChoices.MATCH_EXACT, ImportRecordMatchChoices.MATCH_MANUAL,
            ImportRecordMatchChoices.MATCH_SLUG,
        ):
            ImportRecord.objects.filter(pk=self.record.pk).update(match_method=method)
            with self.subTest(method=method), disable_warnings('django.request'):
                self.assertHttpStatus(self.client.post(self.url, {'action': 'rename'}), 403)
        self.device_type.refresh_from_db()
        self.assertEqual(self.device_type.model, 'Old Name')

    def test_rename_requires_permission_to_change_object(self):
        self.remove_permissions('dcim.change_devicetype')
        with disable_warnings('django.request'):
            self.assertHttpStatus(self.client.post(self.url, {'action': 'rename'}), 403)
        self.device_type.refresh_from_db()
        self.assertEqual(self.device_type.model, 'Old Name')

    def test_rename_constrained_by_object_permission(self):
        # The renamed object must remain within the user's permitted objects
        self.remove_permissions('dcim.change_devicetype')
        constrain(self.user, DeviceType, ['change'], model='Old Name')
        response = self.client.post(self.url, {'action': 'rename'})
        self.assertTrue(any('You do not have permission to modify Old Name' in t for t in get_message_texts(response)))
        self.device_type.refresh_from_db()
        self.assertEqual(self.device_type.model, 'Old Name')

    def test_rename_invalid(self):
        create_local_device_type(model='New Name', slug='new-name')
        response = self.client.post(self.url, {'action': 'rename'})
        self.assertTrue(any('Unable to rename Old Name' in text for text in get_message_texts(response)))
        self.device_type.refresh_from_db()
        self.assertEqual(self.device_type.model, 'Old Name')

    def test_already_renamed(self):
        DeviceType.objects.filter(pk=self.device_type.pk).update(model='New Name')
        response = self.client.post(self.url, {'action': 'rename'})
        self.assertEqual(get_message_texts(response), ['New Name already has the catalog\'s name.'])

    def test_no_catalog_name(self):
        self.record.catalog_values = {}
        self.record.save()
        response = self.client.post(self.url, {'action': 'rename'})
        self.assertRedirects(response, self.record.get_absolute_url(), fetch_redirect_response=False)
        self.device_type.refresh_from_db()
        self.assertEqual(self.device_type.model, 'Old Name')

    def test_keep_name(self):
        response = self.client.post(self.url, {'action': 'keep'})
        self.assertRedirects(response, self.record.get_absolute_url(), fetch_redirect_response=False)
        self.assertEqual(get_message_texts(response), ['Kept the name Old Name.'])
        self.record.refresh_from_db()
        self.assertEqual(self.record.pinned_fields, ['model'])
        self.device_type.refresh_from_db()
        self.assertEqual(self.device_type.model, 'Old Name')

    def test_keep_name_of_matched_object(self):
        # Any object may keep its local name, not only those created by the import
        ImportRecord.objects.filter(pk=self.record.pk).update(match_method=ImportRecordMatchChoices.MATCH_EXACT)
        self.remove_permissions('dcim.change_devicetype')
        self.client.post(self.url, {'action': 'keep'})
        self.record.refresh_from_db()
        self.assertEqual(self.record.pinned_fields, ['model'])

    def test_object_missing(self):
        record = create_import_record(DeviceType(pk=999999), 'cisco/orphan')
        url = reverse('ndx:importrecord_rename', kwargs={'pk': record.pk})
        response = self.client.post(url, {'action': 'rename'})
        self.assertEqual(
            get_message_texts(response), ['The object tracked by this import record no longer exists.']
        )

    def test_permission_required(self):
        self.remove_permissions('ndx.change_importrecord')
        with disable_warnings('django.request'):
            self.assertHttpStatus(self.client.post(self.url, {'action': 'rename'}), 403)
            self.assertHttpStatus(self.client.post(self.url, {'action': 'keep'}), 403)

    def test_get_redirects(self):
        self.assertRedirects(
            self.client.get(self.url), self.record.get_absolute_url(), fetch_redirect_response=False
        )


class ObjectImportRecordViewTestCase(TestCase):

    def setUp(self):
        super().setUp()
        self.device_type, self.record = create_tracked_device_type(model='Old Name')
        self.url = reverse('dcim:devicetype_ndx', kwargs={'pk': self.device_type.pk})
        self.add_permissions('dcim.view_devicetype', 'ndx.view_importrecord')

    def test_tab(self):
        response = self.client.get(self.url)
        self.assertHttpStatus(response, 200)
        self.assertContains(response, 'cisco/model-1')
        self.assertContains(response, 'Match method')
        self.assertContains(response, 'Catalog Values')
        # The field which differs from the catalog is a conflict
        self.assertContains(response, 'Conflict')
        self.assertNotContains(response, 'Use Catalog')

    def test_field_actions_without_object_permission(self):
        # Catalog values can be applied only by a user who may change the object
        self.add_permissions('ndx.change_importrecord')
        response = self.client.get(self.url)
        self.assertContains(response, 'Keep Local')
        self.assertNotContains(response, 'Use Catalog')
        self.assertNotContains(response, 'Use All Catalog Values')

    def test_blocked_field(self):
        # The catalog's unit can't be applied if a measurement which the catalog doesn't supply is expressed in it
        self.add_permissions('ndx.change_importrecord', 'dcim.change_devicetype')
        DeviceType.objects.filter(pk=self.device_type.pk).update(u_height=2, weight=5, weight_unit='lb')
        self.record.catalog_values = {**self.record.catalog_values, 'weight_unit': 'kg'}
        self.record.save()
        response = self.client.get(self.url)
        self.assertContains(response, 'a value for Weight, which uses the same unit')
        self.assertContains(response, 'Keep Local')
        self.assertNotContains(response, 'Use Catalog')
        self.assertNotContains(response, 'Use All Catalog Values')

    def test_field_actions(self):
        self.add_permissions('ndx.change_importrecord', 'dcim.change_devicetype')
        response = self.client.get(self.url)
        fields_url = reverse('ndx:importrecord_fields', kwargs={'pk': self.record.pk})
        self.assertContains(response, f'action="{fields_url}"')
        self.assertContains(response, 'Use Catalog')
        self.assertContains(response, 'Keep Local')
        self.assertContains(response, 'Use All Catalog Values')

        # No actions are offered once the fields are resolved
        DeviceType.objects.filter(pk=self.device_type.pk).update(u_height=2)
        self.assertNotContains(self.client.get(self.url), 'Use All Catalog Values')

    def test_pinned_field(self):
        self.add_permissions('ndx.change_importrecord', 'dcim.change_devicetype')
        self.record.pinned_fields = ['u_height']
        self.record.conflicts = []
        self.record.save()
        response = self.client.get(self.url)
        self.assertContains(response, 'Pinned')
        self.assertContains(response, 'Use Catalog')
        self.assertNotContains(response, 'Keep Local')

    def test_untracked_record_without_catalog_values(self):
        # The importer of a plugin need not record catalog values
        self.record.catalog_values = {}
        self.record.conflicts = []
        self.record.save()
        response = self.client.get(self.url)
        self.assertHttpStatus(response, 200)
        self.assertNotContains(response, 'Catalog Values')

    def test_legacy_record_without_catalog_values(self):
        self.record.catalog_values = {}
        self.record.conflicts = []
        self.record.match_method = ImportRecordMatchChoices.MATCH_LEGACY
        self.record.save()
        response = self.client.get(self.url)
        self.assertContains(response, 'imported before its catalog values were recorded')

    def get_tab(self):
        """
        Return the markup of the NDX tab on the device type's page.
        """
        content = self.client.get(self.device_type.get_absolute_url()).content.decode()
        match = re.search(rf'<a href="{re.escape(self.url)}"[^>]*>(.*?)</a>', content, re.DOTALL)
        return match.group(1) if match else None

    def test_tab_listed_on_object_page(self):
        # The badge counts the conflicts
        self.assertEqual(self.record.conflicts, ['u_height'])
        tab = self.get_tab()
        self.assertIn('NDX', tab)
        self.assertRegex(tab, r'<span[^>]*badge[^>]*>\s*1\s*</span>')

        # There is no badge once the conflicts are resolved
        ImportRecord.objects.filter(pk=self.record.pk).update(conflicts=[])
        tab = self.get_tab()
        self.assertIn('NDX', tab)
        self.assertNotIn('badge', tab)

    def test_tab_hidden_without_record(self):
        other = create_local_device_type()
        self.assertNotContains(self.client.get(other.get_absolute_url()), f'/dcim/device-types/{other.pk}/ndx/')
        self.assertHttpStatus(self.client.get(reverse('dcim:devicetype_ndx', kwargs={'pk': other.pk})), 404)

    def test_tab_requires_permission(self):
        self.remove_permissions('ndx.view_importrecord')
        self.assertNotContains(self.client.get(self.device_type.get_absolute_url()), f'href="{self.url}"')
        with disable_warnings('django.request'):
            self.assertHttpStatus(self.client.get(self.url), 403)

    def test_record_constrained_by_object_permission(self):
        self.remove_permissions('ndx.view_importrecord')
        constrain(self.user, ImportRecord, ['view'], ndx_id='cisco/other')
        self.assertHttpStatus(self.client.get(self.url), 404)
        # The tab is hidden
        self.assertIsNone(self.get_tab())

    def test_object_controls_retained(self):
        self.add_permissions('dcim.change_devicetype')
        response = self.client.get(self.url)
        self.assertContains(response, 'Add Components')

    def test_object_constrained_by_object_permission(self):
        self.remove_permissions('dcim.view_devicetype')
        constrain(self.user, DeviceType, ['view'], model='Other')
        self.assertHttpStatus(self.client.get(self.url), 404)

    def test_other_object_types(self):
        manufacturer = Manufacturer.objects.get(slug='cisco')
        self.add_permissions('dcim.view_moduletype', 'dcim.view_racktype')
        module_type = ModuleType.objects.create(manufacturer=manufacturer, model='Module')
        rack_type = RackType.objects.create(manufacturer=manufacturer, model='Rack', slug='rack', width=19)
        for obj, viewname in ((module_type, 'dcim:moduletype_ndx'), (rack_type, 'dcim:racktype_ndx')):
            with self.subTest(viewname=viewname):
                create_import_record(obj, f'cisco/{obj.model.lower()}', entry_type='module-type')
                response = self.client.get(reverse(viewname, kwargs={'pk': obj.pk}))
                self.assertHttpStatus(response, 200)
                self.assertContains(response, f'cisco/{obj.model.lower()}')

    @override_settings(NDX_API_TOKEN='token', ISOLATED_DEPLOYMENT=False)
    def test_review_button(self):
        review_url = reverse('ndx:catalog_entry_review', kwargs={'vendor_slug': 'cisco', 'slug': 'model-1'})
        self.assertContains(self.client.get(self.url), f'href="{review_url}"')

    def test_review_button_hidden_when_disabled(self):
        review_url = reverse('ndx:catalog_entry_review', kwargs={'vendor_slug': 'cisco', 'slug': 'model-1'})
        self.assertNotContains(self.client.get(self.url), review_url)

    def test_renamed_in_catalog(self):
        self.record.catalog_values = {**self.record.catalog_values, 'model': 'New Name'}
        self.record.save()
        rename_url = reverse('ndx:importrecord_rename', kwargs={'pk': self.record.pk})

        # The rename is offered only to users who may change the record
        response = self.client.get(self.url)
        self.assertContains(response, 'in the catalog.')
        self.assertContains(response, 'New Name')
        self.assertNotContains(response, rename_url)

        self.add_permissions('ndx.change_importrecord')
        response = self.client.get(self.url)
        self.assertContains(response, 'Keep Local Name')
        self.assertNotContains(response, 'value="rename"')

        self.add_permissions('dcim.change_devicetype')
        response = self.client.get(self.url)
        self.assertContains(response, rename_url)
        self.assertContains(response, 'value="rename"')
        self.assertContains(response, 'Keep Local Name')

    def test_renamed_in_catalog_matched_object(self):
        self.add_permissions('ndx.change_importrecord', 'dcim.change_devicetype')
        self.record.catalog_values = {**self.record.catalog_values, 'model': 'New Name'}
        self.record.match_method = ImportRecordMatchChoices.MATCH_EXACT
        self.record.save()
        response = self.client.get(self.url)
        self.assertContains(response, 'Its local name is retained')
        self.assertContains(response, 'Keep Local Name')
        self.assertNotContains(response, 'value="rename"')

    def test_not_renamed_when_name_pinned(self):
        self.record.catalog_values = {**self.record.catalog_values, 'model': 'New Name'}
        self.record.pinned_fields = ['model']
        self.record.save()
        self.assertNotContains(self.client.get(self.url), 'in the catalog.')


@override_settings(NDX_API_TOKEN='token', ISOLATED_DEPLOYMENT=False)
class CatalogEntryMatchNoticeTestCase(NDXViewTestCase):

    def setUp(self):
        super().setUp()
        self.url = reverse('ndx:catalog_entry', kwargs={'vendor_slug': 'cisco', 'slug': 'catalyst-9300'})
        self.review_url = reverse(
            'ndx:catalog_entry_review', kwargs={'vendor_slug': 'cisco', 'slug': 'catalyst-9300'}
        )
        self.add_permissions('dcim.view_devicetype', 'dcim.change_devicetype', 'dcim.add_devicetype')

    def test_review_link(self):
        response = self.client.get(self.url)
        self.assertContains(response, f'href="{self.review_url}"')
        # A user who may not import is not offered the review
        self.remove_permissions('dcim.add_devicetype', 'dcim.change_devicetype')
        self.assertNotContains(self.client.get(self.url), self.review_url)

    def test_retired_entry(self):
        import_button = f'<form action="{reverse("ndx:catalog_import")}" method="post">'
        for kwargs, message, importable in (
            ({'superseded_by': 'v2'}, 'cisco/v2', True),
            ({'superseded_by_any': ['v2', 'v3']}, 'cisco/v3', False),
            ({'retired': True}, 'can no longer be imported', False),
        ):
            with self.subTest(**kwargs):
                self.mock_client.get_entry.return_value = mock_entry(dtl={}, **kwargs)
                response = self.client.get(self.url)
                self.assertContains(response, message)
                self.assertNotContains(response, self.review_url)
                self.assertEqual(import_button in response.content.decode(), importable)

    def test_new_entry_manufacturer_notice(self):
        self.add_permissions('ndx.add_manufacturermapping')
        response = self.client.get(self.url)
        self.assertContains(response, 'Importing this entry creates the manufacturer')
        self.assertContains(response, 'Map it to an existing manufacturer')

        Manufacturer.objects.create(name='Cisco', slug='cisco')
        self.assertNotContains(self.client.get(self.url), 'Importing this entry creates the manufacturer')

    def test_template_changes_notice(self):
        # No templates are changed by creating a new object
        self.assertNotContains(self.client.get(self.url), 'Importing this entry adds')

        device_type = create_local_device_type(model='Catalyst 9300', slug='local')
        response = self.client.get(self.url)
        added = sum(component['add'] for component in response.context['preview'].components)
        self.assertGreater(added, 0)
        self.assertContains(response, f'Importing this entry adds {added} templates.')

        # The notice is omitted when the matched object is hidden
        self.remove_permissions('dcim.view_devicetype')
        self.assertNotContains(self.client.get(self.url), 'Importing this entry adds')
        self.assertTrue(DeviceType.objects.filter(pk=device_type.pk).exists())

    def test_match_notice(self):
        device_type = create_local_device_type(model='Catalyst 9300', slug='local')
        response = self.client.get(self.url)
        self.assertContains(response, 'This entry matches the existing')
        self.assertContains(response, device_type.get_absolute_url())
        self.assertContains(response, 'retaining its name')
        self.assertContains(response, 'btn-yellow')

    def test_ambiguous_notice(self):
        for i in (1, 2):
            create_local_device_type(model=f'Local {i}', slug=f'local-{i}', part_number='C9300-24T')
        response = self.client.get(self.url)
        self.assertContains(response, 'Several existing objects match this entry')
        # The entry may not be imported directly
        self.assertNotContains(response, reverse('ndx:catalog_import'))
        self.assertContains(response, f'href="{self.review_url}"')

    def test_blocked_notice(self):
        device_type = create_local_device_type(model='Catalyst 9300', slug='local')
        create_import_record(device_type, 'cisco/other')
        response = self.client.get(self.url)
        self.assertContains(response, 'tracked by catalog entry cisco/other')
        self.assertNotContains(response, reverse('ndx:catalog_import'))

    def test_hidden_match_notice(self):
        self.remove_permissions('dcim.view_devicetype')
        create_local_device_type(model='Secret', slug='secret', part_number='C9300-24T')
        response = self.client.get(self.url)
        self.assertContains(response, 'which you do not have permission to view')
        self.assertNotContains(response, 'Secret')

    def test_update_denied_notice(self):
        self.remove_permissions('dcim.change_devicetype')
        create_local_device_type(model='Catalyst 9300', slug='local')
        response = self.client.get(self.url)
        self.assertContains(response, 'You do not have permission to modify this device type.')
        self.assertNotContains(response, reverse('ndx:catalog_import'))

    def test_rename_notice(self):
        device_type, record = create_tracked_device_type(model='Old Name', ndx_id='cisco/catalyst-9300')
        response = self.client.get(self.url)
        # The catalog entry's current name differs from the object's
        self.assertContains(response, 'in the catalog.')
        self.assertContains(response, 'It can be renamed from its NDX tab.')

        ImportRecord.objects.filter(pk=record.pk).update(match_method=ImportRecordMatchChoices.MATCH_EXACT)
        response = self.client.get(self.url)
        self.assertContains(response, 'Its local name is retained')

        ImportRecord.objects.filter(pk=record.pk).update(pinned_fields=['model'])
        self.assertNotContains(self.client.get(self.url), 'in the catalog.')

    def test_conflict_notice(self):
        device_type, _record = create_tracked_device_type(model='Catalyst 9300', ndx_id='cisco/catalyst-9300')
        # The height has been changed locally since it was last imported, and differs from the catalog's
        DeviceType.objects.filter(pk=device_type.pk).update(u_height=3)
        response = self.client.get(self.url)
        self.assertContains(response, 'differs from the catalog')
        self.assertContains(response, 'Height')


class ObjectPanelCatalogSearchTestCase(TestCase):

    @override_settings(NDX_API_TOKEN='token', ISOLATED_DEPLOYMENT=False)
    def test_find_in_catalog(self):
        self.add_permissions('dcim.view_devicetype', 'ndx.view_importrecord')
        device_type = create_local_device_type(model='Model', slug='model', part_number='PN-1')
        catalog_url = reverse('ndx:catalog')

        # An object which hasn't been imported may be found in the catalog (by part number, if it has one)
        response = self.client.get(device_type.get_absolute_url())
        self.assertContains(response, 'Not imported from the NDX catalog.')
        self.assertContains(response, f'{catalog_url}?q=PN-1')

        DeviceType.objects.filter(pk=device_type.pk).update(part_number='')
        self.assertContains(self.client.get(device_type.get_absolute_url()), f'{catalog_url}?q=Model')

        self.remove_permissions('ndx.view_importrecord')
        self.assertNotContains(self.client.get(device_type.get_absolute_url()), 'Not imported from the NDX catalog.')

    def test_not_offered_when_disabled(self):
        self.add_permissions('dcim.view_devicetype', 'ndx.view_importrecord')
        device_type = create_local_device_type()
        self.assertNotContains(self.client.get(device_type.get_absolute_url()), 'Not imported from the NDX catalog.')

    def test_import_record_panel_shows_match_method_and_conflicts(self):
        self.add_permissions('dcim.view_devicetype', 'ndx.view_importrecord')
        device_type, record = create_tracked_device_type()
        ImportRecord.objects.filter(pk=record.pk).update(match_method=ImportRecordMatchChoices.MATCH_PART_NUMBER)
        response = self.client.get(device_type.get_absolute_url())
        self.assertContains(response, 'Part number')
        self.assertContains(response, reverse('dcim:devicetype_ndx', kwargs={'pk': device_type.pk}))
