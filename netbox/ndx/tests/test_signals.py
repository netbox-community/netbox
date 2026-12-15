from unittest.mock import patch

from django.test import TestCase

from dcim.models import DeviceType, Manufacturer
from ndx.models import Enrichment, ImportRecord, Provenance

from .utils import create_import_record


class SignalsTestCase(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.manufacturer = Manufacturer.objects.create(name='Manufacturer', slug='manufacturer')

    def test_delete_object_deletes_import_record(self):
        device_type = DeviceType.objects.create(manufacturer=self.manufacturer, model='Model', slug='model')
        other_device_type = DeviceType.objects.create(manufacturer=self.manufacturer, model='Other', slug='other')
        record = create_import_record(device_type, 'acme/model')
        create_import_record(other_device_type, 'acme/other')
        enrichment = Enrichment.objects.create(import_record=record)
        Provenance.objects.create(enrichment=enrichment, field='lifecycle.ga_date')

        device_type.delete()

        self.assertEqual(list(ImportRecord.objects.values_list('ndx_id', flat=True)), ['acme/other'])
        self.assertFalse(Enrichment.objects.exists())
        self.assertFalse(Provenance.objects.exists())

    def test_save_object_updates_conflicts(self):
        device_type = DeviceType.objects.create(
            manufacturer=self.manufacturer, model='Model', slug='model', comments='From NDX'
        )
        create_import_record(device_type, 'acme/model', catalog_values={'comments': 'From NDX'})

        device_type.comments = 'Local'
        device_type.save()

        self.assertEqual(ImportRecord.objects.get().conflicts, ['comments'])

    @patch('ndx.signals.router')
    def test_records_stored_elsewhere(self, router):
        """
        Import records which are not written to the database of a modified object (e.g. as they are exempt from a
        netbox-branching branch) are left alone.
        """
        device_type = DeviceType.objects.create(
            manufacturer=self.manufacturer, model='Model', slug='model', comments='From NDX'
        )
        create_import_record(device_type, 'acme/model', catalog_values={'comments': 'From NDX'})
        router.db_for_write.return_value = 'other'

        device_type.comments = 'Local'
        device_type.save()
        self.assertEqual(ImportRecord.objects.get().conflicts, [])

        device_type.delete()
        self.assertTrue(ImportRecord.objects.exists())
