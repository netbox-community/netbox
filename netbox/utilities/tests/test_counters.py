import json
import threading
from unittest.mock import patch

from django.db import connection, transaction
from django.db.utils import ConnectionDoesNotExist
from django.test import TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from core.models import ObjectType
from dcim.models import *
from users.models import ObjectPermission
from utilities.counters import (
    buffer_counter_updates,
    connect_counters,
    flush_counter_updates,
    post_delete_receiver,
    post_save_receiver,
    pre_delete_receiver,
    update_counter,
)
from utilities.testing import APITestCase
from utilities.testing.base import TestCase
from utilities.testing.utils import create_test_device


class CountersTestCase(TestCase):
    """
    Validate the operation of the CounterCacheField (tracking counters).
    """
    @classmethod
    def setUpTestData(cls):
        # Create devices
        device1 = create_test_device('Device 1')
        device2 = create_test_device('Device 2')

        # Create interfaces
        Interface.objects.create(device=device1, name='Interface 1')
        Interface.objects.create(device=device1, name='Interface 2')
        Interface.objects.create(device=device2, name='Interface 3')
        Interface.objects.create(device=device2, name='Interface 4')

    def test_interface_count_creation(self):
        """
        When a tracked object (Interface) is added, the tracking counter should be updated.
        """
        device1, device2 = Device.objects.all()
        self.assertEqual(device1.interface_count, 2)
        self.assertEqual(device2.interface_count, 2)

        interface1 = Interface.objects.create(device=device1, name='Interface 5')
        Interface.objects.create(device=device2, name='Interface 6')
        device1.refresh_from_db()
        device2.refresh_from_db()
        self.assertEqual(device1.interface_count, 3)
        self.assertEqual(device2.interface_count, 3)

        # test saving an existing object - counter should not change
        interface1.save()
        device1.refresh_from_db()
        self.assertEqual(device1.interface_count, 3)

        # test save where tracked object FK back pointer is None
        vc = VirtualChassis.objects.create(name='Virtual Chassis 1')
        device1.virtual_chassis = vc
        device1.save()
        vc.refresh_from_db()
        self.assertEqual(vc.member_count, 1)

    def test_interface_count_deletion(self):
        """
        When a tracked object (Interface) is deleted, the tracking counter should be updated.
        """
        device1, device2 = Device.objects.all()
        self.assertEqual(device1.interface_count, 2)
        self.assertEqual(device2.interface_count, 2)

        Interface.objects.get(name='Interface 1').delete()
        Interface.objects.get(name='Interface 3').delete()
        device1.refresh_from_db()
        device2.refresh_from_db()
        self.assertEqual(device1.interface_count, 1)
        self.assertEqual(device2.interface_count, 1)

    def test_counter_skipped_when_parent_deleted(self):
        """
        Deleting a parent object should not issue a counter update for each cascaded child on that
        same parent (the row is being removed, so the UPDATE is a no-op). Counters on surviving
        related objects must still be updated.
        """
        device1 = Device.objects.get(name='Device 1')
        device_type = device1.device_type
        self.assertEqual(device_type.device_count, 2)

        # The Device must have tracked children for the suppression to be meaningful; otherwise the
        # assertions below would pass trivially with nothing to suppress
        self.assertEqual(device1.interfaces.count(), 2)

        # Wrap update_counter so the real counter logic still runs while we record each call
        with patch('utilities.counters.update_counter', wraps=update_counter) as mock_update:
            device1.delete()

        # The Device's own interface counter must not be updated per cascaded Interface, since the
        # Device is itself being deleted
        counter_names = [call.args[2] for call in mock_update.call_args_list]
        self.assertNotIn('interface_count', counter_names)

        # The counter on the surviving parent (DeviceType) must still be decremented
        self.assertIn('device_count', counter_names)
        device_type.refresh_from_db()
        self.assertEqual(device_type.device_count, 1)

        # Exactly one update should fire (DeviceType.device_count). Without the optimization the two
        # cascaded Interfaces on Device 1 would each have triggered an interface_count update.
        self.assertEqual(mock_update.call_count, 1)

    def test_counter_skipped_when_parent_deleted_via_queryset(self):
        """
        A bulk QuerySet delete (e.g. Device.objects.filter(...).delete(), as used by scripts,
        plugins, and programmatic callers) sets `origin` to the QuerySet rather than a single
        object. Counter updates for children whose parent belongs to that QuerySet must be
        suppressed, while counters on surviving related objects are still updated.
        """
        device1 = Device.objects.get(name='Device 1')
        device_type = device1.device_type
        self.assertEqual(device_type.device_count, 2)

        # The Device must have tracked children for the suppression to be meaningful
        self.assertEqual(device1.interfaces.count(), 2)

        # Wrap update_counter so the real counter logic still runs while we record each call
        with patch('utilities.counters.update_counter', wraps=update_counter) as mock_update:
            Device.objects.filter(name='Device 1').delete()

        # The deleted Device's interface_count must not be decremented per cascaded Interface, and
        # the only update should be the surviving DeviceType's device_count
        counter_names = [call.args[2] for call in mock_update.call_args_list]
        self.assertEqual(counter_names, ['device_count'])
        device_type.refresh_from_db()
        self.assertEqual(device_type.device_count, 1)

    def test_interface_count_move(self):
        """
        When a tracked object (Interface) is moved, the tracking counter should be updated.
        """
        device1, device2 = Device.objects.all()
        self.assertEqual(device1.interface_count, 2)
        self.assertEqual(device2.interface_count, 2)

        interface1 = Interface.objects.get(name='Interface 1')
        interface1.device = device2
        interface1.save()

        device1.refresh_from_db()
        device2.refresh_from_db()
        self.assertEqual(device1.interface_count, 1)
        self.assertEqual(device2.interface_count, 3)

    def test_mptt_child_delete(self):
        device1 = Device.objects.first()
        inventory_item1 = InventoryItem.objects.create(device=device1, name='Inventory Item 1')
        InventoryItem.objects.create(device=device1, name='Inventory Item 2', parent=inventory_item1)
        device1.refresh_from_db()
        self.assertEqual(device1.inventory_item_count, 2)

        # Setup bulk_delete for the inventory items
        self.add_permissions('dcim.view_inventoryitem', 'dcim.delete_inventoryitem')
        pk_list = device1.inventoryitems.values_list('pk', flat=True)
        data = {
            'pk': pk_list,
            'confirm': True,
            '_confirm': True,  # Form button
        }

        # Try POST with model-level permission
        self.client.post(reverse("dcim:inventoryitem_bulk_delete"), data)
        device1.refresh_from_db()
        self.assertEqual(device1.inventory_item_count, 0)

    def test_signal_connections_are_idempotent_per_sender(self):
        """
        Calling connect_counters() again must not register duplicate receivers.
        Creating a device after repeated "connect_counters" should still yield +1.
        """
        connect_counters(DeviceType, VirtualChassis)
        vc, _ = VirtualChassis.objects.get_or_create(name='Virtual Chassis 1')
        device1, device2 = Device.objects.all()
        self.assertEqual(device1.device_type.device_count, 2)
        self.assertEqual(vc.member_count, 0)

        # Call again (should be a no-op for sender registrations)
        connect_counters(DeviceType, VirtualChassis)

        # Create one new device
        device3 = create_test_device('Device 3')
        device3.virtual_chassis = vc
        device3.save()

        # Ensure counter incremented correctly
        device1.refresh_from_db()
        vc.refresh_from_db()
        self.assertEqual(device1.device_type.device_count, 3, 'device_count should increment exactly once')
        self.assertEqual(vc.member_count, 1, 'member_count should increment exactly once')

        # Clean up and ensure counter decremented correctly
        device3.delete()
        device1.refresh_from_db()
        vc.refresh_from_db()
        self.assertEqual(device1.device_type.device_count, 2, 'device_count should decrement exactly once')
        self.assertEqual(vc.member_count, 0, 'member_count should decrement exactly once')


