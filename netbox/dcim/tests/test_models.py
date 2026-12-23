import os
import tempfile
import uuid
from decimal import Decimal
from unittest.mock import patch

from django.conf import settings
from django.core.exceptions import NON_FIELD_ERRORS, ValidationError
from django.db import IntegrityError, connection, transaction
from django.db.models import ProtectedError
from django.db.models.signals import post_save
from django.test import RequestFactory, TestCase, override_settings, tag
from django.test.utils import CaptureQueriesContext
from django.utils.safestring import mark_safe
from django.utils.text import slugify
from jinja2 import TemplateSyntaxError
from jinja2.sandbox import SecurityError
from netaddr import EUI

from circuits.models import *
from core.choices import ObjectChangeActionChoices
from core.models import ObjectChange, ObjectType
from dcim.choices import *
from dcim.models import *
from dcim.utils import object_to_path_node, resolve_module_placeholder
from extras.events import serialize_for_event
from extras.models import ConfigTemplate, CustomField
from ipam.models import IPAddress, Prefix
from netbox.choices import DiameterUnitChoices, FlowRateUnitChoices, WeightUnitChoices
from netbox.context_managers import event_tracking
from tenancy.models import Tenant
from users.models import ObjectPermission, User
from utilities.data import drange
from utilities.exceptions import AbortRequest
from utilities.testing import PinnedConnectionRouter, create_test_device, create_test_image
from virtualization.models import Cluster, ClusterType


class MACAddressTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        site = Site.objects.create(name='Test Site 1', slug='test-site-1')
        manufacturer = Manufacturer.objects.create(name='Test Manufacturer 1', slug='test-manufacturer-1')
        device_type = DeviceType.objects.create(
            manufacturer=manufacturer, model='Test Device Type 1', slug='test-device-type-1'
        )
        device_role = DeviceRole.objects.create(name='Test Role 1', slug='test-role-1')
        device = Device.objects.create(
            name='Device 1', device_type=device_type, role=device_role, site=site,
        )
        cls.interface = Interface.objects.create(
            device=device,
            name='Interface 1',
            type=InterfaceTypeChoices.TYPE_1GE_FIXED,
            mgmt_only=True
        )

        cls.mac_a = MACAddress.objects.create(mac_address='1234567890ab', assigned_object=cls.interface)
        cls.mac_b = MACAddress.objects.create(mac_address='1234567890ba', assigned_object=cls.interface)

        cls.interface.primary_mac_address = cls.mac_a
        cls.interface.save()

    @tag('regression')  # Ref: #23617
    def test_primary_mac_assignment_on_interface_creation_records_prechange(self):
        mac = MACAddress.objects.create(mac_address='1234567890cd')
        request = RequestFactory().get('/')
        request.id = uuid.uuid4()
        request.user = User.objects.create_user(username='testuser')

        with event_tracking(request):
            interface = Interface.objects.create(
                device=self.interface.device, name='Interface 2', type=InterfaceTypeChoices.TYPE_1GE_FIXED,
                primary_mac_address=mac
            )

        change = ObjectChange.objects.get(
            changed_object_type=ObjectType.objects.get_for_model(MACAddress),
            changed_object_id=mac.pk,
        )
        self.assertIsNone(change.prechange_data['assigned_object_id'])
        self.assertEqual(change.postchange_data['assigned_object_id'], interface.pk)
        self.assertFalse(hasattr(mac, '_prechange_snapshot'))

    @tag('regression')  # Ref: #23617
    def test_primary_mac_assignment_keeps_existing_snapshot(self):
        mac = MACAddress.objects.create(mac_address='1234567890ce')
        request = RequestFactory().get('/')
        request.id = uuid.uuid4()
        request.user = User.objects.create_user(username='testuser')

        with event_tracking(request):
            mac.snapshot()
            mac.description = 'updated'
            Interface.objects.create(
                device=self.interface.device, name='Interface 2', type=InterfaceTypeChoices.TYPE_1GE_FIXED,
                primary_mac_address=mac
            )

        change = ObjectChange.objects.get(
            changed_object_type=ObjectType.objects.get_for_model(MACAddress),
            changed_object_id=mac.pk,
        )
        self.assertEqual(change.prechange_data['description'], '')
        self.assertEqual(change.postchange_data['description'], 'updated')

    @tag('regression')
    def test_clean_will_not_allow_removal_of_assigned_object_if_primary(self):
        self.mac_a.assigned_object = None
        with self.assertRaisesMessage(ValidationError, 'Cannot unassign MAC Address while'):
            self.mac_a.clean()

    @tag('regression')
    def test_clean_will_allow_removal_of_assigned_object_if_not_primary(self):
        self.mac_b.assigned_object = None
        self.mac_b.clean()

    def test_set_primary_mac_address_assigns(self):
        self.interface.set_primary_mac_address(self.mac_b)
        self.interface.refresh_from_db()
        self.assertEqual(self.interface.primary_mac_address_id, self.mac_b.pk)

    def test_set_primary_mac_address_clears(self):
        self.interface.set_primary_mac_address(None)
        self.interface.refresh_from_db()
        self.assertIsNone(self.interface.primary_mac_address_id)

    def test_set_primary_mac_address_noop_when_already_primary(self):
        # mac_a is already primary; re-setting it changes nothing and doesn't error.
        self.interface.set_primary_mac_address(self.mac_a)
        self.interface.refresh_from_db()
        self.assertEqual(self.interface.primary_mac_address_id, self.mac_a.pk)

    def test_set_primary_mac_address_from_value_finds_existing(self):
        # A value already present on the interface is promoted, not duplicated.
        count_before = self.interface.mac_addresses.count()
        self.interface.set_primary_mac_address_from_value(str(self.mac_b.mac_address))
        self.interface.refresh_from_db()
        self.assertEqual(self.interface.primary_mac_address_id, self.mac_b.pk)
        self.assertEqual(self.interface.mac_addresses.count(), count_before)

    def test_set_primary_mac_address_from_value_creates(self):
        count_before = self.interface.mac_addresses.count()
        self.interface.set_primary_mac_address_from_value('aabbccddeeff')
        self.interface.refresh_from_db()
        self.assertEqual(self.interface.mac_addresses.count(), count_before + 1)
        self.assertEqual(str(self.interface.primary_mac_address.mac_address).lower(), 'aa:bb:cc:dd:ee:ff')

    def test_set_primary_mac_address_rejects_foreign_mac(self):
        # A MAC assigned to a different interface can't be made primary here.
        other = Interface.objects.create(
            device=self.interface.device,
            name='Interface 2',
            type=InterfaceTypeChoices.TYPE_1GE_FIXED,
        )
        foreign_mac = MACAddress.objects.create(mac_address='ffeeddccbbaa', assigned_object=other)
        with self.assertRaises(ValidationError):
            self.interface.set_primary_mac_address(foreign_mac)

    def test_clean_rejects_unassigned_primary_mac_on_update(self):
        # An existing interface can't point its primary at a MAC that isn't assigned to it.
        unassigned = MACAddress.objects.create(mac_address='aabbccdd0099')
        self.interface.primary_mac_address = unassigned
        with self.assertRaises(ValidationError):
            self.interface.full_clean()

    def test_clean_allows_unassigned_primary_mac_on_create(self):
        # On create the MAC is assigned by a post_save signal after clean(), so an as-yet-unassigned
        # primary MAC must pass validation on a new (adding) instance.
        mac = MACAddress.objects.create(mac_address='aabbccdd00aa')
        new_iface = Interface(
            device=self.interface.device,
            name='Interface Create Heal',
            type=InterfaceTypeChoices.TYPE_1GE_FIXED,
            primary_mac_address=mac,
        )
        new_iface.full_clean()  # must not raise


class WebMercatorTestCase(TestCase):

    def test_web_mercator_coordinates(self):
        for model in (Site, Device):
            with self.subTest(model=model.__name__):
                obj = model(latitude=Decimal('40.712800'), longitude=Decimal('-74.006000'))
                self.assertEqual(obj.mercator_x, -8238310.24)
                self.assertEqual(obj.mercator_y, 4970071.58)

    def test_web_mercator_coordinates_missing_gps(self):
        for latitude, longitude in ((None, None), (Decimal('10'), None), (None, Decimal('10'))):
            site = Site(latitude=latitude, longitude=longitude)
            self.assertIsNone(site.mercator_x)
            self.assertIsNone(site.mercator_y)

    def test_web_mercator_coordinates_at_poles(self):
        site = Site(latitude=Decimal('90'), longitude=Decimal('180'))
        self.assertEqual(site.mercator_x, 20037508.34)
        self.assertEqual(site.mercator_y, 20037508.34)

        site = Site(latitude=Decimal('-90'), longitude=Decimal('-180'))
        self.assertEqual(site.mercator_x, -20037508.34)
        self.assertEqual(site.mercator_y, -20037508.34)


class MACBlockTestCase(TestCase):

    def test_prefix_normalized(self):
        mac_block = MACBlock.objects.create(prefix='BC:24:11:12:34:56', prefix_length=24)
        mac_block.refresh_from_db()
        self.assertEqual(str(mac_block.prefix), 'BC:24:11:00:00:00')
        self.assertEqual(str(mac_block.last_address), 'BC:24:11:FF:FF:FF')
        self.assertEqual(str(mac_block._last_address), 'BC:24:11:FF:FF:FF')
        self.assertEqual(str(mac_block), 'BC:24:11:00:00:00/24')

    def test_invalid_prefix(self):
        for prefix, prefix_length in (('invalid', 24), ('BC:24:11:00:00:00', 49), ('BC:24:11:00:00:00', 'x')):
            mac_block = MACBlock(prefix=prefix, prefix_length=prefix_length, enforce_unique=True)
            self.assertIsNone(mac_block.first_address)
            with self.assertRaises(ValidationError):
                mac_block.full_clean()

    def test_duplicate_prefix_with_host_bits(self):
        MACBlock.objects.create(prefix='BC:24:11:00:00:00', prefix_length=24)
        mac_block = MACBlock(prefix='BC:24:11:AA:BB:CC', prefix_length=24)
        with self.assertRaises(ValidationError):
            mac_block.full_clean()

    def test_save_invalid_prefix(self):
        with self.assertRaisesMessage(ValueError, 'Invalid MAC address block'):
            MACBlock.objects.create(prefix='BC:24:11:00:00:00', prefix_length=0)

    def test_size(self):
        self.assertEqual(MACBlock(prefix='BC:24:11:00:00:00', prefix_length=24).size, 2 ** 24)
        self.assertEqual(MACBlock(prefix='BC:24:11:50:00:00', prefix_length=28).size, 2 ** 20)
        self.assertEqual(MACBlock(prefix='BC:24:11:00:00:01', prefix_length=48).size, 1)

    def test_duplicate_prefix(self):
        MACBlock.objects.create(prefix='BC:24:11:00:00:00', prefix_length=24)
        mac_block = MACBlock(prefix='BC:24:11:00:00:00', prefix_length=24)
        with self.assertRaises(ValidationError):
            mac_block.full_clean()
        # A block of a different length may share the same first address
        MACBlock(prefix='BC:24:11:00:00:00', prefix_length=28).full_clean()

    def test_get_mac_addresses(self):
        mac_block = MACBlock.objects.create(prefix='BC:24:11:50:00:00', prefix_length=28)
        MACAddress.objects.bulk_create((
            MACAddress(mac_address='BC:24:11:4F:FF:FF'),
            MACAddress(mac_address='BC:24:11:50:00:00'),
            MACAddress(mac_address='BC:24:11:5F:FF:FF'),
            MACAddress(mac_address='BC:24:11:60:00:00'),
        ))
        self.assertEqual(
            sorted(str(mac.mac_address) for mac in mac_block.get_mac_addresses()),
            ['BC:24:11:50:00:00', 'BC:24:11:5F:FF:FF']
        )

    def test_get_child_blocks(self):
        mac_blocks = (
            MACBlock.objects.create(prefix='BC:24:11:00:00:00', prefix_length=24),
            MACBlock.objects.create(prefix='BC:24:11:00:00:00', prefix_length=28),
            MACBlock.objects.create(prefix='BC:24:11:F0:00:00', prefix_length=28),
            MACBlock.objects.create(prefix='BC:24:12:00:00:00', prefix_length=28),
        )
        self.assertEqual(list(mac_blocks[0].get_child_blocks()), [mac_blocks[1], mac_blocks[2]])
        self.assertEqual(list(mac_blocks[1].get_child_blocks()), [])

    def test_mac_address_mac_block(self):
        mac_blocks = (
            MACBlock.objects.create(prefix='BC:24:11:00:00:00', prefix_length=24),
            MACBlock.objects.create(prefix='BC:24:11:50:00:00', prefix_length=28),
        )
        self.assertEqual(MACAddress(mac_address='BC:24:11:51:00:00').mac_block, mac_blocks[1])
        self.assertEqual(MACAddress(mac_address='BC:24:11:61:00:00').mac_block, mac_blocks[0])
        self.assertIsNone(MACAddress(mac_address='BC:24:12:00:00:00').mac_block)

    def test_available_mac_addresses(self):
        mac_block = MACBlock.objects.create(prefix='BC:24:11:00:00:00', prefix_length=45)
        self.assertEqual(str(mac_block.get_first_available_mac_address()), 'BC:24:11:00:00:00')

        MACAddress.objects.bulk_create((
            MACAddress(mac_address='BC:24:11:00:00:00'),
            MACAddress(mac_address='BC:24:11:00:00:01'),
            MACAddress(mac_address='BC:24:11:00:00:01'),  # Duplicate
            MACAddress(mac_address='BC:24:11:00:00:03'),
            MACAddress(mac_address='BC:24:11:00:00:07'),
            MACAddress(mac_address='BC:24:11:00:00:08'),  # Outside the block
        ))
        self.assertEqual(str(mac_block.get_first_available_mac_address()), 'BC:24:11:00:00:02')
        self.assertEqual(
            [str(mac) for mac in mac_block.iter_available_mac_addresses()],
            ['BC:24:11:00:00:02', 'BC:24:11:00:00:04', 'BC:24:11:00:00:05', 'BC:24:11:00:00:06']
        )

        # Fetching occupied addresses in batches finds the same gaps
        self.assertEqual(
            list(mac_block._iter_occupied(batch_size=2)),
            [int(EUI(mac)) for mac in ('BC:24:11:00:00:00', 'BC:24:11:00:00:01', 'BC:24:11:00:00:03',
                                       'BC:24:11:00:00:07')]
        )

    def test_no_available_mac_addresses(self):
        mac_block = MACBlock.objects.create(prefix='BC:24:11:00:00:00', prefix_length=47)
        MACAddress.objects.bulk_create((
            MACAddress(mac_address='BC:24:11:00:00:00'),
            MACAddress(mac_address='BC:24:11:00:00:01'),
        ))
        self.assertIsNone(mac_block.get_first_available_mac_address())
        self.assertEqual(mac_block.utilization, 100)

    def test_utilization(self):
        mac_block = MACBlock.objects.create(prefix='BC:24:11:00:00:00', prefix_length=46)
        MACAddress.objects.bulk_create((
            MACAddress(mac_address='BC:24:11:00:00:00'),
            MACAddress(mac_address='BC:24:11:00:00:00'),  # Duplicate
            MACAddress(mac_address='BC:24:11:00:00:02'),
        ))
        self.assertEqual(mac_block.utilization, 50)
        annotated = MACBlock.objects.annotate_mac_address_count().get(pk=mac_block.pk)
        self.assertEqual(annotated.mac_address_count, 2)
        self.assertEqual(annotated.utilization, 50)

    def test_enforce_unique(self):
        MACBlock.objects.create(prefix='BC:24:11:00:00:00', prefix_length=24, enforce_unique=True)
        MACAddress.objects.create(mac_address='BC:24:11:00:00:01')
        MACAddress.objects.create(mac_address='BC:24:12:00:00:01')

        # A duplicate within the block is rejected
        with self.assertRaisesMessage(ValidationError, 'BC:24:11:00:00:00/24'):
            MACAddress(mac_address='BC:24:11:00:00:01').full_clean()

        # A duplicate Outside the block is permitted
        MACAddress(mac_address='BC:24:12:00:00:01').full_clean()

        # Saving an existing MAC address does not count it as its own duplicate
        MACAddress.objects.get(mac_address='BC:24:11:00:00:01').full_clean()

    def test_enforce_unique_with_duplicates(self):
        MACAddress.objects.bulk_create((
            MACAddress(mac_address='BC:24:11:00:00:01'),
            MACAddress(mac_address='BC:24:11:00:00:01'),
        ))
        mac_block = MACBlock(prefix='BC:24:11:00:00:00', prefix_length=24, enforce_unique=True)
        with self.assertRaisesMessage(ValidationError, 'BC:24:11:00:00:01'):
            mac_block.full_clean()

        # Uniqueness is not enforced by default
        mac_block.enforce_unique = False
        mac_block.full_clean()


class LocationTestCase(TestCase):

    def test_change_location_site(self):
        """
        Check that all child Locations and Racks get updated when a Location is moved to a new Site. Topology:
        Site A
          - Location A1
            - Location A2
              - Rack 2
              - Device 2
            - Rack 1
            - Device 1
        """
        manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1')
        device_type = DeviceType.objects.create(
            manufacturer=manufacturer, model='Device Type 1', slug='device-type-1'
        )
        role = DeviceRole.objects.create(
            name='Device Role 1', slug='device-role-1', color='ff0000'
        )

        site_a = Site.objects.create(name='Site A', slug='site-a')
        site_b = Site.objects.create(name='Site B', slug='site-b')

        location_a1 = Location(site=site_a, name='Location A1', slug='location-a1')
        location_a1.save()
        location_a2 = Location(site=site_a, parent=location_a1, name='Location A2', slug='location-a2')
        location_a2.save()

        rack1 = Rack.objects.create(site=site_a, location=location_a1, name='Rack 1')
        rack2 = Rack.objects.create(site=site_a, location=location_a2, name='Rack 2')

        device1 = Device.objects.create(
            site=site_a,
            location=location_a1,
            name='Device 1',
            device_type=device_type,
            role=role
        )
        device2 = Device.objects.create(
            site=site_a,
            location=location_a2,
            name='Device 2',
            device_type=device_type,
            role=role
        )

        powerpanel1 = PowerPanel.objects.create(site=site_a, location=location_a1, name='Power Panel 1')

        # Move Location A1 to Site B
        location_a1.site = site_b
        location_a1.save()

        # Check that all objects within Location A1 now belong to Site B
        self.assertEqual(Location.objects.get(pk=location_a1.pk).site, site_b)
        self.assertEqual(Location.objects.get(pk=location_a2.pk).site, site_b)
        self.assertEqual(Rack.objects.get(pk=rack1.pk).site, site_b)
        self.assertEqual(Rack.objects.get(pk=rack2.pk).site, site_b)
        self.assertEqual(Device.objects.get(pk=device1.pk).site, site_b)
        self.assertEqual(Device.objects.get(pk=device2.pk).site, site_b)
        self.assertEqual(PowerPanel.objects.get(pk=powerpanel1.pk).site, site_b)


class DeviceTypeTestCase(TestCase):

    def test_component_template_counts(self):
        """
        DeviceType component template counters should track the addition and removal of templates.
        """
        manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1')
        device_type = DeviceType.objects.create(
            manufacturer=manufacturer, model='Device Type 1', slug='device-type-1'
        )

        # Counters should start at zero
        self.assertEqual(device_type.interface_template_count, 0)
        self.assertEqual(device_type.console_port_template_count, 0)
        self.assertEqual(device_type.module_bay_template_count, 0)
        self.assertEqual(device_type.device_bay_template_count, 0)

        # Adding templates should increment the relevant counters
        InterfaceTemplate.objects.create(device_type=device_type, name='Interface 1')
        InterfaceTemplate.objects.create(device_type=device_type, name='Interface 2')
        ConsolePortTemplate.objects.create(device_type=device_type, name='Console 1')
        ModuleBayTemplate.objects.create(device_type=device_type, name='Module Bay 1')
        DeviceBayTemplate.objects.create(device_type=device_type, name='Device Bay 1')
        device_type.refresh_from_db()
        self.assertEqual(device_type.interface_template_count, 2)
        self.assertEqual(device_type.console_port_template_count, 1)
        self.assertEqual(device_type.module_bay_template_count, 1)
        self.assertEqual(device_type.device_bay_template_count, 1)

        # Deleting a template should decrement the counter
        InterfaceTemplate.objects.get(device_type=device_type, name='Interface 1').delete()
        device_type.refresh_from_db()
        self.assertEqual(device_type.interface_template_count, 1)


class DeviceTypeImageTestCase(TestCase):
    """
    Test the handling of DeviceType front/rear image files.
    """
    def setUp(self):
        media_root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(override_settings(MEDIA_ROOT=media_root))
        self.manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1')

    def _create_device_type(self, model='Device Type 1', **images):
        """
        Create a DeviceType with an uploaded image for each image field mapped to a filename.
        """
        return DeviceType.objects.create(
            manufacturer=self.manufacturer,
            model=model,
            slug=slugify(model),
            **{field_name: create_test_image(filename) for field_name, filename in images.items()},
        )

    def _save(self, device_type, **kwargs):
        # Execute the on-commit deletion of replaced image files, which TestCase otherwise discards
        with self.captureOnCommitCallbacks(execute=True):
            device_type.save(**kwargs)

    def test_create_with_images(self):
        device_type = self._create_device_type(front_image='front.png', rear_image='rear.png')
        self.assertTrue(os.path.exists(device_type.front_image.path))
        self.assertTrue(os.path.exists(device_type.rear_image.path))

    def test_replace_and_clear_images(self):
        device_type = self._create_device_type(front_image='front1.png', rear_image='rear.png')
        front_image_path = device_type.front_image.path
        rear_image_path = device_type.rear_image.path

        # Replacing an image should delete the original file
        device_type = DeviceType.objects.get(pk=device_type.pk)
        device_type.front_image = create_test_image('front2.png')
        self._save(device_type)
        self.assertFalse(os.path.exists(front_image_path))
        self.assertTrue(os.path.exists(device_type.front_image.path))

        # Clearing an image should delete its file
        device_type.rear_image = None
        self._save(device_type)
        self.assertFalse(os.path.exists(rear_image_path))

    def test_replace_image_on_same_instance(self):
        """
        Replacing an image repeatedly on the instance it was created with should delete each prior file.
        """
        device_type = self._create_device_type(front_image='front1.png')
        first_image_path = device_type.front_image.path

        device_type.front_image = create_test_image('front2.png')
        self._save(device_type)
        second_image_path = device_type.front_image.path
        self.assertFalse(os.path.exists(first_image_path))
        self.assertTrue(os.path.exists(second_image_path))

        device_type.front_image = create_test_image('front3.png')
        self._save(device_type)
        self.assertFalse(os.path.exists(second_image_path))
        self.assertTrue(os.path.exists(device_type.front_image.path))

    def test_replace_initial_image_path_before_first_save(self):
        """
        Replacing an image path assigned to a new DeviceType before its first save should not delete that file, which
        here belongs to another DeviceType.
        """
        device_type1 = self._create_device_type(front_image='front1.png')
        shared_image_path = device_type1.front_image.path

        device_type2 = DeviceType(
            manufacturer=self.manufacturer,
            model='Device Type 2',
            slug='device-type-2',
            front_image=device_type1.front_image.name,
        )
        device_type2.front_image = create_test_image('front2.png')
        self._save(device_type2)
        self.assertTrue(os.path.exists(shared_image_path))
        self.assertTrue(os.path.exists(device_type2.front_image.path))

    def test_update_fields_omitting_image(self):
        """
        Saving with update_fields which omits an image field should not delete its stored file, which a later full
        save then replaces.
        """
        device_type = self._create_device_type(front_image='front1.png')
        original_image_path = device_type.front_image.path

        device_type = DeviceType.objects.get(pk=device_type.pk)
        device_type.front_image = create_test_image('front2.png')
        device_type.description = 'New description'
        self._save(device_type, update_fields=['description'])
        self.assertTrue(os.path.exists(original_image_path))
        device_type.refresh_from_db(fields=['front_image'])
        self.assertEqual(device_type.front_image.path, original_image_path)

        device_type.front_image = create_test_image('front2.png')
        self._save(device_type)
        self.assertFalse(os.path.exists(original_image_path))
        self.assertTrue(os.path.exists(device_type.front_image.path))

    def test_update_fields_iterator(self):
        """
        Replacing an image via a save with iterator-valued update_fields should delete the original file.
        """
        device_type = self._create_device_type(front_image='front1.png')
        original_image_path = device_type.front_image.path

        device_type = DeviceType.objects.get(pk=device_type.pk)
        device_type.front_image = create_test_image('front2.png')
        self._save(device_type, update_fields=iter(['front_image']))
        self.assertFalse(os.path.exists(original_image_path))
        self.assertTrue(os.path.exists(device_type.front_image.path))

    def test_deferred_images(self):
        """
        Saving a DeviceType with deferred image fields should neither load them nor delete their stored files.
        """
        device_type = self._create_device_type(front_image='front.png', rear_image='rear.png')
        front_image_path = device_type.front_image.path
        rear_image_path = device_type.rear_image.path

        device_type = DeviceType.objects.defer('front_image', 'rear_image').get(pk=device_type.pk)
        device_type.description = 'New description'
        self._save(device_type)
        self.assertTrue({'front_image', 'rear_image'}.issubset(device_type.get_deferred_fields()))
        self.assertTrue(os.path.exists(front_image_path))
        self.assertTrue(os.path.exists(rear_image_path))

    def test_replace_deferred_image(self):
        """
        Replacing an image which was deferred when the DeviceType was loaded should delete the original file.
        """
        device_type = self._create_device_type(front_image='front1.png')
        original_image_path = device_type.front_image.path

        device_type = DeviceType.objects.defer('front_image').get(pk=device_type.pk)
        device_type.front_image = create_test_image('front2.png')
        self._save(device_type)
        self.assertFalse(os.path.exists(original_image_path))
        self.assertTrue(os.path.exists(device_type.front_image.path))

    def test_replace_image_on_stale_instance(self):
        """
        Replacing an image on an instance loaded before another change to that image should delete the file currently
        stored, not the one originally loaded.
        """
        device_type = self._create_device_type(front_image='front1.png')
        stale_instance = DeviceType.objects.get(pk=device_type.pk)

        device_type.front_image = create_test_image('front2.png')
        self._save(device_type)
        second_image_path = device_type.front_image.path

        stale_instance.front_image = create_test_image('front3.png')
        self._save(stale_instance)
        self.assertFalse(os.path.exists(second_image_path))
        self.assertTrue(os.path.exists(stale_instance.front_image.path))

    def test_replace_image_rolled_back(self):
        """
        Replacing an image within a transaction which is rolled back should not delete the original file.
        """
        device_type = self._create_device_type(front_image='front1.png')
        original_image_path = device_type.front_image.path

        device_type.front_image = create_test_image('front2.png')
        with self.captureOnCommitCallbacks(execute=True), self.assertRaises(RuntimeError):
            with transaction.atomic():
                device_type.save()
                raise RuntimeError('Roll back the transaction')
        self.assertTrue(os.path.exists(original_image_path))
        device_type.refresh_from_db()
        self.assertEqual(device_type.front_image.path, original_image_path)

    def test_replace_image_storage_error(self):
        """
        A failure to delete a replaced image file should be logged rather than raised, as the change itself has
        already been committed.
        """
        device_type = self._create_device_type(front_image='front1.png')
        original_image_name = device_type.front_image.name

        # A non-robust on-commit callback would re-raise the OSError here
        device_type.front_image = create_test_image('front2.png')
        with patch(
            'dcim.models.devices.default_storage.delete', side_effect=OSError('Storage unavailable')
        ) as mock_delete:
            self._save(device_type)
        mock_delete.assert_called_once_with(original_image_name)
        device_type.refresh_from_db()
        self.assertTrue(os.path.exists(device_type.front_image.path))
        self.assertTrue(device_type.front_image.name.endswith('front2.png'))


