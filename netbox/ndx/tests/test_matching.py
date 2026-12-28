from datetime import date
from decimal import Decimal
from io import StringIO
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.core.management import call_command
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext

from dcim.models import (
    DeviceType,
    FrontPortTemplate,
    InterfaceTemplate,
    InventoryItemTemplate,
    Manufacturer,
    ModuleType,
    ModuleTypeProfile,
    PortTemplateMapping,
    RackType,
    RearPortTemplate,
    Site,
)
from ndx.catalog import annotate_matches, get_rename
from ndx.choices import FieldChoices, ImportRecordMatchChoices
from ndx.field_tracking import KEEP_NAME_PIN, FieldState, get_catalog_name, get_field_states
from ndx.importers import get_importer, import_entries
from ndx.importers.dcim import DeviceTypeImporter
from ndx.importers.metadata import apply_catalog_values, set_pinned_fields, update_pinned_fields
from ndx.importers.utils import form_changes
from ndx.models import Enrichment, ImportRecord, ManufacturerMapping
from users.models import User
from utilities.exceptions import AbortRequest
from utilities.testing import TestCase

from .utils import (
    create_import_record,
    mock_enrichment,
    mock_entry,
    mock_error_response,
    mock_manifest_response,
    mock_pdu_entry,
)


def device_type_entry(**kwargs):
    """
    Return a device type entry with a single interface template.
    """
    kwargs.setdefault('dtl', {
        'u_height': 1.0,
        'airflow': 'front-to-rear',
        'weight': 6.5,
        'weight_unit': 'kg',
        'comments': 'From NDX',
        'interfaces': [{'name': 'GigabitEthernet1/0/1', 'type': '1000base-t'}],
    })
    return mock_entry(**kwargs)


def module_type_entry(**pluggable):
    """
    Return a transceiver module type entry.
    """
    enrichment = mock_enrichment()
    enrichment['extensions']['pluggable'] = {'form_factor': 'QSFP28', 'reach_m': 10000, **pluggable}
    return mock_entry(slug='qsfp-100g-lr4', model='QSFP-100G-LR4', entry_type='module-type', enrichment=enrichment)


def get_client(*entries):
    entries = {f"{entry['vendor_slug']}/{entry['slug']}": entry for entry in entries}
    client = MagicMock()
    client.get_manifest.return_value = mock_manifest_response({'cisco': 'abc123'})
    client.get_entry.side_effect = lambda vendor_slug, slug: entries[f'{vendor_slug}/{slug}']
    client.get_image.return_value = None
    return client