class UnpinnedQuery(Exception):
    """Raised when a query which should have been pinned to a connection is routed instead."""


class PinnedConnectionRouter:
    """
    Fails any read or write of the given models which is not pinned to an explicit database alias.
    Django consults DATABASE_ROUTERS only for queries which name no connection, so a signal handler
    which threads through the alias supplied by the signal never reaches this router. Each test
    leaves out the model being written, as Django routes that write itself.
    """
    def __init__(self, *models):
        self.models = models

    def _check(self, model, **hints):
        if model in self.models:
            raise UnpinnedQuery(f"{model.__name__} query was routed rather than pinned to a connection")

    db_for_read = _check
    db_for_write = _check


class CounterConnectionTestCase(TestCase):
    """
    Validate that the counter cache handlers issue their queries against the connection the
    triggering object was written to, rather than letting DATABASE_ROUTERS select one. A routed
    query updates a counter in a different database than the one holding the change which triggered
    it, leaving the cached count silently wrong.
    """
    @classmethod
    def setUpTestData(cls):
        cls.device = create_test_device('Device 1')

    def test_create_pins_counter_increment(self):
        with override_settings(DATABASE_ROUTERS=[PinnedConnectionRouter(Device)]):
            Interface.objects.create(device=self.device, name='Interface 1')

        self.device.refresh_from_db()
        self.assertEqual(self.device.interface_count, 1)

    def test_move_pins_both_counter_updates(self):
        other = create_test_device('Device 2')
        interface = Interface.objects.create(device=self.device, name='Interface 1')

        interface = Interface.objects.get(pk=interface.pk)
        interface.device = other
        with override_settings(DATABASE_ROUTERS=[PinnedConnectionRouter(Device)]):
            interface.save()

        self.device.refresh_from_db()
        other.refresh_from_db()
        self.assertEqual(self.device.interface_count, 0)
        self.assertEqual(other.interface_count, 1)

    def test_receivers_use_the_alias_supplied_by_the_signal(self):
        """
        The tests above prove the queries name *an* alias, but with one configured database that
        alias is always 'default' — they would pass just as well against a hardcoded
        .using('default'). Invoking each receiver with an alias that does not exist distinguishes
        "threaded through from the signal" from "happens to be the default".
        """
        interface = Interface.objects.create(device=self.device, name='Interface 1')
        interface = Interface.objects.get(pk=interface.pk)

        with self.assertRaises(ConnectionDoesNotExist):
            post_save_receiver(Interface, interface, created=True, using='nonexistent')

        # origin=None: the parent is not itself being deleted, so the existence guard runs
        with self.assertRaises(ConnectionDoesNotExist):
            pre_delete_receiver(Interface, interface, origin=None, using='nonexistent')

        with self.assertRaises(ConnectionDoesNotExist):
            post_delete_receiver(Interface, interface, origin=None, using='nonexistent')

    def test_delete_pins_counter_decrement(self):
        interface = Interface.objects.create(device=self.device, name='Interface 1')
        self.device.refresh_from_db()
        self.assertEqual(self.device.interface_count, 1)

        # The delete itself is pinned, as Django routes an unpinned one; that leaves
        # pre_delete_receiver's existence guard as the only Interface query in scope, and that read
        # decides whether the decrement below happens at all.
        with override_settings(DATABASE_ROUTERS=[PinnedConnectionRouter(Device, Interface)]):
            Interface.objects.using('default').filter(pk=interface.pk).delete()

        self.device.refresh_from_db()
        self.assertEqual(self.device.interface_count, 0)


