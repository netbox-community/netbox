from django.contrib.contenttypes.models import ContentType
from django.test import TestCase

from dcim.models import DeviceType, Manufacturer, RackType
from ndx.choices import ImportRecordMatchChoices, ImportRecordSourceChoices
from ndx.filtersets import EnrichmentFilterSet, ImportRecordFilterSet, ManufacturerMappingFilterSet
from ndx.models import Enrichment, ImportRecord, ManufacturerMapping
from utilities.testing import ChangeLoggedFilterSetTestMixin

from .utils import create_import_record


class ImportRecordTestCase(TestCase, ChangeLoggedFilterSetTestMixin):
    queryset = ImportRecord.objects.all()
    filterset = ImportRecordFilterSet
    ignore_fields = ('enrichment', 'catalog_values', 'conflicts')

    @classmethod
    def setUpTestData(cls):
        manufacturer = Manufacturer.objects.create(name='Manufacturer', slug='manufacturer')
        device_types = [
            DeviceType.objects.create(manufacturer=manufacturer, model=f'Model {i}', slug=f'model-{i}')
            for i in range(1, 3)
        ]
        rack_type = RackType.objects.create(manufacturer=manufacturer, model='Rack', slug='rack', width=19)
        records = (
            create_import_record(
                device_types[0], 'cisco/model-1', source=ImportRecordSourceChoices.SOURCE_COMMUNITY,
                checksum='aaa',
            ),
            create_import_record(
                device_types[1], 'cisco/model-2', source=ImportRecordSourceChoices.SOURCE_NETBOX_LABS,
                checksum='bbb', status='check-required', match_method=ImportRecordMatchChoices.MATCH_EXACT,
                pinned_fields=['u_height', 'model'], conflicts=['u_height'],
            ),
            create_import_record(
                rack_type, 'apc/rack', entry_type='rack-type', source=ImportRecordSourceChoices.SOURCE_BOTH,
                checksum='ccc', match_method=ImportRecordMatchChoices.MATCH_MANUAL, pinned_fields=['model'],
            ),
        )
        Enrichment.objects.create(import_record=records[0])

    def test_q(self):
        params = {'q': 'cisco'}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 2)

    def test_ndx_id(self):
        params = {'ndx_id': ['cisco/model-1', 'apc/rack']}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 2)

    def test_entry_type(self):
        params = {'entry_type': ['rack-type']}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 1)

    def test_vendor_slug(self):
        params = {'vendor_slug': ['cisco']}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 2)

    def test_source(self):
        params = {'source': [ImportRecordSourceChoices.SOURCE_COMMUNITY, ImportRecordSourceChoices.SOURCE_BOTH]}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 2)

    def test_checksum(self):
        params = {'checksum': ['aaa', 'bbb']}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 2)

    def test_status(self):
        params = {'status': ['check-required']}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 1)

    def test_has_enrichment(self):
        params = {'has_enrichment': True}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 1)
        params = {'has_enrichment': False}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 2)

    def test_match_method(self):
        params = {'match_method': [ImportRecordMatchChoices.MATCH_CREATED]}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 1)
        params = {'match_method': [ImportRecordMatchChoices.MATCH_EXACT, ImportRecordMatchChoices.MATCH_MANUAL]}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 2)

    def test_has_conflicts(self):
        params = {'has_conflicts': True}
        self.assertEqual(
            list(self.filterset(params, self.queryset).qs.values_list('ndx_id', flat=True)), ['cisco/model-2']
        )
        params = {'has_conflicts': False}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 2)

    def test_pinned_fields(self):
        params = {'pinned_fields': 'u_height'}
        self.assertEqual(
            list(self.filterset(params, self.queryset).qs.values_list('ndx_id', flat=True)), ['cisco/model-2']
        )
        params = {'pinned_fields': 'model'}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 2)
        params = {'pinned_fields': 'weight'}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 0)

    def test_object_type(self):
        params = {'object_type': ['dcim.devicetype']}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 2)
        params = {'object_type_id': [ContentType.objects.get_for_model(RackType).pk]}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 1)

    def test_object_id(self):
        # Objects of different types may share an ID, so filter by those of both device types
        object_ids = list(DeviceType.objects.values_list('pk', flat=True))
        params = {'object_id': object_ids}
        self.assertEqual(
            self.filterset(params, self.queryset).qs.count(),
            ImportRecord.objects.filter(object_id__in=object_ids).count(),
        )
        self.assertGreaterEqual(self.filterset(params, self.queryset).qs.count(), 2)


