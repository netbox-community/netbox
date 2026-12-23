from io import StringIO
from unittest.mock import MagicMock, patch

from django.core.management import CommandError, call_command
from django.test import TestCase, override_settings

from core.choices import JobStatusChoices
from core.models import Job, ObjectChange
from dcim.models import (
    DeviceType,
    FrontPortTemplate,
    InterfaceTemplate,
    InventoryItemTemplate,
    Manufacturer,
    PortTemplateMapping,
    RearPortTemplate,
)
from ndx.choices import ImportRecordMatchChoices
from ndx.jobs import SyncJob
from ndx.models import ImportRecord
from users.models import User
from utilities.request import apply_request_processors

from .utils import (
    create_import_record,
    mock_auth_response,
    mock_entry,
    mock_error_response,
    mock_manifest_response,
)


@override_settings(NDX_API_TOKEN='token', ISOLATED_DEPLOYMENT=False)
class NDXSyncCommandTestCase(TestCase):

    @classmethod
    def setUpTestData(cls):
        manufacturer = Manufacturer.objects.create(name='Cisco', slug='cisco')
        cls.device_type = DeviceType.objects.create(
            manufacturer=manufacturer, model='Catalyst 9300', slug='catalyst-9300'
        )
        create_import_record(cls.device_type, 'cisco/catalyst-9300', checksum='old')
        cls.user = User.objects.create(username='admin', is_superuser=True)

    def setUp(self):
        self.client = MagicMock()
        self.client.verify_auth.return_value = mock_auth_response('paid')
        self.client.get_manifest.return_value = mock_manifest_response({'cisco': 'new'})
        self.client.check_sync.return_value = {'total_count': 50000}
        self.client.get_entry.return_value = mock_entry(model='Catalyst 9300')
        self.client.get_image.return_value = None
        for target in ('ndx.jobs.get_client', 'ndx.importers.workflow.get_client'):
            patcher = patch(target, return_value=self.client)
            patcher.start()
            self.addCleanup(patcher.stop)

    def call(self, *args):
        stdout = StringIO()
        call_command('ndx_sync', *args, stdout=stdout)
        return stdout.getvalue()

    def test_sync(self):
        output = self.call()
        self.assertIn('1 status change(s); 0 current, 1 check(s) required, 0 unknown', output)
        self.assertEqual(ImportRecord.objects.get().status, 'check-required')
        self.client.get_entry.assert_not_called()

        # The sync is recorded as a job
        job = Job.objects.get(name=SyncJob.name)
        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)
        self.assertEqual(job.data['check_required'], 1)

    def test_sync_vendor(self):
        self.call('--vendor', 'juniper')
        self.assertEqual(ImportRecord.objects.get().status, 'current')
        self.assertEqual(Job.objects.get(name=SyncJob.name).data['vendor'], 'juniper')

    def test_apply(self):
        output = self.call('--apply', '--user', 'admin')
        self.assertIn('1 updated', output)
        record = ImportRecord.objects.get()
        self.assertEqual(record.status, 'current')
        self.assertEqual(record.checksum, 'new')
        self.assertTrue(ObjectChange.objects.filter(user=self.user, changed_object_id=self.device_type.pk).exists())

    def test_apply_failure(self):
        self.client.get_entry.return_value = mock_error_response(404)
        with self.assertRaisesMessage(CommandError, 'Failed to apply 1 of 1 update(s)'):
            self.call('--apply', '--user', 'admin')
        self.assertEqual(ImportRecord.objects.get().status, 'check-required')

    def test_apply_requires_user(self):
        with self.assertRaises(CommandError):
            self.call('--apply')
        with self.assertRaises(CommandError):
            self.call('--apply', '--user', 'nobody')
        self.client.verify_auth.assert_not_called()

    def test_sync_failure(self):
        self.client.verify_auth.return_value = mock_error_response(401)
        with self.assertRaisesMessage(CommandError, 'HTTP 401'), self.assertLogs('netbox.jobs', 'WARNING'):
            self.call()
        self.assertEqual(Job.objects.get(name=SyncJob.name).status, JobStatusChoices.STATUS_FAILED)

    @override_settings(NDX_API_TOKEN=None)
    def test_disabled(self):
        with self.assertRaises(CommandError):
            self.call()