def get_counter_updates(queries, table):
    """Return the indexes of the captured queries which update the given table."""
    return [i for i, query in enumerate(queries) if query['sql'].startswith(f'UPDATE "{table}"')]


class BufferedCounterTestCase(TestCase):
    """
    Validate the buffering of counter updates within a buffer_counter_updates() block.
    """
    @classmethod
    def setUpTestData(cls):
        cls.device1 = create_test_device('Device 1')
        cls.device2 = create_test_device('Device 2')

    def test_updates_are_deferred_and_collapsed(self):
        with CaptureQueriesContext(connection) as queries:
            with transaction.atomic(), buffer_counter_updates():
                Interface.objects.create(device=self.device2, name='Interface 1')
                Interface.objects.create(device=self.device1, name='Interface 2')
                Interface.objects.create(device=self.device1, name='Interface 3')
                FrontPort.objects.create(device=self.device1, name='Front Port 1', type='8p8c')
                self.assertEqual(get_counter_updates(queries.captured_queries, 'dcim_device'), [])
                self.device1.refresh_from_db()
                self.assertEqual(self.device1.interface_count, 0)

        # One UPDATE per parent row, in PK order
        updates = [queries.captured_queries[i]['sql'] for i in get_counter_updates(queries, 'dcim_device')]
        self.assertEqual(len(updates), 2)
        self.assertRegex(updates[0], rf'"id" = {self.device1.pk}$')
        self.assertRegex(updates[1], rf'"id" = {self.device2.pk}$')

        self.device1.refresh_from_db()
        self.device2.refresh_from_db()
        self.assertEqual(self.device1.interface_count, 2)
        self.assertEqual(self.device1.front_port_count, 1)
        self.assertEqual(self.device2.interface_count, 1)

    def test_net_zero_change_issues_no_update(self):
        with CaptureQueriesContext(connection) as queries:
            with transaction.atomic(), buffer_counter_updates():
                interface = Interface.objects.create(device=self.device1, name='Interface 1')
                interface.delete()

        self.assertEqual(get_counter_updates(queries, 'dcim_device'), [])
        self.device1.refresh_from_db()
        self.assertEqual(self.device1.interface_count, 0)

    def test_nested_rollback_discards_updates(self):
        """
        Updates buffered within a nested block which is rolled back must be dropped, while those of
        the enclosing transaction are kept.
        """
        with transaction.atomic(), buffer_counter_updates():
            Interface.objects.create(device=self.device1, name='Interface 1')
            with self.assertRaises(ValueError):
                with transaction.atomic(), buffer_counter_updates():
                    Interface.objects.create(device=self.device1, name='Interface 2')
                    raise ValueError()
            with transaction.atomic(), buffer_counter_updates():
                Interface.objects.create(device=self.device1, name='Interface 3')
                transaction.set_rollback(True)
            with transaction.atomic(), buffer_counter_updates():
                Interface.objects.create(device=self.device1, name='Interface 4')

        self.device1.refresh_from_db()
        self.assertEqual(self.device1.interfaces.count(), 2)
        self.assertEqual(self.device1.interface_count, 2)

    def test_unbuffered_nested_rollback_discards_updates(self):
        """
        Updates made within a nested atomic() block which is rolled back must be dropped, even where
        that block does not open a buffer of its own.
        """
        with transaction.atomic(), buffer_counter_updates():
            Interface.objects.create(device=self.device1, name='Interface 1')
            try:
                with transaction.atomic():
                    Interface.objects.create(device=self.device1, name='Interface 2')
                    with transaction.atomic():
                        Interface.objects.create(device=self.device1, name='Interface 3')
                    raise ValueError()
            except ValueError:
                pass
            with transaction.atomic():
                Interface.objects.create(device=self.device1, name='Interface 4')

        self.device1.refresh_from_db()
        self.assertEqual(self.device1.interfaces.count(), 2)
        self.assertEqual(self.device1.interface_count, 2)

    def test_flush_order_spans_models(self):
        """
        Parent rows are updated in a fixed order across models, whatever order their children changed in.
        """
        module_bay = ModuleBay.objects.create(device=self.device1, name='Module Bay 1')
        module_type = ModuleType.objects.create(manufacturer=self.device1.device_type.manufacturer, model='Module 1')
        with CaptureQueriesContext(connection) as queries:
            with transaction.atomic(), buffer_counter_updates():
                Module.objects.create(device=self.device1, module_bay=module_bay, module_type=module_type)
                create_test_device('Device 3')
                Interface.objects.create(device=self.device2, name='Interface 1')

        updates = [
            query['sql'].split(' SET ')[0] for query in queries
            if query['sql'].startswith('UPDATE') and '_count" = ' in query['sql']
        ]
        self.assertEqual(
            updates,
            ['UPDATE "dcim_device"', 'UPDATE "dcim_devicetype"', 'UPDATE "dcim_moduletype"'],
        )

    def test_outer_rollback_discards_updates(self):
        with CaptureQueriesContext(connection) as queries:
            with transaction.atomic(), buffer_counter_updates():
                Interface.objects.create(device=self.device1, name='Interface 1')
                transaction.set_rollback(True)

        self.assertEqual(get_counter_updates(queries, 'dcim_device'), [])
        self.device1.refresh_from_db()
        self.assertEqual(self.device1.interface_count, 0)

    def test_flush_writes_pending_updates_once(self):
        with CaptureQueriesContext(connection) as queries:
            with transaction.atomic(), buffer_counter_updates():
                Interface.objects.create(device=self.device1, name='Interface 1')
                Interface.objects.create(device=self.device2, name='Interface 2')
                flush_counter_updates()
                self.device1.refresh_from_db()
                self.assertEqual(self.device1.interface_count, 1)
                Interface.objects.create(device=self.device1, name='Interface 3')

        # Two UPDATEs from the flush, and one for the change made after it
        self.assertEqual(len(get_counter_updates(queries, 'dcim_device')), 3)
        self.device1.refresh_from_db()
        self.device2.refresh_from_db()
        self.assertEqual(self.device1.interface_count, 2)
        self.assertEqual(self.device2.interface_count, 1)

    def test_flush_within_rolled_back_savepoint_keeps_outer_updates(self):
        """
        An update buffered by the enclosing transaction but flushed within a nested block must still be
        applied if that nested block is rolled back.
        """
        with transaction.atomic(), buffer_counter_updates():
            Interface.objects.create(device=self.device1, name='Interface 1')
            with self.assertRaises(ValueError):
                with transaction.atomic():
                    Interface.objects.create(device=self.device1, name='Interface 2')
                    flush_counter_updates()
                    raise ValueError()

        self.device1.refresh_from_db()
        self.assertEqual(self.device1.interfaces.count(), 1)
        self.assertEqual(self.device1.interface_count, 1)

    def test_flush_outside_block_is_noop(self):
        with CaptureQueriesContext(connection) as queries:
            flush_counter_updates()
        self.assertEqual(len(queries), 0)

    def test_other_database_is_not_buffered(self):
        """
        A buffer holds the updates for its own database only; any other is written to immediately.
        """
        with transaction.atomic(), buffer_counter_updates():
            with self.assertRaises(ConnectionDoesNotExist):
                update_counter(Device, self.device1.pk, 'interface_count', 1, using='nonexistent')

    def test_updates_are_immediate_outside_block(self):
        with transaction.atomic(), buffer_counter_updates():
            pass
        Interface.objects.create(device=self.device1, name='Interface 1')
        self.device1.refresh_from_db()
        self.assertEqual(self.device1.interface_count, 1)