class ImportTestCase(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.manufacturer = Manufacturer.objects.create(name='Cisco', slug='cisco')

    def setUp(self):
        super().setUp()
        self.user.is_superuser = True
        self.user.save()

    def run_import(self, entry, client=None, **kwargs):
        client = client or get_client(entry)
        ndx_id = f"{entry['vendor_slug']}/{entry['slug']}"
        return import_entries([ndx_id], self.user, client=client, **kwargs)[0]


class MatchingTestCase(ImportTestCase):

    def assertMatched(self, entry, obj, method):
        result = self.run_import(entry)
        self.assertTrue(result.success, result.errors)
        self.assertFalse(result.created)
        self.assertEqual(result.object, obj)
        self.assertEqual(result.match_method, method)
        record = ImportRecord.objects.get(ndx_id=f"{entry['vendor_slug']}/{entry['slug']}")
        self.assertEqual(record.object, obj)
        self.assertEqual(record.match_method, method)
        return result

    def test_no_match(self):
        result = self.run_import(device_type_entry())
        self.assertTrue(result.created)
        self.assertEqual(result.match_method, ImportRecordMatchChoices.MATCH_CREATED)
        self.assertEqual(ImportRecord.objects.get().match_method, ImportRecordMatchChoices.MATCH_CREATED)

    def test_exact(self):
        device_type = DeviceType.objects.create(manufacturer=self.manufacturer, model='Catalyst 9300', slug='c9300')
        self.assertMatched(device_type_entry(), device_type, ImportRecordMatchChoices.MATCH_EXACT)
        # The object's model name and slug are retained
        device_type.refresh_from_db()
        self.assertEqual(device_type.slug, 'c9300')

    def test_normalized_name(self):
        for i, model in enumerate(('catalyst  9300', 'Catalyst 9300 ', 'Catalyst 9300')):
            with self.subTest(model=model):
                DeviceType.objects.all().delete()
                device_type = DeviceType.objects.create(manufacturer=self.manufacturer, model=model, slug=f'dt{i}')
                self.assertMatched(device_type_entry(), device_type, ImportRecordMatchChoices.MATCH_NAME)
                self.assertEqual(DeviceType.objects.count(), 1)

    def test_part_number(self):
        device_type = DeviceType.objects.create(
            manufacturer=self.manufacturer, model='Switch', slug='switch', part_number=' c9300-24t '
        )
        self.assertMatched(device_type_entry(), device_type, ImportRecordMatchChoices.MATCH_PART_NUMBER)

    def test_model_is_part_number(self):
        # An object isn't matched by comparing its model name with the entry's part number
        DeviceType.objects.create(
            manufacturer=self.manufacturer, model='C9300-24T', slug='switch', part_number='C9300-48T'
        )
        result = self.run_import(device_type_entry())
        self.assertTrue(result.created)

    def test_slug(self):
        device_type = DeviceType.objects.create(manufacturer=self.manufacturer, model='Switch', slug='catalyst-9300')
        self.assertMatched(device_type_entry(), device_type, ImportRecordMatchChoices.MATCH_SLUG)

    def test_module_type_part_number(self):
        module_type = ModuleType.objects.create(manufacturer=self.manufacturer, model='Module', part_number='C9300-24T')
        entry = device_type_entry(slug='nm-8x', entry_type='module-type', dtl={})
        self.assertMatched(entry, module_type, ImportRecordMatchChoices.MATCH_PART_NUMBER)

    def test_rack_type_slug(self):
        rack_type = RackType.objects.create(
            manufacturer=self.manufacturer, model='Rack', slug='rack-42u', form_factor='4-post-cabinet', width=19
        )
        entry = device_type_entry(slug='rack-42u', model='Rack 42U', entry_type='rack-type', dtl={})
        self.assertMatched(entry, rack_type, ImportRecordMatchChoices.MATCH_SLUG)

    def test_ambiguous(self):
        for i in range(2):
            DeviceType.objects.create(
                manufacturer=self.manufacturer, model=f'Switch {i}', slug=f'switch-{i}', part_number='C9300-24T'
            )
        result = self.run_import(device_type_entry())
        self.assertTrue(result.skipped)
        self.assertEqual(len(result.candidates), 2)
        self.assertFalse(ImportRecord.objects.exists())
        self.assertEqual(DeviceType.objects.count(), 2)

    def test_tracked_by_other_entry(self):
        device_type = DeviceType.objects.create(
            manufacturer=self.manufacturer, model='Switch', slug='switch', part_number='C9300-24T'
        )
        create_import_record(device_type, 'cisco/other')
        # The tracked object is not a candidate, so a new device type is created
        result = self.run_import(device_type_entry())
        self.assertTrue(result.created, result.message)
        self.assertEqual(DeviceType.objects.count(), 2)

    def test_tracked_by_other_entry_blocks_create(self):
        device_type = DeviceType.objects.create(manufacturer=self.manufacturer, model='Catalyst 9300', slug='c9300')
        create_import_record(device_type, 'cisco/other')
        result = self.run_import(device_type_entry())
        self.assertTrue(result.skipped)
        self.assertIn('cisco/other', result.message)
        self.assertEqual(DeviceType.objects.count(), 1)

    def test_tracked_object_renamed(self):
        self.run_import(device_type_entry())
        device_type = DeviceType.objects.get()
        device_type.model = 'Local name'
        device_type.save()
        result = self.run_import(device_type_entry())
        self.assertFalse(result.created)
        self.assertFalse(result.matched)
        self.assertEqual(result.object, device_type)
        self.assertEqual(ImportRecord.objects.get().match_method, ImportRecordMatchChoices.MATCH_CREATED)

    def test_manufacturer_mapping(self):
        manufacturer = Manufacturer.objects.create(name='Cisco Systems', slug='cisco-systems')
        ManufacturerMapping.objects.create(name='cisco', manufacturer=manufacturer)
        device_type = DeviceType.objects.create(manufacturer=manufacturer, model='Catalyst 9300', slug='c9300')
        self.assertMatched(device_type_entry(), device_type, ImportRecordMatchChoices.MATCH_EXACT)

        # A new object is created under the mapped manufacturer
        result = self.run_import(device_type_entry(slug='catalyst-9500', model='Catalyst 9500'))
        self.assertTrue(result.created)
        self.assertEqual(result.object.manufacturer, manufacturer)

    def test_manual_link(self):
        device_type = DeviceType.objects.create(manufacturer=self.manufacturer, model='Unrelated', slug='unrelated')
        result = self.run_import(device_type_entry(), target=device_type)
        self.assertTrue(result.success, result.errors)
        self.assertEqual(result.object, device_type)
        self.assertEqual(result.match_method, ImportRecordMatchChoices.MATCH_MANUAL)

    def test_manual_link_moves_record(self):
        self.run_import(device_type_entry())
        record = ImportRecord.objects.get()
        record.pinned_fields = ['comments']
        record.save()
        device_type = DeviceType.objects.create(manufacturer=self.manufacturer, model='Other', slug='other')

        result = self.run_import(device_type_entry(), target=device_type)
        self.assertTrue(result.success, result.errors)
        record.refresh_from_db()
        self.assertEqual(record.object, device_type)
        self.assertEqual(record.match_method, ImportRecordMatchChoices.MATCH_MANUAL)
        # The pinned fields of the previously tracked object do not apply to the new one
        self.assertEqual(record.pinned_fields, [])

    def test_manual_link_to_tracked_object(self):
        device_type = DeviceType.objects.create(manufacturer=self.manufacturer, model='Other', slug='other')
        create_import_record(device_type, 'cisco/other')
        result = self.run_import(device_type_entry(), target=device_type)
        self.assertTrue(result.skipped)
        self.assertIn('cisco/other', result.message)

    def test_alias(self):
        device_type = DeviceType.objects.create(manufacturer=self.manufacturer, model='Catalyst 9300 Old', slug='c9300')
        entry = device_type_entry(model_aliases=['Catalyst 9300 Old', 'Catalyst 9300'])
        result = self.assertMatched(entry, device_type, ImportRecordMatchChoices.MATCH_EXACT)
        self.assertTrue(result.matched)

    def test_alias_agreement(self):
        # The catalog list, Review, and import agree on a match by former model name, relying on the catalog's aliases
        # rather than searching for other entries
        device_type = DeviceType.objects.create(manufacturer=self.manufacturer, model='Catalyst 9300 Old', slug='c9300')
        entry = device_type_entry(model_aliases=['Catalyst 9300 Old'])
        listed = annotate_matches([dict(entry, import_record=None)], self.user)[0]['match']
        self.assertEqual(listed.obj, device_type)
        self.assertEqual(get_importer('device-type').preview(entry).match.obj, device_type)
        client = get_client(entry)
        self.assertEqual(self.run_import(entry, client=client).object, device_type)
        client.search.assert_not_called()

    def test_required_permissions(self):
        importer = get_importer('device-type')
        perms = importer.get_required_permissions(device_type_entry(manufacturer='Juniper'), None)
        self.assertIn('dcim.view_manufacturer', perms)
        self.assertIn('dcim.add_manufacturer', perms)
        # A mapped manufacturer exists
        ManufacturerMapping.objects.create(name='Juniper', manufacturer=self.manufacturer)
        perms = importer.get_required_permissions(device_type_entry(manufacturer='Juniper'), None)
        self.assertNotIn('dcim.add_manufacturer', perms)

    def test_hidden_candidates(self):
        for i in range(2):
            DeviceType.objects.create(
                manufacturer=self.manufacturer, model=f'Switch {i}', slug=f'switch-{i}', part_number='C9300-24T'
            )
        self.user.is_superuser = False
        self.user.save()
        result = self.run_import(device_type_entry())
        self.assertTrue(result.skipped)
        self.assertEqual(result.candidates, [])
        self.assertNotIn('Switch', result.message)

    def test_hidden_blocking_object(self):
        device_type = DeviceType.objects.create(manufacturer=self.manufacturer, model='Catalyst 9300', slug='c9300')
        create_import_record(device_type, 'cisco/other')
        self.user.is_superuser = False
        self.user.save()
        result = self.run_import(device_type_entry())
        self.assertTrue(result.skipped)
        self.assertNotIn('Catalyst 9300', result.message)
        self.assertNotIn('cisco/other', result.message)

        entries = [dict(device_type_entry(), import_record=None)]
        annotate_matches(entries, self.user)
        self.assertNotIn('Catalyst 9300', entries[0]['match'].blocked)

    def test_catalog_matches(self):
        DeviceType.objects.create(manufacturer=self.manufacturer, model='Catalyst 9300', slug='c9300')
        entries = [
            dict(device_type_entry(slug=f'entry-{i}', model=f'Catalyst {i}'), import_record=None) for i in range(10)
        ]
        entries.append(dict(device_type_entry(), import_record=None))
        with CaptureQueriesContext(connection) as queries:
            annotate_matches(entries, self.user)
        # Matching is not performed per entry
        self.assertLess(len(queries), 10)
        self.assertIsNone(entries[0]['match'].obj)
        self.assertEqual(entries[-1]['match'].obj.model, 'Catalyst 9300')


class FieldOwnershipTestCase(ImportTestCase):

    def get_states(self, device_type):
        record = ImportRecord.objects.get()
        return {state.name: state for state in get_field_states(device_type, record)}

    def test_catalog_values_recorded(self):
        self.run_import(device_type_entry())
        record = ImportRecord.objects.get()
        self.assertEqual(record.catalog_values['model'], 'Catalyst 9300')
        self.assertEqual(record.catalog_values['airflow'], 'front-to-rear')
        self.assertEqual(record.catalog_values['comments'], 'From NDX')
        self.assertEqual(record.conflicts, [])

    def test_unchanged_field_follows_catalog(self):
        self.run_import(device_type_entry())
        entry = device_type_entry()
        entry['dtl']['comments'] = 'Updated'
        result = self.run_import(entry)
        self.assertEqual(result.conflicts, [])
        self.assertEqual(DeviceType.objects.get().comments, 'Updated')

    def test_local_change_kept(self):
        self.run_import(device_type_entry())
        device_type = DeviceType.objects.get()
        device_type.comments = 'Local'
        device_type.save()

        entry = device_type_entry()
        entry['dtl']['comments'] = 'Updated'
        result = self.run_import(entry)
        self.assertEqual(result.conflicts, ['comments'])
        self.assertTrue(result.message.endswith(
            'Catalyst 9300. Kept the local value of 1 field which differs from the catalog.'
        ), result.message)
        device_type.refresh_from_db()
        self.assertEqual(device_type.comments, 'Local')
        record = ImportRecord.objects.get()
        self.assertEqual(record.conflicts, ['comments'])
        self.assertEqual(record.catalog_values['comments'], 'Updated')

    def test_conflicts_updated_on_save(self):
        self.run_import(device_type_entry())
        device_type = DeviceType.objects.get()
        device_type.comments = 'Local'
        device_type.save()
        self.assertEqual(ImportRecord.objects.get().conflicts, ['comments'])

        device_type.comments = 'From NDX'
        device_type.save()
        self.assertEqual(ImportRecord.objects.get().conflicts, [])

    def test_surrounding_whitespace_ignored(self):
        # Import forms strip text, so whitespace surrounding a catalog value isn't a conflict
        DeviceType.objects.create(
            manufacturer=self.manufacturer, model='Catalyst 9300', slug='c9300', comments='From NDX'
        )
        entry = device_type_entry()
        entry['dtl']['comments'] = 'From NDX\n'
        self.assertNotIn('comments', self.run_import(entry).conflicts)

        # Applying the catalog's value resolves a conflict
        device_type = DeviceType.objects.get()
        device_type.comments = 'Local'
        device_type.save()
        self.assertIn('comments', ImportRecord.objects.get().conflicts)
        self.run_import(entry, choices={'comments': FieldChoices.CHOICE_CATALOG})
        device_type.refresh_from_db()
        self.assertEqual(device_type.comments, 'From NDX')
        device_type.save()
        self.assertNotIn('comments', ImportRecord.objects.get().conflicts)

    def test_choices(self):
        self.run_import(device_type_entry())
        device_type = DeviceType.objects.get()
        device_type.comments = 'Local'
        device_type.airflow = 'rear-to-front'
        device_type.save()

        choices = {'comments': FieldChoices.CHOICE_CATALOG, 'airflow': FieldChoices.CHOICE_LOCAL}
        result = self.run_import(device_type_entry(), choices=choices)
        self.assertEqual(result.conflicts, [])
        device_type.refresh_from_db()
        self.assertEqual(device_type.comments, 'From NDX')
        self.assertEqual(device_type.airflow, 'rear-to-front')
        record = ImportRecord.objects.get()
        self.assertEqual(record.pinned_fields, ['airflow'])
        self.assertEqual(self.get_states(device_type)['airflow'].status, FieldState.PINNED)

    def test_pinned_field_not_updated(self):
        self.run_import(device_type_entry())
        ImportRecord.objects.update(pinned_fields=['comments'])
        entry = device_type_entry()
        entry['dtl']['comments'] = 'Updated'
        self.run_import(entry)
        self.assertEqual(DeviceType.objects.get().comments, 'From NDX')

    def test_matched_object(self):
        # Empty fields are populated, and fields with other values are kept
        device_type = DeviceType.objects.create(
            manufacturer=self.manufacturer, model='Catalyst 9300', slug='c9300', comments='Local', airflow=''
        )
        result = self.run_import(device_type_entry())
        self.assertIn('comments', result.conflicts)
        device_type.refresh_from_db()
        self.assertEqual(device_type.comments, 'Local')
        self.assertEqual(device_type.airflow, 'front-to-rear')

    def test_unit_kept_with_measurement(self):
        self.run_import(device_type_entry())
        device_type = DeviceType.objects.get()
        device_type.weight = 9
        device_type.save()

        # The catalog changes the unit, which is not applied while the local weight is kept
        entry = device_type_entry()
        entry['dtl']['weight_unit'] = 'lb'
        result = self.run_import(entry)
        device_type.refresh_from_db()
        self.assertEqual(device_type.weight_unit, 'kg')
        self.assertIn('weight', result.conflicts)
        self.assertIn('weight_unit', result.conflicts)

    def test_legacy_record(self):
        device_type = DeviceType.objects.create(
            manufacturer=self.manufacturer, model='Catalyst 9300', slug='catalyst-9300', comments='Local', airflow=''
        )
        create_import_record(device_type, 'cisco/catalyst-9300', match_method=ImportRecordMatchChoices.MATCH_LEGACY)
        result = self.run_import(device_type_entry())
        self.assertEqual(result.conflicts, ['comments'])
        device_type.refresh_from_db()
        self.assertEqual(device_type.comments, 'Local')
        self.assertEqual(device_type.airflow, 'front-to-rear')
        record = ImportRecord.objects.get()
        self.assertEqual(record.match_method, ImportRecordMatchChoices.MATCH_LEGACY)
        self.assertEqual(record.catalog_values['comments'], 'From NDX')

    def test_legacy_end_of_life(self):
        # The end of life date last imported is inferred from the enrichment of a legacy record
        device_type = DeviceType.objects.create(
            manufacturer=self.manufacturer, model='Catalyst 9300', slug='catalyst-9300', end_of_life=date(2028, 1, 1)
        )
        record = create_import_record(
            device_type, 'cisco/catalyst-9300', match_method=ImportRecordMatchChoices.MATCH_LEGACY
        )
        Enrichment.objects.create(import_record=record, last_support_date='2028-01-01')
        entry = device_type_entry(enrichment={'lifecycle': {'last_support_date': '2029-06-30'}})
        self.run_import(entry)
        device_type.refresh_from_db()
        self.assertEqual(device_type.end_of_life, date(2029, 6, 30))

    def test_catalog_name(self):
        self.run_import(device_type_entry())
        device_type = DeviceType.objects.get()
        record = ImportRecord.objects.get()
        self.assertEqual(get_catalog_name(record, device_type), '')

        self.run_import(device_type_entry(model='Catalyst 9300 Series'))
        device_type.refresh_from_db()
        record.refresh_from_db()
        # The object is not renamed
        self.assertEqual(device_type.model, 'Catalyst 9300')
        self.assertEqual(get_catalog_name(record, device_type), 'Catalyst 9300 Series')

        record.pinned_fields = [KEEP_NAME_PIN]
        self.assertEqual(get_catalog_name(record, device_type), '')

    def test_catalog_name_without_model_field(self):
        # An object imported by a plugin's importer may have no model name to offer a rename of
        site = Site.objects.create(name='Site 1', slug='site-1')
        record = create_import_record(site, 'acme/site-1', entry_type='site', catalog_values={'model': 'Other'})
        self.assertEqual(get_catalog_name(record, site), '')
        preview = SimpleNamespace(match=SimpleNamespace(obj=site, tracking=record), former_name='')
        self.assertEqual(get_rename(preview, {'model': 'Other'}), '')

    def test_null_value_clears_unchanged_field(self):
        self.run_import(device_type_entry())
        entry = device_type_entry()
        entry['dtl']['comments'] = None
        result = self.run_import(entry)
        self.assertEqual(result.conflicts, [])
        record = ImportRecord.objects.get()
        self.assertIsNone(record.catalog_values['comments'])
        self.assertEqual(record.conflicts, [])
        self.assertEqual(DeviceType.objects.get().comments, '')

    def test_null_value_keeps_local_change(self):
        self.run_import(device_type_entry())
        device_type = DeviceType.objects.get()
        device_type.comments = 'Local'
        device_type.save()

        entry = device_type_entry()
        entry['dtl']['comments'] = None
        result = self.run_import(entry)
        self.assertEqual(result.conflicts, ['comments'])
        device_type.refresh_from_db()
        self.assertEqual(device_type.comments, 'Local')

    def test_dropped_value_follows_catalog(self):
        self.run_import(device_type_entry())
        entry = device_type_entry()
        del entry['dtl']['weight']
        result = self.run_import(entry)
        self.assertEqual(result.conflicts, [])
        self.assertIsNone(DeviceType.objects.get().weight)

        # A value supplied again is imported without flagging a conflict
        entry['dtl']['weight'] = 10
        result = self.run_import(entry)
        self.assertEqual(result.conflicts, [])
        self.assertEqual(DeviceType.objects.get().weight, 10)
        self.assertEqual(ImportRecord.objects.get().conflicts, [])

    def test_null_value_ignored_for_required_field(self):
        self.run_import(device_type_entry())
        entry = device_type_entry()
        entry['dtl']['u_height'] = None
        result = self.run_import(entry)
        self.assertTrue(result.success, result.errors)
        self.assertEqual(result.conflicts, [])
        self.assertEqual(DeviceType.objects.get().u_height, 1)
        self.assertNotIn('u_height', ImportRecord.objects.get().catalog_values)

    def test_apply_measurement_with_unit(self):
        self.run_import(device_type_entry())
        device_type = DeviceType.objects.get()
        for local, names, applied in (
            # If the units differ, a measurement and its unit are applied together
            ((11, 'lb'), ['weight'], ['weight', 'weight_unit']),
            ((11, 'lb'), ['weight_unit'], ['weight', 'weight_unit']),
            ((11, 'kg'), ['weight'], ['weight']),
        ):
            with self.subTest(local=local, names=names):
                device_type.weight, device_type.weight_unit = local
                device_type.save()
                self.assertCountEqual(
                    apply_catalog_values(ImportRecord.objects.get(), names, self.user), applied
                )
                device_type.refresh_from_db()
                self.assertEqual((device_type.weight, device_type.weight_unit), (6.5, 'kg'))
                self.assertEqual(ImportRecord.objects.get().conflicts, [])

    def test_unit_kept_with_unsupplied_measurement(self):
        # A unit isn't changed if a local measurement which the catalog doesn't supply is expressed in it
        def get_entry(outer_width, outer_unit):
            return mock_entry(slug='rack', model='Rack', entry_type='rack-type', dtl={
                'form_factor': '4-post-cabinet', 'width': 19, 'u_height': 42,
                'outer_width': outer_width, 'outer_unit': outer_unit,
            })

        self.run_import(get_entry(600, 'mm'))
        rack_type = RackType.objects.get()
        rack_type.outer_height = 2000
        rack_type.save()
        entry = get_entry(24, 'in')
        for kwargs in ({}, {'choices': {'outer_width': FieldChoices.CHOICE_CATALOG}}):
            with self.subTest(**kwargs):
                result = self.run_import(entry, **kwargs)
                self.assertCountEqual(result.conflicts, ['outer_width', 'outer_unit'])
                rack_type.refresh_from_db()
                self.assertEqual(
                    (rack_type.outer_width, rack_type.outer_height, rack_type.outer_unit), (600, 2000, 'mm')
                )

        record = ImportRecord.objects.get()
        states = {state.name: state for state in get_field_states(rack_type, record)}
        self.assertEqual(states['outer_width'].blocked_by, ('outer_height',))
        with self.assertRaisesMessage(AbortRequest, 'outer height'):
            apply_catalog_values(record, ['outer_width'], self.user)
        self.assertEqual(apply_catalog_values(record, None, self.user), [])

        # The catalog's values can be applied once the local measurement has been removed
        rack_type.outer_height = None
        rack_type.save()
        self.assertCountEqual(
            apply_catalog_values(ImportRecord.objects.get(), None, self.user), ['outer_width', 'outer_unit']
        )
        rack_type.refresh_from_db()
        self.assertEqual((rack_type.outer_width, rack_type.outer_unit), (24, 'in'))

    def test_empty_value_ignored(self):
        # An empty value isn't compared with a local value unless the catalog previously supplied one
        entry = device_type_entry()
        entry['part_number'] = None
        entry['dtl'].update({'comments': '', 'weight': None, 'weight_unit': None})
        self.run_import(entry)
        self.assertNotIn('part_number', ImportRecord.objects.get().catalog_values)
        device_type = DeviceType.objects.get()
        device_type.part_number, device_type.comments = 'Local', 'Local'
        device_type.save()
        self.assertEqual(ImportRecord.objects.get().conflicts, [])
        result = self.run_import(entry)
        self.assertEqual(result.conflicts, [])
        device_type.refresh_from_db()
        self.assertEqual((device_type.part_number, device_type.comments), ('Local', 'Local'))

    def test_import_measurement_with_unit(self):
        # Choosing the catalog's value for a measurement applies its unit as well, which is not pinned
        self.run_import(device_type_entry())
        device_type = DeviceType.objects.get()
        device_type.weight, device_type.weight_unit = 11, 'lb'
        device_type.save()
        result = self.run_import(device_type_entry(), choices={
            'weight': FieldChoices.CHOICE_CATALOG, 'weight_unit': FieldChoices.CHOICE_LOCAL,
        })
        self.assertEqual(result.conflicts, [])
        device_type.refresh_from_db()
        self.assertEqual((device_type.weight, device_type.weight_unit), (6.5, 'kg'))
        self.assertEqual(ImportRecord.objects.get().pinned_fields, [])

    def test_attributes_of_other_profile_ignored(self):
        # The catalog's transceiver attributes don't apply to a module type assigned another profile (or none)
        self.run_import(module_type_entry())
        profile = ModuleTypeProfile.objects.create(name='Custom')
        for profile, attributes in ((profile, {'vendor': 'Acme'}), (None, None)):
            with self.subTest(profile=profile):
                module_type = ModuleType.objects.get()
                module_type.profile, module_type.attribute_data = profile, attributes
                module_type.save()
                record = ImportRecord.objects.get()
                self.assertEqual(record.conflicts, [])
                self.assertNotIn('attribute_data', [state.name for state in get_field_states(module_type, record)])
                with self.assertRaises(AbortRequest):
                    apply_catalog_values(record, ['attribute_data'], self.user)
                self.assertEqual(ModuleType.objects.get().attribute_data, attributes)

    def test_pin_with_stale_record(self):
        self.run_import(device_type_entry())
        stale = ImportRecord.objects.get()
        entry = device_type_entry()
        entry['dtl']['comments'] = 'Updated'
        self.run_import(entry)

        # Changes made since the record was loaded are retained
        record = update_pinned_fields(stale, pin=['airflow'])
        self.assertEqual(record.pinned_fields, ['airflow'])
        record = set_pinned_fields(stale, ['comments'])
        self.assertEqual(record.pinned_fields, ['comments'])
        record = ImportRecord.objects.get()
        self.assertEqual(record.catalog_values['comments'], 'Updated')
        self.assertGreater(record.last_updated, stale.last_updated)

    def test_pin_after_target_changed(self):
        self.run_import(device_type_entry())
        stale = ImportRecord.objects.get()
        other = DeviceType.objects.create(manufacturer=self.manufacturer, model='Other', slug='other', u_height=2)
        self.run_import(device_type_entry(), target=other)

        for func, args in (
            (update_pinned_fields, (['u_height'],)),
            (set_pinned_fields, (['u_height'],)),
            (apply_catalog_values, (['u_height'], self.user)),
        ):
            with self.subTest(func=func.__name__), self.assertRaises(AbortRequest):
                func(stale, *args)
        record = ImportRecord.objects.get()
        self.assertEqual((record.object, record.pinned_fields), (other, []))
        other.refresh_from_db()
        self.assertEqual(other.u_height, 2)

    def test_pin_deleted_record(self):
        self.run_import(device_type_entry())
        stale = ImportRecord.objects.get()
        ImportRecord.objects.all().delete()
        with self.assertRaises(AbortRequest):
            update_pinned_fields(stale, pin=['u_height'])
        self.assertFalse(ImportRecord.objects.exists())

    def test_decimal_value_rounded(self):
        entry = device_type_entry()
        entry['dtl']['weight'] = 7.4
        self.run_import(entry)
        self.assertEqual(ImportRecord.objects.get().catalog_values['weight'], '7.40')

        # The catalog value can be applied after a local change
        device_type = DeviceType.objects.get()
        device_type.weight = 9
        device_type.save()
        record = ImportRecord.objects.get()
        apply_catalog_values(record, ['weight'], self.user)
        device_type.refresh_from_db()
        self.assertEqual(device_type.weight, Decimal('7.40'))

    def test_rejected_value_not_tracked(self):
        entry = device_type_entry()
        entry['dtl']['airflow'] = 'invalid-airflow'
        result = self.run_import(entry)
        self.assertTrue(result.success, result.errors)
        record = ImportRecord.objects.get()
        # The value saved in place of the rejected value is recorded
        self.assertEqual(record.catalog_values['airflow'], DeviceType.objects.get().airflow)
        result = self.run_import(entry)
        self.assertEqual(result.conflicts, [])
        self.assertEqual(ImportRecord.objects.get().conflicts, [])

    def test_rename_pinned_former_name(self):
        self.run_import(device_type_entry(model='Catalyst 9300 Old'))
        entry = device_type_entry(model_aliases=['Catalyst 9300 Old'])
        importer = get_importer('device-type')
        preview = importer.preview(entry)
        self.assertEqual(preview.former_name, 'Catalyst 9300 Old')
        self.assertEqual(get_rename(preview, entry), 'Catalyst 9300')

        ImportRecord.objects.update(pinned_fields=[KEEP_NAME_PIN])
        preview = importer.preview(entry)
        self.assertEqual(get_rename(preview, entry), '')

    def test_hidden_object_fields(self):
        self.run_import(device_type_entry())
        record = ImportRecord.objects.get()
        self.user.is_superuser = False
        self.user.save()
        self.add_permissions('ndx.view_importrecord')
        response = self.client.get(record.get_absolute_url())
        self.assertHttpStatus(response, 200)
        self.assertNotContains(response, 'Catalog Values')
        self.add_permissions('dcim.view_devicetype')
        response = self.client.get(record.get_absolute_url())
        self.assertContains(response, 'Catalog Values')

    def test_preview(self):
        device_type = DeviceType.objects.create(
            manufacturer=self.manufacturer, model='Catalyst 9300', slug='c9300', comments='Local'
        )
        preview = get_importer('device-type').preview(device_type_entry())
        self.assertEqual(preview.match.obj, device_type)
        self.assertEqual([state.name for state in preview.undecided], ['comments'])
        self.assertEqual(preview.components[0]['add'], 1)
        self.assertTrue(preview.hash)
        # Nothing is written
        self.assertFalse(ImportRecord.objects.exists())
        self.assertFalse(InterfaceTemplate.objects.exists())

    def test_local_attribute_data_kept(self):
        self.run_import(module_type_entry())
        module_type = ModuleType.objects.get()
        module_type.attribute_data = {**module_type.attribute_data, 'reach': 8000}
        module_type.save()

        result = self.run_import(module_type_entry(reach_m=40000))
        self.assertEqual(result.conflicts, ['attribute_data'])
        module_type.refresh_from_db()
        self.assertEqual(module_type.attribute_data['reach'], 8000)
        self.assertEqual(ImportRecord.objects.get().catalog_values['attribute_data']['reach'], 40000)

    def test_unchanged_attribute_data_follows_catalog(self):
        self.run_import(module_type_entry())
        result = self.run_import(module_type_entry(reach_m=40000))
        self.assertEqual(result.conflicts, [])
        self.assertEqual(ModuleType.objects.get().attribute_data['reach'], 40000)

    def test_profile_assigned_to_matched_object(self):
        module_type = ModuleType.objects.create(manufacturer=self.manufacturer, model='QSFP-100G-LR4')
        result = self.run_import(module_type_entry())
        self.assertTrue(result.success, result.errors)
        self.assertEqual(result.conflicts, [])
        module_type.refresh_from_db()
        self.assertEqual(module_type.profile.name, 'Transceiver')
        self.assertEqual(module_type.attribute_data['reach'], 10000)

    def test_local_profile_kept(self):
        self.run_import(module_type_entry())
        profile = ModuleTypeProfile.objects.create(name='Optic')
        module_type = ModuleType.objects.get()
        module_type.profile = profile
        module_type.attribute_data = {}
        module_type.save()

        result = self.run_import(module_type_entry(reach_m=40000))
        self.assertTrue(result.success, result.errors)
        self.assertEqual(result.conflicts, [])
        module_type.refresh_from_db()
        self.assertEqual(module_type.profile, profile)
        self.assertEqual(module_type.attribute_data, {})
        self.assertNotIn('attribute_data', ImportRecord.objects.get().catalog_values)


class ComponentTemplateTestCase(ImportTestCase):

    def get_entry(self, *names):
        entry = device_type_entry()
        entry['dtl']['interfaces'] = [{'name': name, 'type': '1000base-t'} for name in names]
        return entry

    def test_failed_import_reports_no_changes(self):
        self.run_import(self.get_entry('Gi1'))
        with patch('ndx.importers.workflow.update_import_record', side_effect=AbortRequest('Aborted')):
            result = self.run_import(self.get_entry('Gi1', 'Gi2'))
        self.assertFalse(result.success)
        self.assertEqual(result.errors, ['Aborted'])
        self.assertEqual(result.templates_added, [])
        self.assertEqual(result.record_fields, {})
        self.assertFalse(DeviceType.objects.get().interfacetemplates.filter(name='Gi2').exists())

    def test_matched_object_templates(self):
        # Existing templates of a matched object are not modified, and only missing templates are added
        device_type = DeviceType.objects.create(manufacturer=self.manufacturer, model='Catalyst 9300', slug='c9300')
        InterfaceTemplate.objects.create(device_type=device_type, name='Gi1', type='virtual')
        result = self.run_import(self.get_entry('Gi1', 'Gi2'))
        self.assertEqual(result.templates_added, ['interfaces Gi2'])
        self.assertEqual(device_type.interfacetemplates.get(name='Gi1').type, 'virtual')
        self.assertEqual(device_type.interfacetemplates.get(name='Gi2').type, '1000base-t')

    def test_owned_object_templates(self):
        self.run_import(self.get_entry('Gi1'))
        device_type = DeviceType.objects.get()
        device_type.interfacetemplates.update(type='virtual')
        result = self.run_import(self.get_entry('Gi1'))
        self.assertEqual(result.templates_updated, ['interfaces Gi1'])
        self.assertEqual(device_type.interfacetemplates.get().type, '1000base-t')

    def test_renamed_template(self):
        self.run_import(self.get_entry('GigabitEthernet1/0/1'))
        template = InterfaceTemplate.objects.get()
        result = self.run_import(self.get_entry('GigabitEthernet{vc_position:1}/0/1'))
        self.assertTrue(result.success, result.component_errors)
        self.assertEqual(len(result.templates_renamed), 1)
        # The template is renamed in place
        template.refresh_from_db()
        self.assertEqual(template.name, 'GigabitEthernet{vc_position:1}/0/1')
        self.assertEqual(InterfaceTemplate.objects.count(), 1)

    def test_duplicate_template_removed(self):
        self.run_import(self.get_entry('GigabitEthernet{vc_position:1}/0/1'))
        device_type = DeviceType.objects.get()
        InterfaceTemplate.objects.create(device_type=device_type, name='GigabitEthernet1/0/1', type='1000base-t')
        result = self.run_import(self.get_entry('GigabitEthernet{vc_position:1}/0/1'))
        self.assertEqual(result.templates_removed, ['interfaces GigabitEthernet1/0/1'])
        self.assertEqual(
            list(device_type.interfacetemplates.values_list('name', flat=True)), ['GigabitEthernet{vc_position:1}/0/1']
        )

    def test_duplicate_port_templates_removed(self):
        # Leftover front and rear ports are removed along with the port mapping between them
        entry = self.get_entry()
        entry['dtl'].update({
            'front-ports': [{'name': 'Front{vc_position:1}', 'type': '8p8c'}],
            'rear-ports': [{'name': 'Rear{vc_position:1}', 'type': '8p8c'}],
            'port-mappings': [{'front_port': 'Front{vc_position:1}', 'rear_port': 'Rear{vc_position:1}'}],
        })
        self.run_import(entry)
        device_type = DeviceType.objects.get()
        front_port = FrontPortTemplate.objects.create(device_type=device_type, name='Front1', type='8p8c')
        rear_port = RearPortTemplate.objects.create(device_type=device_type, name='Rear1', type='8p8c')
        PortTemplateMapping.objects.create(device_type=device_type, front_port=front_port, rear_port=rear_port)

        result = self.run_import(entry)

        self.assertCountEqual(result.templates_removed, ['front-ports Front1', 'rear-ports Rear1'])
        self.assertEqual(result.component_errors, [])
        self.assertEqual(len(result.notes), 1)
        mapping = device_type.port_mappings.get()
        self.assertEqual(mapping.front_port.name, 'Front{vc_position:1}')
        self.assertEqual(mapping.rear_port.name, 'Rear{vc_position:1}')

    def test_duplicate_rear_port_mapping_restored(self):
        # The mapping of a port which is still in use is recreated for the catalog's rear port
        entry = self.get_entry()
        entry['dtl'].update({
            'front-ports': [{'name': 'Front', 'type': '8p8c'}],
            'rear-ports': [{'name': 'Rear{vc_position:1}', 'type': '8p8c'}],
            'port-mappings': [{'front_port': 'Front', 'rear_port': 'Rear{vc_position:1}'}],
        })
        self.run_import(entry)
        device_type = DeviceType.objects.get()
        rear_port = RearPortTemplate.objects.create(device_type=device_type, name='Rear1', type='8p8c')
        device_type.port_mappings.update(rear_port=rear_port)

        result = self.run_import(entry)

        self.assertEqual(result.templates_removed, ['rear-ports Rear1'])
        self.assertEqual(device_type.port_mappings.get().rear_port.name, 'Rear{vc_position:1}')

    def test_duplicate_parent_template_removed(self):
        # A leftover parent interface can be removed only once its leftover child has been removed
        entry = self.get_entry('X{vc_position:1}', 'X{vc_position:1}.100')
        self.run_import(entry)
        device_type = DeviceType.objects.get()
        parent = InterfaceTemplate.objects.create(device_type=device_type, name='X1', type='1000base-t')
        InterfaceTemplate.objects.create(device_type=device_type, name='X1.100', type='virtual', parent=parent)
        result = self.run_import(entry)
        self.assertTrue(result.success, result.errors)
        self.assertEqual(result.templates_removed, ['interfaces X1.100', 'interfaces X1'])
        self.assertEqual(device_type.interfacetemplates.count(), 2)

    def test_duplicate_parent_template_kept(self):
        # A leftover parent interface with a child which is not in the catalog is kept
        entry = self.get_entry('X{vc_position:1}')
        self.run_import(entry)
        device_type = DeviceType.objects.get()
        parent = InterfaceTemplate.objects.create(device_type=device_type, name='X1', type='1000base-t')
        InterfaceTemplate.objects.create(device_type=device_type, name='X1.200', type='virtual', parent=parent)
        result = self.run_import(entry)
        self.assertTrue(result.success, result.errors)
        self.assertEqual(result.templates_removed, [])
        self.assertIn('X1.200', result.notes[0])
        self.assertTrue(device_type.interfacetemplates.filter(name='X1').exists())

    def test_duplicate_template_with_inventory_item_kept(self):
        # A leftover template to which an inventory item template is assigned is kept
        entry = self.get_entry('X{vc_position:1}')
        self.run_import(entry)
        device_type = DeviceType.objects.get()
        interface = InterfaceTemplate.objects.create(device_type=device_type, name='X1', type='1000base-t')
        item = InventoryItemTemplate.objects.create(device_type=device_type, name='Optic', component=interface)
        result = self.run_import(entry)
        self.assertTrue(result.success, result.errors)
        self.assertEqual(result.templates_removed, [])
        self.assertIn('Optic', result.notes[0])
        self.assertEqual(InventoryItemTemplate.objects.get(pk=item.pk).component, interface)

    def test_numeric_names(self):
        entry = self.get_entry(1, 2)
        entry['dtl'].update({
            'front-ports': [{'name': 1, 'type': '8p8c'}],
            'rear-ports': [{'name': 1, 'type': '8p8c'}],
            'port-mappings': [{'front_port': 1, 'rear_port': 1}],
        })
        entry['dtl']['interfaces'][0]['bridge'] = 2
        for __ in range(2):
            result = self.run_import(entry)
            self.assertTrue(result.success, result.errors)
            self.assertEqual(result.component_errors, [])
        self.assertEqual(result.templates_updated, [])
        device_type = DeviceType.objects.get()
        self.assertEqual(device_type.interfacetemplates.get(name='1').bridge.name, '2')
        self.assertEqual(device_type.port_mappings.count(), 1)

    def test_unrelated_template_kept(self):
        self.run_import(self.get_entry('Gi1'))
        device_type = DeviceType.objects.get()
        InterfaceTemplate.objects.create(device_type=device_type, name='Mgmt0', type='1000base-t')
        result = self.run_import(self.get_entry('Gi1'))
        self.assertEqual(result.templates_removed, [])
        self.assertTrue(device_type.interfacetemplates.filter(name='Mgmt0').exists())

    def test_matched_object_equivalent_template(self):
        # A template whose name resolves to that of an existing template is not added to a matched object
        device_type = DeviceType.objects.create(manufacturer=self.manufacturer, model='Catalyst 9300', slug='c9300')
        InterfaceTemplate.objects.create(device_type=device_type, name='GigabitEthernet1/0/1', type='1000base-t')
        result = self.run_import(self.get_entry('GigabitEthernet{vc_position:1}/0/1'))
        self.assertEqual(len(result.notes), 1)
        self.assertEqual(list(device_type.interfacetemplates.values_list('name', flat=True)), ['GigabitEthernet1/0/1'])

    def test_preview(self):
        self.run_import(self.get_entry('GigabitEthernet1/0/1', 'Gi2'))
        device_type = DeviceType.objects.get()
        device_type.interfacetemplates.filter(name='Gi2').update(type='virtual')
        entry = self.get_entry('GigabitEthernet{vc_position:1}/0/1', 'Gi2', 'Gi3')
        preview = get_importer('device-type').preview(entry)
        interfaces = preview.components[0]
        self.assertEqual(interfaces['add'], 1)
        self.assertEqual(interfaces['update'], 1)
        self.assertEqual(interfaces['rename'], 1)
        self.assertEqual(interfaces['remove'], 0)

    def test_preview_matches_import(self):
        # New templates whose names resolve to the same name are previewed as they are imported
        self.run_import(self.get_entry('Gi1'))
        entry = self.get_entry('Gi1', 'Gi1/0/1', 'Gi{vc_position:1}/0/1')
        interfaces = get_importer('device-type').preview(entry).components[0]
        self.assertEqual((interfaces['add'], interfaces['kept']), (1, 1))
        result = self.run_import(entry)
        self.assertEqual(result.templates_added, ['interfaces Gi1/0/1'])
        self.assertEqual(len(result.notes), 1)

    def test_preview_hash(self):
        def get_hash(entry):
            return get_importer('device-type').preview(entry).hash

        # A new object
        entry = self.get_entry('Gi1')
        self.assertEqual(get_hash(entry), get_hash(self.get_entry('Gi1')))
        taller = self.get_entry('Gi1')
        taller['dtl']['u_height'] = 2
        self.assertNotEqual(get_hash(entry), get_hash(taller))
        self.assertNotEqual(get_hash(entry), get_hash(self.get_entry('Gi1', 'Gi2')))

        # An existing object
        self.run_import(entry)
        original = get_hash(entry)
        self.assertNotEqual(original, get_hash(self.get_entry('Gi1', 'Gi2')))
        retyped = self.get_entry('Gi1')
        retyped['dtl']['interfaces'][0]['type'] = '10gbase-t'
        self.assertNotEqual(original, get_hash(retyped))
        ImportRecord.objects.update(match_method=ImportRecordMatchChoices.MATCH_EXACT)
        self.assertNotEqual(original, get_hash(entry))

    def test_preview_unchanged_templates(self):
        # Templates which hold the catalog's values (including references by name) are compared without validating
        # the import form
        entry = mock_pdu_entry()
        self.run_import(entry)
        with patch('ndx.importers.dcim.form_changes', wraps=form_changes) as mock_form_changes:
            preview = get_importer('device-type').preview(entry)
        mock_form_changes.assert_not_called()
        self.assertEqual([component['update'] for component in preview.components], [0, 0])

        device_type = DeviceType.objects.get()
        device_type.poweroutlettemplates.filter(name='Outlet 1').update(power_port=None)
        with patch('ndx.importers.dcim.form_changes', wraps=form_changes) as mock_form_changes:
            preview = get_importer('device-type').preview(entry)
        self.assertEqual(mock_form_changes.call_count, 1)
        self.assertEqual([component['update'] for component in preview.components], [0, 1])


class RetiredEntryTestCase(ImportTestCase):

    def test_superseded(self):
        self.run_import(device_type_entry())
        record = ImportRecord.objects.get()
        retired = device_type_entry(superseded_by='catalyst-9300-v2', dtl={})
        successor = device_type_entry(slug='catalyst-9300-v2')
        result = self.run_import(retired, client=get_client(retired, successor))
        self.assertTrue(result.success, result.errors)
        self.assertEqual(result.object, record.object)
        record.refresh_from_db()
        self.assertEqual(record.ndx_id, 'cisco/catalyst-9300-v2')

    def test_superseded_by_imported_entry(self):
        # A retired entry whose replacement has been imported separately is skipped, and not offered for update again
        self.run_import(device_type_entry())
        successor = device_type_entry(slug='catalyst-9300-v2', model='Catalyst 9300 v2')
        successor['part_number'] = 'C9300-V2'
        self.run_import(successor)
        self.assertEqual(ImportRecord.objects.count(), 2)
        ImportRecord.objects.update(status='check-required', checksum='old')
        retired = device_type_entry(superseded_by='catalyst-9300-v2', dtl={})
        result = self.run_import(retired, client=get_client(retired, successor))
        self.assertTrue(result.skipped)
        self.assertIn('imported separately', result.message)
        record = ImportRecord.objects.get(ndx_id='cisco/catalyst-9300')
        self.assertEqual((record.status, record.checksum), ('current', 'abc123'))
        self.assertEqual(ImportRecord.objects.get(ndx_id='cisco/catalyst-9300-v2').status, 'check-required')

    def test_superseded_by_retired_entry(self):
        # A chain of replacements is followed to the entry which hasn't been retired
        self.run_import(device_type_entry())
        entries = [
            device_type_entry(superseded_by='v2', dtl={}), device_type_entry(slug='v2', superseded_by='v3', dtl={}),
        ]
        result = self.run_import(entries[0], client=get_client(*entries, device_type_entry(slug='v3')))
        self.assertTrue(result.success, result.errors)
        self.assertIn('replaced by cisco/v3', result.message)
        self.assertEqual(ImportRecord.objects.get().ndx_id, 'cisco/v3')

    def test_superseded_by_dead_end(self):
        self.run_import(device_type_entry())
        for successor in (
            # Replaced by each other, and retired without a replacement
            device_type_entry(slug='v2', superseded_by='catalyst-9300', dtl={}),
            device_type_entry(slug='v2', retired=True, dtl={}),
        ):
            with self.subTest(successor=successor):
                ImportRecord.objects.update(status='check-required', checksum='old')
                retired = device_type_entry(superseded_by='v2', dtl={})
                result = self.run_import(retired, client=get_client(retired, successor))
                self.assertTrue(result.skipped)
                self.assertIn('has itself been retired', result.message)
                self.assertEqual(ImportRecord.objects.get().status, 'current')

    def test_replacement_not_retrieved(self):
        self.run_import(device_type_entry())
        retired = device_type_entry(superseded_by='v2', dtl={})
        # Only a replacement which doesn't exist is skipped; any other error is a failure
        for status_code, status in ((404, 'skipped'), (429, 'failed'), (503, 'failed')):
            with self.subTest(status_code=status_code):
                client = get_client(retired)
                client.get_entry.side_effect = [retired, mock_error_response(status_code)]
                result = self.run_import(retired, client=client)
                self.assertEqual(result.status, status)
                self.assertIn('could not be retrieved', result.message or result.errors[0])
                self.assertEqual(ImportRecord.objects.get().ndx_id, 'cisco/catalyst-9300')

    def test_replacement_reported_without_record(self):
        retired = device_type_entry(superseded_by='v2', dtl={})
        result = self.run_import(retired, client=get_client(retired, device_type_entry(slug='v2')))
        self.assertTrue(result.created)
        self.assertIn('Catalog entry cisco/catalyst-9300 has been replaced by cisco/v2', result.message)

    def test_retired_record_acknowledged(self):
        self.run_import(device_type_entry())
        ImportRecord.objects.update(status='check-required', checksum='old')
        retired = device_type_entry(retired=True, dtl={})
        # The record is unchanged if the user may not change its object
        user = User.objects.create_user(username='unprivileged')
        import_entries(['cisco/catalyst-9300'], user, client=get_client(retired))
        self.assertEqual(ImportRecord.objects.get().status, 'check-required')
        self.assertTrue(self.run_import(retired).skipped)
        self.assertEqual(ImportRecord.objects.get().status, 'current')

    def test_superseded_failure(self):
        self.run_import(device_type_entry())
        retired = device_type_entry(superseded_by='catalyst-9300-v2', dtl={})
        successor = device_type_entry(slug='catalyst-9300-v2', model='')
        result = self.run_import(retired, client=get_client(retired, successor))
        self.assertFalse(result.success)
        # The record is not moved
        self.assertEqual(ImportRecord.objects.get().ndx_id, 'cisco/catalyst-9300')

    def test_superseded_reviewed(self):
        self.run_import(device_type_entry())
        device_type = DeviceType.objects.get()
        retired = device_type_entry(superseded_by='catalyst-9300-v2', dtl={})
        successor = device_type_entry(slug='catalyst-9300-v2', dtl={'u_height': 2.0})
        # A target or choices decided by reviewing the retired entry are not applied to its replacement
        for kwargs in ({'target': device_type}, {'choices': {'u_height': FieldChoices.CHOICE_CATALOG}}):
            with self.subTest(**kwargs):
                result = self.run_import(retired, client=get_client(retired, successor), **kwargs)
                self.assertTrue(result.skipped)
                self.assertIn('Review cisco/catalyst-9300-v2 instead', result.message)
                self.assertEqual(ImportRecord.objects.get().ndx_id, 'cisco/catalyst-9300')
                device_type.refresh_from_db()
                self.assertEqual(device_type.u_height, 1)

    def test_superseded_by_other_type(self):
        retired = device_type_entry(superseded_by='nm-8x', dtl={})
        successor = device_type_entry(slug='nm-8x', entry_type='module-type')
        result = self.run_import(retired, client=get_client(retired, successor))
        self.assertTrue(result.skipped)
        self.assertFalse(ModuleType.objects.exists())

    def test_superseded_by_several(self):
        retired = device_type_entry(superseded_by_any=['catalyst-9300-a', 'catalyst-9300-b'], dtl={})
        result = self.run_import(retired)
        self.assertTrue(result.skipped)
        self.assertIn('catalyst-9300-a', result.message)

    def test_retired(self):
        retired = device_type_entry(retired=True, dtl={})
        result = self.run_import(retired)
        self.assertTrue(result.skipped)
        self.assertFalse(DeviceType.objects.exists())

    def test_superseded_post_import(self):
        # Post-import processing happens outside the database transaction of the import
        self.run_import(device_type_entry())
        retired = device_type_entry(superseded_by='catalyst-9300-v2', dtl={})
        successor = device_type_entry(slug='catalyst-9300-v2')
        depth = len(connection.savepoint_ids)
        depths = []
        post_import = lambda *args: depths.append(len(connection.savepoint_ids))  # noqa: E731
        with patch.object(DeviceTypeImporter, 'post_import', post_import):
            result = self.run_import(retired, client=get_client(retired, successor))
        self.assertTrue(result.success, result.errors)
        self.assertEqual(depths, [depth])


@override_settings(NDX_API_TOKEN='token', ISOLATED_DEPLOYMENT=False)
class RepairTemplatesTestCase(ImportTestCase):

    def test_invalid_ndx_id(self):
        device_type = DeviceType.objects.create(manufacturer=self.manufacturer, model='Catalyst 9300', slug='c9300')
        InterfaceTemplate.objects.create(device_type=device_type, name='Gi1/0/1', type='1000base-t')
        InterfaceTemplate.objects.create(device_type=device_type, name='Gi{vc_position:1}/0/1', type='1000base-t')
        create_import_record(device_type, 'invalid')
        stdout = StringIO()
        with patch('ndx.management.commands.ndx_repair_templates.get_client', return_value=get_client()):
            call_command('ndx_repair_templates', stdout=stdout)
        self.assertIn('invalid: skipped', stdout.getvalue())
        self.assertEqual(device_type.interfacetemplates.count(), 2)