class NDXReportRenamesCommandTestCase(TestCase):

    @classmethod
    def setUpTestData(cls):
        cisco = Manufacturer.objects.create(name='Cisco', slug='cisco')
        juniper = Manufacturer.objects.create(name='Juniper', slug='juniper')
        specs = (
            # (manufacturer, local model, vendor slug, catalog model, match method, pinned fields)
            (cisco, 'Old Created', 'cisco', 'New Created', ImportRecordMatchChoices.MATCH_CREATED, []),
            (cisco, 'Old Legacy', 'cisco', 'New Legacy', ImportRecordMatchChoices.MATCH_LEGACY, []),
            (cisco, 'Old Matched', 'cisco', 'New Matched', ImportRecordMatchChoices.MATCH_EXACT, []),
            (cisco, 'Old Pinned', 'cisco', 'New Pinned', ImportRecordMatchChoices.MATCH_CREATED, ['model']),
            (cisco, 'Unchanged', 'cisco', 'unchanged ', ImportRecordMatchChoices.MATCH_CREATED, []),
            (cisco, 'No Values', 'cisco', None, ImportRecordMatchChoices.MATCH_CREATED, []),
            (juniper, 'Old Juniper', 'juniper', 'New Juniper', ImportRecordMatchChoices.MATCH_CREATED, []),
        )
        for i, (manufacturer, model, vendor, catalog_model, method, pinned) in enumerate(specs):
            device_type = DeviceType.objects.create(manufacturer=manufacturer, model=model, slug=f'model-{i}')
            create_import_record(
                device_type, f'{vendor}/model-{i}', match_method=method, pinned_fields=pinned,
                catalog_values={'model': catalog_model} if catalog_model else {},
            )

    def call(self, *args):
        stdout = StringIO()
        call_command('ndx_report_renames', *args, stdout=stdout)
        return stdout.getvalue()

    def test_owned(self):
        output = self.call()
        self.assertIn('cisco/model-0: Old Created -> New Created', output)
        self.assertIn('cisco/model-1: Old Legacy -> New Legacy', output)
        self.assertIn('juniper/model-6: Old Juniper -> New Juniper', output)
        # A matched object, an object whose name is pinned, and one whose name matches (ignoring case and spacing)
        # are not reported
        self.assertNotIn('Old Matched', output)
        self.assertNotIn('Old Pinned', output)
        self.assertNotIn('Unchanged', output)
        self.assertNotIn('No Values', output)
        self.assertIn('3 object(s) have a different name in the catalog.', output)

    def test_include_matched(self):
        output = self.call('--include-matched')
        self.assertIn('cisco/model-2: Old Matched -> New Matched', output)
        self.assertIn('4 object(s) have a different name in the catalog.', output)

    def test_vendor(self):
        output = self.call('--vendor', 'juniper')
        self.assertIn('juniper/model-6: Old Juniper -> New Juniper', output)
        self.assertNotIn('cisco/', output)
        self.assertIn('1 object(s) have a different name in the catalog.', output)

    def test_none_renamed(self):
        output = self.call('--vendor', 'arista')
        self.assertEqual(output.strip(), 'No objects have a different name in the catalog.')

    def test_orphaned_record(self):
        # A record whose object no longer exists is ignored
        create_import_record(DeviceType(pk=999999), 'cisco/orphan', catalog_values={'model': 'Orphan'})
        output = self.call()
        self.assertNotIn('cisco/orphan', output)
        self.assertIn('3 object(s) have a different name', output)