class ModuleTypeTestCase(TestCase):

    def test_component_template_counts(self):
        """
        ModuleType component template counters should track the addition and removal of templates.
        """
        manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1')
        module_type = ModuleType.objects.create(manufacturer=manufacturer, model='Module Type 1')

        # Counters should start at zero
        self.assertEqual(module_type.interface_template_count, 0)
        self.assertEqual(module_type.console_port_template_count, 0)
        self.assertEqual(module_type.module_bay_template_count, 0)

        # Adding templates should increment the relevant counters
        InterfaceTemplate.objects.create(module_type=module_type, name='Interface 1')
        InterfaceTemplate.objects.create(module_type=module_type, name='Interface 2')
        ConsolePortTemplate.objects.create(module_type=module_type, name='Console 1')
        ModuleBayTemplate.objects.create(module_type=module_type, name='Module Bay 1')
        module_type.refresh_from_db()
        self.assertEqual(module_type.interface_template_count, 2)
        self.assertEqual(module_type.console_port_template_count, 1)
        self.assertEqual(module_type.module_bay_template_count, 1)

        # Deleting a template should decrement the counter
        InterfaceTemplate.objects.get(module_type=module_type, name='Interface 1').delete()
        module_type.refresh_from_db()
        self.assertEqual(module_type.interface_template_count, 1)

    def test_module_bay_template_to_yaml_includes_module_bay_types(self):
        """
        ModuleBayTemplate.to_yaml() should export its assigned module bay types by name.
        """
        manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1')
        module_type = ModuleType.objects.create(manufacturer=manufacturer, model='Module Type 1')
        bay_type = ModuleBayType.objects.create(name='SFP28', slug='sfp28')
        module_bay_template = ModuleBayTemplate.objects.create(module_type=module_type, name='Module Bay 1')
        module_bay_template.module_bay_types.set([bay_type])

        data = module_bay_template.to_yaml()
        self.assertEqual(data['module_bay_types'], ['SFP28'])

    def test_module_bay_template_to_yaml_orders_module_bay_types(self):
        """
        Multiple module bay types should export in ModuleBayType's own ordering
        (manufacturer, name), independent of assignment order.
        """
        manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1')
        module_type = ModuleType.objects.create(manufacturer=manufacturer, model='Module Type 1')
        bay_type_b = ModuleBayType.objects.create(name='QSFP28', slug='qsfp28')
        bay_type_a = ModuleBayType.objects.create(name='SFP28', slug='sfp28')
        module_bay_template = ModuleBayTemplate.objects.create(module_type=module_type, name='Module Bay 1')
        module_bay_template.module_bay_types.set([bay_type_b, bay_type_a])

        data = module_bay_template.to_yaml()
        self.assertEqual(data['module_bay_types'], ['QSFP28', 'SFP28'])

    def test_attributes(self):
        """
        ModuleType.attributes should normalize iterable values into strings for presentation.
        """
        manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1')
        profile = ModuleTypeProfile.objects.create(
            name='Module Type Profile 1',
            schema={
                'properties': {
                    'media': {
                        'title': 'Media',
                        'type': 'array',
                        'items': {'type': 'string'},
                    },
                    'enabled': {
                        'title': 'Enabled',
                        'type': 'boolean',
                    },
                },
            },
        )
        module_type = ModuleType.objects.create(
            manufacturer=manufacturer,
            model='Module Type 1',
            profile=profile,
            attribute_data={
                'media': ['sfp', 'qsfp28'],
                'enabled': True,
            },
        )

        self.assertEqual(
            module_type.attributes,
            {
                'Enabled': True,
                'Media': 'sfp, qsfp28',
            },
        )

    def test_profile_schema_remote_reference(self):
        """
        A remote reference in a profile's schema must be rejected, and never retrieved.
        """
        manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1')
        profile = ModuleTypeProfile.objects.create(
            name='Module Type Profile 1',
            schema={'$ref': 'https://example.com/schema.json'},
        )

        with patch('urllib.request.urlopen') as urlopen:
            with self.assertRaises(ValidationError) as cm:
                profile.full_clean()
            self.assertIn('schema', cm.exception.message_dict)
            with self.assertRaises(ValidationError):
                ModuleType(
                    manufacturer=manufacturer, model='Module Type 1', profile=profile, attribute_data={'foo': 'bar'}
                ).clean()
        urlopen.assert_not_called()


class ModuleTypeImageTestCase(TestCase):
    """
    Test the handling of ModuleType front/rear image files.
    """
    def setUp(self):
        media_root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(override_settings(MEDIA_ROOT=media_root))
        self.manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1')

    def _create_module_type(self, model='Module Type 1'):
        """
        Create a ModuleType with an uploaded front and rear image.
        """
        return ModuleType.objects.create(
            manufacturer=self.manufacturer,
            model=model,
            front_image=create_test_image('front.png'),
            rear_image=create_test_image('rear.png'),
        )

    def test_saves_without_image_fields_preserve_files(self):
        """
        A save which leaves out or defers the image fields should keep the stored files.
        """
        module_type = self._create_module_type()
        front_image_name = module_type.front_image.name
        storage = module_type.front_image.storage
        module_type.front_image = create_test_image('replacement.png')
        module_type.description = 'Updated description'

        with self.captureOnCommitCallbacks(execute=True):
            module_type.save(update_fields=iter(['description']))

        self.assertTrue(storage.exists(front_image_name))
        module_type = ModuleType.objects.defer('front_image', 'rear_image').get(pk=module_type.pk)
        module_type.description = 'Another description'
        with self.captureOnCommitCallbacks(execute=True):
            module_type.save()

        self.assertTrue({'front_image', 'rear_image'}.issubset(module_type.get_deferred_fields()))
        module_type.refresh_from_db()
        self.assertEqual(module_type.front_image.name, front_image_name)
        self.assertTrue(storage.exists(front_image_name))

    def test_image_restored_before_commit(self):
        """
        Restoring the original image before the transaction commits should keep it and delete the replacement.
        """
        module_type = self._create_module_type()
        original_name = module_type.front_image.name
        storage = module_type.front_image.storage

        with self.captureOnCommitCallbacks(execute=True):
            module_type.front_image = create_test_image('replacement.png')
            module_type.save()
            replacement_name = module_type.front_image.name
            module_type.front_image = original_name
            module_type.save()

        self.assertTrue(storage.exists(original_name))
        self.assertFalse(storage.exists(replacement_name))

    @override_settings(STORAGES={
        **settings.STORAGES,
        'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage', 'OPTIONS': {'allow_overwrite': True}},
    })
    def test_image_shared_between_module_types(self):
        """
        An image file stored for two module types should be deleted only once neither references it.
        """
        # Overwriting storage (S3 by default) gives two uploads of the same file one stored name
        module_type = self._create_module_type()
        other_type = self._create_module_type(model='Module Type 2')
        front_image_name = module_type.front_image.name
        rear_image_name = module_type.rear_image.name
        storage = module_type.front_image.storage
        self.assertEqual(other_type.front_image.name, front_image_name)
        self.assertEqual(other_type.rear_image.name, rear_image_name)

        with self.captureOnCommitCallbacks(execute=True):
            module_type.front_image = ''
            module_type.save()
        self.assertTrue(storage.exists(front_image_name))

        with self.captureOnCommitCallbacks(execute=True):
            other_type.delete()
        self.assertFalse(storage.exists(front_image_name))
        self.assertTrue(storage.exists(rear_image_name))

    def test_image_deletion_after_commit(self):
        """
        Deleting a module type should delete its stored image files once the deletion commits.
        """
        for operation in ('instance', 'deferred', 'unsaved_image', 'queryset'):
            with self.subTest(operation=operation):
                module_type = self._create_module_type()
                images = (module_type.front_image.name, module_type.rear_image.name)
                storage = module_type.front_image.storage
                if operation == 'deferred':
                    module_type = ModuleType.objects.only('pk').get(pk=module_type.pk)
                elif operation == 'unsaved_image':
                    module_type.front_image = create_test_image('unsaved.png')

                with self.captureOnCommitCallbacks(execute=True):
                    if operation == 'queryset':
                        ModuleType.objects.filter(pk=module_type.pk).delete()
                    else:
                        module_type.delete()
                    for name in images:
                        self.assertTrue(storage.exists(name))

                for name in images:
                    self.assertFalse(storage.exists(name))

    def test_image_cleanup_rollback(self):
        """
        Replacing an image or deleting a module type in a transaction which is rolled back should keep the file.
        """
        for operation in ('replace', 'delete'):
            with self.subTest(operation=operation):
                module_type = self._create_module_type(model=operation)
                pk = module_type.pk
                original_name = module_type.front_image.name
                storage = module_type.front_image.storage

                with self.captureOnCommitCallbacks(execute=True), self.assertRaises(RuntimeError):
                    with transaction.atomic():
                        if operation == 'replace':
                            module_type.front_image = create_test_image('replacement.png')
                            module_type.save()
                        else:
                            module_type.delete()
                        raise RuntimeError('Roll back the transaction')

                self.assertEqual(ModuleType.objects.get(pk=pk).front_image.name, original_name)
                self.assertTrue(storage.exists(original_name))


class RackTypeTestCase(TestCase):

    @classmethod
    def setUpTestData(cls):
        manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1')

        RackType.objects.create(
            manufacturer=manufacturer,
            model='RackType 1',
            slug='rack-type-1',
            width=11,
            u_height=22,
            starting_unit=3,
            desc_units=True,
            outer_width=444,
            outer_depth=5,
            outer_unit=RackDimensionUnitChoices.UNIT_MILLIMETER,
            weight=66,
            weight_unit=WeightUnitChoices.UNIT_POUND,
            max_weight=7777,
            mounting_depth=8,
            cooling_capability=RackCoolingCapabilityChoices.CAPABILITY_LIQUID_ONLY,
            cooling_capacity=80,
        )

    def test_rack_creation(self):
        rack_type = RackType.objects.first()
        sites = (
            Site(name='Site 1', slug='site-1'),
        )
        Site.objects.bulk_create(sites)
        locations = (
            Location(name='Location 1', slug='location-1', site=sites[0]),
        )
        for location in locations:
            location.save()

        rack = Rack.objects.create(
            name='Rack 1',
            facility_id='A101',
            site=sites[0],
            location=locations[0],
            rack_type=rack_type,
        )
        self.assertEqual(rack.width, rack_type.width)
        self.assertEqual(rack.u_height, rack_type.u_height)
        self.assertEqual(rack.starting_unit, rack_type.starting_unit)
        self.assertEqual(rack.desc_units, rack_type.desc_units)
        self.assertEqual(rack.outer_width, rack_type.outer_width)
        self.assertEqual(rack.outer_depth, rack_type.outer_depth)
        self.assertEqual(rack.outer_unit, rack_type.outer_unit)
        self.assertEqual(rack.weight, rack_type.weight)
        self.assertEqual(rack.weight_unit, rack_type.weight_unit)
        self.assertEqual(rack.max_weight, rack_type.max_weight)
        self.assertEqual(rack.mounting_depth, rack_type.mounting_depth)
        # Cooling capability/capacity are inherited from the rack type
        self.assertEqual(rack.cooling_capability, rack_type.cooling_capability)
        self.assertEqual(rack.cooling_capacity, rack_type.cooling_capacity)


class RackTestCase(TestCase):

    @classmethod
    def setUpTestData(cls):

        sites = (
            Site(name='Site 1', slug='site-1'),
            Site(name='Site 2', slug='site-2'),
        )
        Site.objects.bulk_create(sites)

        locations = (
            Location(name='Location 1', slug='location-1', site=sites[0]),
            Location(name='Location 2', slug='location-2', site=sites[1]),
        )
        for location in locations:
            location.save()

        Rack.objects.create(
            name='Rack 1',
            facility_id='A101',
            site=sites[0],
            location=locations[0],
            u_height=42
        )

        manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1')
        device_types = (
            DeviceType(manufacturer=manufacturer, model='Device Type 1', slug='device-type-1', u_height=1),
            DeviceType(manufacturer=manufacturer, model='Device Type 2', slug='device-type-2', u_height=0),
            DeviceType(manufacturer=manufacturer, model='Device Type 3', slug='device-type-3', u_height=0.5),
        )
        DeviceType.objects.bulk_create(device_types)

        DeviceRole.objects.create(name='Device Role 1', slug='device-role-1')

    def test_rack_device_outside_height(self):
        site = Site.objects.first()
        rack = Rack.objects.first()

        device1 = Device(
            name='Device 1',
            device_type=DeviceType.objects.first(),
            role=DeviceRole.objects.first(),
            site=site,
            rack=rack,
            position=43,
            face=DeviceFaceChoices.FACE_FRONT,
        )
        device1.save()

        with self.assertRaises(ValidationError):
            rack.clean()

    def test_location_site(self):
        site1 = Site.objects.get(name='Site 1')
        location2 = Location.objects.get(name='Location 2')

        rack2 = Rack(
            name='Rack 2',
            site=site1,
            location=location2,
            u_height=42
        )
        rack2.save()

        with self.assertRaises(ValidationError):
            rack2.clean()

    def test_mount_single_device(self):
        site = Site.objects.first()
        rack = Rack.objects.first()

        device1 = Device(
            name='TestSwitch1',
            device_type=DeviceType.objects.first(),
            role=DeviceRole.objects.first(),
            site=site,
            rack=rack,
            position=10.0,
            face=DeviceFaceChoices.FACE_REAR,
        )
        device1.save()

        # Validate rack height
        self.assertEqual(list(rack.units), list(drange(42.5, 0.5, -0.5)))

        # Validate inventory (front face)
        rack1_inventory_front = {
            u['id']: u for u in rack.get_rack_units(face=DeviceFaceChoices.FACE_FRONT)
        }
        self.assertEqual(rack1_inventory_front[10.0]['device'], device1)
        self.assertEqual(rack1_inventory_front[10.5]['device'], device1)
        del rack1_inventory_front[10.0]
        del rack1_inventory_front[10.5]
        for u in rack1_inventory_front.values():
            self.assertIsNone(u['device'])

        # Validate inventory (rear face)
        rack1_inventory_rear = {
            u['id']: u for u in rack.get_rack_units(face=DeviceFaceChoices.FACE_REAR)
        }
        self.assertEqual(rack1_inventory_rear[10.0]['device'], device1)
        self.assertEqual(rack1_inventory_rear[10.5]['device'], device1)
        del rack1_inventory_rear[10.0]
        del rack1_inventory_rear[10.5]
        for u in rack1_inventory_rear.values():
            self.assertIsNone(u['device'])

    def test_mount_zero_ru(self):
        """
        Check that a 0RU device can be mounted in a rack with no face/position.
        """
        site = Site.objects.first()
        rack = Rack.objects.first()

        Device(
            name='Device 1',
            role=DeviceRole.objects.first(),
            device_type=DeviceType.objects.first(),
            site=site,
            rack=rack
        ).save()

    def test_mount_half_u_devices(self):
        """
        Check that two 0.5U devices can be mounted in the same rack unit.
        """
        rack = Rack.objects.first()
        attrs = {
            'device_type': DeviceType.objects.get(u_height=0.5),
            'role': DeviceRole.objects.first(),
            'site': Site.objects.first(),
            'rack': rack,
            'face': DeviceFaceChoices.FACE_FRONT,
        }

        Device(name='Device 1', position=1, **attrs).save()
        Device(name='Device 2', position=1.5, **attrs).save()

        self.assertEqual(len(rack.get_available_units()), rack.u_height * 2 - 3)

    def test_change_rack_site(self):
        """
        Check that child Devices get updated when a Rack is moved to a new Site.
        """
        site_a = Site.objects.create(name='Site A', slug='site-a')
        site_b = Site.objects.create(name='Site B', slug='site-b')

        # Create Rack1 in Site A
        rack1 = Rack.objects.create(site=site_a, name='Rack 1')

        # Create Device1 in Rack1
        device1 = Device.objects.create(
            site=site_a,
            rack=rack1,
            device_type=DeviceType.objects.first(),
            role=DeviceRole.objects.first()
        )

        # Move Rack1 to Site B
        rack1.site = site_b
        rack1.save()

        # Check that Device1 is now assigned to Site B
        self.assertEqual(Device.objects.get(pk=device1.pk).site, site_b)

    def test_utilization(self):
        site = Site.objects.first()
        rack = Rack.objects.first()

        Device(
            name='Device 1',
            role=DeviceRole.objects.first(),
            device_type=DeviceType.objects.first(),
            site=site,
            rack=rack,
            position=1
        ).save()
        rack.refresh_from_db()
        self.assertEqual(rack.get_utilization(), 1 / 42 * 100)

        # create device excluded from utilization calculations
        dt = DeviceType.objects.create(
            manufacturer=Manufacturer.objects.first(),
            model='Device Type 4',
            slug='device-type-4',
            u_height=1,
            exclude_from_utilization=True
        )
        Device(
            name='Device 2',
            role=DeviceRole.objects.first(),
            device_type=dt,
            site=site,
            rack=rack,
            position=5
        ).save()
        rack.refresh_from_db()
        self.assertEqual(rack.get_utilization(), 1 / 42 * 100)


class PlatformTestCase(TestCase):

    @tag('regression')  # Ref: #23818
    def test_duplicate_name_pagination(self):
        """
        Root platforms sharing a name are paginated once each, in name and then primary key order.
        """
        manufacturers = Manufacturer.objects.bulk_create(
            Manufacturer(name=f'Manufacturer {i}', slug=f'manufacturer-{i}') for i in range(4)
        )
        Platform.objects.bulk_create(
            Platform(name=f'Platform {i}', slug=f'platform-{i}', manufacturer=manufacturer)
            for manufacturer in manufacturers for i in range(3)
        )
        expected = [obj.pk for obj in sorted(Platform.objects.all(), key=lambda obj: (obj.sort_path, obj.pk))]

        queryset = Platform.objects.values_list('pk', flat=True)
        paginated = [pk for offset in range(0, len(expected), 5) for pk in queryset[offset:offset + 5]]
        self.assertEqual(paginated, expected)
        self.assertTrue(queryset.totally_ordered)


class DeviceTestCase(TestCase):

    @classmethod
    def setUpTestData(cls):

        Site.objects.create(name='Test Site 1', slug='test-site-1')
        manufacturer = Manufacturer.objects.create(name='Test Manufacturer 1', slug='test-manufacturer-1')
        device_type = DeviceType.objects.create(
            manufacturer=manufacturer, model='Test Device Type 1', slug='test-device-type-1'
        )
        roles = (
            DeviceRole(name='Test Role 1', slug='test-role-1'),
            DeviceRole(name='Test Role 2', slug='test-role-2'),
        )
        for role in roles:
            role.save()

        # Create a CustomField with a default value & assign it to all component models
        cf1 = CustomField.objects.create(name='cf1', default='foo')
        cf1.object_types.set(
            ObjectType.objects.filter(app_label='dcim', model__in=[
                'consoleport',
                'consoleserverport',
                'powerport',
                'poweroutlet',
                'interface',
                'rearport',
                'frontport',
                'modulebay',
                'devicebay',
                'inventoryitem',
            ])
        )

        # Create DeviceType components
        ConsolePortTemplate(
            device_type=device_type,
            name='Console Port 1'
        ).save()

        ConsoleServerPortTemplate(
            device_type=device_type,
            name='Console Server Port 1'
        ).save()

        powerport = PowerPortTemplate(
            device_type=device_type,
            name='Power Port 1',
            maximum_draw=1000,
            allocated_draw=500
        )
        powerport.save()

        PowerOutletTemplate(
            device_type=device_type,
            name='Power Outlet 1',
            power_port=powerport,
            feed_leg=PowerOutletFeedLegChoices.FEED_LEG_A
        ).save()

        InterfaceTemplate(
            device_type=device_type,
            name='Interface 1',
            type=InterfaceTypeChoices.TYPE_1GE_FIXED,
            mgmt_only=True
        ).save()

        rearport = RearPortTemplate(
            device_type=device_type,
            name='Rear Port 1',
            type=PortTypeChoices.TYPE_8P8C,
            positions=8
        )
        rearport.save()

        frontport = FrontPortTemplate(
            device_type=device_type,
            name='Front Port 1',
            type=PortTypeChoices.TYPE_8P8C,
        )
        frontport.save()

        PortTemplateMapping.objects.create(
            device_type=device_type,
            front_port=frontport,
            rear_port=rearport,
            rear_port_position=2,
        )

        ModuleBayTemplate(
            device_type=device_type,
            name='Module Bay 1'
        ).save()

        DeviceBayTemplate(
            device_type=device_type,
            name='Device Bay 1'
        ).save()

        InventoryItemTemplate(
            device_type=device_type,
            name='Inventory Item 1'
        ).save()

    def test_device_creation(self):
        """
        Ensure that all Device components are copied automatically from the DeviceType.
        """
        device = Device(
            site=Site.objects.first(),
            device_type=DeviceType.objects.first(),
            role=DeviceRole.objects.first(),
            name='Test Device 1'
        )
        device.save()

        consoleport = ConsolePort.objects.get(
            device=device,
            name='Console Port 1'
        )
        self.assertEqual(consoleport.cf['cf1'], 'foo')

        consoleserverport = ConsoleServerPort.objects.get(
            device=device,
            name='Console Server Port 1'
        )
        self.assertEqual(consoleserverport.cf['cf1'], 'foo')

        powerport = PowerPort.objects.get(
            device=device,
            name='Power Port 1',
            maximum_draw=1000,
            allocated_draw=500
        )
        self.assertEqual(powerport.cf['cf1'], 'foo')

        poweroutlet = PowerOutlet.objects.get(
            device=device,
            name='Power Outlet 1',
            power_port=powerport,
            feed_leg=PowerOutletFeedLegChoices.FEED_LEG_A,
            status=PowerOutletStatusChoices.STATUS_ENABLED,
        )
        self.assertEqual(poweroutlet.cf['cf1'], 'foo')

        interface = Interface.objects.get(
            device=device,
            name='Interface 1',
            type=InterfaceTypeChoices.TYPE_1GE_FIXED,
            mgmt_only=True
        )
        self.assertEqual(interface.cf['cf1'], 'foo')

        rearport = RearPort.objects.get(
            device=device,
            name='Rear Port 1',
            type=PortTypeChoices.TYPE_8P8C,
            positions=8
        )
        self.assertEqual(rearport.cf['cf1'], 'foo')

        frontport = FrontPort.objects.get(
            device=device,
            name='Front Port 1',
            type=PortTypeChoices.TYPE_8P8C,
            positions=1
        )
        self.assertEqual(frontport.cf['cf1'], 'foo')

        self.assertTrue(PortMapping.objects.filter(front_port=frontport, rear_port=rearport).exists())

        modulebay = ModuleBay.objects.get(
            device=device,
            name='Module Bay 1'
        )
        self.assertEqual(modulebay.cf['cf1'], 'foo')

        devicebay = DeviceBay.objects.get(
            device=device,
            name='Device Bay 1'
        )
        self.assertEqual(devicebay.cf['cf1'], 'foo')

        inventoryitem = InventoryItem.objects.get(
            device=device,
            name='Inventory Item 1'
        )
        self.assertEqual(inventoryitem.cf['cf1'], 'foo')

    def test_device_creation_without_replication(self):
        """
        Ensure that no components are created when component replication has been disabled.
        """
        device = Device(
            site=Site.objects.first(),
            device_type=DeviceType.objects.first(),
            role=DeviceRole.objects.first(),
            name='Test Device 1',
            replicate_components=False
        )
        device.save()

        self.assertFalse(ConsolePort.objects.filter(device=device).exists())
        self.assertFalse(ConsoleServerPort.objects.filter(device=device).exists())
        self.assertFalse(PowerPort.objects.filter(device=device).exists())
        self.assertFalse(PowerOutlet.objects.filter(device=device).exists())
        self.assertFalse(Interface.objects.filter(device=device).exists())
        self.assertFalse(RearPort.objects.filter(device=device).exists())
        self.assertFalse(FrontPort.objects.filter(device=device).exists())
        self.assertFalse(ModuleBay.objects.filter(device=device).exists())
        self.assertFalse(DeviceBay.objects.filter(device=device).exists())
        self.assertFalse(InventoryItem.objects.filter(device=device).exists())

    def test_device_creation_nested_inventory_items(self):
        """
        Inventory items are instantiated from nested templates beneath the correct parents, including when names
        repeat under different parents.
        """
        device_type = DeviceType.objects.create(
            manufacturer=Manufacturer.objects.first(),
            model='Chassis Type',
            slug='chassis-type'
        )
        # The default template ordering lists child templates ahead of their parents
        for chassis_name in ('Chassis A', 'Chassis B'):
            chassis = InventoryItemTemplate.objects.create(device_type=device_type, name=chassis_name)
            psu = InventoryItemTemplate.objects.create(device_type=device_type, name='PSU', parent=chassis)
            InventoryItemTemplate.objects.create(device_type=device_type, name='Fan', parent=psu)

        device = Device.objects.create(
            site=Site.objects.first(),
            device_type=device_type,
            role=DeviceRole.objects.first(),
            name='Test Device 1'
        )

        self.assertEqual(InventoryItem.objects.filter(device=device).count(), 6)
        for chassis_name in ('Chassis A', 'Chassis B'):
            chassis = InventoryItem.objects.get(device=device, name=chassis_name, parent__isnull=True)
            psu = InventoryItem.objects.get(device=device, name='PSU', parent=chassis)
            fan = InventoryItem.objects.get(device=device, name='Fan', parent=psu)
            self.assertEqual(fan.cf['cf1'], 'foo')

    def test_device_creation_duplicate_root_inventory_items(self):
        """
        Root inventory item templates with the same name abort device creation.
        """
        device_type = DeviceType.objects.create(
            manufacturer=Manufacturer.objects.first(),
            model='Chassis Type',
            slug='chassis-type'
        )
        # The unique constraint treats NULL parents as distinct, so these can both be saved
        InventoryItemTemplate.objects.create(device_type=device_type, name='PSU')
        InventoryItemTemplate.objects.create(device_type=device_type, name='PSU')

        with self.assertRaises(AbortRequest):
            Device.objects.create(
                site=Site.objects.first(),
                device_type=device_type,
                role=DeviceRole.objects.first(),
                name='Test Device 1'
            )

    def test_multiple_unnamed_devices(self):

        device1 = Device(
            site=Site.objects.first(),
            device_type=DeviceType.objects.first(),
            role=DeviceRole.objects.first(),
            name=None
        )
        device1.save()

        device2 = Device(
            site=device1.site,
            device_type=device1.device_type,
            role=device1.role,
            name=None
        )
        device2.full_clean()
        device2.save()

        self.assertEqual(Device.objects.filter(name__isnull=True).count(), 2)

    def test_device_name_case_sensitivity(self):

        device1 = Device(
            site=Site.objects.first(),
            device_type=DeviceType.objects.first(),
            role=DeviceRole.objects.first(),
            name='device 1'
        )
        device1.save()

        device2 = Device(
            site=device1.site,
            device_type=device1.device_type,
            role=device1.role,
            name='DEVICE 1'
        )

        # Uniqueness validation for name should ignore case
        with self.assertRaises(ValidationError):
            device2.full_clean()

    def test_device_duplicate_names(self):

        device1 = Device(
            site=Site.objects.first(),
            device_type=DeviceType.objects.first(),
            role=DeviceRole.objects.first(),
            name='Test Device 1'
        )
        device1.save()

        device2 = Device(
            site=device1.site,
            device_type=device1.device_type,
            role=device1.role,
            name=device1.name
        )

        # Two devices assigned to the same Site and no Tenant should fail validation
        with self.assertRaises(ValidationError):
            device2.full_clean()

        tenant = Tenant.objects.create(name='Test Tenant 1', slug='test-tenant-1')
        device1.tenant = tenant
        device1.save()
        device2.tenant = tenant

        # Two devices assigned to the same Site and the same Tenant should fail validation
        with self.assertRaises(ValidationError):
            device2.full_clean()

        device2.tenant = None

        # Two devices assigned to the same Site and different Tenants should pass validation
        device2.full_clean()
        device2.save()

    def test_empty_asset_tag_coerced_to_null_on_clean(self):
        """
        An empty string assigned to a unique nullable CharField (e.g. asset_tag) must be coerced
        to None on save so that multiple objects can be saved without violating the unique
        constraint. Test that this is done on clean().
        """
        common_kwargs = {
            'site': Site.objects.first(),
            'device_type': DeviceType.objects.first(),
            'role': DeviceRole.objects.first(),
        }
        device1 = Device(name='Device 1', asset_tag='', **common_kwargs)
        device1.clean()
        self.assertIsNone(device1.asset_tag)

    def test_empty_asset_tag_coerced_to_null_on_save(self):
        """
        An empty string assigned to a unique nullable CharField (e.g. asset_tag) must be coerced
        to None on save so that multiple objects can be saved without violating the unique
        constraint. Test that this is done on save().
        """
        common_kwargs = {
            'site': Site.objects.first(),
            'device_type': DeviceType.objects.first(),
            'role': DeviceRole.objects.first(),
        }
        device1 = Device(name='Device 1', asset_tag='', **common_kwargs)
        device1.save()
        device2 = Device(name='Device 2', asset_tag='', **common_kwargs)
        device2.save()

        device1.refresh_from_db()
        device2.refresh_from_db()
        self.assertIsNone(device1.asset_tag)
        self.assertIsNone(device2.asset_tag)

    def test_device_label(self):
        device1 = Device(
            site=Site.objects.first(),
            device_type=DeviceType.objects.first(),
            role=DeviceRole.objects.first(),
            name=None,
        )
        self.assertEqual(device1.label, None)

        device1.name = 'Test Device 1'
        self.assertEqual(device1.label, 'Test Device 1')

        virtual_chassis = VirtualChassis.objects.create(name='VC 1')
        device2 = Device(
            site=Site.objects.first(),
            device_type=DeviceType.objects.first(),
            role=DeviceRole.objects.first(),
            name=None,
            virtual_chassis=virtual_chassis,
            vc_position=2,
        )
        self.assertEqual(device2.label, 'VC 1:2')

        device2.name = 'Test Device 2'
        self.assertEqual(device2.label, 'Test Device 2')

    def test_device_mismatched_site_cluster(self):
        cluster_type = ClusterType.objects.create(name='Cluster Type 1', slug='cluster-type-1')
        Cluster.objects.create(name='Cluster 1', type=cluster_type)

        sites = (
            Site(name='Site 1', slug='site-1'),
            Site(name='Site 2', slug='site-2'),
        )
        Site.objects.bulk_create(sites)

        clusters = (
            Cluster(name='Cluster 1', type=cluster_type, scope=sites[0]),
            Cluster(name='Cluster 2', type=cluster_type, scope=sites[1]),
            Cluster(name='Cluster 3', type=cluster_type, scope=None),
        )
        for cluster in clusters:
            cluster.save()

        device_type = DeviceType.objects.first()
        device_role = DeviceRole.objects.first()

        # Device with site only should pass
        Device(
            name='device1',
            site=sites[0],
            device_type=device_type,
            role=device_role
        ).full_clean()

        # Device with site, cluster non-site should pass
        Device(
            name='device1',
            site=sites[0],
            device_type=device_type,
            role=device_role,
            cluster=clusters[2]
        ).full_clean()

        # Device with mismatched site & cluster should fail
        with self.assertRaises(ValidationError):
            Device(
                name='device1',
                site=sites[0],
                device_type=device_type,
                role=device_role,
                cluster=clusters[1]
            ).full_clean()

    @tag('regression')  # Ref: #22717
    def test_device_mismatched_location_cluster(self):
        """
        A cluster scoped to a different location than the device must be rejected
        with a field validation error naming that location.
        """
        site = Site.objects.create(name='Site 1', slug='site-1')
        locations = (
            Location(site=site, name='Location A', slug='location-a'),
            Location(site=site, name='Location B', slug='location-b'),
        )
        for location in locations:
            location.save()

        cluster_type = ClusterType.objects.create(name='Cluster Type 1', slug='cluster-type-1')
        cluster = Cluster.objects.create(name='Cluster 1', type=cluster_type, scope=locations[0])

        device_type = DeviceType.objects.first()
        device_role = DeviceRole.objects.first()

        # Device in the cluster's location should pass
        Device(
            name='device1',
            site=site,
            location=locations[0],
            device_type=device_type,
            role=device_role,
            cluster=cluster
        ).full_clean()

        # Device in a different location of the same site should fail
        with self.assertRaisesMessage(
            ValidationError,
            'The assigned cluster belongs to a different location (Location A)'
        ):
            Device(
                name='device1',
                site=site,
                location=locations[1],
                device_type=device_type,
                role=device_role,
                cluster=cluster
            ).full_clean()

    @tag('regression')  # Ref: #23274
    def test_vc_interfaces_unsaved_device(self):
        """An unsaved device outside a virtual chassis matches no interfaces and runs no query."""
        device = create_test_device('Device 1')
        Interface.objects.create(device=device, name='eth0', type=InterfaceTypeChoices.TYPE_OTHER)
        unsaved = Device(name='Device 2', site=device.site, device_type=device.device_type, role=device.role)

        for if_master in (True, False):
            with self.subTest(if_master=if_master), self.assertNumQueries(0):
                self.assertEqual(list(unsaved.vc_interfaces(if_master=if_master)), [])

    @tag('regression')  # Ref: #23274
    def test_unsaved_device_rejects_ips_of_other_devices(self):
        """An unsaved device rejects a primary or OOB IP assigned to another device's interface."""
        device = create_test_device('Device 1')
        interface = Interface.objects.create(device=device, name='eth0', type=InterfaceTypeChoices.TYPE_OTHER)
        ip4 = IPAddress.objects.create(address='192.0.2.1/24', assigned_object=interface)
        ip6 = IPAddress.objects.create(address='2001:db8::1/64', assigned_object=interface)
        nat_ip4 = IPAddress.objects.create(address='198.51.100.1/24', nat_inside=ip4)

        for field, ip in (('primary_ip4', ip4), ('primary_ip4', nat_ip4), ('primary_ip6', ip6), ('oob_ip', ip4)):
            with self.subTest(field=field, ip=ip):
                unsaved = Device(
                    name='Device 2', site=device.site, device_type=device.device_type, role=device.role,
                    **{field: ip}
                )
                with self.assertRaises(ValidationError) as cm:
                    unsaved.full_clean()
                self.assertIn(field, cm.exception.message_dict)

    @tag('regression')  # Ref: #23274
    def test_unsaved_device_accepts_ips_of_virtual_chassis_peers(self):
        """An unsaved virtual chassis member accepts a peer's IP unless its interface is management-only."""
        virtual_chassis = VirtualChassis.objects.create(name='Virtual Chassis 1')
        peer = create_test_device('Device 1', virtual_chassis=virtual_chassis, vc_position=1)
        interface = Interface.objects.create(device=peer, name='eth0', type=InterfaceTypeChoices.TYPE_OTHER)
        mgmt_interface = Interface.objects.create(
            device=peer, name='mgmt0', type=InterfaceTypeChoices.TYPE_OTHER, mgmt_only=True
        )
        ip4 = IPAddress.objects.create(address='192.0.2.1/24', assigned_object=interface)
        ip6 = IPAddress.objects.create(address='2001:db8::1/64', assigned_object=interface)
        mgmt_ip4 = IPAddress.objects.create(address='192.0.2.2/24', assigned_object=mgmt_interface)
        common_kwargs = {
            'name': 'Device 2',
            'site': peer.site,
            'device_type': peer.device_type,
            'role': peer.role,
            'virtual_chassis': virtual_chassis,
            'vc_position': 2,
        }

        for field, ip in (('primary_ip4', ip4), ('primary_ip6', ip6), ('oob_ip', ip4)):
            with self.subTest(field=field):
                Device(**common_kwargs, **{field: ip}).full_clean()

        with self.assertRaises(ValidationError) as cm:
            Device(**common_kwargs, primary_ip4=mgmt_ip4).full_clean()
        self.assertIn('primary_ip4', cm.exception.message_dict)