class BufferedCounterAPITestCase(APITestCase):
    """
    Validate that REST API writes buffer their counter updates until the end of the transaction.
    """
    model = Device
    user_permissions = ('dcim.add_device', 'dcim.change_device', 'dcim.delete_device', 'dcim.add_module')

    @classmethod
    def setUpTestData(cls):
        cls.device = create_test_device('Device 1')
        cls.device2 = create_test_device('Device 2')
        cls.device_type2 = DeviceType.objects.create(
            manufacturer=cls.device.device_type.manufacturer, model='Device Type 2', slug='device-type-2'
        )

    def assertDeviceCounts(self, count1, count2):
        device_type = DeviceType.objects.get(pk=self.device.device_type_id)
        self.assertEqual(device_type.device_count, count1)
        self.device_type2.refresh_from_db()
        self.assertEqual(self.device_type2.device_count, count2)

    def test_bulk_create_updates_counter_once(self):
        device_type = self.device.device_type
        data = [
            {
                'name': f'Device {i}',
                'device_type': device_type.pk,
                'role': self.device.role_id,
                'site': self.device.site_id,
            }
            for i in range(3, 6)
        ]
        with CaptureQueriesContext(connection) as queries:
            response = self.client.post(reverse('dcim-api:device-list'), data, format='json', **self.header)
        self.assertHttpStatus(response, 201)

        # A single UPDATE, issued only once every device has been inserted
        updates = get_counter_updates(queries, 'dcim_devicetype')
        inserts = [i for i, q in enumerate(queries) if q['sql'].startswith('INSERT INTO "dcim_device"')]
        self.assertEqual(len(inserts), 3)
        self.assertEqual(len(updates), 1)
        self.assertGreater(updates[0], inserts[-1])

        device_type.refresh_from_db()
        self.assertEqual(device_type.device_count, 5)

    def test_failed_bulk_create_leaves_counter_unchanged(self):
        data = [
            {
                'name': name,
                'device_type': self.device.device_type_id,
                'role': self.device.role_id,
                'site': self.device.site_id,
            }
            for name in ('Device 3', 'Device 1')  # The second duplicates an existing device
        ]
        response = self.client.post(reverse('dcim-api:device-list'), data, format='json', **self.header)
        self.assertHttpStatus(response, 400)
        self.assertDeviceCounts(2, 0)

    def test_update_moves_count_between_parents(self):
        url = reverse('dcim-api:device-detail', kwargs={'pk': self.device.pk})
        response = self.client.patch(url, {'device_type': self.device_type2.pk}, format='json', **self.header)
        self.assertHttpStatus(response, 200)
        self.assertDeviceCounts(1, 1)

    def test_bulk_update_updates_counters(self):
        data = [{'id': device.pk, 'device_type': self.device_type2.pk} for device in (self.device, self.device2)]
        with CaptureQueriesContext(connection) as queries:
            response = self.client.patch(reverse('dcim-api:device-list'), data, format='json', **self.header)
        self.assertHttpStatus(response, 200)
        self.assertEqual(len(get_counter_updates(queries, 'dcim_devicetype')), 2)
        self.assertDeviceCounts(0, 2)

    def test_failed_bulk_update_leaves_counters_unchanged(self):
        data = [
            {'id': self.device.pk, 'device_type': self.device_type2.pk},
            {'id': self.device2.pk, 'device_type': self.device_type2.pk, 'status': 'invalid'},
        ]
        response = self.client.patch(reverse('dcim-api:device-list'), data, format='json', **self.header)
        self.assertHttpStatus(response, 400)
        self.assertDeviceCounts(2, 0)

    def test_delete_updates_counter(self):
        response = self.client.delete(reverse('dcim-api:device-detail', kwargs={'pk': self.device.pk}), **self.header)
        self.assertHttpStatus(response, 204)
        self.assertDeviceCounts(1, 0)

    def test_bulk_delete_updates_counter_once(self):
        data = [{'id': device.pk} for device in (self.device, self.device2)]
        with CaptureQueriesContext(connection) as queries:
            response = self.client.delete(reverse('dcim-api:device-list'), data, format='json', **self.header)
        self.assertHttpStatus(response, 204)
        self.assertEqual(len(get_counter_updates(queries, 'dcim_devicetype')), 1)
        self.assertDeviceCounts(0, 0)

    def test_failed_bulk_delete_leaves_counter_unchanged(self):
        # A virtual chassis protects its master from deletion
        VirtualChassis.objects.create(name='Virtual Chassis 1', master=self.device2)
        data = [{'id': device.pk} for device in (self.device, self.device2)]
        response = self.client.delete(reverse('dcim-api:device-list'), data, format='json', **self.header)
        self.assertHttpStatus(response, 409)
        self.assertEqual(Device.objects.count(), 2)
        self.assertDeviceCounts(2, 0)

    def test_module_create_updates_counters(self):
        module_bay = ModuleBay.objects.create(device=self.device, name='Module Bay 1')
        module_type = ModuleType.objects.create(manufacturer=self.device.device_type.manufacturer, model='Module 1')
        InterfaceTemplate.objects.bulk_create([
            InterfaceTemplate(module_type=module_type, name=f'Interface {i}', type='1000base-t') for i in range(1, 4)
        ])
        data = {'device': self.device.pk, 'module_bay': module_bay.pk, 'module_type': module_type.pk}
        with CaptureQueriesContext(connection) as queries:
            response = self.client.post(reverse('dcim-api:module-list'), data, format='json', **self.header)
        self.assertHttpStatus(response, 201)

        # One UPDATE per parent row, covering the module and each of its components
        self.assertEqual(len(get_counter_updates(queries, 'dcim_device')), 1)
        self.assertEqual(len(get_counter_updates(queries, 'dcim_moduletype')), 1)
        module_type.refresh_from_db()
        self.assertEqual(module_type.module_count, 1)
        self.device.refresh_from_db()
        self.assertEqual(self.device.interface_count, 3)