@override_settings(NDX_API_TOKEN='token', ISOLATED_DEPLOYMENT=False)
class NDXRepairTemplatesCommandTestCase(TestCase):
    CONFLICTING = ('Gi0/0/1', 'Gi{vc_position}/0/1')

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create(username='admin', is_superuser=True)
        cls.manufacturer = Manufacturer.objects.create(name='Cisco', slug='cisco')

    def setUp(self):
        self.client = MagicMock()
        self.client.get_entry.side_effect = self.get_entry
        # Interface templates listed by each catalog entry
        self.catalog = {}
        patcher = patch('ndx.management.commands.ndx_repair_templates.get_client', return_value=self.client)
        patcher.start()
        self.addCleanup(patcher.stop)

    def get_entry(self, vendor_slug, slug):
        names = self.catalog.get(slug)
        if names is None:
            return mock_error_response(404)
        return mock_entry(slug=slug, dtl={'interfaces': [{'name': name, 'type': '1000base-t'} for name in names]})

    def create_device_type(self, slug='model', names=CONFLICTING, catalog=('Gi{vc_position}/0/1',), **kwargs):
        device_type = DeviceType.objects.create(manufacturer=self.manufacturer, model=slug, slug=slug)
        create_import_record(device_type, f'cisco/{slug}', **kwargs)
        for name in names:
            InterfaceTemplate.objects.create(device_type=device_type, name=name, type='1000base-t')
        self.catalog[slug] = catalog
        return device_type

    def call(self, *args):
        stdout = StringIO()
        call_command('ndx_repair_templates', *args, stdout=stdout)
        return stdout.getvalue()

    def get_names(self, device_type):
        return sorted(device_type.interfacetemplates.values_list('name', flat=True))

    def test_dry_run(self):
        device_type = self.create_device_type()
        output = self.call()
        self.assertIn('cisco/model: interfaces Gi0/0/1 conflicts with Gi{vc_position}/0/1', output)
        self.assertIn('1 template(s) to remove. Run with --apply to remove them.', output)
        self.assertEqual(self.get_names(device_type), sorted(self.CONFLICTING))

    def test_apply(self):
        device_type = self.create_device_type()
        other = self.create_device_type('other', names=('Gi0/0/2',), catalog=('Gi0/0/2',))
        DeviceType.objects.filter(pk=device_type.pk).update(interface_template_count=99)
        template = device_type.interfacetemplates.get(name='Gi0/0/1')

        output = self.call('--apply', '--user', 'admin')

        self.assertIn('Removed 1 template(s) from 1 object(s).', output)
        # The catalog's template is kept, and the cached count is recalculated
        self.assertEqual(self.get_names(device_type), ['Gi{vc_position}/0/1'])
        device_type.refresh_from_db()
        self.assertEqual(device_type.interface_template_count, 1)
        self.assertEqual(self.get_names(other), ['Gi0/0/2'])
        # The deletion is change-logged and attributed to the user
        change = ObjectChange.objects.get(changed_object_id=template.pk, action='delete')
        self.assertEqual(change.user, self.user)

    def test_apply_requires_user(self):
        device_type = self.create_device_type()
        with self.assertRaisesMessage(CommandError, '--user is required'):
            self.call('--apply')
        with self.assertRaisesMessage(CommandError, 'Active user not found: nobody'):
            self.call('--apply', '--user', 'nobody')
        User.objects.filter(username='admin').update(is_active=False)
        with self.assertRaisesMessage(CommandError, 'Active user not found: admin'):
            self.call('--apply', '--user', 'admin')
        self.assertEqual(self.get_names(device_type), sorted(self.CONFLICTING))
        self.client.get_entry.assert_not_called()

    def test_apply_continues_after_failure(self):
        device_type = self.create_device_type()
        other = self.create_device_type('other')
        DeviceType.objects.filter(pk__in=(device_type.pk, other.pk)).update(interface_template_count=99)
        delete = InterfaceTemplate.delete

        def fail_for_model(template, *args, **kwargs):
            if template.device_type_id == device_type.pk:
                raise ValueError('Deletion failed')
            return delete(template, *args, **kwargs)

        with patch.object(InterfaceTemplate, 'delete', fail_for_model):
            with self.assertRaisesMessage(CommandError, 'Failed to remove 1 template(s): model: Gi0/0/1'):
                self.call('--apply', '--user', 'admin')

        self.assertEqual(self.get_names(device_type), sorted(self.CONFLICTING))
        self.assertEqual(self.get_names(other), ['Gi{vc_position}/0/1'])
        other.refresh_from_db()
        self.assertEqual(other.interface_template_count, 1)

    def call_with_change(self, change):
        """
        Apply repairs, making a change after conflicts have been identified but before any template is removed.
        """
        def apply_change(request):
            change()
            return apply_request_processors(request)

        with patch('ndx.management.commands.ndx_repair_templates.apply_request_processors', side_effect=apply_change):
            return self.call('--apply', '--user', 'admin')

    def test_apply_rechecks_dependents(self):
        device_type = self.create_device_type(names=())
        parent = InventoryItemTemplate.objects.create(device_type=device_type, name='Card0')
        InventoryItemTemplate.objects.create(device_type=device_type, name='Card{vc_position}')
        self.client.get_entry.side_effect = None
        self.client.get_entry.return_value = mock_entry(
            slug='model', dtl={'inventory-items': [{'name': 'Card{vc_position}'}]}
        )
        output = self.call_with_change(
            lambda: InventoryItemTemplate.objects.create(device_type=device_type, name='Child', parent=parent)
        )
        self.assertIn('kept Card0 (it has changed since it was checked)', output)
        self.assertEqual(device_type.inventoryitemtemplates.count(), 3)

    def test_apply_rechecks_conflict(self):
        def rename_template(device_type):
            device_type.interfacetemplates.filter(name='Gi0/0/1').update(name='Gi0/0/9')

        def rename_listed_template(device_type):
            device_type.interfacetemplates.filter(name='Gi{vc_position}/0/1').update(name='Gi0/0/9')

        def delete_listed_template(device_type):
            device_type.interfacetemplates.filter(name='Gi{vc_position}/0/1').delete()

        def disown(device_type):
            ImportRecord.objects.filter(object_id=device_type.pk).update(
                match_method=ImportRecordMatchChoices.MATCH_MANUAL
            )

        def unlink(device_type):
            ImportRecord.objects.filter(object_id=device_type.pk).delete()

        changes = (rename_template, rename_listed_template, delete_listed_template, disown, unlink)
        for i, change in enumerate(changes):
            with self.subTest(change=change.__name__):
                device_type = self.create_device_type(f'model-{i}')
                template = device_type.interfacetemplates.get(name='Gi0/0/1')

                output = self.call_with_change(lambda: change(device_type))
                self.assertIn(f'cisco/model-{i}: kept Gi0/0/1 (it has changed since it was checked)', output)
                self.assertIn('Removed 0 template(s) from 0 object(s).', output)
                self.assertTrue(InterfaceTemplate.objects.filter(pk=template.pk).exists())
                DeviceType.objects.filter(pk=device_type.pk).delete()
                ImportRecord.objects.all().delete()

    @override_settings(NDX_API_TOKEN=None)
    def test_disabled(self):
        self.create_device_type()
        with self.assertRaisesMessage(CommandError, 'The NDX integration is not enabled'):
            self.call()
        self.client.get_entry.assert_not_called()

    def test_no_conflicts(self):
        self.create_device_type(names=('Gi0/0/1', 'Gi0/0/2'), catalog=('Gi0/0/1',))
        self.assertIn('No conflicting templates to remove.', self.call('--apply', '--user', 'admin'))
        self.client.get_entry.assert_not_called()

    def test_catalog_lists_none(self):
        device_type = self.create_device_type(catalog=('Gi0/0/9',))
        output = self.call('--apply', '--user', 'admin')
        self.assertIn('skipped interfaces Gi0/0/1, Gi{vc_position}/0/1 (the catalog lists none of them)', output)
        self.assertIn('No conflicting templates to remove.', output)
        self.assertEqual(self.get_names(device_type), sorted(self.CONFLICTING))

    def test_catalog_lists_both(self):
        device_type = self.create_device_type(catalog=self.CONFLICTING)
        output = self.call('--apply', '--user', 'admin')
        self.assertIn('(the catalog lists more than one of them)', output)
        self.assertEqual(self.get_names(device_type), sorted(self.CONFLICTING))

    def test_catalog_error(self):
        device_type = self.create_device_type()
        del self.catalog['model']
        output = self.call('--apply', '--user', 'admin')
        self.assertIn('cisco/model: skipped (Not found in the NDX catalog)', output)
        self.assertEqual(self.get_names(device_type), sorted(self.CONFLICTING))

    def test_orphaned_record(self):
        create_import_record(DeviceType(pk=999999), 'cisco/orphan')
        self.assertIn('No conflicting templates to remove.', self.call('--apply', '--user', 'admin'))

    def test_matched_objects_ignored(self):
        device_type = self.create_device_type(match_method=ImportRecordMatchChoices.MATCH_EXACT)
        self.assertIn('No conflicting templates to remove.', self.call('--apply', '--user', 'admin'))
        self.assertEqual(self.get_names(device_type), sorted(self.CONFLICTING))

    def test_legacy_objects_repaired(self):
        device_type = self.create_device_type(match_method=ImportRecordMatchChoices.MATCH_LEGACY)
        self.call('--apply', '--user', 'admin')
        self.assertEqual(self.get_names(device_type), ['Gi{vc_position}/0/1'])

    def test_template_with_port_mappings_removed(self):
        device_type = self.create_device_type(names=())
        front_port = FrontPortTemplate.objects.create(device_type=device_type, name='Front1', type='8p8c')
        rear_port = RearPortTemplate.objects.create(device_type=device_type, name='Rear0', type='8p8c')
        RearPortTemplate.objects.create(device_type=device_type, name='Rear{vc_position}', type='8p8c')
        PortTemplateMapping.objects.create(
            device_type=device_type, front_port=front_port, front_port_position=1, rear_port=rear_port,
            rear_port_position=1,
        )
        self.client.get_entry.side_effect = None
        self.client.get_entry.return_value = mock_entry(
            slug='model', dtl={'rear-ports': [{'name': 'Rear{vc_position}', 'type': '8p8c'}]}
        )

        output = self.call('--apply', '--user', 'admin')

        self.assertIn('rear-ports Rear0 conflicts with Rear{vc_position} (and has 1 port mapping(s)', output)
        self.assertEqual(list(device_type.rearporttemplates.values_list('name', flat=True)), ['Rear{vc_position}'])
        self.assertFalse(PortTemplateMapping.objects.exists())
        self.assertTrue(device_type.frontporttemplates.filter(name='Front1').exists())

    def test_conflicting_parent_removed(self):
        names = ('X{vc_position}', 'X{vc_position}.100', 'X0', 'X0.100')
        device_type = self.create_device_type(names=names)
        parent = device_type.interfacetemplates.get(name='X0')
        device_type.interfacetemplates.filter(name='X0.100').update(type='virtual', parent=parent)
        self.client.get_entry.side_effect = None
        self.client.get_entry.return_value = mock_entry(
            slug='model', dtl={'interfaces': [{'name': name} for name in names[:2]]}
        )
        self.call('--apply', '--user', 'admin')
        self.assertEqual(self.get_names(device_type), sorted(names[:2]))

    def test_template_with_inventory_item_kept(self):
        device_type = self.create_device_type()
        interface = device_type.interfacetemplates.get(name='Gi0/0/1')
        InventoryItemTemplate.objects.create(device_type=device_type, name='Optic', component=interface)

        output = self.call('--apply', '--user', 'admin')

        self.assertIn('kept interfaces Gi0/0/1 (other templates depend on it: ', output)
        self.assertIn('Optic', output)
        self.assertEqual(self.get_names(device_type), sorted(self.CONFLICTING))

    def test_template_with_dependents_kept(self):
        device_type = self.create_device_type(names=())
        parent = InventoryItemTemplate.objects.create(device_type=device_type, name='Card0')
        InventoryItemTemplate.objects.create(device_type=device_type, name='Card{vc_position}')
        InventoryItemTemplate.objects.create(device_type=device_type, name='Child', parent=parent)
        self.client.get_entry.side_effect = None
        self.client.get_entry.return_value = mock_entry(
            slug='model', dtl={'inventory-items': [{'name': 'Card{vc_position}'}, {'name': 'Child'}]}
        )

        output = self.call('--apply', '--user', 'admin')

        self.assertIn('kept inventory-items Card0 (other templates depend on it: ', output)
        self.assertIn('Child', output)
        self.assertEqual(device_type.inventoryitemtemplates.count(), 3)