class DeviceRenderConfigTestCase(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.device = create_test_device('Device 1', local_context_data={'foo': 'context', 'bar': 'context'})

    def test_render_config_without_template(self):
        self.assertIsNone(self.device.render_config())

    def test_render_config_resolves_template(self):
        role = self.device.role
        role.config_template = ConfigTemplate.objects.create(
            name='Role Template', template_code='Role config for {{ device.name }}'
        )
        role.save()
        self.device.config_template = ConfigTemplate.objects.create(
            name='Device Template', template_code='Device config for {{ device.name }}'
        )
        self.device.save()
        self.assertEqual(self.device.render_config(), 'Device config for Device 1')

        self.device.config_template = None
        self.device.save()
        self.assertEqual(self.device.render_config(), 'Role config for Device 1')

    def test_render_config_with_template_and_extra_context(self):
        config_template = ConfigTemplate.objects.create(
            name='Template 1', template_code='{{ device.name }} {{ foo }} {{ bar }} {{ baz }}'
        )
        self.assertEqual(
            self.device.render_config(config_template, extra_context={'bar': 'extra', 'baz': 'extra'}),
            'Device 1 context extra extra'
        )

    def test_get_render_context(self):
        context = self.device.get_render_context({'bar': 'extra', 'device': 'spoofed'})
        self.assertEqual(context['foo'], 'context')
        self.assertEqual(context['bar'], 'extra')
        self.assertEqual(context['device'], self.device)

    def test_render_config_error_propagates(self):
        config_template = ConfigTemplate.objects.create(name='Template 1', template_code='{{ device.name ')
        with self.assertRaises(TemplateSyntaxError):
            self.device.render_config(config_template)


@override_settings(TEMPLATE_RENDERING={'config_templates': 'restricted'})
class DeviceRestrictedRenderConfigTestCase(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.device = create_test_device('Device 1', local_context_data={'ntp': '192.0.2.1'})
        Interface.objects.bulk_create([
            Interface(device=cls.device, name='eth0', type='1000base-t'),
            Interface(device=cls.device, name='eth1', type='1000base-t'),
        ])
        cls.superuser = User.objects.create_user(username='admin', is_superuser=True)

    def render(self, template_code, user=None, **kwargs):
        config_template = ConfigTemplate.objects.create(name='Template 1', template_code=template_code)
        return self.device.render_config(config_template, user=user or self.superuser, **kwargs)

    def test_user_required(self):
        config_template = ConfigTemplate.objects.create(name='Template 1', template_code='{{ device.name }}')
        with self.assertRaisesMessage(ValueError, 'renders in restricted mode, which requires a user'):
            self.device.render_config(config_template)

    def test_context(self):
        cases = (
            ('{{ device.name }} {{ device.status.value }} {{ device.site.slug }}', 'Device 1 active site-1'),
            ('{% for i in device.interfaces.all() %}{{ i.name }} {% endfor %}', 'eth0 eth1 '),
            ('{{ ntp }} {{ device.config_context.ntp }}', '192.0.2.1 192.0.2.1'),
            ('{{ query("dcim.device").count() }} {{ dcim is defined }}', '1 False'),
            ('{{ extra.key }}', 'value'),
        )
        for template_code, expected in cases:
            with self.subTest(template_code=template_code):
                try:
                    self.assertEqual(self.render(template_code, extra_context={'extra': {'key': 'value'}}), expected)
                finally:
                    ConfigTemplate.objects.all().delete()

    def test_extra_context_objects(self):
        extra_context = {
            'site': self.device.site,
            'interfaces': self.device.interfaces,
            'devices': [self.device],
            'sites': {self.device.site},
            'banner': mark_safe('Banner'),
        }
        output = self.render(
            '{{ site.slug }} {{ interfaces | map(attribute="name") | join(",") }} {{ devices[0].name }} '
            '{{ sites[0].slug }} {{ banner.upper() }}',
            extra_context=extra_context,
        )
        self.assertEqual(output, 'site-1 eth0,eth1 Device 1 site-1 BANNER')

    def test_extra_context_values_queryset(self):
        # A values queryset is passed as its values, as in legacy mode
        interfaces = self.device.interfaces.order_by('name')
        extra_context = {
            'names': interfaces.values_list('name', flat=True),
            'rows': interfaces.values('name'),
        }
        template_code = '{{ names | join(",") }} {{ names[0].upper() }} {{ rows[1].name }}'
        self.assertEqual(self.render(template_code, extra_context=extra_context), 'eth0,eth1 ETH0 eth1')

    def test_extra_context_sliced_queryset(self):
        template_code = '{{ interfaces | map(attribute="name") | join(",") }}'
        interfaces = self.device.interfaces.order_by('name')
        self.assertEqual(self.render(template_code, extra_context={'interfaces': interfaces[1:]}), 'eth1')
        ConfigTemplate.objects.all().delete()

        # The slice is taken of the objects the user is permitted to view
        user = User.objects.create_user(username='user')
        permission = ObjectPermission.objects.create(name='Interfaces', actions=['view'], constraints={'name': 'eth1'})
        permission.object_types.set([ObjectType.objects.get_for_model(Interface)])
        permission.users.set([user])
        self.assertEqual(self.render(template_code, user=user, extra_context={'interfaces': interfaces[:1]}), 'eth1')

    def test_extra_context_unsupported_model(self):
        with self.assertRaises(ValueError):
            self.render('{{ paths | length }}', extra_context={'paths': CablePath.objects.all()})

    def test_related_objects_are_restricted(self):
        user = User.objects.create_user(username='user')
        permission = ObjectPermission.objects.create(name='Interfaces', actions=['view'], constraints={'name': 'eth1'})
        permission.object_types.set([ObjectType.objects.get_for_model(Interface)])
        permission.users.set([user])
        self.assertEqual(self.render('{{ device.interfaces | map(attribute="name") | join }}', user=user), 'eth1')

    def test_restricted_access(self):
        with self.assertRaises(SecurityError):
            self.render('{{ device._model }}')

    def test_render_requires_user(self):
        # Rendering the template directly without a user fails too, even if its context holds no objects
        config_template = ConfigTemplate.objects.create(name='Template 1', template_code='{{ foo }}')
        with self.assertRaisesMessage(ValueError, 'renders in restricted mode, which requires a user'):
            config_template.render(context={'foo': 'bar'})

    @override_settings(TEMPLATE_RENDERING={'config_templates': 'legacy'})
    def test_restricted_template(self):
        # A template which opts in renders in restricted mode, while others still render in legacy mode
        template_code = '{{ device.status.value }} {{ dcim is defined }}'
        config_template = ConfigTemplate.objects.create(name='Template 1', template_code=template_code, restricted=True)
        self.assertEqual(self.device.render_config(config_template, user=self.superuser), 'active False')
        config_template = ConfigTemplate.objects.create(name='Template 2', template_code=template_code)
        self.assertEqual(self.device.render_config(config_template, user=self.superuser), ' True')


class DeviceBayTestCase(TestCase):

    @classmethod
    def setUpTestData(cls):
        site = Site.objects.create(name='Test Site 1', slug='test-site-1')
        manufacturer = Manufacturer.objects.create(name='Test Manufacturer 1', slug='test-manufacturer-1')

        # Parent device type must support device bays (is_parent_device=True)
        parent_device_type = DeviceType.objects.create(
            manufacturer=manufacturer,
            model='Parent Device Type',
            slug='parent-device-type',
            subdevice_role=SubdeviceRoleChoices.ROLE_PARENT
        )
        # Child device type for installation
        child_device_type = DeviceType.objects.create(
            manufacturer=manufacturer,
            model='Child Device Type',
            slug='child-device-type',
            u_height=0,
            subdevice_role=SubdeviceRoleChoices.ROLE_CHILD
        )
        device_role = DeviceRole.objects.create(name='Test Role 1', slug='test-role-1')

        cls.parent_device = Device.objects.create(
            name='Parent Device',
            device_type=parent_device_type,
            role=device_role,
            site=site
        )
        cls.child_device = Device.objects.create(
            name='Child Device',
            device_type=child_device_type,
            role=device_role,
            site=site
        )
        cls.child_device_2 = Device.objects.create(
            name='Child Device 2',
            device_type=child_device_type,
            role=device_role,
            site=site
        )

    def test_cannot_install_device_in_disabled_bay(self):
        """
        Test that a device cannot be installed into a disabled DeviceBay.
        """
        # Create a disabled device bay with a device being installed
        device_bay = DeviceBay(
            device=self.parent_device,
            name='Disabled Bay',
            enabled=False,
            installed_device=self.child_device
        )

        with self.assertRaises(ValidationError) as cm:
            device_bay.clean()

        self.assertIn('installed_device', cm.exception.message_dict)
        self.assertIn('disabled device bay', str(cm.exception.message_dict['installed_device']))

    @tag('regression')  # Ref: #23617
    def test_moving_parent_device_records_child_prechange(self):
        DeviceBay.objects.create(device=self.parent_device, name='Bay 1', installed_device=self.child_device)
        old_site = self.parent_device.site
        new_site = Site.objects.create(name='Test Site 2', slug='test-site-2')
        request = RequestFactory().get('/')
        request.id = uuid.uuid4()
        request.user = User.objects.create_user(username='testuser')

        with event_tracking(request):
            parent = Device.objects.get(pk=self.parent_device.pk)
            parent.snapshot()
            parent.site = new_site
            parent.save()

        change = ObjectChange.objects.get(
            changed_object_type=ObjectType.objects.get_for_model(Device),
            changed_object_id=self.child_device.pk,
            action=ObjectChangeActionChoices.ACTION_UPDATE,
        )
        self.assertEqual(change.prechange_data['site'], old_site.pk)
        self.assertEqual(change.postchange_data['site'], new_site.pk)

    @tag('regression')  # Ref: #23807
    def test_moving_parent_device_skips_concurrently_deleted_child(self):
        DeviceBay.objects.create(device=self.parent_device, name='Bay 1', installed_device=self.child_device)
        DeviceBay.objects.create(device=self.parent_device, name='Bay 2', installed_device=self.child_device_2)
        new_site = Site.objects.create(name='Test Site 2', slug='test-site-2')
        request = RequestFactory().get('/')
        request.id = uuid.uuid4()
        request.user = User.objects.create_user(username='testuser')
        snapshot = Device.snapshot
        handled = []

        def snapshot_then_delete(device):
            snapshot(device)
            handled.append(device.pk)
            if device.pk == self.child_device.pk:
                # Simulate a concurrent deletion, which unseats the device before deleting its row
                DeviceBay.objects.filter(installed_device=device).update(installed_device=None)
                Device.objects.filter(pk=device.pk)._raw_delete(using=device._state.db)

        parent = Device.objects.get(pk=self.parent_device.pk)
        parent.snapshot()
        parent.site = new_site
        with event_tracking(request), patch.object(Device, 'snapshot', snapshot_then_delete):
            parent.save()

        # In any other order, a skip that ended the loop would go unnoticed
        self.assertEqual(handled, [self.child_device.pk, self.child_device_2.pk])
        self.assertFalse(Device.objects.filter(pk=self.child_device.pk).exists())
        self.child_device_2.refresh_from_db()
        self.assertEqual(self.child_device_2.site, new_site)
        changes = ObjectChange.objects.filter(
            request_id=request.id,
            changed_object_type=ObjectType.objects.get_for_model(Device),
        )
        self.assertFalse(changes.filter(changed_object_id=self.child_device.pk).exists())
        self.assertEqual(
            changes.get(changed_object_id=self.child_device_2.pk).action,
            ObjectChangeActionChoices.ACTION_UPDATE,
        )

    def test_moving_parent_device_propagates_child_save_errors(self):
        DeviceBay.objects.create(device=self.parent_device, name='Bay 1', installed_device=self.child_device)
        parent = Device.objects.get(pk=self.parent_device.pk)
        parent.site = Site.objects.create(name='Test Site 2', slug='test-site-2')
        save = Device.save

        def save_or_fail(device, *args, **kwargs):
            if device.pk == self.child_device.pk:
                raise IntegrityError('Simulated save error')
            return save(device, *args, **kwargs)

        # Only a missing row is skipped, so any other error still aborts the save
        with (
            self.assertRaisesMessage(IntegrityError, 'Simulated save error'),
            transaction.atomic(),
            patch.object(Device, 'save', save_or_fail),
        ):
            parent.save()

        self.assertEqual(Device.objects.get(pk=self.parent_device.pk).site, self.parent_device.site)

    def test_moving_parent_device_pins_child_queries_to_saving_connection(self):
        DeviceBay.objects.create(device=self.parent_device, name='Bay 1', installed_device=self.child_device)
        parent = Device.objects.get(pk=self.parent_device.pk)
        parent.site = Site.objects.create(name='Test Site 2', slug='test-site-2')

        # Naming the connection keeps the parent's own save off the router
        with override_settings(DATABASE_ROUTERS=[PinnedConnectionRouter(Device)]):
            parent.save(using='default')

        self.child_device.refresh_from_db()
        self.assertEqual(self.child_device.site, parent.site)

    def test_can_disable_bay_with_existing_device(self):
        """
        Test that disabling a bay that already has a device installed does NOT raise an error
        (same installed_device_id).
        """
        # First, create an enabled device bay with a device installed
        device_bay = DeviceBay.objects.create(
            device=self.parent_device,
            name='Bay To Disable',
            enabled=True,
            installed_device=self.child_device
        )

        # Now disable the bay while keeping the same installed device
        device_bay.enabled = False
        # This should NOT raise a ValidationError
        device_bay.clean()
        device_bay.save()

        device_bay.refresh_from_db()
        self.assertFalse(device_bay.enabled)
        self.assertEqual(device_bay.installed_device, self.child_device)

    def test_cannot_change_installed_device_in_disabled_bay(self):
        """
        Test that changing the installed device in a disabled bay raises a ValidationError.
        """
        # Create an enabled device bay with a device installed
        device_bay = DeviceBay.objects.create(
            device=self.parent_device,
            name='Bay With Device',
            enabled=True,
            installed_device=self.child_device
        )

        # Disable the bay and try to change the installed device
        device_bay.enabled = False
        device_bay.installed_device = self.child_device_2

        with self.assertRaises(ValidationError) as cm:
            device_bay.clean()

        self.assertIn('installed_device', cm.exception.message_dict)


class ModuleBayTestCase(TestCase):

    @classmethod
    def setUpTestData(cls):
        site = Site.objects.create(name='Test Site 1', slug='test-site-1')
        manufacturer = Manufacturer.objects.create(name='Test Manufacturer 1', slug='test-manufacturer-1')
        device_type = DeviceType.objects.create(
            manufacturer=manufacturer, model='Test Device Type 1', slug='test-device-type-1'
        )
        device_role = DeviceRole.objects.create(name='Test Role 1', slug='test-role-1')

        # Create a CustomField with a default value & assign it to all component models
        location = Location.objects.create(name='Location 1', slug='location-1', site=site)
        rack = Rack.objects.create(name='Rack 1', site=site)
        device = Device.objects.create(
            name='Device 1', device_type=device_type, role=device_role, site=site, location=location, rack=rack
        )

        module_bays = (
            ModuleBay(device=device, name='Module Bay 1', label='A', description='First'),
            ModuleBay(device=device, name='Module Bay 2', label='B', description='Second'),
            ModuleBay(device=device, name='Module Bay 3', label='C', description='Third'),
        )
        for module_bay in module_bays:
            module_bay.save()

        manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1')
        module_type = ModuleType.objects.create(manufacturer=manufacturer, model='Module Type 1')
        modules = (
            Module(device=device, module_bay=module_bays[0], module_type=module_type),
            Module(device=device, module_bay=module_bays[1], module_type=module_type),
            Module(device=device, module_bay=module_bays[2], module_type=module_type),
        )
        # M3 -> MB3 -> M2 -> MB2 -> M1 -> MB1
        Module.objects.bulk_create(modules)
        module_bays[1].module = modules[0]
        module_bays[1].clean()
        module_bays[1].save()
        module_bays[2].module = modules[1]
        module_bays[2].clean()
        module_bays[2].save()

    def test_module_bay_recursion(self):
        module_bay_1 = ModuleBay.objects.get(name='Module Bay 1')
        module_bay_3 = ModuleBay.objects.get(name='Module Bay 3')
        module_1 = Module.objects.get(module_bay=module_bay_1)
        module_3 = Module.objects.get(module_bay=module_bay_3)

        # Confirm error if ModuleBay recurses
        with self.assertRaises(ValidationError):
            module_bay_1.module = module_3
            module_bay_1.clean()
            module_bay_1.save()

        # Confirm error if Module recurses (empty target bay, so the occupied-bay check cannot mask it)
        module_bay_4 = ModuleBay.objects.create(device=module_1.device, name='Module Bay 4', module=module_3)
        with self.assertRaisesMessage(ValidationError, 'cannot belong to a module installed within it'):
            module_1.module_bay = module_bay_4
            module_1.clean()
            module_1.save()

    @tag('regression')  # #22146
    def test_module_bay_ordering_after_recreate(self):
        """
        Module bays must remain in name order after a delete-and-recreate cycle,
        even though MPTT no longer renumbers tree_ids on root insertion.
        """
        device_type = DeviceType.objects.first()
        device_role = DeviceRole.objects.first()
        site = Site.objects.first()
        device = Device.objects.create(
            name='Ordering Test Device',
            device_type=device_type,
            role=device_role,
            site=site,
        )
        for name in ('Bay 1', 'Bay 2', 'Bay 3', 'Bay 4'):
            ModuleBay.objects.create(device=device, name=name)

        ModuleBay.objects.get(device=device, name='Bay 3').delete()
        ModuleBay.objects.create(device=device, name='Bay 3')

        names = list(ModuleBay.objects.filter(device=device).values_list('name', flat=True))
        self.assertEqual(names, ['Bay 1', 'Bay 2', 'Bay 3', 'Bay 4'])

    @tag('regression')  # #22146
    def test_module_bay_natural_ordering(self):
        """
        Module bays must be returned in natural (numeric-aware) order, e.g.
        "Bay 2" before "Bay 10".
        """
        device_type = DeviceType.objects.first()
        device_role = DeviceRole.objects.first()
        site = Site.objects.first()
        device = Device.objects.create(
            name='Natural Sort Device',
            device_type=device_type,
            role=device_role,
            site=site,
        )
        # Insert in non-natural order to confirm sort is not insertion-driven.
        for name in ('Bay 10', 'Bay 1', 'Bay 2', 'Bay 11'):
            ModuleBay.objects.create(device=device, name=name)

        names = list(ModuleBay.objects.filter(device=device).values_list('name', flat=True))
        self.assertEqual(names, ['Bay 1', 'Bay 2', 'Bay 10', 'Bay 11'])

    @tag('regression')  # #22146
    def test_child_module_bay_ordering(self):
        """
        Child module bays inside a module must be returned in name order even
        when inserted out of order.
        """
        device_type = DeviceType.objects.first()
        device_role = DeviceRole.objects.first()
        site = Site.objects.first()
        device = Device.objects.create(
            name='Child Ordering Device',
            device_type=device_type,
            role=device_role,
            site=site,
        )
        root_bay = ModuleBay.objects.create(device=device, name='Bay 1')
        manufacturer = Manufacturer.objects.first()
        module_type = ModuleType.objects.create(
            manufacturer=manufacturer, model='Child Ordering Type'
        )
        module = Module.objects.create(
            device=device, module_bay=root_bay, module_type=module_type
        )
        # Insert children out of name order.
        for name in ('Bay 1.1', 'Bay 1.3', 'Bay 1.2'):
            ModuleBay.objects.create(device=device, module=module, name=name)

        names = list(ModuleBay.objects.filter(device=device).values_list('name', flat=True))
        self.assertEqual(names, ['Bay 1', 'Bay 1.1', 'Bay 1.2', 'Bay 1.3'])

    @tag('regression')  # #22146
    def test_root_module_bay_rename_preserves_paths(self):
        """
        Renaming a root module bay must not rewrite any tree's path. Renaming
        touches only sort_path (the display-ordering column), so every bay's
        path — including the renamed bay's own — must be unchanged afterward.
        """
        device_type = DeviceType.objects.first()
        device_role = DeviceRole.objects.first()
        site = Site.objects.first()
        device = Device.objects.create(
            name='Rename Path Device',
            device_type=device_type,
            role=device_role,
            site=site,
        )
        for name in ('Bay 1', 'Bay 2', 'Bay 3', 'Bay 4'):
            ModuleBay.objects.create(device=device, name=name)

        paths_before = {
            bay.pk: str(bay.path)
            for bay in ModuleBay.objects.filter(device=device)
        }

        bay = ModuleBay.objects.get(device=device, name='Bay 2')
        bay.name = 'Bay 99'
        bay.save()

        paths_after = {
            bay.pk: str(bay.path)
            for bay in ModuleBay.objects.filter(device=device)
        }
        self.assertEqual(paths_after, paths_before)

    @tag('regression')  # #22146
    def test_root_module_bay_rename_updates_display_order(self):
        """
        Even though renaming a root module bay does not rewrite its path,
        the manager's _root_name annotation must reflect the new name so the
        display ordering is correct.
        """
        device_type = DeviceType.objects.first()
        device_role = DeviceRole.objects.first()
        site = Site.objects.first()
        device = Device.objects.create(
            name='Rename Order Device',
            device_type=device_type,
            role=device_role,
            site=site,
        )
        for name in ('Bay 1', 'Bay 2', 'Bay 3'):
            ModuleBay.objects.create(device=device, name=name)

        bay = ModuleBay.objects.get(device=device, name='Bay 1')
        bay.name = 'Bay 4'
        bay.save()

        names = list(ModuleBay.objects.filter(device=device).values_list('name', flat=True))
        self.assertEqual(names, ['Bay 2', 'Bay 3', 'Bay 4'])

    @tag('regression')  # #22146
    def test_child_module_bay_rename_preserves_intra_tree_ordering(self):
        """
        Renaming a *child* module bay must still trigger MPTT's intra-tree
        reorder, so siblings appear in name order after the rename. The
        rename-bypass only covers root bays.
        """
        device_type = DeviceType.objects.first()
        device_role = DeviceRole.objects.first()
        site = Site.objects.first()
        device = Device.objects.create(
            name='Child Rename Device',
            device_type=device_type,
            role=device_role,
            site=site,
        )
        root_bay = ModuleBay.objects.create(device=device, name='Bay 1')
        manufacturer = Manufacturer.objects.first()
        module_type = ModuleType.objects.create(
            manufacturer=manufacturer, model='Child Rename Type'
        )
        module = Module.objects.create(
            device=device, module_bay=root_bay, module_type=module_type
        )
        for name in ('Bay 1.1', 'Bay 1.2', 'Bay 1.3'):
            ModuleBay.objects.create(device=device, module=module, name=name)

        child = ModuleBay.objects.get(device=device, name='Bay 1.1')
        child.name = 'Bay 1.4'
        child.save()

        names = list(ModuleBay.objects.filter(device=device).values_list('name', flat=True))
        self.assertEqual(names, ['Bay 1', 'Bay 1.2', 'Bay 1.3', 'Bay 1.4'])

    @tag('regression')  # #22146
    def test_root_to_child_transition_still_relocates(self):
        """
        Promoting an existing root module bay to a child (by assigning a
        module) must still flow through MPTT's normal move logic. The
        rename-bypass must not suppress legitimate parent changes.
        """
        device_type = DeviceType.objects.first()
        device_role = DeviceRole.objects.first()
        site = Site.objects.first()
        device = Device.objects.create(
            name='Root To Child Device',
            device_type=device_type,
            role=device_role,
            site=site,
        )
        host_bay = ModuleBay.objects.create(device=device, name='Host Bay')
        movable_bay = ModuleBay.objects.create(device=device, name='Movable Bay')

        manufacturer = Manufacturer.objects.first()
        module_type = ModuleType.objects.create(
            manufacturer=manufacturer, model='Root To Child Type'
        )
        host_module = Module.objects.create(
            device=device, module_bay=host_bay, module_type=module_type
        )

        movable_bay.module = host_module
        movable_bay.save()

        movable_bay.refresh_from_db()
        host_bay.refresh_from_db()
        self.assertEqual(movable_bay.parent_id, host_bay.pk)
        # The trigger cascade must have re-rooted the moved bay into host_bay's
        # tree: its path is now a strict descendant of host_bay's path.
        self.assertTrue(str(movable_bay.path).startswith(f'{host_bay.path}.'))

    @tag('regression')  # #22251
    def test_moving_module_reparents_child_module_bays(self):
        """
        When a module is moved to a different module bay, each child ModuleBay
        (a bay that belongs to the module) must have its parent updated to the
        new host bay. Without the fix the children stay parented to the old bay
        even though Module.module_bay_id has changed.
        """
        device_type = DeviceType.objects.first()
        device_role = DeviceRole.objects.first()
        site = Site.objects.first()
        device = Device.objects.create(
            name='Move Module Device',
            device_type=device_type,
            role=device_role,
            site=site,
        )
        bay_a = ModuleBay.objects.create(device=device, name='Bay A')
        bay_b = ModuleBay.objects.create(device=device, name='Bay B')

        manufacturer = Manufacturer.objects.first()
        module_type = ModuleType.objects.create(
            manufacturer=manufacturer, model='Move Module Type'
        )
        module = Module.objects.create(
            device=device, module_bay=bay_a, module_type=module_type
        )

        child_1 = ModuleBay.objects.create(device=device, module=module, name='Child Bay 1')
        child_2 = ModuleBay.objects.create(device=device, module=module, name='Child Bay 2')
        self.assertEqual(child_1.parent_id, bay_a.pk)
        self.assertEqual(child_2.parent_id, bay_a.pk)

        # Move the module to bay_b.
        module.module_bay = bay_b
        module.save()

        child_1.refresh_from_db()
        child_2.refresh_from_db()
        self.assertEqual(child_1.parent_id, bay_b.pk)
        self.assertEqual(child_2.parent_id, bay_b.pk)
        # Children must be re-rooted under bay_b in the ltree hierarchy.
        bay_b.refresh_from_db()
        self.assertTrue(str(child_1.path).startswith(f'{bay_b.path}.'))
        self.assertTrue(str(child_2.path).startswith(f'{bay_b.path}.'))

    @tag('regression')  # #22251
    def test_moving_module_reparents_grandchild_module_bays(self):
        """
        When a module is moved, grandchild ModuleBays (bays inside a module
        that is itself installed inside a child bay of the moved module) must
        also land in the new ltree subtree. The trigger cascade moves subtrees
        atomically, so calling save() only on direct children is sufficient —
        this test documents and preserves that invariant for future tree-backend
        changes.
        """
        device_type = DeviceType.objects.first()
        device_role = DeviceRole.objects.first()
        site = Site.objects.first()
        device = Device.objects.create(
            name='Grandchild Move Device',
            device_type=device_type,
            role=device_role,
            site=site,
        )
        bay_a = ModuleBay.objects.create(device=device, name='Bay A')
        bay_b = ModuleBay.objects.create(device=device, name='Bay B')

        manufacturer = Manufacturer.objects.first()
        module_type = ModuleType.objects.create(
            manufacturer=manufacturer, model='Grandchild Move Type'
        )
        # Depth-1: module installed in bay_a, with one child bay.
        module_1 = Module.objects.create(device=device, module_bay=bay_a, module_type=module_type)
        child_bay = ModuleBay.objects.create(device=device, module=module_1, name='Child Bay')

        # Depth-2: module installed in child_bay, with one grandchild bay.
        module_2 = Module.objects.create(device=device, module_bay=child_bay, module_type=module_type)
        grandchild_bay = ModuleBay.objects.create(device=device, module=module_2, name='Grandchild Bay')

        self.assertEqual(child_bay.parent_id, bay_a.pk)
        self.assertEqual(grandchild_bay.parent_id, child_bay.pk)
        bay_a.refresh_from_db()
        self.assertTrue(str(grandchild_bay.path).startswith(f'{bay_a.path}.'))

        # Move the top-level module to bay_b.
        module_1.module_bay = bay_b
        module_1.save()

        child_bay.refresh_from_db()
        grandchild_bay.refresh_from_db()
        bay_b.refresh_from_db()

        self.assertEqual(child_bay.parent_id, bay_b.pk)
        self.assertTrue(str(child_bay.path).startswith(f'{bay_b.path}.'))
        # Grandchild's direct parent (child_bay) is unchanged; only tree placement moves.
        self.assertEqual(grandchild_bay.parent_id, child_bay.pk)
        self.assertTrue(str(grandchild_bay.path).startswith(f'{bay_b.path}.'))

    def test_single_module_token(self):
        device_type = DeviceType.objects.first()
        device_role = DeviceRole.objects.first()
        site = Site.objects.first()
        location = Location.objects.first()
        rack = Rack.objects.first()

        # Create DeviceType components
        ConsolePortTemplate.objects.create(
            device_type=device_type,
            name='{module}',
            label='{module}',
        )
        ModuleBayTemplate.objects.create(
            device_type=device_type,
            name='Module Bay 1'
        )

        device = Device.objects.create(
            name='Device 2',
            device_type=device_type,
            role=device_role,
            site=site,
            location=location,
            rack=rack
        )
        device.consoleports.first()

    @tag('regression')  # #19918
    def test_nested_module_bay_label_resolution(self):
        """Test that nested module bay labels properly resolve {module} placeholders"""
        manufacturer = Manufacturer.objects.first()
        site = Site.objects.first()
        device_role = DeviceRole.objects.first()

        # Create device type with module bay template (position='A')
        device_type = DeviceType.objects.create(
            manufacturer=manufacturer,
            model='Device with Bays',
            slug='device-with-bays'
        )
        ModuleBayTemplate.objects.create(
            device_type=device_type,
            name='Bay A',
            position='A'
        )

        # Create module type with nested bay template using {module} placeholder
        module_type = ModuleType.objects.create(
            manufacturer=manufacturer,
            model='Module with Nested Bays'
        )
        ModuleBayTemplate.objects.create(
            module_type=module_type,
            name='SFP {module}-21',
            label='{module}-21',
            position='21'
        )

        # Create device and install module
        device = Device.objects.create(
            name='Test Device',
            device_type=device_type,
            role=device_role,
            site=site
        )
        module_bay = device.modulebays.get(name='Bay A')
        module = Module.objects.create(
            device=device,
            module_bay=module_bay,
            module_type=module_type
        )

        # Verify nested bay label resolves {module} to parent position
        nested_bay = module.modulebays.get(name='SFP A-21')
        self.assertEqual(nested_bay.label, 'A-21')

    @tag('regression')  # #21418
    def test_module_install_nests_module_bay_parent(self):
        """
        A module bay instantiated when a module is installed must be nested under the
        installing module's bay. bulk_create() bypasses ModuleBay.save(), so the parent
        is assigned in ModuleBayTemplate.instantiate(); without it the bay would be left
        a root with a top-level ltree path.
        """
        manufacturer = Manufacturer.objects.first()
        site = Site.objects.first()
        device_role = DeviceRole.objects.first()

        device_type = DeviceType.objects.create(
            manufacturer=manufacturer, model='Chassis with Bay', slug='chassis-with-bay'
        )
        ModuleBayTemplate.objects.create(device_type=device_type, name='Bay A')

        module_type = ModuleType.objects.create(manufacturer=manufacturer, model='Module with Sub-bay')
        ModuleBayTemplate.objects.create(module_type=module_type, name='Sub-bay 1')

        device = Device.objects.create(
            name='Nested Bay Parent Device', device_type=device_type, role=device_role, site=site
        )
        parent_bay = device.modulebays.get(name='Bay A')
        module = Module.objects.create(device=device, module_bay=parent_bay, module_type=module_type)

        nested_bay = module.modulebays.get(name='Sub-bay 1')
        self.assertEqual(nested_bay.parent, parent_bay)
        # The ltree path/level must reflect the nesting, not a root placement.
        self.assertEqual(nested_bay.level, parent_bay.level + 1)
        self.assertTrue(str(nested_bay.path).startswith(f'{parent_bay.path}.'))

    @tag('regression')  # #20467
    def test_nested_module_bay_position_resolution(self):
        """Test that {module} in a module bay template's position field is resolved when the module is installed."""
        manufacturer = Manufacturer.objects.first()
        site = Site.objects.first()
        device_role = DeviceRole.objects.first()

        device_type = DeviceType.objects.create(
            manufacturer=manufacturer,
            model='Device with Position Test',
            slug='device-with-position-test'
        )
        ModuleBayTemplate.objects.create(
            device_type=device_type,
            name='Slot 1',
            position='1'
        )

        module_type = ModuleType.objects.create(
            manufacturer=manufacturer,
            model='Module with Position Placeholder'
        )
        ModuleBayTemplate.objects.create(
            module_type=module_type,
            name='Sub-bay {module}-1',
            position='{module}-1'
        )

        device = Device.objects.create(
            name='Position Test Device',
            device_type=device_type,
            role=device_role,
            site=site
        )
        module_bay = device.modulebays.get(name='Slot 1')
        module = Module.objects.create(
            device=device,
            module_bay=module_bay,
            module_type=module_type
        )

        nested_bay = module.modulebays.get(name='Sub-bay 1-1')
        self.assertEqual(nested_bay.position, '1-1')

    #
    # Position inheritance tests (#19796)
    #

    def test_position_inheritance_depth_2(self):
        """
        A module bay with position '{module}/2' under a parent bay with position '1'
        should resolve to position '1/2'. A single {module} in the interface template
        should then resolve to '1/2'.
        """
        manufacturer = Manufacturer.objects.first()
        site = Site.objects.first()
        device_role = DeviceRole.objects.first()

        device_type = DeviceType.objects.create(
            manufacturer=manufacturer,
            model='Chassis for Inheritance',
            slug='chassis-for-inheritance'
        )
        ModuleBayTemplate.objects.create(
            device_type=device_type,
            name='Line card slot 1',
            position='1'
        )

        line_card_type = ModuleType.objects.create(
            manufacturer=manufacturer,
            model='Line Card with Inherited Bays'
        )
        ModuleBayTemplate.objects.create(
            module_type=line_card_type,
            name='SFP bay {module}/1',
            position='{module}/1'
        )
        ModuleBayTemplate.objects.create(
            module_type=line_card_type,
            name='SFP bay {module}/2',
            position='{module}/2'
        )

        sfp_type = ModuleType.objects.create(
            manufacturer=manufacturer,
            model='SFP with Inherited Path'
        )
        InterfaceTemplate.objects.create(
            module_type=sfp_type,
            name='SFP {module}',
            type=InterfaceTypeChoices.TYPE_10GE_SFP_PLUS
        )

        device = Device.objects.create(
            name='Inheritance Chassis',
            device_type=device_type,
            role=device_role,
            site=site
        )

        lc_bay = device.modulebays.get(name='Line card slot 1')
        line_card = Module.objects.create(
            device=device,
            module_bay=lc_bay,
            module_type=line_card_type
        )

        sfp_bay = line_card.modulebays.get(name='SFP bay 1/2')
        sfp_module = Module.objects.create(
            device=device,
            module_bay=sfp_bay,
            module_type=sfp_type
        )

        interface = sfp_module.interfaces.first()
        self.assertEqual(interface.name, 'SFP 1/2')

    def test_position_inheritance_depth_3(self):
        """
        Position inheritance at depth 3: positions should chain through the tree.
        """
        manufacturer = Manufacturer.objects.first()
        site = Site.objects.first()
        device_role = DeviceRole.objects.first()

        device_type = DeviceType.objects.create(
            manufacturer=manufacturer,
            model='Deep Chassis',
            slug='deep-chassis'
        )
        ModuleBayTemplate.objects.create(
            device_type=device_type,
            name='Slot A',
            position='A'
        )

        mid_type = ModuleType.objects.create(
            manufacturer=manufacturer,
            model='Mid Module'
        )
        ModuleBayTemplate.objects.create(
            module_type=mid_type,
            name='Sub {module}-1',
            position='{module}-1'
        )

        leaf_type = ModuleType.objects.create(
            manufacturer=manufacturer,
            model='Leaf Module'
        )
        InterfaceTemplate.objects.create(
            module_type=leaf_type,
            name='Port {module}',
            type=InterfaceTypeChoices.TYPE_1GE_FIXED
        )

        device = Device.objects.create(
            name='Deep Device',
            device_type=device_type,
            role=device_role,
            site=site
        )

        slot_a = device.modulebays.get(name='Slot A')
        mid_module = Module.objects.create(
            device=device,
            module_bay=slot_a,
            module_type=mid_type
        )

        sub_bay = mid_module.modulebays.get(name='Sub A-1')
        self.assertEqual(sub_bay.position, 'A-1')

        leaf_module = Module.objects.create(
            device=device,
            module_bay=sub_bay,
            module_type=leaf_type
        )

        interface = leaf_module.interfaces.first()
        self.assertEqual(interface.name, 'Port A-1')

    def test_position_inheritance_custom_separator(self):
        """
        Users control the separator through the position field template.
        Using '.' instead of '/' should work correctly.
        """
        manufacturer = Manufacturer.objects.first()
        site = Site.objects.first()
        device_role = DeviceRole.objects.first()

        device_type = DeviceType.objects.create(
            manufacturer=manufacturer,
            model='Dot Separator Chassis',
            slug='dot-separator-chassis'
        )
        ModuleBayTemplate.objects.create(
            device_type=device_type,
            name='Bay 1',
            position='1'
        )

        card_type = ModuleType.objects.create(
            manufacturer=manufacturer,
            model='Card with Dot Separator'
        )
        ModuleBayTemplate.objects.create(
            module_type=card_type,
            name='Port {module}.1',
            position='{module}.1'
        )

        sfp_type = ModuleType.objects.create(
            manufacturer=manufacturer,
            model='SFP Dot'
        )
        InterfaceTemplate.objects.create(
            module_type=sfp_type,
            name='eth{module}',
            type=InterfaceTypeChoices.TYPE_10GE_SFP_PLUS
        )

        device = Device.objects.create(
            name='Dot Device',
            device_type=device_type,
            role=device_role,
            site=site
        )

        bay = device.modulebays.get(name='Bay 1')
        card = Module.objects.create(
            device=device,
            module_bay=bay,
            module_type=card_type
        )

        port_bay = card.modulebays.get(name='Port 1.1')
        sfp = Module.objects.create(
            device=device,
            module_bay=port_bay,
            module_type=sfp_type
        )

        interface = sfp.interfaces.first()
        self.assertEqual(interface.name, 'eth1.1')

    def test_multi_token_backwards_compat(self):
        """
        Multi-token {module}/{module} at matching depth should still resolve
        level-by-level (backwards compatibility).
        """
        manufacturer = Manufacturer.objects.first()
        site = Site.objects.first()
        device_role = DeviceRole.objects.first()

        device_type = DeviceType.objects.create(
            manufacturer=manufacturer,
            model='Multi Token Chassis',
            slug='multi-token-chassis'
        )
        ModuleBayTemplate.objects.create(
            device_type=device_type,
            name='Slot 1',
            position='1'
        )

        card_type = ModuleType.objects.create(
            manufacturer=manufacturer,
            model='Card for Multi Token'
        )
        ModuleBayTemplate.objects.create(
            module_type=card_type,
            name='Port 1',
            position='2'
        )

        iface_type = ModuleType.objects.create(
            manufacturer=manufacturer,
            model='Interface Module Multi Token'
        )
        InterfaceTemplate.objects.create(
            module_type=iface_type,
            name='Gi{module}/{module}',
            type=InterfaceTypeChoices.TYPE_1GE_FIXED
        )

        device = Device.objects.create(
            name='Multi Token Device',
            device_type=device_type,
            role=device_role,
            site=site
        )

        slot = device.modulebays.get(name='Slot 1')
        card = Module.objects.create(
            device=device,
            module_bay=slot,
            module_type=card_type
        )

        port = card.modulebays.get(name='Port 1')
        iface_module = Module.objects.create(
            device=device,
            module_bay=port,
            module_type=iface_type
        )

        interface = iface_module.interfaces.first()
        self.assertEqual(interface.name, 'Gi1/2')

    @tag('regression')  # #23478
    def test_module_token_depth_mismatch_in_label_raises_abort_request(self):
        """An unresolvable {module} label aborts a direct module install with AbortRequest."""
        device = Device.objects.first()
        module_bay = ModuleBay.objects.create(device=device, name='Token Label Bay', position='1')
        module_type = ModuleType.objects.create(manufacturer=Manufacturer.objects.first(), model='Token Label Type')
        InterfaceTemplate.objects.create(
            module_type=module_type, name='eth0', label='{module}/{module}', type=InterfaceTypeChoices.TYPE_1GE_FIXED
        )
        module = Module(device=device, module_bay=module_bay, module_type=module_type)
        with self.assertRaises(AbortRequest) as cm:
            module.save()
        self.assertIn('2 placeholders given', cm.exception.message)

    @tag('regression')  # #23478
    def test_module_token_without_bay_position_raises_abort_request(self):
        """A {module} name in a bay without a position aborts a direct module install with AbortRequest."""
        device = Device.objects.first()
        module_bay = ModuleBay.objects.create(device=device, name='Token Name Bay')
        module_type = ModuleType.objects.create(manufacturer=Manufacturer.objects.first(), model='Token Name Type')
        InterfaceTemplate.objects.create(
            module_type=module_type, name='eth{module}', type=InterfaceTypeChoices.TYPE_1GE_FIXED
        )
        module = Module(device=device, module_bay=module_bay, module_type=module_type)
        with self.assertRaises(AbortRequest) as cm:
            module.save()
        self.assertIn('no position defined', cm.exception.message)

    @tag('regression')  # #23478
    def test_module_token_without_positions_raises_value_error(self):
        """A {module} token with no bay position to resolve against raises ValueError."""
        with self.assertRaises(ValueError) as cm:
            resolve_module_placeholder('eth{module}', [])
        self.assertIn('no position defined', str(cm.exception))

    @tag('regression')  # #20912
    def test_module_bay_parent_cleared_when_module_removed(self):
        """Test that the parent field is properly cleared when a module bay's module assignment is removed"""
        device = Device.objects.first()
        manufacturer = Manufacturer.objects.first()
        module_type = ModuleType.objects.create(manufacturer=manufacturer, model='Test Module Type')
        bay1 = ModuleBay.objects.create(device=device, name='Test Bay 1')
        bay2 = ModuleBay.objects.create(device=device, name='Test Bay 2')

        # Install a module in bay1
        module1 = Module.objects.create(device=device, module_bay=bay1, module_type=module_type)

        # Assign bay2 to module1 and verify parent is now set to bay1 (module1's bay)
        bay2.module = module1
        bay2.save()
        bay2.refresh_from_db()
        self.assertEqual(bay2.parent, bay1)
        self.assertEqual(bay2.module, module1)

        # Clear the module assignment (return bay2 to device level) Verify parent is cleared
        bay2.module = None
        bay2.save()
        bay2.refresh_from_db()
        self.assertIsNone(bay2.parent)
        self.assertIsNone(bay2.module)

    def test_module_installation_creates_port_mappings(self):
        """
        Test that installing a module with front/rear port templates correctly
        creates PortMapping instances for the device.
        """
        device = Device.objects.first()
        manufacturer = Manufacturer.objects.first()
        module_bay = ModuleBay.objects.create(device=device, name='Test Bay PortMapping 1')

        # Create a module type with a rear port template
        module_type_with_mappings = ModuleType.objects.create(
            manufacturer=manufacturer,
            model='Module Type With Mappings',
        )

        # Create a rear port template with 12 positions (splice)
        rear_port_template = RearPortTemplate.objects.create(
            module_type=module_type_with_mappings,
            name='Rear Port 1',
            type=PortTypeChoices.TYPE_SPLICE,
            positions=12,
        )

        # Create 12 front port templates mapped to the rear port
        front_port_templates = []
        for i in range(1, 13):
            front_port_template = FrontPortTemplate.objects.create(
                module_type=module_type_with_mappings,
                name=f'port {i}',
                type=PortTypeChoices.TYPE_LC,
                positions=1,
            )
            front_port_templates.append(front_port_template)

            # Create port template mapping
            PortTemplateMapping.objects.create(
                device_type=None,
                module_type=module_type_with_mappings,
                front_port=front_port_template,
                front_port_position=1,
                rear_port=rear_port_template,
                rear_port_position=i,
            )

        # Install the module
        module = Module.objects.create(
            device=device,
            module_bay=module_bay,
            module_type=module_type_with_mappings,
            status=ModuleStatusChoices.STATUS_ACTIVE,
        )

        # Verify that front ports were created
        front_ports = FrontPort.objects.filter(device=device, module=module)
        self.assertEqual(front_ports.count(), 12)

        # Verify that the rear port was created
        rear_ports = RearPort.objects.filter(device=device, module=module)
        self.assertEqual(rear_ports.count(), 1)
        rear_port = rear_ports.first()
        self.assertEqual(rear_port.positions, 12)

        # Verify that port mappings were created
        port_mappings = PortMapping.objects.filter(front_port__module=module)
        self.assertEqual(port_mappings.count(), 12)

        # Verify each mapping is correct
        for i, front_port_template in enumerate(front_port_templates, start=1):
            front_port = FrontPort.objects.get(
                device=device,
                name=front_port_template.name,
                module=module,
            )

            # Check that a mapping exists for this front port
            mapping = PortMapping.objects.get(
                device=device,
                front_port=front_port,
                front_port_position=1,
            )

            self.assertEqual(mapping.rear_port, rear_port)
            self.assertEqual(mapping.front_port_position, 1)
            self.assertEqual(mapping.rear_port_position, i)

    def test_module_installation_without_mappings(self):
        """
        Test that installing a module without port template mappings
        doesn't create any PortMapping instances.
        """
        device = Device.objects.first()
        manufacturer = Manufacturer.objects.first()
        module_bay = ModuleBay.objects.create(device=device, name='Test Bay PortMapping 2')

        # Create a module type without any port template mappings
        module_type_no_mappings = ModuleType.objects.create(
            manufacturer=manufacturer,
            model='Module Type Without Mappings',
        )

        # Create a rear port template
        RearPortTemplate.objects.create(
            module_type=module_type_no_mappings,
            name='Rear Port 1',
            type=PortTypeChoices.TYPE_SPLICE,
            positions=12,
        )

        # Create front port templates but DO NOT create PortTemplateMapping rows
        for i in range(1, 13):
            FrontPortTemplate.objects.create(
                module_type=module_type_no_mappings,
                name=f'port {i}',
                type=PortTypeChoices.TYPE_LC,
                positions=1,
            )

        # Install the module
        module = Module.objects.create(
            device=device,
            module_bay=module_bay,
            module_type=module_type_no_mappings,
            status=ModuleStatusChoices.STATUS_ACTIVE,
        )

        # Verify no port mappings were created for this module
        port_mappings = PortMapping.objects.filter(
            device=device,
            front_port__module=module,
            front_port_position=1,
        )
        self.assertEqual(port_mappings.count(), 0)
        self.assertEqual(FrontPort.objects.filter(module=module).count(), 12)
        self.assertEqual(RearPort.objects.filter(module=module).count(), 1)
        self.assertEqual(PortMapping.objects.filter(front_port__module=module).count(), 0)

    def _create_line_card_type(self):
        manufacturer = Manufacturer.objects.first()
        line_card = ModuleType.objects.create(manufacturer=manufacturer, model='Line Card')
        rear_port_template = RearPortTemplate.objects.create(
            module_type=line_card, name='R{module}', type=PortTypeChoices.TYPE_LC, positions=1
        )
        front_port_template = FrontPortTemplate.objects.create(
            module_type=line_card, name='F{module}', type=PortTypeChoices.TYPE_LC
        )
        PortTemplateMapping.objects.create(front_port=front_port_template, rear_port=rear_port_template)
        ModuleBayTemplate.objects.create(module_type=line_card, name='Sub', position='1')
        return line_card

    def _cable_interface_to_front_port(self, device, module):
        interface = Interface.objects.create(device=device, name='eth0', type=InterfaceTypeChoices.TYPE_1GE_FIXED)
        front_port = FrontPort.objects.get(module=module)
        self.assertTrue(PortMapping.objects.filter(front_port=front_port, rear_port__module=module).exists())
        cable = Cable(a_terminations=[interface], b_terminations=[front_port])
        cable.save()
        self.assertTrue(CablePath.objects.filter(_nodes__contains=front_port).exists())
        return interface, cable

    def _module_component_pks(self, module):
        return {
            FrontPort: list(FrontPort.objects.filter(module=module).values_list('pk', flat=True)),
            RearPort: list(RearPort.objects.filter(module=module).values_list('pk', flat=True)),
            PortMapping: list(PortMapping.objects.filter(front_port__module=module).values_list('pk', flat=True)),
            ModuleBay: list(ModuleBay.objects.filter(module=module).values_list('pk', flat=True)),
        }

    def _assert_deleted(self, pks_by_model):
        for model, pks in pks_by_model.items():
            self.assertTrue(pks, f'No {model.__name__} PKs captured')
            self.assertFalse(model.objects.filter(pk__in=pks).exists(), f'{model.__name__} not deleted')

    def _assert_path_ends_at_cable(self, interface, cable):
        path = CablePath.objects.get(_nodes__contains=interface)
        self.assertFalse(path.is_complete)
        self.assertEqual(path._nodes, [object_to_path_node(interface), object_to_path_node(cable)])

    @tag('regression')  # Ref: #23744
    def test_delete_module_bay_holding_module_with_port_mappings(self):
        """
        Deleting a module bay with a nested bay and port mappings retraces affected cable paths.
        """
        device = Device.objects.first()
        line_card = self._create_line_card_type()
        slot = ModuleBay.objects.create(device=device, name='Slot A', position='1')
        module = Module.objects.create(device=device, module_bay=slot, module_type=line_card)
        interface, cable = self._cable_interface_to_front_port(device, module)
        deleted_pks = {**self._module_component_pks(module), Module: [module.pk]}
        slot_pk = slot.pk

        slot.delete()
        self._assert_deleted({**deleted_pks, ModuleBay: [slot_pk, *deleted_pks[ModuleBay]]})
        self._assert_path_ends_at_cable(interface, cable)

    @tag('regression')  # Ref: #23744
    def test_delete_module_with_port_mappings_and_installed_module(self):
        """
        Deleting a module with port mappings and a nested module retraces affected cable paths.
        """
        device = Device.objects.first()
        line_card = self._create_line_card_type()
        plain_module_type = ModuleType.objects.create(manufacturer=line_card.manufacturer, model='Plain Module')
        slot = ModuleBay.objects.create(device=device, name='Slot B', position='2')
        module = Module.objects.create(device=device, module_bay=slot, module_type=line_card)
        sub_bay = ModuleBay.objects.get(module=module, name='Sub')
        nested_module = Module.objects.create(device=device, module_bay=sub_bay, module_type=plain_module_type)
        interface, cable = self._cable_interface_to_front_port(device, module)
        deleted_pks = {**self._module_component_pks(module), Module: [module.pk, nested_module.pk]}

        module.delete()
        self._assert_deleted(deleted_pks)
        self.assertTrue(ModuleBay.objects.filter(pk=slot.pk).exists())
        self._assert_path_ends_at_cable(interface, cable)

    def test_cannot_install_module_in_disabled_bay(self):
        """
        Test that a Module cannot be installed into a disabled ModuleBay.
        """
        device = Device.objects.first()
        manufacturer = Manufacturer.objects.first()
        module_type = ModuleType.objects.create(manufacturer=manufacturer, model='Test Module Type Disabled')

        # Create a disabled module bay
        disabled_bay = ModuleBay.objects.create(device=device, name='Disabled Bay', enabled=False)

        # Attempt to install a module into the disabled bay
        module = Module(device=device, module_bay=disabled_bay, module_type=module_type)
        with self.assertRaises(ValidationError) as cm:
            module.clean()

        self.assertIn('module_bay', cm.exception.message_dict)
        self.assertIn('disabled module bay', str(cm.exception.message_dict['module_bay']))


class ModuleBayTypeCompatibilityTestCase(TestCase):
    """Tests for bay type compatibility: Module.is_bay_compatible, ModuleType.get_incompatible_modules,
    ModuleBay.is_module_compatible, and Module.clean() validation."""

    @classmethod
    def setUpTestData(cls):
        site = Site.objects.create(name='Compat Site', slug='compat-site')
        manufacturer = Manufacturer.objects.create(name='Compat Mfr', slug='compat-mfr')
        device_type = DeviceType.objects.create(
            manufacturer=manufacturer, model='Compat Device Type', slug='compat-dt'
        )
        device_role = DeviceRole.objects.create(name='Compat Role', slug='compat-role')
        cls.device = Device.objects.create(
            name='Compat Device', device_type=device_type, role=device_role, site=site
        )

        cls.bay_type_a = ModuleBayType.objects.create(
            manufacturer=manufacturer, name='Bay Type A', slug='bay-type-a'
        )
        cls.bay_type_b = ModuleBayType.objects.create(
            manufacturer=manufacturer, name='Bay Type B', slug='bay-type-b'
        )

        cls.module_type_a = ModuleType.objects.create(manufacturer=manufacturer, model='Module Type A')
        cls.module_type_a.module_bay_types.set([cls.bay_type_a])

        cls.module_type_b = ModuleType.objects.create(manufacturer=manufacturer, model='Module Type B')
        cls.module_type_b.module_bay_types.set([cls.bay_type_b])

        cls.module_type_any = ModuleType.objects.create(manufacturer=manufacturer, model='Module Type Any')

    def _make_bay(self, name, *bay_types):
        bay = ModuleBay.objects.create(device=self.device, name=name)
        if bay_types:
            bay.module_bay_types.set(bay_types)
        return bay

    def _install(self, bay, module_type):
        return Module.objects.create(device=self.device, module_bay=bay, module_type=module_type)

    # --- Module.clean() validation ---

    def test_clean_blocks_incompatible_install(self):
        """Module.clean() raises ValidationError when bay and module type have disjoint type sets."""
        bay = self._make_bay('Bay Compat 1', self.bay_type_b)
        module = Module(device=self.device, module_bay=bay, module_type=self.module_type_a)
        with self.assertRaises(ValidationError):
            module.clean()

    def test_clean_allows_compatible_install(self):
        """Module.clean() passes when bay and module type share at least one bay type."""
        bay = self._make_bay('Bay Compat 2', self.bay_type_a)
        module = Module(device=self.device, module_bay=bay, module_type=self.module_type_a)
        module.clean()  # should not raise

    def test_clean_allows_unconstrained_module_type(self):
        """Module.clean() passes when the module type has no bay type constraints."""
        bay = self._make_bay('Bay Compat 3', self.bay_type_a)
        module = Module(device=self.device, module_bay=bay, module_type=self.module_type_any)
        module.clean()  # should not raise

    def test_clean_allows_unconstrained_bay(self):
        """Module.clean() passes when the bay has no bay type constraints."""
        bay = self._make_bay('Bay Compat 4')
        module = Module(device=self.device, module_bay=bay, module_type=self.module_type_a)
        module.clean()  # should not raise

    # --- Module.is_bay_compatible ---

    def test_is_bay_compatible_false_when_disjoint(self):
        """Module.is_bay_compatible returns False when bay and module type sets are disjoint."""
        bay = self._make_bay('Bay Compat 5', self.bay_type_b)
        # Bypass clean() to create an incompatible installation for testing the property
        module = Module.objects.create(device=self.device, module_bay=bay, module_type=self.module_type_a)
        module.refresh_from_db()
        self.assertFalse(module.is_bay_compatible)

    def test_is_bay_compatible_true_when_overlapping(self):
        """Module.is_bay_compatible returns True when bay and module type share a bay type."""
        bay = self._make_bay('Bay Compat 6', self.bay_type_a)
        module = self._install(bay, self.module_type_a)
        self.assertTrue(module.is_bay_compatible)

    def test_is_bay_compatible_true_when_module_type_unconstrained(self):
        """Module.is_bay_compatible returns True when module type has no constraints."""
        bay = self._make_bay('Bay Compat 7', self.bay_type_a)
        module = self._install(bay, self.module_type_any)
        self.assertTrue(module.is_bay_compatible)

    def test_is_bay_compatible_true_when_bay_unconstrained(self):
        """Module.is_bay_compatible returns True when bay has no constraints."""
        bay = self._make_bay('Bay Compat 8')
        module = self._install(bay, self.module_type_a)
        self.assertTrue(module.is_bay_compatible)

    # --- ModuleType.get_incompatible_modules ---

    def test_get_incompatible_modules_returns_incompatible(self):
        """ModuleType.get_incompatible_modules includes modules in bays with disjoint type sets."""
        bay = self._make_bay('Bay Compat 9', self.bay_type_b)
        module = Module.objects.create(device=self.device, module_bay=bay, module_type=self.module_type_a)
        qs = self.module_type_a.get_incompatible_modules()
        self.assertIn(module, qs)

    def test_get_incompatible_modules_excludes_compatible(self):
        """ModuleType.get_incompatible_modules excludes modules in bays with matching type sets."""
        bay = self._make_bay('Bay Compat 10', self.bay_type_a)
        module = self._install(bay, self.module_type_a)
        qs = self.module_type_a.get_incompatible_modules()
        self.assertNotIn(module, qs)

    def test_get_incompatible_modules_excludes_unconstrained_bay(self):
        """ModuleType.get_incompatible_modules excludes modules in unconstrained bays."""
        bay = self._make_bay('Bay Compat 11')
        module = self._install(bay, self.module_type_a)
        qs = self.module_type_a.get_incompatible_modules()
        self.assertNotIn(module, qs)

    def test_get_incompatible_modules_empty_when_type_unconstrained(self):
        """ModuleType.get_incompatible_modules returns empty queryset when type has no constraints."""
        bay = self._make_bay('Bay Compat 12', self.bay_type_a)
        self._install(bay, self.module_type_any)
        qs = self.module_type_any.get_incompatible_modules()
        self.assertFalse(qs.exists())

    # --- ModuleBay.is_module_compatible ---

    def test_bay_is_module_compatible_false_when_disjoint(self):
        """ModuleBay.is_module_compatible returns False when bay and installed module sets are disjoint."""
        bay = self._make_bay('Bay Compat 13', self.bay_type_b)
        Module.objects.create(device=self.device, module_bay=bay, module_type=self.module_type_a)
        bay.refresh_from_db()
        self.assertFalse(bay.is_module_compatible)

    def test_bay_is_module_compatible_true_when_overlapping(self):
        """ModuleBay.is_module_compatible returns True when sets overlap."""
        bay = self._make_bay('Bay Compat 14', self.bay_type_a)
        self._install(bay, self.module_type_a)
        bay.refresh_from_db()
        self.assertTrue(bay.is_module_compatible)

    def test_bay_is_module_compatible_true_when_no_module(self):
        """ModuleBay.is_module_compatible returns True when nothing is installed."""
        bay = self._make_bay('Bay Compat 15', self.bay_type_a)
        self.assertTrue(bay.is_module_compatible)

    def test_bay_is_module_compatible_true_when_bay_unconstrained(self):
        """ModuleBay.is_module_compatible returns True when bay has no constraints."""
        bay = self._make_bay('Bay Compat 16')
        Module.objects.create(device=self.device, module_bay=bay, module_type=self.module_type_a)
        bay.refresh_from_db()
        self.assertTrue(bay.is_module_compatible)


class CableTestCase(TestCase):

    @classmethod
    def setUpTestData(cls):

        site = Site.objects.create(name='Test Site 1', slug='test-site-1')
        manufacturer = Manufacturer.objects.create(name='Test Manufacturer 1', slug='test-manufacturer-1')
        devicetype = DeviceType.objects.create(
            manufacturer=manufacturer, model='Test Device Type 1', slug='test-device-type-1'
        )
        role = DeviceRole.objects.create(
            name='Test Device Role 1', slug='test-device-role-1', color='ff0000'
        )
        device1 = Device.objects.create(
            device_type=devicetype, role=role, name='TestDevice1', site=site
        )
        device2 = Device.objects.create(
            device_type=devicetype, role=role, name='TestDevice2', site=site
        )
        interfaces = (
            Interface(device=device1, name='eth0'),
            Interface(device=device2, name='eth0'),
            Interface(device=device2, name='eth1'),
        )
        Interface.objects.bulk_create(interfaces)
        Cable(a_terminations=[interfaces[0]], b_terminations=[interfaces[1]]).save()
        PowerPort.objects.create(device=device2, name='psu1')

        patch_panel = Device.objects.create(
            device_type=devicetype, role=role, name='TestPatchPanel', site=site
        )
        rear_ports = (
            RearPort(device=patch_panel, name='RP1', type='8p8c'),
            RearPort(device=patch_panel, name='RP2', type='8p8c', positions=2),
            RearPort(device=patch_panel, name='RP3', type='8p8c', positions=3),
            RearPort(device=patch_panel, name='RP4', type='8p8c', positions=3),
        )
        RearPort.objects.bulk_create(rear_ports)
        front_ports = (
            FrontPort(device=patch_panel, name='FP1', type='8p8c'),
            FrontPort(device=patch_panel, name='FP2', type='8p8c'),
            FrontPort(device=patch_panel, name='FP3', type='8p8c'),
            FrontPort(device=patch_panel, name='FP4', type='8p8c'),
        )
        FrontPort.objects.bulk_create(front_ports)
        PortMapping.objects.bulk_create([
            PortMapping(device=patch_panel, front_port=front_ports[0], rear_port=rear_ports[0]),
            PortMapping(device=patch_panel, front_port=front_ports[1], rear_port=rear_ports[1]),
            PortMapping(device=patch_panel, front_port=front_ports[2], rear_port=rear_ports[2]),
            PortMapping(device=patch_panel, front_port=front_ports[3], rear_port=rear_ports[3]),
        ])

        provider = Provider.objects.create(name='Provider 1', slug='provider-1')
        provider_network = ProviderNetwork.objects.create(name='Provider Network 1', provider=provider)
        circuittype = CircuitType.objects.create(name='Circuit Type 1', slug='circuit-type-1')
        circuit1 = Circuit.objects.create(provider=provider, type=circuittype, cid='1')
        circuit2 = Circuit.objects.create(provider=provider, type=circuittype, cid='2')
        CircuitTermination.objects.create(circuit=circuit1, termination=site, term_side='A')
        CircuitTermination.objects.create(circuit=circuit1, termination=site, term_side='Z')
        CircuitTermination.objects.create(circuit=circuit2, termination=provider_network, term_side='A')

    def test_cable_creation(self):
        """
        When a new Cable is created, it must be cached on either termination point.
        """
        interface1 = Interface.objects.get(device__name='TestDevice1', name='eth0')
        interface2 = Interface.objects.get(device__name='TestDevice2', name='eth0')
        cable = Cable.objects.first()
        self.assertEqual(interface1.cable, cable)
        self.assertEqual(interface2.cable, cable)
        self.assertEqual(interface1.cable_end, 'A')
        self.assertEqual(interface2.cable_end, 'B')
        self.assertEqual(interface1.link_peers, [interface2])
        self.assertEqual(interface2.link_peers, [interface1])

    def test_clone_includes_color_and_length(self):
        """
        Cloning a cable preserves its color, length, and length unit.
        """
        cable = Cable.objects.first()
        cable.color = 'ff0000'
        cable.length = Decimal('3.50')
        cable.length_unit = CableLengthUnitChoices.UNIT_METER

        attrs = cable.clone()
        self.assertEqual(attrs['color'], 'ff0000')
        self.assertEqual(attrs['length'], Decimal('3.50'))
        self.assertEqual(attrs['length_unit'], CableLengthUnitChoices.UNIT_METER)

    def test_cable_deletion(self):
        """
        When a Cable is deleted, the `cable` field on its termination points must be nullified. The str() method
        should still return the PK of the string even after being nullified.
        """
        interface1 = Interface.objects.get(device__name='TestDevice1', name='eth0')
        interface2 = Interface.objects.get(device__name='TestDevice2', name='eth0')
        cable = Cable.objects.first()

        cable.delete()
        self.assertIsNone(cable.pk)
        self.assertNotEqual(str(cable), '#None')
        interface1 = Interface.objects.get(pk=interface1.pk)
        self.assertIsNone(interface1.cable)
        self.assertListEqual(interface1.link_peers, [])
        interface2 = Interface.objects.get(pk=interface2.pk)
        self.assertIsNone(interface2.cable)
        self.assertListEqual(interface2.link_peers, [])

    def test_cable_validates_same_parent_object(self):
        """
        The clean method should ensure that all terminations at either end of a Cable belong to the same parent object.
        """
        interface1 = Interface.objects.get(device__name='TestDevice1', name='eth0')
        powerport1 = PowerPort.objects.get(device__name='TestDevice2', name='psu1')

        cable = Cable(a_terminations=[interface1], b_terminations=[powerport1])
        with self.assertRaises(ValidationError):
            cable.clean()

    def test_cable_validates_same_type(self):
        """
        The clean method should ensure that all terminations at either end of a Cable are of the same type.
        """
        interface1 = Interface.objects.get(device__name='TestDevice1', name='eth0')
        frontport1 = FrontPort.objects.get(device__name='TestPatchPanel', name='FP1')
        rearport1 = RearPort.objects.get(device__name='TestPatchPanel', name='RP1')

        cable = Cable(a_terminations=[frontport1, rearport1], b_terminations=[interface1])
        with self.assertRaises(ValidationError):
            cable.clean()

    def test_cable_validates_compatible_types(self):
        """
        The clean method should have a check to ensure only compatible port types can be connected by a cable
        """
        interface1 = Interface.objects.get(device__name='TestDevice1', name='eth0')
        powerport1 = PowerPort.objects.get(device__name='TestDevice2', name='psu1')

        # An interface cannot be connected to a power port, for example
        cable = Cable(a_terminations=[interface1], b_terminations=[powerport1])
        with self.assertRaises(ValidationError):
            cable.clean()

    def test_cable_cannot_terminate_to_a_provider_network_circuittermination(self):
        """
        Neither side of a cable can be terminated to a CircuitTermination which is attached to a ProviderNetwork
        """
        interface3 = Interface.objects.get(device__name='TestDevice2', name='eth1')
        circuittermination3 = CircuitTermination.objects.get(circuit__cid='2', term_side='A')

        cable = Cable(a_terminations=[interface3], b_terminations=[circuittermination3])
        with self.assertRaises(ValidationError):
            cable.clean()

    def test_cable_cannot_terminate_to_a_virtual_interface(self):
        """
        A cable cannot terminate to a virtual interface
        """
        device1 = Device.objects.get(name='TestDevice1')
        interface2 = Interface.objects.get(device__name='TestDevice2', name='eth0')

        virtual_interface = Interface(device=device1, name="V1", type=InterfaceTypeChoices.TYPE_VIRTUAL)
        cable = Cable(a_terminations=[interface2], b_terminations=[virtual_interface])
        with self.assertRaises(ValidationError):
            cable.clean()

    def test_cable_cannot_terminate_to_a_wireless_interface(self):
        """
        A cable cannot terminate to a wireless interface
        """
        device1 = Device.objects.get(name='TestDevice1')
        interface2 = Interface.objects.get(device__name='TestDevice2', name='eth0')

        wireless_interface = Interface(device=device1, name="W1", type=InterfaceTypeChoices.TYPE_80211A)
        cable = Cable(a_terminations=[interface2], b_terminations=[wireless_interface])
        with self.assertRaises(ValidationError):
            cable.clean()

    @tag('regression')
    def test_cable_cannot_terminate_to_a_cellular_interface(self):
        """
        A cable cannot terminate to a cellular interface
        """
        device1 = Device.objects.get(name='TestDevice1')
        interface2 = Interface.objects.get(device__name='TestDevice2', name='eth0')

        cellular_interface = Interface(device=device1, name="W1", type=InterfaceTypeChoices.TYPE_LTE)
        cable = Cable(a_terminations=[interface2], b_terminations=[cellular_interface])
        with self.assertRaises(ValidationError):
            cable.clean()

    def test_cannot_cable_to_mark_connected(self):
        """
        Test that a cable cannot be connected to an interface marked as connected.
        """
        device1 = Device.objects.get(name='TestDevice1')
        interface1 = Interface.objects.get(device__name='TestDevice2', name='eth1')

        mark_connected_interface = Interface(device=device1, name='mark_connected1', mark_connected=True)
        cable = Cable(a_terminations=[mark_connected_interface], b_terminations=[interface1])
        with self.assertRaises(ValidationError):
            cable.clean()

    def test_partial_save_does_not_apply_an_unwritten_profile(self):
        """
        A save excluding profile must leave the terminations alone but keep the change pending.
        """
        cable = Cable.objects.first()
        interface1 = Interface.objects.get(device__name='TestDevice1', name='eth0')
        termination_pks = set(CableTermination.objects.filter(cable=cable).values_list('pk', flat=True))

        cable.profile = CableProfileChoices.SINGLE_1C1P
        cable.save(update_fields=['label'])

        interface1.refresh_from_db()
        # Requery rather than refresh, so the pending profile stays on the instance under test
        self.assertEqual(Cable.objects.get(pk=cable.pk).profile, '')
        self.assertIsNone(interface1.cable_connector)
        self.assertEqual(
            set(CableTermination.objects.filter(cable=cable).values_list('pk', flat=True)),
            termination_pks
        )

        # _orig_profile was not advanced, so the pending change still applies here
        cable.save()

        interface1.refresh_from_db()
        self.assertEqual(Cable.objects.get(pk=cable.pk).profile, CableProfileChoices.SINGLE_1C1P)
        self.assertEqual(interface1.cable_connector, 1)

    def test_cable_profile_change_preserves_terminations(self):
        """
        When a Cable's profile is changed via save() without explicitly setting terminations (as happens during
        bulk edit), the existing termination points must be preserved.
        """
        cable = Cable.objects.first()
        interface1 = Interface.objects.get(device__name='TestDevice1', name='eth0')
        interface2 = Interface.objects.get(device__name='TestDevice2', name='eth0')

        # Verify initial state: cable has terminations and no profile
        self.assertEqual(cable.profile, '')
        self.assertEqual(CableTermination.objects.filter(cable=cable).count(), 2)

        # Simulate what bulk edit does: load the cable from DB, set profile via setattr, and save.
        # Crucially, do NOT set a_terminations or b_terminations on the instance.
        cable_from_db = Cable.objects.get(pk=cable.pk)
        cable_from_db.profile = CableProfileChoices.SINGLE_1C1P
        cable_from_db.save()

        # Verify terminations are preserved
        self.assertEqual(CableTermination.objects.filter(cable=cable).count(), 2)

        # Verify the correct interfaces are still terminated
        cable_from_db.refresh_from_db()
        a_terms = [ct.termination for ct in CableTermination.objects.filter(cable=cable, cable_end='A')]
        b_terms = [ct.termination for ct in CableTermination.objects.filter(cable=cable, cable_end='B')]
        self.assertEqual(a_terms, [interface1])
        self.assertEqual(b_terms, [interface2])

    def _create_multiposition_cable(self, count=4):
        """
        Create a cable with `count` terminations at either end, using the 4C1P trunk profile. Returns
        the cable and its A & B terminating objects.
        """
        device1 = Device.objects.get(name='TestDevice1')
        device2 = Device.objects.get(name='TestDevice2')
        a_interfaces = [
            Interface.objects.create(device=device1, name=f'trunk-a{i}') for i in range(count)
        ]
        b_interfaces = [
            Interface.objects.create(device=device2, name=f'trunk-b{i}') for i in range(count)
        ]
        cable = Cable(
            a_terminations=a_interfaces,
            b_terminations=b_interfaces,
            profile=CableProfileChoices.TRUNK_4C1P,
        )
        cable.save()

        return cable, a_interfaces, b_interfaces

    def _get_connectors(self, cable, cable_end):
        return [
            (ct.connector, ct.termination) for ct in cable.terminations.filter(cable_end=cable_end)
        ]

    def test_reordering_terminations_reassigns_connectors(self):
        """
        A Cable's terminations are assigned to connectors in the order given, so reordering them must
        rewire the Cable even though its set of terminating objects is unchanged.
        """
        cable, a_interfaces, b_interfaces = self._create_multiposition_cable()
        self.assertEqual(
            self._get_connectors(cable, 'B'), list(enumerate(b_interfaces, start=1))
        )

        # Reverse the B side terminations
        cable = Cable.objects.get(pk=cable.pk)
        cable.b_terminations = list(reversed(b_interfaces))
        cable.save()
        self.assertEqual(
            self._get_connectors(cable, 'B'), list(enumerate(reversed(b_interfaces), start=1))
        )

        # The A side, which was not modified, must be left alone
        self.assertEqual(
            self._get_connectors(cable, 'A'), list(enumerate(a_interfaces, start=1))
        )

        # The reordering must be reflected in the terminations' link peers
        self.assertEqual(
            Interface.objects.get(pk=a_interfaces[0].pk).link_peers, [b_interfaces[-1]]
        )

    def test_removing_a_termination_reassigns_connectors(self):
        """
        Removing a termination from the middle of a Cable's list must renumber the connectors of those
        which follow it.
        """
        cable, a_interfaces, b_interfaces = self._create_multiposition_cable()

        cable = Cable.objects.get(pk=cable.pk)
        cable.b_terminations = [b_interfaces[0], b_interfaces[2], b_interfaces[3]]
        cable.save()
        self.assertEqual(
            self._get_connectors(cable, 'B'),
            [(1, b_interfaces[0]), (2, b_interfaces[2]), (3, b_interfaces[3])]
        )

    def test_appending_a_termination_preserves_connectors(self):
        """
        Appending a termination must not disturb the connectors already assigned to the terminations
        which precede it.
        """
        cable, a_interfaces, b_interfaces = self._create_multiposition_cable(count=3)
        original_cts = {ct.termination: ct.pk for ct in cable.terminations.filter(cable_end='B')}
        new_interface = Interface.objects.create(device=Device.objects.get(name='TestDevice2'), name='trunk-b3')

        cable = Cable.objects.get(pk=cable.pk)
        cable.b_terminations = [*b_interfaces, new_interface]
        cable.save()
        self.assertEqual(
            self._get_connectors(cable, 'B'), list(enumerate([*b_interfaces, new_interface], start=1))
        )

        # The existing CableTerminations must not have been recreated
        for ct in cable.terminations.filter(cable_end='B'):
            if ct.termination in original_cts:
                self.assertEqual(ct.pk, original_cts[ct.termination])

    @tag('regression')  # #23094
    def test_clearing_an_end_of_a_fresh_instance_removes_its_terminations(self):
        """
        Assigning an empty list to an end of a freshly loaded cable must delete that end's terminations only.
        """
        interface1 = Interface.objects.get(device__name='TestDevice1', name='eth0')
        interface2 = Interface.objects.get(device__name='TestDevice2', name='eth0')
        cable_pk = Cable.objects.first().pk

        for attr, kept_side, cleared, kept in (
            ('a_terminations', CableEndChoices.SIDE_B, interface1, interface2),
            ('b_terminations', CableEndChoices.SIDE_A, interface2, interface1),
        ):
            with self.subTest(attr=attr):
                cable = Cable.objects.get(pk=cable_pk)
                kept_row_pk = CableTermination.objects.get(cable=cable, cable_end=kept_side).pk
                setattr(cable, attr, [])
                self.assertTrue(cable._terminations_modified)
                cable.full_clean()
                cable.save()

                self.assertEqual(
                    list(CableTermination.objects.filter(cable=cable).values_list('pk', 'cable_end')),
                    [(kept_row_pk, kept_side)]
                )
                cleared.refresh_from_db()
                self.assertIsNone(cleared.cable)
                self.assertIsNone(cleared._path_id)
                kept.refresh_from_db()
                self.assertEqual(kept.cable, cable)
                self.assertFalse(kept._path.is_complete)

                # Reconnect the cleared end so the other side starts from a complete cable
                cable = Cable.objects.get(pk=cable_pk)
                setattr(cable, attr, [cleared])
                cable.save()

        # A profiled cable keeps the other end's rows and connectors
        cable, a_interfaces, b_interfaces = self._create_multiposition_cable()
        a_row_pks = set(cable.terminations.filter(cable_end=CableEndChoices.SIDE_A).values_list('pk', flat=True))
        cable = Cable.objects.get(pk=cable.pk)
        cable.b_terminations = []
        cable.full_clean()
        cable.save()

        self.assertEqual(self._get_connectors(cable, 'B'), [])
        self.assertEqual(self._get_connectors(cable, 'A'), list(enumerate(a_interfaces, start=1)))
        self.assertEqual(
            set(cable.terminations.filter(cable_end=CableEndChoices.SIDE_A).values_list('pk', flat=True)), a_row_pks
        )

    @tag('regression')  # #23094
    def test_reassigning_a_mutated_termination_list_flags_a_change(self):
        """
        Appending to a retrieved termination list and assigning it back must be applied on save.
        """
        cable = Cable.objects.first()
        interface1 = Interface.objects.get(device__name='TestDevice1', name='eth0')
        interface3 = Interface.objects.create(device=interface1.device, name='eth1')

        # Assigning warms the A end's cache and the save resets the flag
        cable.a_terminations = [interface1]
        cable.save()
        self.assertFalse(cable._terminations_modified)

        terminations = cable.a_terminations
        terminations.append(interface3)
        cable.a_terminations = terminations
        self.assertTrue(cable._terminations_modified)
        cable.full_clean()
        cable.save()

        self.assertEqual(
            [ct.termination for ct in cable.terminations.filter(cable_end=CableEndChoices.SIDE_A)],
            [interface1, interface3]
        )

    @tag('regression')  # #23094
    def test_assigned_termination_list_is_copied(self):
        """
        Mutating a list after assigning it to an end must not change the cable's terminations.
        """
        interface1 = Interface.objects.get(device__name='TestDevice1', name='eth0')
        interface3 = Interface.objects.get(device__name='TestDevice2', name='eth1')
        cable = Cable.objects.first()

        terminations = [interface1]
        cable.a_terminations = terminations
        terminations.append(interface3)

        self.assertEqual(cable.a_terminations, [interface1])

    @tag('regression')  # #23094
    def test_assigning_an_iterable_stores_a_list_of_its_terminations(self):
        """
        Single-pass iterables and querysets assigned to an end must be stored as a list of the resolved terminations.
        """
        interface1 = Interface.objects.get(device__name='TestDevice1', name='eth0')
        interface3 = Interface.objects.get(device__name='TestDevice2', name='eth1')
        row_pk = CableTermination.objects.get(cable_end=CableEndChoices.SIDE_A).pk

        for label, value, expected in (
            ('iterator of objects', iter([interface1, interface3]), [interface1, interface3]),
            ('iterator of IDs', iter([row_pk]), [interface1]),
            ('queryset', Interface.objects.filter(pk=interface1.pk), [interface1]),
        ):
            with self.subTest(value=label):
                cable = Cable.objects.first()
                cable.a_terminations = value
                self.assertIsInstance(cable._a_terminations, list)
                self.assertEqual(cable.a_terminations, expected)

    def test_assigning_terminations_to_a_fresh_instance_flags_a_change(self):
        """
        Assigning an end of a freshly loaded cable must flag a change, even when it repeats the stored terminations.
        """
        interface1 = Interface.objects.get(device__name='TestDevice1', name='eth0')
        interface2 = Interface.objects.get(device__name='TestDevice2', name='eth0')
        data = Cable.objects.first().serialize_object()

        # Change replay writes the CableTermination rows first and relies on this to retrace the paths
        for attr, interface in (('a_terminations', interface1), ('b_terminations', interface2)):
            for label, value in (('objects', [interface]), ('IDs', data[attr])):
                with self.subTest(attr=attr, value=label):
                    cable = Cable.objects.first()
                    setattr(cable, attr, value)
                    self.assertEqual(getattr(cable, attr), [interface])
                    self.assertTrue(cable._terminations_modified)

    def test_reassigning_an_unchanged_end_on_a_warm_instance_does_not_flag_a_change(self):
        """
        Assigning the value an end already holds in memory must not flag a change or clear a pending one.
        """
        interface1 = Interface.objects.get(device__name='TestDevice1', name='eth0')
        interface3 = Interface.objects.get(device__name='TestDevice2', name='eth1')

        # Assigning warms the A end's cache and the save resets the flag
        cable = Cable.objects.first()
        cable.a_terminations = [interface1]
        cable.save()
        self.assertFalse(cable._terminations_modified)
        termination_pks = set(CableTermination.objects.filter(cable=cable).values_list('pk', flat=True))
        path_pks = set(CablePath.objects.filter(_nodes__contains=cable).values_list('pk', flat=True))

        cable.a_terminations = [interface1]
        self.assertFalse(cable._terminations_modified)
        cable.save()
        self.assertEqual(
            set(CableTermination.objects.filter(cable=cable).values_list('pk', flat=True)),
            termination_pks
        )
        self.assertEqual(set(CablePath.objects.filter(_nodes__contains=cable).values_list('pk', flat=True)), path_pks)

        cable.b_terminations = [interface3]
        cable.a_terminations = [interface1]
        self.assertTrue(cable._terminations_modified)

    @tag('regression')  # #21498
    def test_path_refreshes_replaced_cablepath_reference(self):
        """
        An already-instantiated interface should refresh its denormalized
        `_path` foreign key when the referenced CablePath row has been
        replaced in the database.
        """
        stale_interface = Interface.objects.get(device__name='TestDevice1', name='eth0')
        old_path = CablePath.objects.get(pk=stale_interface._path_id)

        new_path = CablePath(
            path=old_path.path,
            is_active=old_path.is_active,
            is_complete=old_path.is_complete,
            is_split=old_path.is_split,
        )
        old_path_id = old_path.pk
        old_path.delete()
        new_path.save()

        # The old CablePath no longer exists
        self.assertFalse(CablePath.objects.filter(pk=old_path_id).exists())

        # The already-instantiated interface still points to the deleted path
        # until the accessor refreshes `_path` from the database.
        self.assertEqual(stale_interface._path_id, old_path_id)
        self.assertEqual(stale_interface.path.pk, new_path.pk)

    @tag('regression')  # #21498
    def test_serialize_for_event_handles_stale_cablepath_reference_after_retermination(self):
        """
        Serializing an interface whose previously cached `_path` row has been
        deleted during cable retermination must not raise.
        """
        stale_interface = Interface.objects.get(device__name='TestDevice2', name='eth0')
        old_path_id = stale_interface._path_id
        new_peer = Interface.objects.get(device__name='TestDevice2', name='eth1')
        cable = stale_interface.cable

        self.assertIsNotNone(cable)
        self.assertIsNotNone(old_path_id)
        self.assertEqual(stale_interface.cable_end, 'B')

        cable.b_terminations = [new_peer]
        cable.save()

        # The old CablePath was deleted during retrace.
        self.assertFalse(CablePath.objects.filter(pk=old_path_id).exists())

        # The stale in-memory instance still holds the deleted FK value.
        self.assertEqual(stale_interface._path_id, old_path_id)

        # Serialization must not raise ObjectDoesNotExist. Because this interface
        # was the former B-side termination, it is now disconnected.
        data = serialize_for_event(stale_interface)
        self.assertIsNone(data['connected_endpoints'])
        self.assertIsNone(data['connected_endpoints_type'])
        self.assertFalse(data['connected_endpoints_reachable'])

    @tag('regression')  # #21338
    def test_path_refreshes_unset_cablepath_reference(self):
        """
        An endpoint instance saved during cable creation, before path tracing,
        should resolve its path and connected endpoints.

        The stale-instance preconditions rely on Cable.save() saving each
        CableTermination (which re-saves the endpoint) before trace_paths
        creates the CablePath records.
        """
        device = Device.objects.get(name='TestDevice2')
        interface_a = Interface.objects.create(device=device, name='eth2')
        interface_b = Interface.objects.create(device=device, name='eth3')

        # Capture the instances handed to the event machinery on save
        saved_instances = []

        def capture(sender, instance, **kwargs):
            saved_instances.append(instance)

        post_save.connect(capture, sender=Interface)
        try:
            Cable(a_terminations=[interface_a], b_terminations=[interface_b]).save()
        finally:
            post_save.disconnect(capture, sender=Interface)

        self.assertEqual(len(saved_instances), 2)
        captured_a = next(i for i in saved_instances if i.pk == interface_a.pk)
        captured_b = next(i for i in saved_instances if i.pk == interface_b.pk)

        # The captured instances predate path tracing: cabled, but no path yet
        self.assertIsNotNone(captured_a.cable_id)
        self.assertIsNone(captured_a._path_id)
        self.assertIsNone(captured_b._path_id)

        # The accessor must repair the unset denormalized reference
        self.assertIsNotNone(captured_a.path)
        self.assertEqual(captured_a.connected_endpoints, [interface_b])

        # Serialization as performed by the event queue must see the peer
        data = serialize_for_event(captured_b)
        self.assertEqual([endpoint['id'] for endpoint in data['connected_endpoints']], [interface_a.pk])
        self.assertEqual([peer['id'] for peer in data['link_peers']], [interface_a.pk])
        self.assertTrue(data['connected_endpoints_reachable'])

    def test_path_returns_none_for_unsaved_endpoint(self):
        """
        An unsaved endpoint with a link assigned should report no path rather
        than attempting a database refresh.
        """
        device = Device.objects.get(name='TestDevice1')
        cable = Cable.objects.first()
        interface = Interface(device=device, name='tmp', cable=cable)
        self.assertIsNone(interface.path)

    def test_cable_length_normalization_large_kilometer_value(self):
        """
        A large kilometer length must pass validation and fit in the normalized length field.
        """
        cable = Cable.objects.first()
        cable.length = Decimal('1234')
        cable.length_unit = CableLengthUnitChoices.UNIT_KILOMETER
        cable.full_clean()
        cable.save()
        cable.refresh_from_db()

        self.assertEqual(cable._abs_length, Decimal('1234000.0000'))

    def test_cable_length_normalization_maximum_mile_value(self):
        """
        The maximum length value expressed in miles must fit in the normalized length field.
        """
        cable = Cable.objects.first()
        cable.length = Decimal('999999.99')
        cable.length_unit = CableLengthUnitChoices.UNIT_MILE
        cable.full_clean()
        cable.save()
        cable.refresh_from_db()

        self.assertEqual(cable._abs_length, Decimal('1609343983.9066'))

    def test_partial_save_persists_normalized_length(self):
        """
        A save naming only length must persist the normalized length alongside it.
        """
        cable = Cable.objects.first()
        cable.length = Decimal('1')
        cable.length_unit = CableLengthUnitChoices.UNIT_METER
        cable.save()

        cable.length = Decimal('2')
        cable.save(update_fields=['length'])
        cable.refresh_from_db()

        self.assertEqual(cable.length, Decimal('2.00'))
        self.assertEqual(cable.length_unit, CableLengthUnitChoices.UNIT_METER)
        self.assertEqual(cable._abs_length, Decimal('2.0000'))

    def test_partial_save_persists_normalized_length_for_a_unit_change(self):
        """
        A save naming only length_unit must renormalize against the stored length.
        """
        cable = Cable.objects.first()
        cable.length = Decimal('10')
        cable.length_unit = CableLengthUnitChoices.UNIT_METER
        cable.save()

        cable.length_unit = CableLengthUnitChoices.UNIT_FOOT
        cable.save(update_fields=['length_unit'])
        cable.refresh_from_db()

        self.assertEqual(cable.length, Decimal('10.00'))
        self.assertEqual(cable.length_unit, CableLengthUnitChoices.UNIT_FOOT)
        self.assertEqual(cable._abs_length, Decimal('3.0480'))

    def test_partial_save_persists_normalized_length_for_both_source_fields(self):
        """
        A save naming both source fields must normalize from the values being written.
        """
        cable = Cable.objects.first()
        cable.length = Decimal('2')
        cable.length_unit = CableLengthUnitChoices.UNIT_KILOMETER
        cable.save(update_fields=['length', 'length_unit'])
        cable.refresh_from_db()

        self.assertEqual(cable._abs_length, Decimal('2000.0000'))

    def test_partial_save_normalizes_against_an_unwritten_length_unit(self):
        """
        A save naming only length must normalize against the stored unit, not an unwritten one.
        """
        cable = Cable.objects.first()
        cable.length = Decimal('1')
        cable.length_unit = CableLengthUnitChoices.UNIT_METER
        cable.save()

        cable.length = Decimal('2')
        cable.length_unit = CableLengthUnitChoices.UNIT_KILOMETER
        cable.save(update_fields=['length'])
        cable.refresh_from_db()

        self.assertEqual(cable.length_unit, CableLengthUnitChoices.UNIT_METER)
        self.assertEqual(cable._abs_length, Decimal('2.0000'))

    def test_partial_save_normalizes_against_an_unwritten_length(self):
        """
        A save naming only length_unit must normalize against the stored length, not an unwritten one.
        """
        cable = Cable.objects.first()
        cable.length = Decimal('1')
        cable.length_unit = CableLengthUnitChoices.UNIT_METER
        cable.save()

        cable.length = Decimal('2')
        cable.length_unit = CableLengthUnitChoices.UNIT_CENTIMETER
        cable.save(update_fields=['length_unit'])
        cable.refresh_from_db()

        self.assertEqual(cable.length, Decimal('1.00'))
        self.assertEqual(cable.length_unit, CableLengthUnitChoices.UNIT_CENTIMETER)
        self.assertEqual(cable._abs_length, Decimal('0.0100'))

    def test_partial_save_normalizes_against_an_unwritten_cleared_length(self):
        """
        A save naming only length_unit must keep the unit when the excluded length is cleared in memory.
        """
        cable = Cable.objects.first()
        cable.length = Decimal('1')
        cable.length_unit = CableLengthUnitChoices.UNIT_METER
        cable.save()

        cable.length = None
        cable.length_unit = CableLengthUnitChoices.UNIT_CENTIMETER
        cable.save(update_fields=['length_unit'])
        cable.refresh_from_db()

        self.assertEqual(cable.length, Decimal('1.00'))
        self.assertEqual(cable.length_unit, CableLengthUnitChoices.UNIT_CENTIMETER)
        self.assertEqual(cable._abs_length, Decimal('0.0100'))

    def test_partial_save_clearing_length_keeps_the_stored_unit(self):
        """
        A save naming only length must clear the normalized length without writing length_unit.
        """
        cable = Cable.objects.first()
        cable.length = Decimal('1')
        cable.length_unit = CableLengthUnitChoices.UNIT_METER
        cable.save()

        cable.length = None
        cable.save(update_fields=['length'])

        # The unit was not written, so the instance must still agree with the row
        self.assertEqual(cable.length_unit, CableLengthUnitChoices.UNIT_METER)

        cable.refresh_from_db()

        self.assertIsNone(cable.length)
        self.assertEqual(cable.length_unit, CableLengthUnitChoices.UNIT_METER)
        self.assertIsNone(cable._abs_length)

    def test_partial_save_leaves_an_unwritten_length_alone(self):
        """
        A save naming an unrelated field must not persist an in-memory length change.
        """
        cable = Cable.objects.first()
        cable.length = Decimal('1')
        cable.length_unit = CableLengthUnitChoices.UNIT_METER
        cable.save()

        cable.length = Decimal('99')
        cable.label = 'Renamed'
        cable.save(update_fields=['label'])
        cable.refresh_from_db()

        self.assertEqual(cable.label, 'Renamed')
        self.assertEqual(cable.length, Decimal('1.00'))
        self.assertEqual(cable._abs_length, Decimal('1.0000'))

    def test_partial_save_normalizes_against_an_out_of_band_length(self):
        """
        A save naming only length_unit must read the stored length, not one cached on the instance.
        """
        cable = Cable.objects.first()
        cable.length = Decimal('1')
        cable.length_unit = CableLengthUnitChoices.UNIT_METER
        cable.save()

        Cable.objects.filter(pk=cable.pk).update(length=Decimal('7'))

        cable.length_unit = CableLengthUnitChoices.UNIT_FOOT
        cable.save(update_fields=['length_unit'])
        cable.refresh_from_db()

        self.assertEqual(cable.length, Decimal('7.00'))
        self.assertEqual(cable._abs_length, Decimal('2.1336'))

    def test_partial_save_clears_a_unit_written_without_a_stored_length(self):
        """
        A save naming only length_unit must drop the unit when the row holds no length.
        """
        cable = Cable.objects.first()

        cable.length_unit = CableLengthUnitChoices.UNIT_METER
        cable.save(update_fields=['length_unit'])
        cable.refresh_from_db()

        self.assertIsNone(cable.length)
        self.assertIsNone(cable.length_unit)
        self.assertIsNone(cable._abs_length)

    def test_full_save_clears_the_unit_when_the_length_is_removed(self):
        """
        A full save with no length must clear the stored unit.
        """
        cable = Cable.objects.first()
        cable.length = Decimal('1')
        cable.length_unit = CableLengthUnitChoices.UNIT_METER
        cable.save()

        cable.length = None
        cable.save()
        cable.refresh_from_db()

        self.assertIsNone(cable.length)
        self.assertIsNone(cable.length_unit)
        self.assertIsNone(cable._abs_length)

    def test_negative_length_rejected_by_database(self):
        """
        A negative length must not reach the database, even through a write which skips validation.
        """
        cable = Cable.objects.first()
        with self.assertRaises(IntegrityError), transaction.atomic():
            Cable.objects.filter(pk=cable.pk).update(
                length=Decimal('-1'), length_unit=CableLengthUnitChoices.UNIT_METER
            )

    def test_partial_save_reads_the_stored_length_only_for_an_unwritten_length(self):
        """
        Only a save writing length_unit without length must read the row back, to decide whether to clear the
        unit; the database computes the normalized length itself.
        """
        cable = Cable.objects.first()
        cable.length = Decimal('1')
        cable.length_unit = CableLengthUnitChoices.UNIT_METER
        cable.save()

        with CaptureQueriesContext(connection) as both_written:
            cable.save(update_fields=['length', 'length_unit'])
        with CaptureQueriesContext(connection) as length_written:
            cable.save(update_fields=['length'])
        with CaptureQueriesContext(connection) as unit_written:
            cable.save(update_fields=['length_unit'])

        def cable_reads(queries):
            return [q for q in queries if q['sql'].startswith('SELECT') and 'FROM "dcim_cable"' in q['sql']]

        self.assertEqual(cable_reads(both_written), [])
        self.assertEqual(cable_reads(length_written), [])
        self.assertEqual(len(cable_reads(unit_written)), 1)


class CableTerminationTestCase(TestCase):

    def test_cache_related_objects_requires_resolvable_termination(self):
        """cache_related_objects raises ValueError when the termination cannot be resolved."""
        cable_termination = CableTermination(
            termination_type=ObjectType.objects.get_for_model(Interface),
            termination_id=0,
        )
        with self.assertRaises(ValueError):
            cable_termination.cache_related_objects()


class CableDisconnectChangeLoggingTestCase(TestCase):
    """
    Deleting a Cable must change-log the disconnect on each terminating object. Its CableTerminations are
    deleted by the cascade, so CableTermination.delete() -- which records the disconnect when a termination
    is removed from a Cable -- never runs.
    """

    @classmethod
    def setUpTestData(cls):
        site = Site.objects.create(name='Test Site 1', slug='test-site-1')
        manufacturer = Manufacturer.objects.create(name='Test Manufacturer 1', slug='test-manufacturer-1')
        device_type = DeviceType.objects.create(
            manufacturer=manufacturer, model='Test Device Type 1', slug='test-device-type-1'
        )
        role = DeviceRole.objects.create(name='Test Device Role 1', slug='test-device-role-1')
        cls.device1 = Device.objects.create(
            name='Device 1', site=site, device_type=device_type, role=role
        )
        cls.device2 = Device.objects.create(
            name='Device 2', site=site, device_type=device_type, role=role
        )
        cls.interface1 = Interface.objects.create(
            device=cls.device1, name='eth0', type=InterfaceTypeChoices.TYPE_1GE_FIXED
        )
        cls.interface2 = Interface.objects.create(
            device=cls.device2, name='eth0', type=InterfaceTypeChoices.TYPE_1GE_FIXED
        )
        cls.interface3 = Interface.objects.create(
            device=cls.device2, name='eth1', type=InterfaceTypeChoices.TYPE_1GE_FIXED
        )
        cls.rear_port = RearPort.objects.create(
            device=cls.device2, name='Rear Port 1', type=PortTypeChoices.TYPE_8P8C, positions=4
        )
        cls.front_port = FrontPort.objects.create(
            device=cls.device2, name='Front Port 1', type=PortTypeChoices.TYPE_8P8C, positions=4
        )
        cls.user = User.objects.create_user(username='testuser')

    def _request(self):
        request = RequestFactory().get('/')
        request.id = uuid.uuid4()
        request.user = self.user
        return request

    def _connect(self, termination_a, termination_b, **kwargs):
        with event_tracking(self._request()):
            cable = Cable(a_terminations=[termination_a], b_terminations=[termination_b], **kwargs)
            cable.save()
        return cable

    def _updates(self, obj):
        return ObjectChange.objects.filter(
            changed_object_type=ObjectType.objects.get_for_model(obj),
            changed_object_id=obj.pk,
            action=ObjectChangeActionChoices.ACTION_UPDATE,
        ).order_by('time')

    @tag('regression')  # Ref: #23617
    def test_cable_creation_records_termination_prechange(self):
        cable = self._connect(self.interface1, self.interface2)

        # The update recording the terminations follows the creation of the Cable itself
        change = self._updates(cable).get()
        self.assertEqual(change.prechange_data['a_terminations'], [])
        self.assertEqual(change.prechange_data['b_terminations'], [])
        self.assertEqual(len(change.postchange_data['a_terminations']), 1)
        self.assertEqual(len(change.postchange_data['b_terminations']), 1)

    @tag('regression')  # Ref: #23617
    def test_resaving_new_cable_records_current_prechange(self):
        # The creation snapshot must not be reused, so the re-save falls back to the database
        with self.assertLogs('netbox.models.features', level='WARNING'), event_tracking(self._request()):
            cable = Cable(a_terminations=[self.interface1], b_terminations=[self.interface2])
            cable.save()
            cable.label = 'x'
            cable.save()

        change = self._updates(cable).last()
        self.assertEqual(len(change.prechange_data['a_terminations']), 1)
        self.assertEqual(len(change.prechange_data['b_terminations']), 1)
        self.assertEqual(change.postchange_data['label'], 'x')

    @tag('regression')  # Ref: #23617
    def test_resaving_new_cable_with_preset_pk_records_current_prechange(self):
        # A new Cable with a preset pk (e.g. restored by deserialize_object()) must also discard its creation snapshot
        with self.assertLogs('netbox.models.features', level='WARNING'), event_tracking(self._request()):
            cable = Cable(pk=1000000, a_terminations=[self.interface1], b_terminations=[self.interface2])
            cable.save()
            cable.label = 'x'
            cable.save()

        change = self._updates(cable).last()
        self.assertEqual(len(change.prechange_data['a_terminations']), 1)
        self.assertEqual(len(change.prechange_data['b_terminations']), 1)
        self.assertEqual(change.postchange_data['label'], 'x')

    @tag('regression')  # Ref: #23617
    def test_termination_update_without_snapshot_records_prechange(self):
        cable = self._connect(self.interface1, self.interface2)
        old_b_termination = CableTermination.objects.get(cable=cable, cable_end=CableEndChoices.SIDE_B)

        request = self._request()
        with self.assertLogs('netbox.models.features', level='WARNING') as logs, event_tracking(request):
            cable = Cable.objects.get(pk=cable.pk)
            cable.label = 'x'
            cable.b_terminations = [self.interface3]
            cable.save()

        change = self._updates(cable).get(request_id=request.id)
        self.assertEqual(change.prechange_data['b_terminations'], [old_b_termination.pk])
        self.assertEqual(change.prechange_data['label'], '')
        self.assertNotEqual(change.postchange_data['b_terminations'], [old_b_termination.pk])
        self.assertEqual(change.postchange_data['label'], 'x')
        self.assertFalse(hasattr(cable, '_prechange_snapshot'))
        self.assertEqual(len(logs.records), 1)

    @tag('regression')  # Ref: netbox-branching#631
    def test_cable_deletion_records_disconnect(self):
        cable = self._connect(self.interface1, self.interface2)
        cable_pk = cable.pk

        with event_tracking(self._request()):
            Cable.objects.get(pk=cable_pk).delete()

        for interface in (self.interface1, self.interface2):
            # One update for the connect, one for the disconnect
            self.assertEqual(self._updates(interface).count(), 2, f'No disconnect recorded for {interface}')
            change = self._updates(interface).last()

            # The cable attributes are cleared in the database before this is recorded, so the pre-change
            # data is only correct if they were restored before the snapshot was taken
            self.assertEqual(change.prechange_data['cable'], cable_pk)
            self.assertIn(change.prechange_data['cable_end'], (CableEndChoices.SIDE_A, CableEndChoices.SIDE_B))

            self.assertIsNone(change.postchange_data['cable'])
            self.assertIsNone(change.postchange_data['cable_end'])
            # The originating path is deleted along with the Cable, outside the changelog
            self.assertIsNone(change.postchange_data['_path'])

            self.assertIsNone(Interface.objects.get(pk=interface.pk).cable_id)
        self.assertFalse(CablePath.objects.exists())

    def test_profiled_cable_deletion_records_connector_and_positions(self):
        cable = self._connect(self.interface1, self.rear_port, profile=CableProfileChoices.SINGLE_1C4P)
        cable_pk = cable.pk
        connector = Interface.objects.get(pk=self.interface1.pk).cable_connector
        positions = Interface.objects.get(pk=self.interface1.pk).cable_positions
        self.assertIsNotNone(connector)
        self.assertTrue(positions)

        with event_tracking(self._request()):
            Cable.objects.get(pk=cable_pk).delete()

        change = self._updates(self.interface1).last()
        self.assertEqual(change.prechange_data['cable_connector'], connector)
        self.assertEqual(change.prechange_data['cable_positions'], positions)
        self.assertIsNone(change.postchange_data['cable_connector'])
        self.assertIsNone(change.postchange_data['cable_positions'])

    def test_queryset_deletion_records_disconnect(self):
        # A queryset delete never calls Cable.delete(), so the tracking is done by CableQuerySet.delete()
        cable = self._connect(self.interface1, self.interface2)
        cable_pk = cable.pk

        with event_tracking(self._request()):
            Cable.objects.filter(pk=cable_pk).delete()

        change = self._updates(self.interface1).last()
        self.assertEqual(change.prechange_data['cable'], cable_pk)
        self.assertIsNone(change.postchange_data['cable'])

    def test_non_path_endpoint_termination(self):
        # A front port carries no _path of its own; the disconnect is recorded the same way
        cable = self._connect(self.interface1, self.front_port)
        cable_pk = cable.pk

        with event_tracking(self._request()):
            Cable.objects.get(pk=cable_pk).delete()

        change = self._updates(self.front_port).last()
        self.assertEqual(change.prechange_data['cable'], cable_pk)
        self.assertIsNone(change.postchange_data['cable'])
        self.assertIsNone(FrontPort.objects.get(pk=self.front_port.pk).cable_id)

    def test_termination_removal_records_disconnect(self):
        # Removing a termination from a Cable (rather than deleting the Cable) is recorded by
        # CableTermination.delete(); the disconnect must not be logged twice or logged as a no-op.
        cable = self._connect(self.interface1, self.interface2)
        cable_pk = cable.pk

        request = self._request()
        with event_tracking(request):
            cable = Cable.objects.get(pk=cable_pk)
            cable.snapshot()
            cable.b_terminations = [self.interface3]
            cable.save()

        changes = self._updates(self.interface2).filter(request_id=request.id)
        self.assertEqual(changes.count(), 1)
        self.assertEqual(changes[0].prechange_data['cable'], cable_pk)
        self.assertIsNone(changes[0].postchange_data['cable'])

    def test_terminating_object_deletion_records_no_update(self):
        # The cascade from deleting the terminating object itself reaches the same handler, but the object
        # is on its way out: it must be left alone rather than resurrected as an update.
        self._connect(self.interface1, self.interface2)

        request = self._request()
        with event_tracking(request):
            Interface.objects.get(pk=self.interface1.pk).delete()

        self.assertFalse(self._updates(self.interface1).filter(request_id=request.id).exists())


class InterfaceLAGAttributesTestCase(TestCase):

    @classmethod
    def setUpTestData(cls):
        site = Site.objects.create(name='Site 1', slug='site-1')
        manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1')
        devicetype = DeviceType.objects.create(manufacturer=manufacturer, model='Device Type 1', slug='device-type-1')
        role = DeviceRole.objects.create(name='Device Role 1', slug='device-role-1', color='ff0000')
        cls.device = Device.objects.create(device_type=devicetype, role=role, name='Device 1', site=site)

    def test_lag_attributes_on_lag_interface(self):
        interface = Interface(
            device=self.device,
            name='bond0',
            type=InterfaceTypeChoices.TYPE_LAG,
            lag_mode=InterfaceLAGModeChoices.MODE_LACP,
            lag_hash_policy=InterfaceLAGHashPolicyChoices.POLICY_LAYER3_4,
        )
        interface.full_clean()

    def test_lag_mode_on_non_lag_interface(self):
        interface = Interface(
            device=self.device,
            name='eth0',
            type=InterfaceTypeChoices.TYPE_1GE_FIXED,
            lag_mode=InterfaceLAGModeChoices.MODE_LACP,
        )
        with self.assertRaises(ValidationError) as cm:
            interface.full_clean()
        self.assertIn('lag_mode', cm.exception.message_dict)

    def test_lag_hash_policy_on_non_lag_interface(self):
        interface = Interface(
            device=self.device,
            name='eth0',
            type=InterfaceTypeChoices.TYPE_1GE_FIXED,
            lag_hash_policy=InterfaceLAGHashPolicyChoices.POLICY_LAYER2,
        )
        with self.assertRaises(ValidationError) as cm:
            interface.full_clean()
        self.assertIn('lag_hash_policy', cm.exception.message_dict)

    def test_lag_hash_policy_lag_mode(self):
        for lag_mode, valid in (
            (None, False),
            (InterfaceLAGModeChoices.MODE_LACP, True),
            (InterfaceLAGModeChoices.MODE_STATIC, True),
            (InterfaceLAGModeChoices.MODE_BALANCE_TLB, False),
            (InterfaceLAGModeChoices.MODE_ACTIVE_BACKUP, False),
            (InterfaceLAGModeChoices.MODE_BALANCE_RR, False),
            (InterfaceLAGModeChoices.MODE_BALANCE_ALB, False),
            (InterfaceLAGModeChoices.MODE_BROADCAST, False),
        ):
            with self.subTest(lag_mode=lag_mode):
                interface = Interface(
                    device=self.device,
                    name='bond0',
                    type=InterfaceTypeChoices.TYPE_LAG,
                    lag_mode=lag_mode,
                    lag_hash_policy=InterfaceLAGHashPolicyChoices.POLICY_LAYER3_4,
                )
                if valid:
                    interface.full_clean()
                else:
                    with self.assertRaises(ValidationError) as cm:
                        interface.full_clean()
                    self.assertIn('lag_hash_policy', cm.exception.message_dict)

    def test_stale_lag_attributes_cleared(self):
        interface = Interface.objects.create(
            device=self.device,
            name='bond0',
            type=InterfaceTypeChoices.TYPE_LAG,
            lag_mode=InterfaceLAGModeChoices.MODE_LACP,
            lag_hash_policy=InterfaceLAGHashPolicyChoices.POLICY_LAYER3_4,
        )

        # Changing the mode clears the hash policy
        interface.lag_mode = InterfaceLAGModeChoices.MODE_ACTIVE_BACKUP
        interface.full_clean()
        interface.save()
        interface.refresh_from_db()
        self.assertEqual(interface.lag_mode, InterfaceLAGModeChoices.MODE_ACTIVE_BACKUP)
        self.assertIsNone(interface.lag_hash_policy)

        # Changing the type clears the mode
        interface.type = InterfaceTypeChoices.TYPE_VIRTUAL
        interface.full_clean()
        interface.save()
        interface.refresh_from_db()
        self.assertIsNone(interface.lag_mode)

    def test_changed_lag_attributes_on_non_lag_interface(self):
        interface = Interface.objects.create(
            device=self.device,
            name='bond0',
            type=InterfaceTypeChoices.TYPE_LAG,
            lag_mode=InterfaceLAGModeChoices.MODE_LACP,
        )

        # A newly assigned value which doesn't apply is still rejected
        interface.type = InterfaceTypeChoices.TYPE_VIRTUAL
        interface.lag_mode = InterfaceLAGModeChoices.MODE_STATIC
        with self.assertRaises(ValidationError) as cm:
            interface.full_clean()
        self.assertIn('lag_mode', cm.exception.message_dict)


class VirtualDeviceContextTestCase(TestCase):

    @classmethod
    def setUpTestData(cls):

        site = Site.objects.create(name='Test Site 1', slug='test-site-1')
        manufacturer = Manufacturer.objects.create(name='Test Manufacturer 1', slug='test-manufacturer-1')
        devicetype = DeviceType.objects.create(
            manufacturer=manufacturer, model='Test Device Type 1', slug='test-device-type-1'
        )
        role = DeviceRole.objects.create(
            name='Test Device Role 1', slug='test-device-role-1', color='ff0000'
        )
        Device.objects.create(
            device_type=devicetype, role=role, name='TestDevice1', site=site
        )

    def test_vdc_and_interface_creation(self):
        device = Device.objects.first()

        vdc = VirtualDeviceContext(device=device, name="VDC 1", identifier=1, status='active')
        vdc.full_clean()
        vdc.save()

        interface = Interface(device=device, name='Eth1/1', type='10gbase-t')
        interface.full_clean()
        interface.save()

        interface.vdcs.set([vdc])

    def test_vdc_duplicate_name(self):
        device = Device.objects.first()

        vdc1 = VirtualDeviceContext(device=device, name="VDC 1", identifier=1, status='active')
        vdc1.full_clean()
        vdc1.save()

        vdc2 = VirtualDeviceContext(device=device, name="VDC 1", identifier=2, status='active')
        with self.assertRaises(ValidationError):
            vdc2.full_clean()

    def test_vdc_duplicate_identifier(self):
        device = Device.objects.first()

        vdc1 = VirtualDeviceContext(device=device, name="VDC 1", identifier=1, status='active')
        vdc1.full_clean()
        vdc1.save()

        vdc2 = VirtualDeviceContext(device=device, name="VDC 2", identifier=1, status='active')
        with self.assertRaises(ValidationError):
            vdc2.full_clean()

    @tag('regression')  # Ref: #23275
    def test_primary_ip_requires_device(self):
        """A primary IP on the device's interface is valid only while that device is assigned."""
        device = Device.objects.first()
        interface = Interface.objects.create(device=device, name='Eth1/1', type='10gbase-t')

        for family, address in ((4, '192.0.2.1/24'), (6, '2001:db8::1/64')):
            field = f'primary_ip{family}'
            ip = IPAddress.objects.create(address=address, assigned_object=interface)
            with self.subTest(family=family):
                VirtualDeviceContext(device=device, name='VDC 1', status='active', **{field: ip}).full_clean()

                vdc = VirtualDeviceContext(name='VDC 1', status='active', **{field: ip})
                with self.assertRaises(ValidationError) as cm:
                    vdc.full_clean()
                self.assertIn(field, cm.exception.message_dict)
                self.assertIn('must belong to an interface', str(cm.exception.message_dict[field]))

    @tag('regression')  # Ref: #23818
    def test_duplicate_name_pagination(self):
        """Virtual device contexts sharing a name are paginated once each, in name and then primary key order."""
        VirtualDeviceContext.objects.bulk_create(
            VirtualDeviceContext(name=f'VDC {i}', status='active') for _ in range(4) for i in range(3)
        )
        expected = [obj.pk for obj in sorted(VirtualDeviceContext.objects.all(), key=lambda obj: (obj.name, obj.pk))]

        queryset = VirtualDeviceContext.objects.values_list('pk', flat=True)
        paginated = [pk for offset in range(0, len(expected), 5) for pk in queryset[offset:offset + 5]]
        self.assertEqual(paginated, expected)
        self.assertTrue(queryset.totally_ordered)


class VirtualChassisTestCase(TestCase):

    @classmethod
    def setUpTestData(cls):
        site = Site.objects.create(name='Test Site 1', slug='test-site-1')
        manufacturer = Manufacturer.objects.create(name='Test Manufacturer 1', slug='test-manufacturer-1')
        devicetype = DeviceType.objects.create(
            manufacturer=manufacturer, model='Test Device Type 1', slug='test-device-type-1'
        )
        role = DeviceRole.objects.create(
            name='Test Device Role 1', slug='test-device-role-1', color='ff0000'
        )
        Device.objects.create(
            device_type=devicetype, role=role, name='TestDevice1', site=site
        )
        Device.objects.create(
            device_type=devicetype, role=role, name='TestDevice2', site=site
        )

    def test_virtualchassis_deletion_clears_vc_position(self):
        """
        Test that when a VirtualChassis is deleted, member devices have their
        vc_position and vc_priority fields set to None.
        """
        devices = Device.objects.all()
        device1 = devices[0]
        device2 = devices[1]

        # Create a VirtualChassis with two member devices
        vc = VirtualChassis.objects.create(name='Test VC', master=device1)

        device1.virtual_chassis = vc
        device1.vc_position = 1
        device1.vc_priority = 10
        device1.save()

        device2.virtual_chassis = vc
        device2.vc_position = 2
        device2.vc_priority = 20
        device2.save()

        # Verify devices are members of the VC with positions set
        device1.refresh_from_db()
        device2.refresh_from_db()
        self.assertEqual(device1.virtual_chassis, vc)
        self.assertEqual(device1.vc_position, 1)
        self.assertEqual(device1.vc_priority, 10)
        self.assertEqual(device2.virtual_chassis, vc)
        self.assertEqual(device2.vc_position, 2)
        self.assertEqual(device2.vc_priority, 20)

        # Delete the VirtualChassis
        vc.delete()

        # Verify devices have vc_position and vc_priority set to None
        device1.refresh_from_db()
        device2.refresh_from_db()
        self.assertIsNone(device1.virtual_chassis)
        self.assertIsNone(device1.vc_position)
        self.assertIsNone(device1.vc_priority)
        self.assertIsNone(device2.virtual_chassis)
        self.assertIsNone(device2.vc_position)
        self.assertIsNone(device2.vc_priority)

    @tag('regression')  # Ref: #22720
    def test_virtualchassis_deletion_blocked_by_cross_chassis_lag(self):
        """
        Deleting a VirtualChassis whose members form a cross-chassis LAG must
        raise ProtectedError exposing the blocking interfaces, leaving the VC
        and its member assignments unchanged.
        """
        device1 = Device.objects.get(name='TestDevice1')
        device2 = Device.objects.get(name='TestDevice2')

        vc = VirtualChassis.objects.create(name='Test VC', master=device1)

        device1.virtual_chassis = vc
        device1.vc_position = 1
        device1.vc_priority = 10
        device1.save()

        device2.virtual_chassis = vc
        device2.vc_position = 2
        device2.vc_priority = 20
        device2.save()

        lag = Interface.objects.create(device=device1, name='lag0', type=InterfaceTypeChoices.TYPE_LAG)
        member_interface = Interface(
            device=device2,
            name='eth0',
            type=InterfaceTypeChoices.TYPE_1GE_FIXED,
            lag=lag,
        )
        # A cross-chassis LAG member is valid while both devices share the VC
        member_interface.full_clean()
        member_interface.save()

        with self.assertRaises(ProtectedError) as cm:
            vc.delete()

        self.assertEqual(
            cm.exception.args[0],
            'Unable to delete virtual chassis Test VC. One or more member interfaces form a cross-chassis LAG.'
        )
        self.assertEqual(set(cm.exception.protected_objects), {member_interface})

        # The failed deletion must not clear the VC or its member assignments
        self.assertTrue(VirtualChassis.objects.filter(pk=vc.pk).exists())
        device1.refresh_from_db()
        device2.refresh_from_db()
        self.assertEqual(device1.virtual_chassis, vc)
        self.assertEqual(device1.vc_position, 1)
        self.assertEqual(device1.vc_priority, 10)
        self.assertEqual(device2.virtual_chassis, vc)
        self.assertEqual(device2.vc_position, 2)
        self.assertEqual(device2.vc_priority, 20)

    @tag('regression')  # Ref: #23212
    def test_member_removal_blocked_by_cross_chassis_lag(self):
        """
        Removing a device from a VirtualChassis must fail validation while any of its
        interfaces form a LAG with another member, from either side of the LAG.
        """
        device1 = Device.objects.get(name='TestDevice1')
        device2 = Device.objects.get(name='TestDevice2')

        vc = VirtualChassis.objects.create(name='Test VC', master=device1)
        Device.objects.filter(pk=device1.pk).update(virtual_chassis=vc, vc_position=1)
        Device.objects.filter(pk=device2.pk).update(virtual_chassis=vc, vc_position=2)
        device1.refresh_from_db()
        device2.refresh_from_db()

        lag = Interface.objects.create(device=device1, name='lag0', type=InterfaceTypeChoices.TYPE_LAG)
        Interface.objects.create(
            device=device2, name='eth0', type=InterfaceTypeChoices.TYPE_1GE_FIXED, lag=lag
        )

        # Both devices remain valid while in the same VC
        device1.full_clean()
        device2.full_clean()

        # Member interface side
        device2.virtual_chassis = None
        device2.vc_position = None
        with self.assertRaises(ValidationError) as cm:
            device2.full_clean()
        self.assertIn('eth0', str(cm.exception.error_dict['virtual_chassis']))

        # LAG interface side (refresh clears the cached vc_master_for so the master guard doesn't fire first)
        VirtualChassis.objects.filter(pk=vc.pk).update(master=device2)
        device1.refresh_from_db()
        device1.virtual_chassis = None
        device1.vc_position = None
        with self.assertRaises(ValidationError) as cm:
            device1.full_clean()
        self.assertIn('eth0', str(cm.exception.error_dict['virtual_chassis']))

    def test_member_removal_error_lists_at_most_five_interfaces(self):
        """
        The cross-chassis LAG error names at most five interfaces and summarizes the rest.
        """
        device1 = Device.objects.get(name='TestDevice1')
        device2 = Device.objects.get(name='TestDevice2')

        vc = VirtualChassis.objects.create(name='Test VC', master=device1)
        Device.objects.filter(pk=device1.pk).update(virtual_chassis=vc, vc_position=1)
        Device.objects.filter(pk=device2.pk).update(virtual_chassis=vc, vc_position=2)
        device2.refresh_from_db()

        lag = Interface.objects.create(device=device1, name='lag0', type=InterfaceTypeChoices.TYPE_LAG)
        Interface.objects.bulk_create([
            Interface(device=device2, name=f'eth{i}', type=InterfaceTypeChoices.TYPE_1GE_FIXED, lag=lag)
            for i in range(7)
        ])

        device2.virtual_chassis = None
        device2.vc_position = None
        with self.assertRaises(ValidationError) as cm:
            device2.full_clean()
        message = str(cm.exception.error_dict['virtual_chassis'])
        self.assertEqual(message.count('lag0'), 5)
        self.assertIn('(and 2 more)', message)

    def test_unrelated_edit_allowed_with_existing_cross_chassis_lag(self):
        """
        Pre-existing cross-chassis LAG data must not block edits that leave VC membership unchanged.
        """
        device1 = Device.objects.get(name='TestDevice1')
        device2 = Device.objects.get(name='TestDevice2')

        vc = VirtualChassis.objects.create(name='Test VC', master=device1)
        Device.objects.filter(pk=device1.pk).update(virtual_chassis=vc, vc_position=1)
        lag = Interface.objects.create(device=device1, name='lag0', type=InterfaceTypeChoices.TYPE_LAG)
        Interface.objects.create(
            device=device2, name='eth0', type=InterfaceTypeChoices.TYPE_1GE_FIXED, lag=lag
        )

        device1.refresh_from_db()
        device2.refresh_from_db()
        device1.description = 'changed'
        device1.full_clean()
        device2.description = 'changed'
        device2.full_clean()

    def test_member_removal_allowed_with_local_lag(self):
        """
        A device may leave a VirtualChassis when its LAG members are all local.
        """
        device1 = Device.objects.get(name='TestDevice1')
        device2 = Device.objects.get(name='TestDevice2')

        vc = VirtualChassis.objects.create(name='Test VC', master=device1)
        Device.objects.filter(pk=device1.pk).update(virtual_chassis=vc, vc_position=1)
        Device.objects.filter(pk=device2.pk).update(virtual_chassis=vc, vc_position=2)
        device2.refresh_from_db()

        lag = Interface.objects.create(device=device2, name='lag0', type=InterfaceTypeChoices.TYPE_LAG)
        Interface.objects.create(
            device=device2, name='eth0', type=InterfaceTypeChoices.TYPE_1GE_FIXED, lag=lag
        )

        device2.virtual_chassis = None
        device2.vc_position = None
        device2.full_clean()

    def test_virtualchassis_duplicate_vc_position(self):
        """
        Test that two devices cannot be assigned to the same vc_position
        within the same VirtualChassis.
        """
        devices = Device.objects.all()
        device1 = devices[0]
        device2 = devices[1]

        # Create a VirtualChassis
        vc = VirtualChassis.objects.create(name='Test VC')

        # Assign first device to vc_position 1
        device1.virtual_chassis = vc
        device1.vc_position = 1
        device1.full_clean()
        device1.save()

        # Try to assign second device to the same vc_position
        device2.virtual_chassis = vc
        device2.vc_position = 1
        with self.assertRaises(ValidationError):
            device2.full_clean()

    @tag('regression')  # Ref: #23818
    def test_duplicate_name_pagination(self):
        """
        Virtual chassis sharing a name are paginated once each, in name and then primary key order.
        """
        VirtualChassis.objects.bulk_create(
            VirtualChassis(name=f'Virtual Chassis {i}') for _ in range(4) for i in range(3)
        )
        expected = [obj.pk for obj in sorted(VirtualChassis.objects.all(), key=lambda obj: (obj.name, obj.pk))]

        queryset = VirtualChassis.objects.values_list('pk', flat=True)
        paginated = [pk for offset in range(0, len(expected), 5) for pk in queryset[offset:offset + 5]]
        self.assertEqual(paginated, expected)
        self.assertTrue(queryset.totally_ordered)


class VCPositionTokenTestCase(TestCase):

    @classmethod
    def setUpTestData(cls):
        Site.objects.create(name='Test Site 1', slug='test-site-1')
        manufacturer = Manufacturer.objects.create(name='Test Manufacturer 1', slug='test-manufacturer-1')
        DeviceType.objects.create(
            manufacturer=manufacturer, model='Test Device Type 1', slug='test-device-type-1'
        )
        ModuleType.objects.create(
            manufacturer=manufacturer, model='Test Module Type 1'
        )
        DeviceRole.objects.create(name='Test Role 1', slug='test-role-1')

    def test_vc_position_token_in_vc(self):
        site = Site.objects.first()
        device_type = DeviceType.objects.first()
        module_type = ModuleType.objects.first()
        device_role = DeviceRole.objects.first()

        InterfaceTemplate.objects.create(
            module_type=module_type,
            name='ge-{vc_position}/{module}/0',
            type='1000base-t',
        )
        vc = VirtualChassis.objects.create(name='Test VC 1')
        device = Device.objects.create(
            name='Device VC 1', device_type=device_type, role=device_role,
            site=site, virtual_chassis=vc, vc_position=8,
        )
        module_bay = ModuleBay.objects.create(device=device, name='Bay 1', position='1')
        Module.objects.create(device=device, module_bay=module_bay, module_type=module_type)

        interface = device.interfaces.get(name='ge-8/1/0')
        self.assertEqual(interface.name, 'ge-8/1/0')

    def test_vc_position_token_not_in_vc_default_fallback(self):
        site = Site.objects.first()
        device_type = DeviceType.objects.first()
        module_type = ModuleType.objects.first()
        device_role = DeviceRole.objects.first()

        InterfaceTemplate.objects.create(
            module_type=module_type,
            name='ge-{vc_position}/{module}/0',
            type='1000base-t',
        )
        device = Device.objects.create(
            name='Device NoVC 1', device_type=device_type, role=device_role,
            site=site,
        )
        module_bay = ModuleBay.objects.create(device=device, name='Bay 1', position='1')
        Module.objects.create(device=device, module_bay=module_bay, module_type=module_type)

        interface = device.interfaces.get(name='ge-0/1/0')
        self.assertEqual(interface.name, 'ge-0/1/0')

    def test_vc_position_token_explicit_fallback(self):
        site = Site.objects.first()
        device_type = DeviceType.objects.first()
        module_type = ModuleType.objects.first()
        device_role = DeviceRole.objects.first()

        InterfaceTemplate.objects.create(
            module_type=module_type,
            name='ge-{vc_position:18}/{module}/0',
            type='1000base-t',
        )
        device = Device.objects.create(
            name='Device NoVC 2', device_type=device_type, role=device_role,
            site=site,
        )
        module_bay = ModuleBay.objects.create(device=device, name='Bay 1', position='1')
        Module.objects.create(device=device, module_bay=module_bay, module_type=module_type)

        interface = device.interfaces.get(name='ge-18/1/0')
        self.assertEqual(interface.name, 'ge-18/1/0')

    def test_vc_position_token_explicit_fallback_ignored_when_in_vc(self):
        site = Site.objects.first()
        device_type = DeviceType.objects.first()
        module_type = ModuleType.objects.first()
        device_role = DeviceRole.objects.first()

        InterfaceTemplate.objects.create(
            module_type=module_type,
            name='ge-{vc_position:99}/{module}/0',
            type='1000base-t',
        )
        vc = VirtualChassis.objects.create(name='Test VC 2')
        device = Device.objects.create(
            name='Device VC 2', device_type=device_type, role=device_role,
            site=site, virtual_chassis=vc, vc_position=2,
        )
        module_bay = ModuleBay.objects.create(device=device, name='Bay 1', position='1')
        Module.objects.create(device=device, module_bay=module_bay, module_type=module_type)

        interface = device.interfaces.get(name='ge-2/1/0')
        self.assertEqual(interface.name, 'ge-2/1/0')

    def test_vc_position_token_device_type_template(self):
        site = Site.objects.first()
        device_type = DeviceType.objects.first()
        device_role = DeviceRole.objects.first()

        InterfaceTemplate.objects.create(
            device_type=device_type,
            name='ge-{vc_position:0}/0/0',
            type='1000base-t',
        )
        vc = VirtualChassis.objects.create(name='Test VC 3')
        device = Device.objects.create(
            name='Device VC 3', device_type=device_type, role=device_role,
            site=site, virtual_chassis=vc, vc_position=3,
        )

        interface = device.interfaces.get(name='ge-3/0/0')
        self.assertEqual(interface.name, 'ge-3/0/0')

    def test_vc_position_token_device_type_template_not_in_vc(self):
        site = Site.objects.first()
        device_type = DeviceType.objects.first()
        device_role = DeviceRole.objects.first()

        InterfaceTemplate.objects.create(
            device_type=device_type,
            name='ge-{vc_position:0}/0/0',
            type='1000base-t',
        )
        device = Device.objects.create(
            name='Device NoVC 3', device_type=device_type, role=device_role,
            site=site,
        )

        interface = device.interfaces.get(name='ge-0/0/0')
        self.assertEqual(interface.name, 'ge-0/0/0')

    def test_vc_position_token_label_resolution(self):
        site = Site.objects.first()
        device_type = DeviceType.objects.first()
        module_type = ModuleType.objects.first()
        device_role = DeviceRole.objects.first()

        InterfaceTemplate.objects.create(
            module_type=module_type,
            name='ge-{vc_position}/{module}/0',
            label='Member {vc_position:0} / Slot {module}',
            type='1000base-t',
        )
        vc = VirtualChassis.objects.create(name='Test VC 4')
        device = Device.objects.create(
            name='Device VC 4', device_type=device_type, role=device_role,
            site=site, virtual_chassis=vc, vc_position=2,
        )
        module_bay = ModuleBay.objects.create(device=device, name='Bay 1', position='1')
        Module.objects.create(device=device, module_bay=module_bay, module_type=module_type)

        interface = device.interfaces.get(name='ge-2/1/0')
        self.assertEqual(interface.label, 'Member 2 / Slot 1')

    @tag('regression')  # Ref: #22707
    def test_vc_position_token_interface_bridge_device_type_template(self):
        site = Site.objects.first()
        device_type = DeviceType.objects.first()
        device_role = DeviceRole.objects.first()

        bridge_template = InterfaceTemplate.objects.create(
            device_type=device_type,
            name='br-{vc_position}',
            type='bridge',
        )
        InterfaceTemplate.objects.create(
            device_type=device_type,
            name='ge-{vc_position}/0/1',
            type='1000base-t',
            bridge=bridge_template,
        )
        vc = VirtualChassis.objects.create(name='Test VC 5')
        device = Device.objects.create(
            name='Device VC 5', device_type=device_type, role=device_role,
            site=site, virtual_chassis=vc, vc_position=5,
        )

        interface = device.interfaces.get(name='ge-5/0/1')
        self.assertEqual(interface.bridge, device.interfaces.get(name='br-5'))

    @tag('regression')  # Ref: #22707
    def test_vc_position_token_port_mapping_device_type_template(self):
        site = Site.objects.first()
        device_type = DeviceType.objects.first()
        device_role = DeviceRole.objects.first()

        rear_port_template = RearPortTemplate.objects.create(
            device_type=device_type,
            name='rp-{vc_position}/1',
            type=PortTypeChoices.TYPE_LC,
            positions=1,
        )
        front_port_template = FrontPortTemplate.objects.create(
            device_type=device_type,
            name='fp-{vc_position}/1',
            type=PortTypeChoices.TYPE_LC,
            positions=1,
        )
        PortTemplateMapping.objects.create(
            device_type=device_type,
            front_port=front_port_template,
            front_port_position=1,
            rear_port=rear_port_template,
            rear_port_position=1,
        )
        vc = VirtualChassis.objects.create(name='Test VC 6')
        device = Device.objects.create(
            name='Device VC 6', device_type=device_type, role=device_role,
            site=site, virtual_chassis=vc, vc_position=6,
        )

        front_port = FrontPort.objects.get(device=device, name='fp-6/1')
        rear_port = RearPort.objects.get(device=device, name='rp-6/1')
        mapping = PortMapping.objects.get(device=device, front_port=front_port)
        self.assertEqual(mapping.rear_port, rear_port)
        self.assertEqual(mapping.front_port_position, 1)
        self.assertEqual(mapping.rear_port_position, 1)

    @tag('regression')  # Ref: #23493
    def test_vc_position_token_inventory_item_component_device_type_template(self):
        site = Site.objects.first()
        device_type = DeviceType.objects.first()
        device_role = DeviceRole.objects.first()

        interface_template = InterfaceTemplate.objects.create(
            device_type=device_type,
            name='eth{vc_position}',
            type='1000base-t',
        )
        InventoryItemTemplate.objects.create(
            device_type=device_type,
            name='NIC',
            component=interface_template,
        )
        vc = VirtualChassis.objects.create(name='Test VC 7')
        device = Device.objects.create(
            name='Device VC 7', device_type=device_type, role=device_role,
            site=site, virtual_chassis=vc, vc_position=7,
        )

        inventory_item = device.inventoryitems.get(name='NIC')
        self.assertEqual(inventory_item.component, device.interfaces.get(name='eth7'))

    @tag('regression')  # Ref: #23747
    def test_vc_position_token_interface_parent_device_type_template(self):
        site = Site.objects.first()
        device_type = DeviceType.objects.first()
        device_role = DeviceRole.objects.first()

        parent_template = InterfaceTemplate.objects.create(
            device_type=device_type,
            name='eth{vc_position}',
            type='1000base-t',
        )
        InterfaceTemplate.objects.create(
            device_type=device_type,
            name='eth{vc_position}.100',
            type='virtual',
            parent=parent_template,
        )
        vc = VirtualChassis.objects.create(name='Test VC 8')
        device = Device.objects.create(
            name='Device VC 8', device_type=device_type, role=device_role,
            site=site, virtual_chassis=vc, vc_position=8,
        )

        interface = device.interfaces.get(name='eth8.100')
        self.assertEqual(interface.parent, device.interfaces.get(name='eth8'))


class SiteSignalTestCase(TestCase):

    @tag('regression')
    def test_edit_site_with_prefix_no_vrf(self):
        site = Site.objects.create(name='Test Site', slug='test-site')
        Prefix.objects.create(prefix='192.0.2.0/24', scope=site, vrf=None)

        # Regression test for #21045: should not raise ValueError
        site.save()


class ComponentTypeImageTestCase(TestCase):

    def test_get_type_image(self):
        for model, choices, value in (
            (ConsolePort, ConsolePortTypeChoices, ConsolePortTypeChoices.TYPE_DE9),
            (ConsoleServerPort, ConsolePortTypeChoices, ConsolePortTypeChoices.TYPE_RJ45),
            (FrontPort, PortTypeChoices, PortTypeChoices.TYPE_8P8C),
            (RearPort, PortTypeChoices, PortTypeChoices.TYPE_LC),
            (PowerPort, PowerPortTypeChoices, PowerPortTypeChoices.TYPE_IEC_C14),
            (PowerOutlet, PowerOutletTypeChoices, PowerOutletTypeChoices.TYPE_IEC_C13),
        ):
            with self.subTest(model=model.__name__):
                self.assertEqual(model(type=value).get_type_image(), choices.images[value])
                self.assertIsNone(model(type=choices.TYPE_OTHER).get_type_image())
                self.assertIsNone(model(type=None).get_type_image())


class PowerPortDrawTestCase(TestCase):
    """
    Tests for PowerPort.get_power_draw() power aggregation logic.
    """

    @classmethod
    def setUpTestData(cls):
        cls.site = Site.objects.create(name='Test Site', slug='test-site')
        manufacturer = Manufacturer.objects.create(name='Generic', slug='generic')
        device_type = DeviceType.objects.create(manufacturer=manufacturer, model='Test Device Type')
        role = DeviceRole.objects.create(name='Test Role', slug='test-role')
        cls.pdu = Device.objects.create(
            device_type=device_type, role=role, site=cls.site, name='pdu'
        )
        cls.server = Device.objects.create(
            device_type=device_type, role=role, site=cls.site, name='server'
        )

    def test_direct_draw_aggregation(self):
        """
        Sanity check: with one PowerOutlet chained directly to a downstream PSU PowerPort,
        the upstream PowerPort should reflect the PSU's allocated/maximum draw.

            [main] -- [outlet] --C-- [psu]
        """
        main = PowerPort.objects.create(device=self.pdu, name='main')
        outlet = PowerOutlet.objects.create(device=self.pdu, name='outlet', power_port=main)
        psu = PowerPort.objects.create(
            device=self.server, name='psu', allocated_draw=200, maximum_draw=400
        )
        Cable(a_terminations=[outlet], b_terminations=[psu]).save()

        draw = main.get_power_draw()
        self.assertEqual(draw['allocated'], 200)
        self.assertEqual(draw['maximum'], 400)

    @tag('regression')
    def test_recursive_draw_through_intermediate_powerport(self):
        """
        Regression test for #21949: A PDU modeled with internal fuses (intermediate PowerPorts in
        auto mode) should still aggregate downstream PSU draw up to the main PowerPort.

            [main] -- [feedback] --C-- [fuse] -- [outlet] --C-- [psu]

        Both `main` and `fuse` are in auto mode (no allocated_draw/maximum_draw set). The draw
        reported by `psu` must propagate through `fuse` and be reflected at `main`.
        """
        main = PowerPort.objects.create(device=self.pdu, name='main')
        feedback = PowerOutlet.objects.create(device=self.pdu, name='feedback', power_port=main)
        fuse = PowerPort.objects.create(device=self.pdu, name='fuse')
        outlet = PowerOutlet.objects.create(device=self.pdu, name='outlet', power_port=fuse)
        psu = PowerPort.objects.create(
            device=self.server, name='psu', allocated_draw=150, maximum_draw=300
        )
        Cable(a_terminations=[feedback], b_terminations=[fuse]).save()
        Cable(a_terminations=[outlet], b_terminations=[psu]).save()

        fuse_draw = fuse.get_power_draw()
        self.assertEqual(fuse_draw['allocated'], 150)
        self.assertEqual(fuse_draw['maximum'], 300)

        main_draw = main.get_power_draw()
        self.assertEqual(main_draw['allocated'], 150)
        self.assertEqual(main_draw['maximum'], 300)

    def test_intermediate_manual_override_stops_recursion(self):
        """
        When an intermediate PowerPort has an explicit allocated_draw/maximum_draw, recursion should
        stop there and the administratively defined values should be used.
        """
        main = PowerPort.objects.create(device=self.pdu, name='main')
        feedback = PowerOutlet.objects.create(device=self.pdu, name='feedback', power_port=main)
        fuse = PowerPort.objects.create(
            device=self.pdu, name='fuse', allocated_draw=500, maximum_draw=1000
        )
        outlet = PowerOutlet.objects.create(device=self.pdu, name='outlet', power_port=fuse)
        psu = PowerPort.objects.create(
            device=self.server, name='psu', allocated_draw=150, maximum_draw=300
        )
        Cable(a_terminations=[feedback], b_terminations=[fuse]).save()
        Cable(a_terminations=[outlet], b_terminations=[psu]).save()

        main_draw = main.get_power_draw()
        self.assertEqual(main_draw['allocated'], 500)
        self.assertEqual(main_draw['maximum'], 1000)

    def _connect_three_phase_feed(self, powerport):
        """
        Helper: attach `powerport` via cable to a newly-created three-phase PowerFeed.
        """
        power_panel = PowerPanel.objects.create(site=self.site, name='Panel')
        power_feed = PowerFeed.objects.create(
            power_panel=power_panel,
            name='Feed',
            phase=PowerFeedPhaseChoices.PHASE_3PHASE,
        )
        Cable(a_terminations=[powerport], b_terminations=[power_feed]).save()

    @tag('regression')
    def test_three_phase_per_leg_aggregation(self):
        """
        Regression test: per-leg totals for a main PowerPort connected to a three-phase PowerFeed
        must be populated even when the full aggregation runs first. Previously, a shared visited
        set caused downstream ports to be skipped during the per-leg passes, zeroing the legs.

            [main] --C-- [3-phase PowerFeed]
              ├── [outlet_A] (leg A) --C-- [portA] (allocated=100, maximum=200)
              ├── [outlet_B] (leg B) --C-- [portB] (allocated=200, maximum=400)
              └── [outlet_C] (leg C) --C-- [portC] (allocated=300, maximum=600)
        """
        main = PowerPort.objects.create(device=self.pdu, name='main')
        self._connect_three_phase_feed(main)

        leg_specs = [
            (PowerOutletFeedLegChoices.FEED_LEG_A, 100, 200),
            (PowerOutletFeedLegChoices.FEED_LEG_B, 200, 400),
            (PowerOutletFeedLegChoices.FEED_LEG_C, 300, 600),
        ]
        for leg, allocated, maximum in leg_specs:
            outlet = PowerOutlet.objects.create(
                device=self.pdu, name=f'outlet_{leg}', power_port=main, feed_leg=leg
            )
            port = PowerPort.objects.create(
                device=self.server, name=f'psu_{leg}',
                allocated_draw=allocated, maximum_draw=maximum,
            )
            Cable(a_terminations=[outlet], b_terminations=[port]).save()

        # Re-fetch to clear cached_property values populated before cable creation
        main = PowerPort.objects.get(pk=main.pk)
        draw = main.get_power_draw()
        self.assertEqual(draw['allocated'], 600)
        self.assertEqual(draw['maximum'], 1200)
        legs_by_name = {leg['name']: leg for leg in draw['legs']}
        self.assertEqual(legs_by_name['A']['allocated'], 100)
        self.assertEqual(legs_by_name['A']['maximum'], 200)
        self.assertEqual(legs_by_name['B']['allocated'], 200)
        self.assertEqual(legs_by_name['B']['maximum'], 400)
        self.assertEqual(legs_by_name['C']['allocated'], 300)
        self.assertEqual(legs_by_name['C']['maximum'], 600)

    @tag('regression')
    def test_three_phase_per_leg_recursive_aggregation(self):
        """
        Regression test for #21949 on three-phase feeds: per-leg totals must aggregate through
        intermediate auto-mode PowerPorts (the PDU-internal "fuse" pattern).

            [main] --C-- [3-phase PowerFeed]
              └── [feedback_A] (leg A) --C-- [fuse_A] (auto)
                                            └── [outlet_A] (leg A) --C-- [psu_A] (allocated=100)
        """
        main = PowerPort.objects.create(device=self.pdu, name='main')
        self._connect_three_phase_feed(main)

        feedback = PowerOutlet.objects.create(
            device=self.pdu, name='feedback_A', power_port=main,
            feed_leg=PowerOutletFeedLegChoices.FEED_LEG_A,
        )
        fuse = PowerPort.objects.create(device=self.pdu, name='fuse_A')
        outlet = PowerOutlet.objects.create(
            device=self.pdu, name='outlet_A', power_port=fuse,
            feed_leg=PowerOutletFeedLegChoices.FEED_LEG_A,
        )
        psu = PowerPort.objects.create(
            device=self.server, name='psu_A', allocated_draw=100, maximum_draw=200
        )
        Cable(a_terminations=[feedback], b_terminations=[fuse]).save()
        Cable(a_terminations=[outlet], b_terminations=[psu]).save()

        # Re-fetch to clear cached_property values populated before cable creation
        main = PowerPort.objects.get(pk=main.pk)
        draw = main.get_power_draw()
        self.assertEqual(draw['allocated'], 100)
        self.assertEqual(draw['maximum'], 200)
        legs_by_name = {leg['name']: leg for leg in draw['legs']}
        self.assertEqual(legs_by_name['A']['allocated'], 100)
        self.assertEqual(legs_by_name['A']['maximum'], 200)
        self.assertEqual(legs_by_name['B']['allocated'], 0)
        self.assertEqual(legs_by_name['C']['allocated'], 0)


class InventoryItemCycleTestCase(TestCase):
    """
    InventoryItem (ltree-backed, not the nested-group base) must reject assigning
    self or a descendant as parent — behavior django-mptt previously enforced via
    InvalidMove on save().
    """
    @classmethod
    def setUpTestData(cls):
        site = Site.objects.create(name='Site 1', slug='inv-site-1')
        manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='inv-mfr-1')
        device_type = DeviceType.objects.create(
            manufacturer=manufacturer, model='Device Type 1', slug='inv-dt-1'
        )
        role = DeviceRole.objects.create(name='Role 1', slug='inv-role-1')
        cls.device = Device.objects.create(
            name='Device 1', device_type=device_type, role=role, site=site
        )

    def test_cannot_assign_descendant_as_parent(self):
        a = InventoryItem.objects.create(device=self.device, name='A')
        b = InventoryItem.objects.create(device=self.device, name='B', parent=a)
        c = InventoryItem.objects.create(device=self.device, name='C', parent=b)
        a.parent = c
        with self.assertRaises(ValidationError):
            a.full_clean()
        # The save()-level guard also rejects the cycle when clean() is bypassed.
        with self.assertRaises(ValidationError):
            a.save()

    def test_cannot_assign_self_as_parent(self):
        a = InventoryItem.objects.create(device=self.device, name='A')
        a.parent = a
        with self.assertRaises(ValidationError):
            a.full_clean()


class InventoryItemTestCase(TestCase):

    @classmethod
    def setUpTestData(cls):
        site = Site.objects.create(name='Site 1', slug='site-1')
        manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1')
        device_type = DeviceType.objects.create(manufacturer=manufacturer, model='Device Type 1', slug='device-type-1')
        role = DeviceRole.objects.create(name='Role 1', slug='role-1')
        cls.device = Device.objects.create(name='Device 1', device_type=device_type, role=role, site=site)
        cls.other_device = Device.objects.create(name='Device 2', device_type=device_type, role=role, site=site)

    @tag('regression')  # Ref: #24025
    def test_parent_must_belong_to_device(self):
        """
        A new item is held to the same rule as an existing one, which can't be edited while its parent is on
        another device.
        """
        own_parent = InventoryItem.objects.create(device=self.device, name='Chassis')
        InventoryItem(device=self.device, name='Optic', parent=own_parent).full_clean()

        foreign_parent = InventoryItem.objects.create(device=self.other_device, name='Chassis')
        item = InventoryItem(device=self.device, name='Optic', parent=foreign_parent)
        with self.assertRaises(ValidationError) as cm:
            item.full_clean()
        self.assertEqual(
            cm.exception.message_dict['parent'], ['Parent inventory item does not belong to the same device.']
        )

        # A foreign component is reported along with a foreign parent
        foreign_interface = Interface.objects.create(
            device=self.other_device, name='eth0', type=InterfaceTypeChoices.TYPE_1GE_FIXED
        )
        item = InventoryItem(device=self.device, name='Optic', parent=foreign_parent, component=foreign_interface)
        with self.assertRaises(ValidationError) as cm:
            item.full_clean()
        self.assertEqual(set(cm.exception.message_dict), {'parent', 'device'})

        # Without a device, report only the missing field, not a mismatch
        for kwargs in ({'parent': foreign_parent}, {'component': foreign_interface}):
            with self.subTest(field=next(iter(kwargs))):
                item = InventoryItem(name='Optic', **kwargs)
                with self.assertRaises(ValidationError) as cm:
                    item.full_clean()
                self.assertEqual(set(cm.exception.error_dict), {'device'})
                self.assertEqual(cm.exception.error_dict['device'][0].code, 'null')

        # A parent that doesn't exist is reported as an invalid choice
        item = InventoryItem(device=self.device, name='Optic', parent_id=foreign_parent.pk + 1000)
        with self.assertRaises(ValidationError) as cm:
            item.full_clean()
        self.assertEqual(cm.exception.error_dict['parent'][0].code, 'invalid')

    def test_move_to_another_device(self):
        """
        Moving a saved item to another device reports a parent left behind and dependent children together, and
        keeps the item's component when the move is rejected. A valid move drops the component.
        """
        parent = InventoryItem.objects.create(device=self.device, name='Chassis')
        interface = Interface.objects.create(device=self.device, name='eth0', type=InterfaceTypeChoices.TYPE_1GE_FIXED)
        item = InventoryItem.objects.create(device=self.device, name='Module', parent=parent, component=interface)
        InventoryItem.objects.create(device=self.device, name='Optic', parent=item)

        item.device = self.other_device
        with self.assertRaises(ValidationError) as cm:
            item.full_clean()
        self.assertEqual(set(cm.exception.message_dict), {'parent', NON_FIELD_ERRORS})
        self.assertEqual(
            cm.exception.message_dict[NON_FIELD_ERRORS], ['Cannot move an inventory item with dependent children']
        )
        self.assertEqual(item.component, interface)

        # Without a parent or children, the move is valid and the component is removed
        loose_item = InventoryItem.objects.create(device=self.device, name='Fan', component=interface)
        loose_item.device = self.other_device
        loose_item.full_clean()
        self.assertIsNone(loose_item.component)


class InventoryItemTemplateTestCase(TestCase):

    @tag('regression')  # Ref: #23818
    def test_duplicate_name_pagination(self):
        """
        Root inventory item templates sharing a name are paginated once each, in name and then primary key order.
        """
        manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1')
        device_type = DeviceType.objects.create(manufacturer=manufacturer, model='Device Type 1', slug='device-type-1')
        InventoryItemTemplate.objects.bulk_create(
            InventoryItemTemplate(device_type=device_type, name=f'Inventory Item {i}')
            for _ in range(4) for i in range(3)
        )
        expected = [obj.pk for obj in sorted(InventoryItemTemplate.objects.all(), key=lambda obj: (obj.name, obj.pk))]

        queryset = InventoryItemTemplate.objects.values_list('pk', flat=True)
        paginated = [pk for offset in range(0, len(expected), 5) for pk in queryset[offset:offset + 5]]
        self.assertEqual(paginated, expected)
        self.assertTrue(queryset.totally_ordered)

    @tag('regression')  # Ref: #23748
    def test_component_must_belong_to_device_type(self):
        """
        A component template on another device type would make creating any device of this type fail.
        """
        manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1')
        device_type = DeviceType.objects.create(manufacturer=manufacturer, model='Device Type 1', slug='device-type-1')
        other_device_type = DeviceType.objects.create(
            manufacturer=manufacturer, model='Device Type 2', slug='device-type-2'
        )
        module_type = ModuleType.objects.create(manufacturer=manufacturer, model='Module Type 1')

        own_interface = InterfaceTemplate.objects.create(
            device_type=device_type, name='eth0', type=InterfaceTypeChoices.TYPE_1GE_FIXED
        )
        InventoryItemTemplate(device_type=device_type, name='Optic', component=own_interface).full_clean()

        other_device_type_interface = InterfaceTemplate.objects.create(
            device_type=other_device_type, name='eth1', type=InterfaceTypeChoices.TYPE_1GE_FIXED
        )
        module_type_interface = InterfaceTemplate.objects.create(
            module_type=module_type, name='eth{module}', type=InterfaceTypeChoices.TYPE_1GE_FIXED
        )
        for interface, message in (
            (other_device_type_interface, 'Component template (eth1) must belong to the same device type.'),
            (module_type_interface, 'Component template (eth{module}) must belong to the same device type.'),
        ):
            with self.subTest(interface=interface):
                template = InventoryItemTemplate(device_type=device_type, name='Optic', component=interface)
                with self.assertRaises(ValidationError) as cm:
                    template.full_clean()
                self.assertEqual(cm.exception.message_dict[NON_FIELD_ERRORS], [message])

        # Without a device type, report only the missing field, not a mismatch
        template = InventoryItemTemplate(name='Optic', component=other_device_type_interface)
        with self.assertRaises(ValidationError) as cm:
            template.full_clean()
        self.assertEqual(cm.exception.error_dict['device_type'][0].code, 'null')
        self.assertNotIn(NON_FIELD_ERRORS, cm.exception.error_dict)

    @tag('regression')  # Ref: #23896
    def test_parent_must_belong_to_device_type(self):
        """
        A parent template on another device type would make creating any device of this type fail.
        """
        manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1')
        device_type = DeviceType.objects.create(manufacturer=manufacturer, model='Device Type 1', slug='device-type-1')
        other_device_type = DeviceType.objects.create(
            manufacturer=manufacturer, model='Device Type 2', slug='device-type-2'
        )
        own_parent = InventoryItemTemplate.objects.create(device_type=device_type, name='Chassis')
        InventoryItemTemplate(device_type=device_type, name='Optic', parent=own_parent).full_clean()

        foreign_parent = InventoryItemTemplate.objects.create(device_type=other_device_type, name='Chassis')
        template = InventoryItemTemplate(device_type=device_type, name='Optic', parent=foreign_parent)
        with self.assertRaises(ValidationError) as cm:
            template.full_clean()
        self.assertEqual(
            cm.exception.message_dict['parent'],
            ['The parent of inventory item template Optic (Chassis) must belong to the same device type.']
        )

        # Without a device type, report only the missing field, not a mismatch
        template = InventoryItemTemplate(name='Optic', parent=foreign_parent)
        with self.assertRaises(ValidationError) as cm:
            template.full_clean()
        self.assertEqual(cm.exception.error_dict['device_type'][0].code, 'null')
        self.assertNotIn('parent', cm.exception.error_dict)

        # A foreign component is reported along with a foreign parent
        interface = InterfaceTemplate.objects.create(
            device_type=other_device_type, name='eth0', type=InterfaceTypeChoices.TYPE_1GE_FIXED
        )
        template = InventoryItemTemplate(
            device_type=device_type, name='Optic', parent=foreign_parent, component=interface
        )
        with self.assertRaises(ValidationError) as cm:
            template.full_clean()
        self.assertEqual(set(cm.exception.message_dict), {'parent', NON_FIELD_ERRORS})

        # A parent that doesn't exist is reported as an invalid choice
        template = InventoryItemTemplate(device_type=device_type, name='Optic', parent_id=foreign_parent.pk + 1000)
        with self.assertRaises(ValidationError) as cm:
            template.full_clean()
        self.assertEqual(cm.exception.error_dict['parent'][0].code, 'invalid')


class InventoryItemTemplateCycleTestCase(TestCase):
    """InventoryItemTemplate must likewise reject self/descendant as parent."""

    @classmethod
    def setUpTestData(cls):
        manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='iit-mfr-1')
        cls.device_type = DeviceType.objects.create(
            manufacturer=manufacturer, model='Device Type 1', slug='iit-dt-1'
        )

    def test_cannot_assign_descendant_as_parent(self):
        a = InventoryItemTemplate.objects.create(device_type=self.device_type, name='A')
        b = InventoryItemTemplate.objects.create(device_type=self.device_type, name='B', parent=a)
        a.parent = b
        with self.assertRaises(ValidationError):
            a.full_clean()
        with self.assertRaises(ValidationError):
            a.save()

    def test_cannot_assign_self_as_parent(self):
        a = InventoryItemTemplate.objects.create(device_type=self.device_type, name='A')
        a.parent = a
        with self.assertRaises(ValidationError):
            a.full_clean()