class BufferedCounterPermissionTestCase(APITestCase):
    """
    Validate that permission constraints which reference an object's cached counters are enforced against the
    counts resulting from the request.
    """
    @classmethod
    def setUpTestData(cls):
        cls.device = create_test_device('Device 1')
        cls.device_type2 = DeviceType.objects.create(
            manufacturer=cls.device.device_type.manufacturer, model='Device Type 2', slug='device-type-2'
        )
        InterfaceTemplate.objects.create(device_type=cls.device_type2, name='Interface 1', type='1000base-t')

    def setUp(self):
        super().setUp()
        permission = ObjectPermission.objects.create(
            name='Devices without interfaces', actions=['add'], constraints={'interface_count': 0}
        )
        permission.users.add(self.user)
        permission.object_types.add(ObjectType.objects.get_for_model(Device))

    def get_device_data(self, name, device_type):
        return {'name': name, 'device_type': device_type.pk, 'role': self.device.role_id, 'site': self.device.site_id}

    def test_create_enforces_counter_constraint(self):
        url = reverse('dcim-api:device-list')
        data = self.get_device_data('Device 2', self.device_type2)
        response = self.client.post(url, data, format='json', **self.header)
        self.assertHttpStatus(response, 403)
        self.assertFalse(Device.objects.filter(name='Device 2').exists())

        data = self.get_device_data('Device 2', self.device.device_type)
        response = self.client.post(url, data, format='json', **self.header)
        self.assertHttpStatus(response, 201)

    def test_bulk_create_enforces_counter_constraint(self):
        url = reverse('dcim-api:device-list')
        data = [
            self.get_device_data('Device 2', self.device.device_type),
            self.get_device_data('Device 3', self.device_type2),
        ]
        response = self.client.post(url, data, format='json', **self.header)
        self.assertHttpStatus(response, 403)
        self.assertEqual(Device.objects.count(), 1)

        # Updates to the parent shared by the batch remain deferred to a single UPDATE
        data = [self.get_device_data(f'Device {i}', self.device.device_type) for i in range(2, 5)]
        with CaptureQueriesContext(connection) as queries:
            response = self.client.post(url, data, format='json', **self.header)
        self.assertHttpStatus(response, 201)
        self.assertEqual(len(get_counter_updates(queries, 'dcim_devicetype')), 1)

    def add_interface_permission(self, *actions):
        permission = ObjectPermission.objects.create(
            name='Interfaces of small devices', actions=actions, constraints={'device__interface_count__lt': 3}
        )
        permission.users.add(self.user)
        permission.object_types.add(ObjectType.objects.get_for_model(Interface))

    def test_bulk_create_enforces_parent_counter_constraint(self):
        self.add_interface_permission('add')
        url = reverse('dcim-api:interface-list')
        data = [
            {'device': self.device.pk, 'name': f'Interface {i}', 'type': '1000base-t'} for i in range(1, 4)
        ]
        response = self.client.post(url, data, format='json', **self.header)
        self.assertHttpStatus(response, 403)
        self.assertEqual(Interface.objects.count(), 0)
        self.device.refresh_from_db()
        self.assertEqual(self.device.interface_count, 0)

        # A batch which stays within the constraint still defers the parent's update to a single UPDATE
        with CaptureQueriesContext(connection) as queries:
            response = self.client.post(url, data[:2], format='json', **self.header)
        self.assertHttpStatus(response, 201)
        self.assertEqual(len(get_counter_updates(queries, 'dcim_device')), 1)
        self.device.refresh_from_db()
        self.assertEqual(self.device.interface_count, 2)

    def test_bulk_create_permits_parent_counter_lower_bound(self):
        permission = ObjectPermission.objects.create(
            name='Interfaces of populated devices', actions=['add'], constraints={'device__interface_count__gte': 1}
        )
        permission.users.add(self.user)
        permission.object_types.add(ObjectType.objects.get_for_model(Interface))
        url = reverse('dcim-api:interface-list')
        data = [
            {'device': self.device.pk, 'name': f'Interface {i}', 'type': '1000base-t'} for i in range(1, 3)
        ]
        response = self.client.post(url, data, format='json', **self.header)
        self.assertHttpStatus(response, 201)
        self.device.refresh_from_db()
        self.assertEqual(self.device.interface_count, 2)

    @override_settings(CUSTOM_VALIDATORS={'dcim.interface': [{'device.interface_count': {'max': 1}}]})
    def test_bulk_create_validation_sees_prior_items(self):
        self.add_permissions('dcim.add_interface')
        url = reverse('dcim-api:interface-list')
        data = [
            {'device': self.device.pk, 'name': f'Interface {i}', 'type': '1000base-t'} for i in range(1, 4)
        ]
        response = self.client.post(url, data, format='json', **self.header)
        self.assertHttpStatus(response, 400)
        self.assertEqual([error['index'] for error in response.data['errors']], [2])
        self.assertEqual(Interface.objects.count(), 0)

    def test_bulk_update_enforces_parent_counter_constraint(self):
        permission = ObjectPermission.objects.create(
            name='Devices of rare types', actions=['change'], constraints={'device_type__device_count__lt': 3}
        )
        permission.users.add(self.user)
        permission.object_types.add(ObjectType.objects.get_for_model(Device))
        manufacturer = self.device.device_type.manufacturer
        device_types = [
            DeviceType.objects.create(manufacturer=manufacturer, model=f'Device Type {i}', slug=f'device-type-{i}')
            for i in (3, 4, 5)
        ]
        devices = [
            Device.objects.create(
                name=f'Device {i}', device_type=device_type, role=self.device.role, site=self.device.site
            )
            for i, device_type in enumerate(device_types[:2] * 2, start=2)
        ][:3]
        target = device_types[2]
        url = reverse('dcim-api:device-list')
        data = [{'id': device.pk, 'device_type': target.pk} for device in devices]
        response = self.client.patch(url, data, format='json', **self.header)
        self.assertHttpStatus(response, 403)
        self.assertEqual(len(response.data['errors']), 3)
        self.assertEqual(response.data['detail'], '3 of 3 objects could not be updated.')
        self.assertFalse(Device.objects.filter(device_type=target).exists())

        response = self.client.patch(url, data[:2], format='json', **self.header)
        self.assertHttpStatus(response, 200)
        target.refresh_from_db()
        self.assertEqual(target.device_count, 2)