class EnrichmentTestCase(TestCase, ChangeLoggedFilterSetTestMixin):
    queryset = Enrichment.objects.all()
    filterset = EnrichmentFilterSet
    ignore_fields = ('api_types', 'extensions')

    @classmethod
    def setUpTestData(cls):
        manufacturer = Manufacturer.objects.create(name='Manufacturer', slug='manufacturer')
        records = [
            create_import_record(
                DeviceType.objects.create(manufacturer=manufacturer, model=f'Model {i}', slug=f'model-{i}'),
                f'cisco/model-{i}',
            )
            for i in range(1, 4)
        ]
        Enrichment.objects.create(import_record=records[0], nos='IOS-XE', nos_family='IOS', has_lifecycle=True)
        Enrichment.objects.create(import_record=records[1], nos='NX-OS', nos_family='NX-OS', has_thermal=True)
        Enrichment.objects.create(import_record=records[2], nos='Junos', nos_family='Junos', has_lifecycle=True)

    def test_q(self):
        params = {'q': 'ios'}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 1)

    def test_import_record(self):
        params = {'import_record_id': [ImportRecord.objects.first().pk]}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 1)

    def test_nos(self):
        params = {'nos': ['IOS-XE', 'Junos']}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 2)

    def test_nos_family(self):
        params = {'nos_family': ['IOS']}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 1)

    def test_has_lifecycle(self):
        params = {'has_lifecycle': True}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 2)

    def test_has_thermal(self):
        params = {'has_thermal': True}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 1)


class ManufacturerMappingTestCase(TestCase, ChangeLoggedFilterSetTestMixin):
    queryset = ManufacturerMapping.objects.all()
    filterset = ManufacturerMappingFilterSet

    @classmethod
    def setUpTestData(cls):
        manufacturers = (
            Manufacturer(name='Manufacturer 1', slug='manufacturer-1'),
            Manufacturer(name='Manufacturer 2', slug='manufacturer-2'),
            Manufacturer(name='Other', slug='other'),
        )
        Manufacturer.objects.bulk_create(manufacturers)
        ManufacturerMapping.objects.bulk_create((
            ManufacturerMapping(name='Acme Inc.', manufacturer=manufacturers[0]),
            ManufacturerMapping(name='Widgets Ltd', manufacturer=manufacturers[1]),
            ManufacturerMapping(name='Gadgets', manufacturer=manufacturers[1]),
            ManufacturerMapping(name='Misc', manufacturer=manufacturers[2]),
        ))

    def test_q(self):
        # Matches the mapping's name or its manufacturer's name
        params = {'q': 'widgets'}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 1)
        params = {'q': 'manufacturer 2'}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 2)
        params = {'q': 'other'}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 1)

    def test_name(self):
        params = {'name': ['Acme Inc.', 'Gadgets']}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 2)

    def test_manufacturer_id(self):
        manufacturers = Manufacturer.objects.filter(slug__in=['manufacturer-1', 'manufacturer-2'])
        params = {'manufacturer_id': [manufacturer.pk for manufacturer in manufacturers]}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 3)

    def test_manufacturer(self):
        params = {'manufacturer': ['manufacturer-2', 'other']}
        self.assertEqual(self.filterset(params, self.queryset).qs.count(), 3)