class CoolingComponentTestCase(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.site = Site.objects.create(name='Site 1', slug='site-1')
        cls.manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1')
        cls.role = DeviceRole.objects.create(name='Device Role 1', slug='device-role-1')

    def test_cooling_method_inherited_from_device_type(self):
        """
        A new Device should inherit its cooling_method from the DeviceType when not explicitly set.
        """
        device_type = DeviceType.objects.create(
            manufacturer=self.manufacturer,
            model='Device Type 1',
            slug='device-type-1',
            cooling_method=CoolingMethodChoices.METHOD_LIQUID
        )
        device = Device.objects.create(
            site=self.site,
            device_type=device_type,
            role=self.role,
            name='Device 1'
        )
        self.assertEqual(device.cooling_method, CoolingMethodChoices.METHOD_LIQUID)

    def test_cooling_method_not_overridden_when_set(self):
        """
        A new Device with an explicitly-set cooling_method should not be overridden by the DeviceType.
        """
        device_type = DeviceType.objects.create(
            manufacturer=self.manufacturer,
            model='Device Type 2',
            slug='device-type-2',
            cooling_method=CoolingMethodChoices.METHOD_LIQUID
        )
        device = Device.objects.create(
            site=self.site,
            device_type=device_type,
            role=self.role,
            name='Device 2',
            cooling_method=CoolingMethodChoices.METHOD_AIR
        )
        self.assertEqual(device.cooling_method, CoolingMethodChoices.METHOD_AIR)

    def test_device_creation_instantiates_cooling_components(self):
        """
        Creating a Device from a DeviceType with cooling component templates should auto-instantiate
        matching CoolingIntake and CoolingOutflow components.
        """
        device_type = DeviceType.objects.create(
            manufacturer=self.manufacturer,
            model='Device Type 3',
            slug='device-type-3'
        )

        cooling_intake_template = CoolingIntakeTemplate.objects.create(
            device_type=device_type,
            name='Cooling Port 1',
            type=CoolingConnectorTypeChoices.TYPE_UQD,
            diameter=Decimal('25'),
            diameter_unit=DiameterUnitChoices.UNIT_MILLIMETER,
            max_flow=100,
            max_flow_unit=FlowRateUnitChoices.UNIT_LITERS_PER_MINUTE
        )
        CoolingOutflowTemplate.objects.create(
            device_type=device_type,
            name='Cooling Outlet 1',
            type=CoolingConnectorTypeChoices.TYPE_UQD,
            diameter=Decimal('25'),
            diameter_unit=DiameterUnitChoices.UNIT_MILLIMETER
        )

        device = Device.objects.create(
            site=self.site,
            device_type=device_type,
            role=self.role,
            name='Device 3'
        )

        cooling_intake = CoolingIntake.objects.get(
            device=device,
            name='Cooling Port 1',
            type=CoolingConnectorTypeChoices.TYPE_UQD,
            diameter=Decimal('25'),
            diameter_unit=DiameterUnitChoices.UNIT_MILLIMETER,
            max_flow=100,
            max_flow_unit=FlowRateUnitChoices.UNIT_LITERS_PER_MINUTE
        )
        self.assertEqual(cooling_intake_template.max_flow, cooling_intake.max_flow)

        CoolingOutflow.objects.get(
            device=device,
            name='Cooling Outlet 1',
            type=CoolingConnectorTypeChoices.TYPE_UQD,
            diameter=Decimal('25'),
            diameter_unit=DiameterUnitChoices.UNIT_MILLIMETER
        )

    def test_cooling_choice_colors_resolve(self):
        """
        ChoiceFieldColumn and ChoiceAttr both render a badge color by calling get_FOO_color() on the
        instance, so every model exposing a colored cooling choice must implement the accessor.
        """
        for model in (Device, DeviceType, ModuleType):
            with self.subTest(model=model.__name__):
                instance = model(cooling_method=CoolingMethodChoices.METHOD_LIQUID)
                self.assertEqual(
                    instance.get_cooling_method_color(),
                    CoolingMethodChoices.colors[CoolingMethodChoices.METHOD_LIQUID]
                )
                # An unset value has no color, which the consumers fall back on
                self.assertIsNone(model().get_cooling_method_color())

        for model in (Rack, RackType):
            with self.subTest(model=model.__name__):
                instance = model(cooling_capability=RackCoolingCapabilityChoices.CAPABILITY_HYBRID)
                self.assertEqual(
                    instance.get_cooling_capability_color(),
                    RackCoolingCapabilityChoices.colors[RackCoolingCapabilityChoices.CAPABILITY_HYBRID]
                )
                self.assertIsNone(model().get_cooling_capability_color())

    def test_measurements_below_minimum_rejected(self):
        """
        A populated diameter or flow rate must be positive and non-zero: anything below the smallest storable
        value (0.01) should raise a ValidationError (via MinValueValidator) rather than a raw ValueError from
        the unit conversion in save().
        """
        device_type = DeviceType.objects.create(
            manufacturer=self.manufacturer, model='Device Type 8', slug='device-type-8'
        )
        device = Device.objects.create(
            site=self.site, device_type=device_type, role=self.role, name='Device F'
        )
        cooling_source = CoolingSource.objects.create(
            site=self.site, name='Cooling Source F', type=CoolingSourceTypeChoices.TYPE_CHILLER
        )

        for value in (Decimal('-5'), Decimal('0')):
            with self.subTest(diameter=value):
                cooling_intake = CoolingIntake(
                    device=device,
                    name='Cooling Port 1',
                    diameter=value,
                    diameter_unit=DiameterUnitChoices.UNIT_MILLIMETER,
                )
                with self.assertRaises(ValidationError):
                    cooling_intake.full_clean()

            with self.subTest(max_flow=value):
                cooling_intake = CoolingIntake(
                    device=device,
                    name='Cooling Port 1',
                    max_flow=value,
                    max_flow_unit=FlowRateUnitChoices.UNIT_LITERS_PER_MINUTE,
                )
                with self.assertRaises(ValidationError):
                    cooling_intake.full_clean()

            with self.subTest(feed_max_flow=value):
                cooling_feed = CoolingFeed(
                    cooling_source=cooling_source,
                    name='Cooling Feed F',
                    max_flow=value,
                    max_flow_unit=FlowRateUnitChoices.UNIT_LITERS_PER_MINUTE,
                )
                with self.assertRaises(ValidationError):
                    cooling_feed.full_clean()

        # The minimum itself is permitted
        CoolingIntake(
            device=device,
            name='Cooling Port 1',
            diameter=Decimal('0.01'),
            diameter_unit=DiameterUnitChoices.UNIT_MILLIMETER,
            max_flow=Decimal('0.01'),
            max_flow_unit=FlowRateUnitChoices.UNIT_LITERS_PER_MINUTE,
        ).full_clean()

        # Sub-unit values are permitted: fractional-inch fittings (e.g. 1/2" NPT) and cold plates rated below
        # one gallon per minute are both commonplace.
        CoolingIntake(
            device=device,
            name='Cooling Port 1',
            diameter=Decimal('0.5'),
            diameter_unit=DiameterUnitChoices.UNIT_INCH,
            max_flow=Decimal('0.75'),
            max_flow_unit=FlowRateUnitChoices.UNIT_GALLONS_PER_MINUTE,
        ).full_clean()

        CoolingFeed(
            cooling_source=cooling_source,
            name='Cooling Feed F',
            max_flow=Decimal('0.5'),
            max_flow_unit=FlowRateUnitChoices.UNIT_GALLONS_PER_MINUTE,
        ).full_clean()

    def test_parent_intake_resolved_on_device_instantiation(self):
        """
        A CoolingOutflowTemplate with a parent CoolingIntakeTemplate should resolve to the newly created
        CoolingIntake on the same device. This depends on intakes being instantiated before outflows.
        """
        device_type = DeviceType.objects.create(
            manufacturer=self.manufacturer, model='Device Type 12', slug='device-type-12'
        )
        cooling_intake_template = CoolingIntakeTemplate.objects.create(
            device_type=device_type, name='Cooling Port 1'
        )
        CoolingOutflowTemplate.objects.create(
            device_type=device_type, name='Cooling Outlet 1', cooling_intake=cooling_intake_template
        )
        # A second outflow with no parent must remain unassigned
        CoolingOutflowTemplate.objects.create(device_type=device_type, name='Cooling Outlet 2')

        device = Device.objects.create(
            site=self.site, device_type=device_type, role=self.role, name='Device J'
        )

        cooling_intake = CoolingIntake.objects.get(device=device, name='Cooling Port 1')
        self.assertEqual(
            CoolingOutflow.objects.get(device=device, name='Cooling Outlet 1').cooling_intake,
            cooling_intake
        )
        self.assertIsNone(CoolingOutflow.objects.get(device=device, name='Cooling Outlet 2').cooling_intake)

    def test_parent_intake_resolved_on_module_instantiation(self):
        """
        The parent intake of a CoolingOutflowTemplate should likewise resolve when the components are
        instantiated for a Module rather than a Device.
        """
        device_type = DeviceType.objects.create(
            manufacturer=self.manufacturer, model='Device Type 13', slug='device-type-13'
        )
        device = Device.objects.create(
            site=self.site, device_type=device_type, role=self.role, name='Device K'
        )
        module_bay = ModuleBay.objects.create(device=device, name='Module Bay 1')

        module_type = ModuleType.objects.create(manufacturer=self.manufacturer, model='Module Type 1')
        cooling_intake_template = CoolingIntakeTemplate.objects.create(
            module_type=module_type, name='Cooling Port 1'
        )
        CoolingOutflowTemplate.objects.create(
            module_type=module_type, name='Cooling Outlet 1', cooling_intake=cooling_intake_template
        )

        module = Module.objects.create(device=device, module_bay=module_bay, module_type=module_type)

        cooling_intake = CoolingIntake.objects.get(module=module, name='Cooling Port 1')
        cooling_outflow = CoolingOutflow.objects.get(module=module, name='Cooling Outlet 1')
        self.assertEqual(cooling_outflow.cooling_intake, cooling_intake)
        self.assertEqual(cooling_outflow.device, device)

    def test_measurements_normalized_on_save(self):
        """
        Saving a component should populate the normalized _abs_* columns, converting from the selected
        unit to the canonical unit (millimeters for diameter, liters per minute for flow).
        """
        device_type = DeviceType.objects.create(
            manufacturer=self.manufacturer, model='Device Type 9', slug='device-type-9'
        )
        device = Device.objects.create(
            site=self.site, device_type=device_type, role=self.role, name='Device G'
        )
        cooling_intake = CoolingIntake.objects.create(
            device=device,
            name='Cooling Port 1',
            diameter=Decimal('1'),
            diameter_unit=DiameterUnitChoices.UNIT_INCH,
            max_flow=Decimal('10'),
            max_flow_unit=FlowRateUnitChoices.UNIT_GALLONS_PER_MINUTE,
        )
        cooling_intake.refresh_from_db()
        self.assertEqual(cooling_intake._abs_diameter, Decimal('25.4'))
        self.assertEqual(cooling_intake._abs_max_flow, Decimal('37.8541'))
        # The public aliases used by templates should mirror the underscore-prefixed columns
        self.assertEqual(cooling_intake.abs_diameter, cooling_intake._abs_diameter)
        self.assertEqual(cooling_intake.abs_max_flow, cooling_intake._abs_max_flow)

        # Clearing a value should null both its unit and its normalized column
        cooling_intake.diameter = None
        cooling_intake.max_flow = None
        cooling_intake.save()
        cooling_intake.refresh_from_db()
        self.assertIsNone(cooling_intake.diameter_unit)
        self.assertIsNone(cooling_intake._abs_diameter)
        self.assertIsNone(cooling_intake.max_flow_unit)
        self.assertIsNone(cooling_intake._abs_max_flow)

    def test_measurements_normalized_on_component_instantiation(self):
        """
        Components instantiated from templates are written via bulk_create, which bypasses save(); the
        normalized _abs_* columns must still be populated.
        """
        device_type = DeviceType.objects.create(
            manufacturer=self.manufacturer, model='Device Type 10', slug='device-type-10'
        )
        CoolingIntakeTemplate.objects.create(
            device_type=device_type,
            name='Cooling Port 1',
            diameter=Decimal('1'),
            diameter_unit=DiameterUnitChoices.UNIT_INCH,
            max_flow=Decimal('6'),
            max_flow_unit=FlowRateUnitChoices.UNIT_CUBIC_METERS_PER_HOUR,
        )
        CoolingOutflowTemplate.objects.create(
            device_type=device_type,
            name='Cooling Outlet 1',
            diameter=Decimal('2.5'),
            diameter_unit=DiameterUnitChoices.UNIT_CENTIMETER,
        )

        device = Device.objects.create(
            site=self.site, device_type=device_type, role=self.role, name='Device H'
        )

        cooling_intake = CoolingIntake.objects.get(device=device, name='Cooling Port 1')
        self.assertEqual(cooling_intake._abs_diameter, Decimal('25.4'))
        self.assertEqual(cooling_intake._abs_max_flow, Decimal('100'))

        cooling_outflow = CoolingOutflow.objects.get(device=device, name='Cooling Outlet 1')
        self.assertEqual(cooling_outflow._abs_diameter, Decimal('25'))

    def test_measurement_unit_required(self):
        """
        Setting a measurement without its accompanying unit should raise a ValidationError.
        """
        device_type = DeviceType.objects.create(
            manufacturer=self.manufacturer, model='Device Type 11', slug='device-type-11'
        )
        device = Device.objects.create(
            site=self.site, device_type=device_type, role=self.role, name='Device I'
        )

        with self.assertRaises(ValidationError):
            CoolingIntake(device=device, name='Cooling Port 1', diameter=Decimal('25')).full_clean()

        with self.assertRaises(ValidationError):
            CoolingIntake(device=device, name='Cooling Port 2', max_flow=Decimal('100')).full_clean()

        with self.assertRaises(ValidationError):
            CoolingOutflow(device=device, name='Cooling Outlet 1', diameter=Decimal('25')).full_clean()

    def test_cooling_feed_flow_normalized(self):
        """
        CoolingFeed shares the flow-rate normalization applied to device components, and likewise requires
        a unit whenever a flow rate is set.
        """
        cooling_source = CoolingSource.objects.create(
            site=self.site,
            name='Cooling Source 1',
            type=CoolingSourceTypeChoices.TYPE_CHILLER,
        )
        cooling_feed = CoolingFeed.objects.create(
            cooling_source=cooling_source,
            name='Cooling Feed 1',
            max_flow=Decimal('6'),
            max_flow_unit=FlowRateUnitChoices.UNIT_CUBIC_METERS_PER_HOUR,
        )
        cooling_feed.refresh_from_db()
        self.assertEqual(cooling_feed._abs_max_flow, Decimal('100'))
        self.assertEqual(cooling_feed.abs_max_flow, cooling_feed._abs_max_flow)

        with self.assertRaises(ValidationError):
            CoolingFeed(
                cooling_source=cooling_source, name='Cooling Feed 2', max_flow=Decimal('100')
            ).full_clean()

    def test_cooling_outflow_clean_different_device(self):
        """
        CoolingOutflow.clean() should raise a ValidationError when its cooling_intake belongs to a
        different device.
        """
        device_type = DeviceType.objects.create(
            manufacturer=self.manufacturer,
            model='Device Type 4',
            slug='device-type-4'
        )
        device1 = Device.objects.create(
            site=self.site, device_type=device_type, role=self.role, name='Device A'
        )
        device2 = Device.objects.create(
            site=self.site, device_type=device_type, role=self.role, name='Device B'
        )

        cooling_intake = CoolingIntake.objects.create(device=device1, name='Cooling Port 1')
        cooling_outflow = CoolingOutflow(device=device2, name='Cooling Outlet 1', cooling_intake=cooling_intake)

        with self.assertRaises(ValidationError):
            cooling_outflow.full_clean()

    def test_cooling_source_location_site_mismatch(self):
        """
        CoolingSource.clean() should raise a ValidationError when its location belongs to a different site.
        """
        site2 = Site.objects.create(name='Site 2', slug='site-2')
        location = Location.objects.create(name='Location 1', slug='location-1', site=site2)
        cooling_source = CoolingSource(
            site=self.site,
            location=location,
            name='Cooling Source 1',
            type=CoolingSourceTypeChoices.TYPE_CHILLER,
            status=CoolingSourceStatusChoices.STATUS_ACTIVE,
        )
        with self.assertRaises(ValidationError):
            cooling_source.full_clean()

    def test_cooling_feed_rack_site_mismatch(self):
        """
        CoolingFeed.clean() should raise a ValidationError when its rack is in a different site than the
        cooling source.
        """
        site2 = Site.objects.create(name='Site 3', slug='site-3')
        cooling_source = CoolingSource.objects.create(
            site=self.site,
            name='Cooling Source 3',
            type=CoolingSourceTypeChoices.TYPE_CHILLER,
            status=CoolingSourceStatusChoices.STATUS_ACTIVE,
        )
        rack = Rack.objects.create(name='Rack 1', site=site2, status=RackStatusChoices.STATUS_ACTIVE)
        cooling_feed = CoolingFeed(
            cooling_source=cooling_source,
            rack=rack,
            name='Cooling Feed 1',
            status=CoolingFeedStatusChoices.STATUS_ACTIVE,
        )
        with self.assertRaises(ValidationError):
            cooling_feed.full_clean()

    def test_cooling_chain_valid(self):
        """
        A non-looping intake/outflow assignment should pass validation.
        """
        device_type = DeviceType.objects.create(
            manufacturer=self.manufacturer, model='Device Type 5', slug='device-type-5'
        )
        device = Device.objects.create(
            site=self.site, device_type=device_type, role=self.role, name='Device C'
        )
        cooling_outflow = CoolingOutflow.objects.create(device=device, name='Cooling Outlet 1')
        cooling_intake = CoolingIntake(device=device, name='Cooling Port 1', cooling_outflow=cooling_outflow)

        # Should not raise
        cooling_intake.full_clean()

    def test_cooling_intake_loop_rejected(self):
        """
        Closing the intake/outflow chain into a loop from the intake side should raise a ValidationError.
        """
        device_type = DeviceType.objects.create(
            manufacturer=self.manufacturer, model='Device Type 6', slug='device-type-6'
        )
        device = Device.objects.create(
            site=self.site, device_type=device_type, role=self.role, name='Device D'
        )
        cooling_intake = CoolingIntake.objects.create(device=device, name='Cooling Port 1')
        cooling_outflow = CoolingOutflow.objects.create(
            device=device, name='Cooling Outlet 1', cooling_intake=cooling_intake
        )

        # The outflow is fed by the intake; supplying that same intake from the outflow closes the loop
        cooling_intake.cooling_outflow = cooling_outflow
        with self.assertRaises(ValidationError):
            cooling_intake.full_clean()

    def test_cooling_outflow_loop_rejected(self):
        """
        Closing the intake/outflow chain into a loop from the outflow side should raise a ValidationError.
        """
        device_type = DeviceType.objects.create(
            manufacturer=self.manufacturer, model='Device Type 7', slug='device-type-7'
        )
        device = Device.objects.create(
            site=self.site, device_type=device_type, role=self.role, name='Device E'
        )
        cooling_outflow = CoolingOutflow.objects.create(device=device, name='Cooling Outlet 1')
        cooling_intake = CoolingIntake.objects.create(
            device=device, name='Cooling Port 1', cooling_outflow=cooling_outflow
        )

        # The intake is supplied by the outflow; feeding that same intake into the outflow closes the loop
        cooling_outflow.cooling_intake = cooling_intake
        with self.assertRaises(ValidationError):
            cooling_outflow.full_clean()

    def test_instantiate_clears_unit_without_value(self):
        """
        bulk_create() bypasses save(), so instantiate() must itself clear a unit whose value is unset.
        """
        device_type = DeviceType.objects.create(
            manufacturer=self.manufacturer, model='Device Type 8', slug='device-type-8'
        )
        intake_template = CoolingIntakeTemplate.objects.create(
            device_type=device_type,
            name='Cooling Port 1',
            diameter=Decimal('10'),
            diameter_unit=DiameterUnitChoices.UNIT_MILLIMETER,
            max_flow=Decimal('5'),
            max_flow_unit=FlowRateUnitChoices.UNIT_LITERS_PER_MINUTE,
        )
        outflow_template = CoolingOutflowTemplate.objects.create(
            device_type=device_type,
            name='Cooling Outlet 1',
            diameter=Decimal('10'),
            diameter_unit=DiameterUnitChoices.UNIT_MILLIMETER,
        )
        # Leave the units dangling without passing through save()
        CoolingIntakeTemplate.objects.filter(pk=intake_template.pk).update(diameter=None, max_flow=None)
        CoolingOutflowTemplate.objects.filter(pk=outflow_template.pk).update(diameter=None)

        device = Device.objects.create(
            site=self.site, device_type=device_type, role=self.role, name='Device F'
        )
        cooling_intake = CoolingIntake.objects.get(device=device, name='Cooling Port 1')
        self.assertIsNone(cooling_intake.diameter)
        self.assertIsNone(cooling_intake.diameter_unit)
        self.assertIsNone(cooling_intake.max_flow)
        self.assertIsNone(cooling_intake.max_flow_unit)
        cooling_outflow = CoolingOutflow.objects.get(device=device, name='Cooling Outlet 1')
        self.assertIsNone(cooling_outflow.diameter)
        self.assertIsNone(cooling_outflow.diameter_unit)

    def test_negative_measurements_rejected_by_database(self):
        """
        A negative diameter or max flow must not reach the database, even through a write which skips validation.
        """
        device_type = DeviceType.objects.create(
            manufacturer=self.manufacturer, model='Device Type 9', slug='device-type-9'
        )
        device = Device.objects.create(
            site=self.site, device_type=device_type, role=self.role, name='Device G'
        )
        writes = {
            CoolingIntakeTemplate: CoolingIntakeTemplate.objects.create(device_type=device_type, name='Intake 1'),
            CoolingOutflowTemplate: CoolingOutflowTemplate.objects.create(device_type=device_type, name='Outflow 1'),
            CoolingIntake: CoolingIntake.objects.create(device=device, name='Intake 1'),
            CoolingOutflow: CoolingOutflow.objects.create(device=device, name='Outflow 1'),
        }
        for model, instance in writes.items():
            with self.subTest(model=model.__name__, field='diameter'):
                with self.assertRaises(IntegrityError), transaction.atomic():
                    model.objects.filter(pk=instance.pk).update(
                        diameter=Decimal('-1'), diameter_unit=DiameterUnitChoices.UNIT_MILLIMETER
                    )
        for model in (CoolingIntakeTemplate, CoolingIntake):
            with self.subTest(model=model.__name__, field='max_flow'):
                with self.assertRaises(IntegrityError), transaction.atomic():
                    model.objects.filter(pk=writes[model].pk).update(
                        max_flow=Decimal('-1'), max_flow_unit=FlowRateUnitChoices.UNIT_LITERS_PER_MINUTE
                    )