class BufferedCounterViewTestCase(TestCase):
    """
    Validate that a UI bulk import buffers its counter updates until the end of the transaction.
    """
    user_permissions = (
        'dcim.add_device', 'dcim.view_devicerole', 'dcim.view_devicetype', 'dcim.view_manufacturer', 'dcim.view_site',
    )

    def test_bulk_import_updates_counter_once(self):
        device = create_test_device('Device 1')
        csv_data = ['name,device_type,manufacturer,role,site,status'] + [
            f'Device {i},Device Type 1,Manufacturer 1,Device Role 1,Site 1,active' for i in range(2, 5)
        ]
        data = {'data': '\n'.join(csv_data), 'format': 'csv', 'csv_delimiter': 'auto'}
        with CaptureQueriesContext(connection) as queries:
            response = self.client.post(reverse('dcim:device_bulk_import'), data)
        self.assertHttpStatus(response, 302)

        self.assertEqual(len(get_counter_updates(queries, 'dcim_devicetype')), 1)
        device.device_type.refresh_from_db()
        self.assertEqual(device.device_type.device_count, 4)

    def test_bulk_import_enforces_related_object_counter_constraint(self):
        manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1')
        self.add_permissions('dcim.add_devicetype')
        permission = ObjectPermission.objects.create(
            name='Interface templates of small device types',
            actions=['add'],
            constraints={'device_type__interface_template_count__lt': 3},
        )
        permission.users.add(self.user)
        permission.object_types.add(ObjectType.objects.get_for_model(InterfaceTemplate))

        def get_data(count):
            interfaces = [{'name': f'Interface {i}', 'type': '1000base-t'} for i in range(1, count + 1)]
            record = {
                'manufacturer': manufacturer.name,
                'model': f'Device Type {count}',
                'slug': f'device-type-{count}',
                'u_height': 1,
                'interfaces': interfaces,
            }
            return {'data': json.dumps([record]), 'format': 'json'}

        # The related objects are checked against the count which results from creating them
        response = self.client.post(reverse('dcim:devicetype_bulk_import'), get_data(3))
        self.assertHttpStatus(response, 200)
        self.assertFalse(DeviceType.objects.exists())
        self.assertFalse(InterfaceTemplate.objects.exists())

        response = self.client.post(reverse('dcim:devicetype_bulk_import'), get_data(2))
        self.assertHttpStatus(response, 302)
        self.assertEqual(DeviceType.objects.get().interface_template_count, 2)


class CounterLockContentionTestCase(TransactionTestCase):
    """
    Validate that a transaction which buffers its counter updates does not hold the parent's row
    lock while it is open. Requires real transactions, and a second connection, to observe locking.
    """
    def test_no_buffering_outside_transaction(self):
        device = create_test_device('Device 1')
        with buffer_counter_updates():
            create_test_device('Device 2')
            device.device_type.refresh_from_db()
            self.assertEqual(device.device_type.device_count, 2)

    def test_buffered_update_does_not_block_concurrent_writer(self):
        device1 = create_test_device('Device 1')
        errors = []

        def create_device():
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SET lock_timeout = '2s'")
                create_test_device('Device 3')
            except Exception as e:
                errors.append(e)
            finally:
                connection.close()

        with transaction.atomic(), buffer_counter_updates():
            create_test_device('Device 2')
            thread = threading.Thread(target=create_device)
            thread.start()
            thread.join()

        self.assertEqual(errors, [])
        device1.device_type.refresh_from_db()
        self.assertEqual(device1.device_type.device_count, 3)
