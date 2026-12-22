import tempfile
from unittest.mock import patch

import yaml
from django import forms
from django.template.loader import render_to_string
from django.test import TestCase, override_settings, tag

from circuits.models import CircuitTermination
from dcim.choices import (
    CableEndChoices,
    CableProfileChoices,
    DeviceFaceChoices,
    DeviceStatusChoices,
    InterfaceLAGHashPolicyChoices,
    InterfaceLAGModeChoices,
    InterfaceModeChoices,
    InterfaceTypeChoices,
    InventoryItemStatusChoices,
    LinkStatusChoices,
    PortTypeChoices,
    PowerOutletStatusChoices,
    VirtualDeviceContextStatusChoices,
)
from dcim.forms import *
from dcim.models import *
from dcim.tests.test_module_moves import fail_after
from ipam.models import ASN, RIR, VLAN
from utilities.exceptions import AbortRequest
from utilities.forms.rendering import M2MAddRemoveFields
from utilities.testing import create_test_device, create_test_image
from virtualization.models import Cluster, ClusterGroup, ClusterType


def get_id(model, slug):
    return model.objects.get(slug=slug).id


class PowerOutletFormTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.site = site = Site.objects.create(name='Site 1', slug='site-1')
        cls.manufacturer = manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1')
        cls.role = role = DeviceRole.objects.create(
            name='Device Role 1', slug='device-role-1', color='ff0000'
        )
        cls.device_type = device_type = DeviceType.objects.create(
            manufacturer=manufacturer, model='Device Type 1', slug='device-type-1', u_height=1
        )
        cls.rack = rack = Rack.objects.create(name='Rack 1', site=site)
        cls.device = Device.objects.create(
            name='Device 1', device_type=device_type, role=role, site=site, rack=rack, position=1
        )

    def test_status_is_required(self):
        form = PowerOutletForm(data={
            'device': self.device,
            'module': None,
            'name': 'New Enabled Outlet',
        })
        self.assertFalse(form.is_valid())
        self.assertIn('status', form.errors)

    def test_status_must_be_defined_choice(self):
        form = PowerOutletForm(data={
            'device': self.device,
            'module': None,
            'name': 'New Enabled Outlet',
            'status': 'this isn\'t a defined choice',
        })
        self.assertFalse(form.is_valid())
        self.assertIn('status', form.errors)
        self.assertTrue(form.errors['status'][-1].startswith('Select a valid choice.'))

    def test_status_recognizes_choices(self):
        for index, choice in enumerate(PowerOutletStatusChoices.CHOICES):
            form = PowerOutletForm(data={
                'device': self.device,
                'module': None,
                'name': f'New Enabled Outlet {index + 1}',
                'status': choice[0],
            })
            self.assertEqual({}, form.errors)
            self.assertTrue(form.is_valid())
            instance = form.save()
            self.assertEqual(instance.status, choice[0])


class DeviceTestCase(TestCase):

    @classmethod
    def setUpTestData(cls):

        site = Site.objects.create(name='Site 1', slug='site-1')
        rack = Rack.objects.create(name='Rack 1', site=site)
        manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1')
        device_type = DeviceType.objects.create(
            manufacturer=manufacturer, model='Device Type 1', slug='device-type-1', u_height=1
        )
        role = DeviceRole.objects.create(
            name='Device Role 1', slug='device-role-1', color='ff0000'
        )
        Platform.objects.create(name='Platform 1', slug='platform-1')
        Device.objects.create(
            name='Device 1', device_type=device_type, role=role, site=site, rack=rack, position=1
        )
        cluster_type = ClusterType.objects.create(name='Cluster Type 1', slug='cluster-type-1')
        cluster_group = ClusterGroup.objects.create(name='Cluster Group 1', slug='cluster-group-1')
        Cluster.objects.create(name='Cluster 1', type=cluster_type, group=cluster_group)

    def test_racked_device(self):
        form = DeviceForm(data={
            'name': 'New Device',
            'role': DeviceRole.objects.first().pk,
            'tenant': None,
            'manufacturer': Manufacturer.objects.first().pk,
            'device_type': DeviceType.objects.first().pk,
            'site': Site.objects.first().pk,
            'rack': Rack.objects.first().pk,
            'face': DeviceFaceChoices.FACE_FRONT,
            'position': 2,
            'platform': Platform.objects.first().pk,
            'status': DeviceStatusChoices.STATUS_ACTIVE,
        })
        self.assertTrue(form.is_valid())
        self.assertTrue(form.save())

    def test_replicate_components(self):
        device_type = DeviceType.objects.first()
        InterfaceTemplate.objects.create(device_type=device_type, name='eth0', type='1000base-t')
        data = {
            'role': DeviceRole.objects.first().pk,
            'device_type': device_type.pk,
            'site': Site.objects.first().pk,
            'status': DeviceStatusChoices.STATUS_ACTIVE,
        }

        form = DeviceForm(data={**data, 'name': 'Device 2', 'replicate_components': True})
        self.assertTrue(form.is_valid(), form.errors)
        self.assertTrue(form.save().interfaces.filter(name='eth0').exists())

        form = DeviceForm(data={**data, 'name': 'Device 3', 'replicate_components': False})
        self.assertTrue(form.is_valid(), form.errors)
        self.assertFalse(form.save().interfaces.exists())

        # Data which omits the field replicates components by default
        form = DeviceForm(data={**data, 'name': 'Device 4'})
        self.assertTrue(form.is_valid(), form.errors)
        self.assertTrue(form.save().interfaces.filter(name='eth0').exists())

        # An unchecked checkbox in the rendered form is omitted from the data, alongside the hidden field
        self.assertIn('name="replicate_components_rendered"', str(DeviceForm()))
        form = DeviceForm(data={**data, 'name': 'Device 5', 'replicate_components_rendered': 'True'})
        self.assertTrue(form.is_valid(), form.errors)
        self.assertFalse(form.save().interfaces.exists())

        # The replicate_components field is not available when editing an existing device
        form = DeviceForm(instance=Device.objects.get(name='Device 1'))
        self.assertNotIn('replicate_components', form.fields)
        self.assertNotIn('replicate_components_rendered', form.fields)

    def test_import_replicate_components(self):
        device_type = DeviceType.objects.first()
        InterfaceTemplate.objects.create(device_type=device_type, name='eth0', type='1000base-t')
        data = {
            'role': DeviceRole.objects.first().name,
            'manufacturer': device_type.manufacturer.name,
            'device_type': device_type.model,
            'site': Site.objects.first().name,
            'status': DeviceStatusChoices.STATUS_ACTIVE,
        }

        # Components are replicated by default
        form = DeviceImportForm(data={**data, 'name': 'Device 2'})
        self.assertTrue(form.is_valid(), form.errors)
        self.assertTrue(form.save().interfaces.filter(name='eth0').exists())

        # A blank value (e.g. an empty CSV cell) is treated as omitted
        for i, value in enumerate(('', None), start=4):
            form = DeviceImportForm(data={**data, 'name': f'Device {i}', 'replicate_components': value})
            self.assertTrue(form.is_valid(), form.errors)
            self.assertTrue(form.save().interfaces.filter(name='eth0').exists())

        form = DeviceImportForm(data={**data, 'name': 'Device 3', 'replicate_components': 'false'})
        self.assertTrue(form.is_valid(), form.errors)
        self.assertFalse(form.save().interfaces.exists())

    def test_racked_device_occupied(self):
        form = DeviceForm(data={
            'name': 'test',
            'role': DeviceRole.objects.first().pk,
            'tenant': None,
            'manufacturer': Manufacturer.objects.first().pk,
            'device_type': DeviceType.objects.first().pk,
            'site': Site.objects.first().pk,
            'rack': Rack.objects.first().pk,
            'face': DeviceFaceChoices.FACE_FRONT,
            'position': 1,
            'platform': Platform.objects.first().pk,
            'status': DeviceStatusChoices.STATUS_ACTIVE,
        })
        self.assertFalse(form.is_valid())
        self.assertIn('position', form.errors)

    def test_non_racked_device(self):
        form = DeviceForm(data={
            'name': 'New Device',
            'role': DeviceRole.objects.first().pk,
            'tenant': None,
            'manufacturer': Manufacturer.objects.first().pk,
            'device_type': DeviceType.objects.first().pk,
            'site': Site.objects.first().pk,
            'rack': None,
            'face': None,
            'position': None,
            'platform': Platform.objects.first().pk,
            'status': DeviceStatusChoices.STATUS_ACTIVE,
        })
        self.assertTrue(form.is_valid())
        self.assertTrue(form.save())

    def test_vc_member_removal_blocked_by_cross_chassis_lag(self):
        device1 = Device.objects.get(name='Device 1')
        device2 = Device.objects.create(
            name='Device 2', device_type=device1.device_type, role=device1.role, site=device1.site
        )
        vc = VirtualChassis.objects.create(name='VC 1', master=device1)
        Device.objects.filter(pk=device1.pk).update(virtual_chassis=vc, vc_position=1)
        Device.objects.filter(pk=device2.pk).update(virtual_chassis=vc, vc_position=2)
        lag = Interface.objects.create(device=device1, name='lag0', type=InterfaceTypeChoices.TYPE_LAG)
        Interface.objects.create(device=device2, name='eth0', type=InterfaceTypeChoices.TYPE_1GE_FIXED, lag=lag)

        device2.refresh_from_db()
        form = DeviceForm(instance=device2, data={
            'name': device2.name,
            'role': device2.role.pk,
            'device_type': device2.device_type.pk,
            'site': device2.site.pk,
            'status': DeviceStatusChoices.STATUS_ACTIVE,
            'virtual_chassis': None,
            'vc_position': None,
        })
        self.assertFalse(form.is_valid())
        self.assertIn('virtual_chassis', form.errors)

    def test_non_racked_device_with_face(self):
        form = DeviceForm(data={
            'name': 'New Device',
            'role': DeviceRole.objects.first().pk,
            'tenant': None,
            'manufacturer': Manufacturer.objects.first().pk,
            'device_type': DeviceType.objects.first().pk,
            'site': Site.objects.first().pk,
            'rack': None,
            'face': DeviceFaceChoices.FACE_REAR,
            'platform': None,
            'status': DeviceStatusChoices.STATUS_ACTIVE,
        })
        self.assertFalse(form.is_valid())
        self.assertIn('face', form.errors)

    def test_non_racked_device_with_position(self):
        form = DeviceForm(data={
            'name': 'New Device',
            'role': DeviceRole.objects.first().pk,
            'tenant': None,
            'manufacturer': Manufacturer.objects.first().pk,
            'device_type': DeviceType.objects.first().pk,
            'site': Site.objects.first().pk,
            'rack': None,
            'position': 10,
            'platform': None,
            'status': DeviceStatusChoices.STATUS_ACTIVE,
        })
        self.assertFalse(form.is_valid())
        self.assertIn('position', form.errors)


class ModuleTypeFormTestCase(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1')
        cls.profile = ModuleTypeProfile.objects.create(
            name='Module Type Profile 1',
            schema={
                'properties': {
                    'media': {
                        'title': 'Media',
                        'type': 'array',
                        'items': {
                            'type': 'string',
                            'enum': ['copper', 'sfp', 'qsfp28'],
                        },
                    },
                },
            },
        )

    def test_upload_and_clear_images(self):
        """
        Upload images through the form, then clear the front image, which should delete only its file.
        """
        data = {
            'manufacturer': self.manufacturer.pk,
            'model': 'Module Type 1',
            'profile': self.profile.pk,
            'attr_media': ['copper', 'qsfp28'],
        }
        form = ModuleTypeForm(data=data, files={
            'front_image': create_test_image('front.png'),
            'rear_image': create_test_image('rear.png'),
        })
        # A profile change re-renders only the profile-attributes fieldset, which must not hold a picked file
        profile_fieldset = next(fieldset for fieldset in form.fieldsets if fieldset.html_id == 'profile-attributes')
        self.assertNotIn('front_image', profile_fieldset.items)
        self.assertNotIn('rear_image', profile_fieldset.items)
        self.assertTrue(form.is_multipart())

        with (
            tempfile.TemporaryDirectory() as media_root,
            override_settings(MEDIA_ROOT=media_root),
            patch('utilities.forms.fields.dynamic.get_action_url', return_value='/'),
        ):
            self.assertTrue(form.is_valid(), form.errors)
            module_type = form.save()
            front_image_name = module_type.front_image.name
            rear_image_name = module_type.rear_image.name
            storage = module_type.front_image.storage
            self.assertTrue(storage.exists(front_image_name))
            self.assertTrue(storage.exists(rear_image_name))
            self.assertEqual(module_type.attribute_data, {'media': ['copper', 'qsfp28']})

            form = ModuleTypeForm(data={**data, 'front_image-clear': True}, instance=module_type)
            self.assertTrue(form.is_valid(), form.errors)
            with self.captureOnCommitCallbacks(execute=True):
                form.save()

            module_type.refresh_from_db()
            self.assertFalse(module_type.front_image)
            self.assertEqual(module_type.rear_image.name, rear_image_name)
            self.assertFalse(storage.exists(front_image_name))
            self.assertTrue(storage.exists(rear_image_name))
            self.assertEqual(module_type.attribute_data, {'media': ['copper', 'qsfp28']})

    def test_enum_array_attribute_uses_multiselect_field(self):
        form = ModuleTypeForm(data={
            'manufacturer': self.manufacturer.pk,
            'model': 'Module Type 1',
            'profile': self.profile.pk,
            'attr_media': ['copper', 'qsfp28'],
        })

        self.assertIsInstance(form.fields['attr_media'], forms.MultipleChoiceField)
        self.assertEqual(
            list(form.fields['attr_media'].choices),
            [
                ('copper', 'copper'),
                ('sfp', 'sfp'),
                ('qsfp28', 'qsfp28'),
            ],
        )
        with patch('utilities.forms.fields.dynamic.get_action_url', return_value='/'):
            self.assertTrue(form.is_valid(), form.errors)

            module_type = form.save()
            self.assertEqual(module_type.attribute_data, {'media': ['copper', 'qsfp28']})

    def test_zero_bound_attribute_is_enforced_by_the_form(self):
        profile = ModuleTypeProfile.objects.create(
            name='Module Type Profile 2',
            schema={
                'properties': {
                    'offset': {
                        'title': 'Offset',
                        'type': 'number',
                        'minimum': 0,
                        'maximum': 0,
                    },
                },
            },
        )
        form = ModuleTypeForm(data={
            'manufacturer': self.manufacturer.pk,
            'model': 'Module Type 2',
            'profile': profile.pk,
            'attr_offset': -5,
        })

        self.assertEqual(form.fields['attr_offset'].min_value, 0)
        self.assertEqual(form.fields['attr_offset'].max_value, 0)
        with patch('utilities.forms.fields.dynamic.get_action_url', return_value='/'):
            self.assertFalse(form.is_valid())
        self.assertIn('attr_offset', form.errors)

    def test_numeric_enum_attribute_is_saved_as_a_number(self):
        profile = ModuleTypeProfile.objects.create(
            name='Module Type Profile 3',
            schema={
                'properties': {
                    'slots': {
                        'title': 'Slots',
                        'type': 'integer',
                        'enum': [0, 1, 2],
                    },
                },
            },
        )
        for value in (0, 1):
            with self.subTest(value=value):
                form = ModuleTypeForm(data={
                    'manufacturer': self.manufacturer.pk,
                    'model': f'Module Type {value}',
                    'profile': profile.pk,
                    'attr_slots': str(value),
                })

                with patch('utilities.forms.fields.dynamic.get_action_url', return_value='/'):
                    self.assertTrue(form.is_valid(), form.errors)

                    module_type = form.save()
                    self.assertEqual(module_type.attribute_data, {'slots': value})


class ModuleTypeImportFormTestCase(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1')
        other_manufacturer = Manufacturer.objects.create(name='Manufacturer 2', slug='manufacturer-2')
        cls.global_type = ModuleBayType.objects.create(name='global-slot', slug='global-slot')
        cls.manufacturer_type = ModuleBayType.objects.create(
            manufacturer=cls.manufacturer, name='manufacturer-slot', slug='manufacturer-slot',
        )
        ModuleBayType.objects.create(name='manufacturer-slot', slug='manufacturer-slot')
        cls.other_type = ModuleBayType.objects.create(
            manufacturer=other_manufacturer, name='Other Bay', slug='other-bay',
        )

    def test_import_module_bay_types(self):
        """Save global and manufacturer-specific bay types, preferring the latter when a name is shared."""
        form = ModuleTypeImportForm(data={
            'manufacturer': self.manufacturer.name,
            'model': 'Imported Module',
            'module_bay_types': ['global-slot', 'manufacturer-slot'],
        })
        self.assertTrue(form.is_valid(), form.errors)
        module_type = form.save()
        self.assertEqual(set(module_type.module_bay_types.all()), {self.global_type, self.manufacturer_type})

    def test_invalid_module_bay_types(self):
        """Reject names that are unknown or belong only to another manufacturer."""
        for name in ('Unknown Bay', self.other_type.name):
            with self.subTest(name=name):
                form = ModuleTypeImportForm(data={
                    'manufacturer': self.manufacturer.name,
                    'model': 'Imported Module',
                    'module_bay_types': [self.global_type.name, name],
                })
                self.assertFalse(form.is_valid())
                self.assertEqual(form.errors.as_data()['module_bay_types'][0].code, 'invalid_choice')

    def test_optional_module_bay_types(self):
        """An omitted or empty bay type list leaves a new module type unconstrained."""
        for extra_data in ({}, {'module_bay_types': []}):
            with self.subTest(data=extra_data):
                form = ModuleTypeImportForm(data={
                    'manufacturer': self.manufacturer.name,
                    'model': 'Imported Module',
                    **extra_data,
                })
                self.assertTrue(form.is_valid(), form.errors)
                module_type = form.save()
                self.assertFalse(module_type.module_bay_types.exists())
                module_type.delete()

    def test_update_module_bay_types_without_manufacturer(self):
        """Resolve bay types against the saved manufacturer when an update omits it."""
        module_type = ModuleType.objects.create(manufacturer=self.manufacturer, model='Existing Module')
        form = ModuleTypeImportForm(instance=module_type, data={'module_bay_types': ['manufacturer-slot']})
        # BulkImportView removes unspecified fields when updating an existing object.
        for name in list(form.fields):
            if name not in form.data:
                del form.fields[name]
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(list(form.save().module_bay_types.all()), [self.manufacturer_type])

    def test_import_export_round_trip(self):
        """Exporting and reimporting a module type preserves its bay type assignments."""
        original = ModuleType.objects.create(manufacturer=self.manufacturer, model='Original Module')
        original.module_bay_types.set([self.global_type, self.manufacturer_type])
        data = yaml.safe_load(original.to_yaml())
        data['model'] = 'Reimported Module'
        form = ModuleTypeImportForm(data=data)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(set(form.save().module_bay_types.all()), set(original.module_bay_types.all()))


class ModuleTypeProfileDescriptionRenderingTestCase(TestCase):
    """
    A profile schema property's description is rendered as the attribute field's help text via the
    `safe` filter, so markup outside HTML_ALLOWED_TAGS must not reach the DOM as a live element.
    Verified end to end because the sanitization and the `safe` filter that makes it necessary sit
    in different layers.
    """

    @classmethod
    def setUpTestData(cls):
        cls.manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1')
        cls.profile = ModuleTypeProfile.objects.create(
            name='Disk',
            schema={
                'properties': {
                    'capacity': {
                        'type': 'integer',
                        'title': 'Capacity (GB)',
                        'description': 'Gross disk size <iframe src="https://example.com"></iframe>',
                    },
                },
            },
        )

    def test_help_text_is_rendered_without_disallowed_markup(self):
        form = ModuleTypeForm(data={
            'manufacturer': self.manufacturer.pk,
            'model': 'Module Type 1',
            'profile': self.profile.pk,
            'attr_capacity': 500,
        })
        rendered = render_to_string('form_helpers/render_field.html', {'field': form['attr_capacity']})

        self.assertInHTML(
            '<span class="form-text" id="id_attr_capacity_helptext">'
            '<div class="rendered-markdown"><p>Gross disk size</p></div></span>',
            rendered,
        )


class ModuleBayTemplateImportFormTestCase(TestCase):

    def test_module_bay_types_prefers_manufacturer_specific_match_over_global(self):
        """A name shared by a global and a manufacturer-scoped type resolves to the scoped one."""
        manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1')
        global_type = ModuleBayType.objects.create(name='SFP28', slug='sfp28-global')
        scoped_type = ModuleBayType.objects.create(
            name='SFP28', slug='sfp28-scoped', manufacturer=manufacturer,
        )
        device_type = DeviceType.objects.create(
            manufacturer=manufacturer, model='Device Type 1', slug='device-type-1',
        )

        form = ModuleBayTemplateImportForm({
            'device_type': device_type.pk,
            'name': 'Module Bay 1',
            'module_bay_types': ['SFP28'],
        })
        self.assertTrue(form.is_valid(), form.errors)

        module_bay_template = form.save()
        self.assertEqual(
            list(module_bay_template.module_bay_types.all()), [scoped_type],
        )
        self.assertNotIn(global_type, module_bay_template.module_bay_types.all())

    def test_module_bay_types_unknown_name_raises_error(self):
        device_type = DeviceType.objects.create(
            manufacturer=Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1'),
            model='Device Type 1',
            slug='device-type-1',
        )

        form = ModuleBayTemplateImportForm({
            'device_type': device_type.pk,
            'name': 'Module Bay 1',
            'module_bay_types': ['Nonexistent'],
        })
        self.assertFalse(form.is_valid())
        self.assertEqual(
            form.errors.as_data()['module_bay_types'][0].code, 'invalid_choice',
        )

    def test_module_bay_types_prefers_manufacturer_specific_match_over_global_for_module_type(self):
        """Same disambiguation, but for a module bay template nested under a ModuleType."""
        manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1')
        global_type = ModuleBayType.objects.create(name='SFP28', slug='sfp28-global')
        scoped_type = ModuleBayType.objects.create(
            name='SFP28', slug='sfp28-scoped', manufacturer=manufacturer,
        )
        module_type = ModuleType.objects.create(manufacturer=manufacturer, model='Module Type 1')

        form = ModuleBayTemplateImportForm({
            'module_type': module_type.pk,
            'name': 'Module Bay 1',
            'module_bay_types': ['SFP28'],
        })
        self.assertTrue(form.is_valid(), form.errors)

        module_bay_template = form.save()
        self.assertEqual(
            list(module_bay_template.module_bay_types.all()), [scoped_type],
        )
        self.assertNotIn(global_type, module_bay_template.module_bay_types.all())

    def test_enabled_honors_explicit_false(self):
        device_type = DeviceType.objects.create(
            manufacturer=Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1'),
            model='Device Type 1',
            slug='device-type-1',
        )

        form = ModuleBayTemplateImportForm({
            'device_type': device_type.pk,
            'name': 'Module Bay 1',
            'enabled': False,
        })
        self.assertTrue(form.is_valid(), form.errors)
        self.assertFalse(form.save().enabled)

    def test_import_export_round_trip_preserves_module_bay_types(self):
        """to_yaml() then re-import through this form preserves module bay types."""
        manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1')
        bay_type_a = ModuleBayType.objects.create(name='SFP28', slug='sfp28')
        bay_type_b = ModuleBayType.objects.create(name='QSFP28', slug='qsfp28')
        device_type = DeviceType.objects.create(
            manufacturer=manufacturer, model='Device Type 1', slug='device-type-1',
        )
        original = ModuleBayTemplate.objects.create(device_type=device_type, name='Module Bay 1')
        original.module_bay_types.set([bay_type_a, bay_type_b])

        exported = original.to_yaml()
        form = ModuleBayTemplateImportForm({
            'device_type': device_type.pk,
            'name': 'Module Bay 2',
            'module_bay_types': exported['module_bay_types'],
        })
        self.assertTrue(form.is_valid(), form.errors)

        reimported = form.save()
        self.assertEqual(
            set(reimported.module_bay_types.values_list('name', flat=True)),
            set(original.module_bay_types.values_list('name', flat=True)),
        )

    def test_module_bay_types_name_belonging_only_to_other_manufacturers_is_unresolvable(self):
        """
        A name that exists only for manufacturers other than the device type's own (and isn't
        global) must not resolve at all -- module_bay_types is scoped to the device type's own
        manufacturer plus global types, with no cross-manufacturer fallback.
        """
        juniper = Manufacturer.objects.create(name='Juniper', slug='juniper')
        cisco = Manufacturer.objects.create(name='Cisco', slug='cisco')
        ModuleBayType.objects.create(name='SFP28', slug='sfp28-cisco', manufacturer=cisco)
        device_type = DeviceType.objects.create(
            manufacturer=juniper, model='Juniper Device Type', slug='juniper-device-type',
        )

        form = ModuleBayTemplateImportForm({
            'device_type': device_type.pk,
            'name': 'Module Bay 1',
            'module_bay_types': ['SFP28'],
        })
        self.assertFalse(form.is_valid())
        self.assertEqual(
            form.errors.as_data()['module_bay_types'][0].code, 'invalid_choice',
        )

    def test_module_bay_types_resolution_is_independent_of_field_order(self):
        """
        Resolution must not depend on the parent type having been cleaned first, so declaring
        module_bay_types ahead of device_type/module_type must not change the outcome.
        """
        class ReorderedImportForm(ModuleBayTemplateImportForm):
            class Meta(ModuleBayTemplateImportForm.Meta):
                fields = [
                    'module_bay_types', 'device_type', 'module_type', 'name', 'label', 'position',
                    'enabled', 'description',
                ]

        self.assertEqual(list(ReorderedImportForm().fields)[0], 'module_bay_types')

        juniper = Manufacturer.objects.create(name='Juniper', slug='juniper')
        cisco = Manufacturer.objects.create(name='Cisco', slug='cisco')
        global_type = ModuleBayType.objects.create(name='SFP28', slug='sfp28-global')
        juniper_type = ModuleBayType.objects.create(name='SFP28', slug='sfp28-juniper', manufacturer=juniper)
        cisco_type = ModuleBayType.objects.create(name='QSFP28', slug='qsfp28-cisco', manufacturer=cisco)
        device_type = DeviceType.objects.create(
            manufacturer=juniper, model='Juniper Device Type', slug='juniper-device-type',
        )

        # The device type's own manufacturer still wins over the global type of the same name
        form = ReorderedImportForm({
            'device_type': device_type.pk,
            'name': 'Module Bay 1',
            'module_bay_types': ['SFP28'],
        })
        self.assertTrue(form.is_valid(), form.errors)
        module_bay_template = form.save()
        self.assertEqual(list(module_bay_template.module_bay_types.all()), [juniper_type])
        self.assertNotIn(global_type, module_bay_template.module_bay_types.all())

        # ...and another manufacturer's bay type is still rejected rather than resolved to
        form = ReorderedImportForm({
            'device_type': device_type.pk,
            'name': 'Module Bay 2',
            'module_bay_types': [cisco_type.name],
        })
        self.assertFalse(form.is_valid())
        self.assertEqual(
            form.errors.as_data()['module_bay_types'][0].code, 'invalid_choice',
        )


class ModuleFormTestCase(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.device = create_test_device('Module Form Device A')
        cls.device_b = create_test_device('Module Form Device B')
        cls.bay_a = ModuleBay.objects.create(device=cls.device, name='Bay A')
        cls.bay_b = ModuleBay.objects.create(device=cls.device, name='Bay B')
        cls.bay_c = ModuleBay.objects.create(device=cls.device_b, name='Bay C')
        manufacturer = Manufacturer.objects.create(
            name='Module Form Manufacturer', slug='module-form-manufacturer'
        )
        cls.module_type = ModuleType.objects.create(manufacturer=manufacturer, model='Module Form Type')
        cls.module = Module.objects.create(
            device=cls.device, module_bay=cls.bay_a, module_type=cls.module_type
        )

    def test_module_device_is_editable_on_edit(self):
        form = ModuleForm(instance=self.module)
        self.assertFalse(form.fields['device'].disabled)
        self.assertTrue(form.fields['replicate_components'].disabled)
        self.assertTrue(form.fields['adopt_components'].disabled)

    def test_module_form_moves_module_to_empty_bay(self):
        form = ModuleForm(
            data={
                'device': self.device.pk,
                'module_bay': self.bay_b.pk,
                'module_type': self.module_type.pk,
                'status': 'active',
            },
            instance=self.module,
        )
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        self.module.refresh_from_db()
        self.assertEqual(self.module.module_bay, self.bay_b)

    def test_module_form_rejects_occupied_bay(self):
        Module.objects.create(device=self.device, module_bay=self.bay_b, module_type=self.module_type)
        form = ModuleForm(
            data={
                'device': self.device.pk,
                'module_bay': self.bay_b.pk,
                'module_type': self.module_type.pk,
                'status': 'active',
            },
            instance=self.module,
        )
        self.assertFalse(form.is_valid())
        self.assertIn('module_bay', form.errors)

    def test_module_form_moves_module_to_different_device(self):
        interface = Interface.objects.create(
            device=self.device, module=self.module, name='eth0', type=InterfaceTypeChoices.TYPE_1GE_FIXED
        )
        form = ModuleForm(
            data={
                'device': self.device_b.pk,
                'module_bay': self.bay_c.pk,
                'module_type': self.module_type.pk,
                'status': 'active',
            },
            instance=self.module,
        )
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        self.module.refresh_from_db()
        self.assertEqual(self.module.device, self.device_b)
        self.assertEqual(self.module.module_bay, self.bay_c)
        interface.refresh_from_db()
        self.assertEqual(interface.device, self.device_b)

    def test_module_create_into_cyclic_hierarchy_is_rejected(self):
        # CREATE into a cyclic hierarchy (bypassing clean() via .update()) must be a form error.
        other_module = Module.objects.create(
            device=self.device, module_bay=self.bay_b, module_type=self.module_type
        )
        child_bay_1 = ModuleBay.objects.create(device=self.device, module=self.module, name='Child Bay 1')
        child_bay_2 = ModuleBay.objects.create(device=self.device, module=other_module, name='Child Bay 2')
        Module.objects.filter(pk=self.module.pk).update(module_bay=child_bay_2)
        Module.objects.filter(pk=other_module.pk).update(module_bay=child_bay_1)
        form = ModuleForm(
            data={
                'device': self.device.pk,
                'module_bay': child_bay_1.pk,
                'module_type': self.module_type.pk,
                'status': 'active',
                'replicate_components': True,
            },
        )
        with fail_after(15):
            self.assertFalse(form.is_valid())
        self.assertIn('contains a cycle', str(form.errors))

    def test_module_form_reports_conflicting_cooling_component(self):
        """
        A cooling component name collision must surface as a form error rather than an
        IntegrityError raised from the replication insert. See netbox#15289.
        """
        cooled_type = ModuleType.objects.create(
            manufacturer=self.module_type.manufacturer, model='Cooled Form Type'
        )
        CoolingIntakeTemplate.objects.create(module_type=cooled_type, name='Intake 1')
        CoolingOutflowTemplate.objects.create(module_type=cooled_type, name='Outflow 1')
        CoolingIntake.objects.create(device=self.device, name='Intake 1')
        form = ModuleForm(
            data={
                'device': self.device.pk,
                'module_bay': self.bay_b.pk,
                'module_type': cooled_type.pk,
                'status': 'active',
                'replicate_components': True,
            },
        )
        self.assertFalse(form.is_valid())
        self.assertIn('Intake 1', str(form.errors))

    def test_module_form_adopts_existing_cooling_component(self):
        cooled_type = ModuleType.objects.create(
            manufacturer=self.module_type.manufacturer, model='Adoptable Cooled Type'
        )
        CoolingIntakeTemplate.objects.create(module_type=cooled_type, name='Intake 1')
        intake = CoolingIntake.objects.create(device=self.device, name='Intake 1')
        form = ModuleForm(
            data={
                'device': self.device.pk,
                'module_bay': self.bay_b.pk,
                'module_type': cooled_type.pk,
                'status': 'active',
                'replicate_components': True,
                'adopt_components': True,
            },
        )
        self.assertTrue(form.is_valid(), form.errors)
        module = form.save()
        intake.refresh_from_db()
        self.assertEqual(intake.module, module)

    def test_module_form_rejects_module_token_without_bay_position(self):
        """Replication and adoption reject a {module} token in any resolved field when the bay has no position."""
        interface_type = InterfaceTypeChoices.TYPE_1GE_FIXED
        templates = (
            (InterfaceTemplate, {'name': 'eth{module}', 'type': interface_type}),
            (InterfaceTemplate, {'name': 'eth0', 'label': 'Port {module}', 'type': interface_type}),
            (ModuleBayTemplate, {'name': 'Bay {module}'}),
            (ModuleBayTemplate, {'name': 'Bay', 'label': 'Bay {module}'}),
            (ModuleBayTemplate, {'name': 'Bay', 'position': '{module}'}),
        )
        for i, (template_model, attrs) in enumerate(templates, start=1):
            module_type = ModuleType.objects.create(
                manufacturer=self.module_type.manufacturer, model=f'Token No-Position Form Type {i}'
            )
            template_model.objects.create(module_type=module_type, **attrs)
            for flags in ({'replicate_components': True}, {'adopt_components': True}):
                with self.subTest(template=template_model.__name__, attrs=attrs, flags=flags):
                    form = ModuleForm(data={
                        'device': self.device.pk,
                        'module_bay': self.bay_b.pk,
                        'module_type': module_type.pk,
                        'status': 'active',
                        **flags,
                    })
                    self.assertFalse(form.is_valid())
                    self.assertIn('no position defined', str(form.errors))

    def test_module_form_rejects_module_token_depth_mismatch(self):
        """Replication and adoption reject more {module} tokens in a resolved field than the bay depth."""
        module_bay = ModuleBay.objects.create(device=self.device, name='Bay D', position='1')
        interface_type = InterfaceTypeChoices.TYPE_1GE_FIXED
        tokens = '{module}/{module}'
        templates = (
            (InterfaceTemplate, {'name': f'eth{tokens}', 'type': interface_type}),
            (InterfaceTemplate, {'name': 'eth0', 'label': tokens, 'type': interface_type}),
            (ModuleBayTemplate, {'name': tokens}),
            (ModuleBayTemplate, {'name': 'Bay', 'label': tokens}),
            (ModuleBayTemplate, {'name': 'Bay', 'position': tokens}),
        )
        for i, (template_model, attrs) in enumerate(templates, start=1):
            module_type = ModuleType.objects.create(
                manufacturer=self.module_type.manufacturer, model=f'Token Depth Form Type {i}'
            )
            template_model.objects.create(module_type=module_type, **attrs)
            for flags in ({'replicate_components': True}, {'adopt_components': True}):
                with self.subTest(template=template_model.__name__, attrs=attrs, flags=flags):
                    form = ModuleForm(data={
                        'device': self.device.pk,
                        'module_bay': module_bay.pk,
                        'module_type': module_type.pk,
                        'status': 'active',
                        **flags,
                    })
                    self.assertFalse(form.is_valid())
                    self.assertIn('2 placeholders given', str(form.errors))

    def test_module_form_adopt_only_creates_no_components(self):
        """Adoption without replication adopts matching components and creates no others."""
        adopt_type = ModuleType.objects.create(
            manufacturer=self.module_type.manufacturer, model='Adopt Only Form Type'
        )
        InterfaceTemplate.objects.create(module_type=adopt_type, name='eth0', type=InterfaceTypeChoices.TYPE_1GE_FIXED)
        InterfaceTemplate.objects.create(module_type=adopt_type, name='eth1', type=InterfaceTypeChoices.TYPE_1GE_FIXED)
        interface = Interface.objects.create(
            device=self.device, name='eth0', type=InterfaceTypeChoices.TYPE_1GE_FIXED
        )
        form = ModuleForm(data={
            'device': self.device.pk,
            'module_bay': self.bay_b.pk,
            'module_type': adopt_type.pk,
            'status': 'active',
            'adopt_components': True,
        })
        self.assertTrue(form.is_valid(), form.errors)
        module = form.save()
        interface.refresh_from_db()
        self.assertEqual(interface.module, module)
        self.assertFalse(self.device.interfaces.filter(name='eth1').exists())

    def test_module_form_adopt_only_rejects_component_of_another_module(self):
        """Adoption without replication refuses a component that already belongs to another module."""
        adopt_type = ModuleType.objects.create(
            manufacturer=self.module_type.manufacturer, model='Owned Adopt Form Type'
        )
        InterfaceTemplate.objects.create(module_type=adopt_type, name='eth0', type=InterfaceTypeChoices.TYPE_1GE_FIXED)
        Interface.objects.create(
            device=self.device, module=self.module, name='eth0', type=InterfaceTypeChoices.TYPE_1GE_FIXED
        )
        form = ModuleForm(data={
            'device': self.device.pk,
            'module_bay': self.bay_b.pk,
            'module_type': adopt_type.pk,
            'status': 'active',
            'adopt_components': True,
        })
        self.assertFalse(form.is_valid())
        self.assertIn('already belongs to a module', str(form.errors))

    def test_module_form_skips_template_checks_without_component_operations(self):
        """Without replication or adoption, templates are neither checked nor instantiated."""
        token_type = ModuleType.objects.create(
            manufacturer=self.module_type.manufacturer, model='No Operations Form Type'
        )
        InterfaceTemplate.objects.create(
            module_type=token_type, name='eth0', label='Port {module}', type=InterfaceTypeChoices.TYPE_1GE_FIXED
        )
        form = ModuleForm(data={
            'device': self.device.pk,
            'module_bay': self.bay_b.pk,
            'module_type': token_type.pk,
            'status': 'active',
        })
        self.assertTrue(form.is_valid(), form.errors)
        module = form.save()
        self.assertFalse(module.interfaces.exists())

    def test_module_import_form_rejects_module_token_without_bay_position(self):
        """Bulk import applies the module form's placeholder checks."""
        token_type = ModuleType.objects.create(
            manufacturer=self.module_type.manufacturer, model='Token Import Type'
        )
        InterfaceTemplate.objects.create(
            module_type=token_type, name='eth0', label='Port {module}', type=InterfaceTypeChoices.TYPE_1GE_FIXED
        )
        form = ModuleImportForm(data={
            'device': self.device.name,
            'module_bay': self.bay_b.name,
            'module_type': token_type.model,
            'status': 'active',
        })
        self.assertFalse(form.is_valid())
        self.assertIn('no position defined', str(form.errors))


class VCPositionTokenFormTestCase(TestCase):

    @classmethod
    def setUpTestData(cls):
        Site.objects.create(name='Site VC 1', slug='site-vc-1')
        manufacturer = Manufacturer.objects.create(name='Manufacturer VC 1', slug='manufacturer-vc-1')
        device_type = DeviceType.objects.create(
            manufacturer=manufacturer, model='Device Type VC 1', slug='device-type-vc-1'
        )
        DeviceRole.objects.create(name='Device Role VC 1', slug='device-role-vc-1', color='ff0000')
        InterfaceTemplate.objects.create(
            device_type=device_type,
            name='ge-{vc_position:0}/0/0',
            type='1000base-t',
        )
        VirtualChassis.objects.create(name='VC 1')

    def test_device_creation_in_vc_resolves_vc_position(self):
        form = DeviceForm(data={
            'name': 'Device VC Form 1',
            'role': DeviceRole.objects.first().pk,
            'tenant': None,
            'manufacturer': Manufacturer.objects.first().pk,
            'device_type': DeviceType.objects.first().pk,
            'site': Site.objects.first().pk,
            'rack': None,
            'face': None,
            'position': None,
            'platform': None,
            'status': DeviceStatusChoices.STATUS_ACTIVE,
            'replicate_components': True,
            'virtual_chassis': VirtualChassis.objects.first().pk,
            'vc_position': 2,
        })
        self.assertTrue(form.is_valid())
        device = form.save()
        self.assertTrue(device.interfaces.filter(name='ge-2/0/0').exists())

    def test_device_creation_not_in_vc_uses_fallback(self):
        form = DeviceForm(data={
            'name': 'Device VC Form 2',
            'role': DeviceRole.objects.first().pk,
            'tenant': None,
            'manufacturer': Manufacturer.objects.first().pk,
            'device_type': DeviceType.objects.first().pk,
            'site': Site.objects.first().pk,
            'rack': None,
            'face': None,
            'position': None,
            'platform': None,
            'status': DeviceStatusChoices.STATUS_ACTIVE,
            'replicate_components': True,
        })
        self.assertTrue(form.is_valid())
        device = form.save()
        self.assertTrue(device.interfaces.filter(name='ge-0/0/0').exists())

    def test_device_creation_duplicate_name_conflict(self):
        # With conflict
        device_type = DeviceType.objects.first()
        # to generate conflicts create an interface that will exist
        InterfaceTemplate.objects.create(
            device_type=device_type,
            name='ge-0/0/0',
            type='1000base-t',
        )
        form = DeviceForm(data={
            'name': 'Device VC Form 3',
            'role': DeviceRole.objects.first().pk,
            'tenant': None,
            'manufacturer': Manufacturer.objects.first().pk,
            'device_type': device_type.pk,
            'site': Site.objects.first().pk,
            'rack': None,
            'face': None,
            'position': None,
            'platform': None,
            'status': DeviceStatusChoices.STATUS_ACTIVE,
            'replicate_components': True,
        })
        self.assertTrue(form.is_valid())
        with self.assertRaises(AbortRequest):
            form.save()


class FrontPortTestCase(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.device = create_test_device('Panel Device 1')
        cls.rear_ports = (
            RearPort(name='RearPort1', device=cls.device, type=PortTypeChoices.TYPE_8P8C),
            RearPort(name='RearPort2', device=cls.device, type=PortTypeChoices.TYPE_8P8C),
            RearPort(name='RearPort3', device=cls.device, type=PortTypeChoices.TYPE_8P8C),
            RearPort(name='RearPort4', device=cls.device, type=PortTypeChoices.TYPE_8P8C),
        )
        RearPort.objects.bulk_create(cls.rear_ports)
        cls.rear_port_templates = (
            RearPortTemplate(name='RearPort1', device_type=cls.device.device_type, type=PortTypeChoices.TYPE_8P8C),
            RearPortTemplate(name='RearPort2', device_type=cls.device.device_type, type=PortTypeChoices.TYPE_8P8C),
            RearPortTemplate(name='RearPort3', device_type=cls.device.device_type, type=PortTypeChoices.TYPE_8P8C),
            RearPortTemplate(name='RearPort4', device_type=cls.device.device_type, type=PortTypeChoices.TYPE_8P8C),
        )
        RearPortTemplate.objects.bulk_create(cls.rear_port_templates)

    def test_front_port_label_count_valid(self):
        """
        Test that generating an equal number of names and labels passes form validation.
        """
        front_port_data = {
            'device': self.device.pk,
            'name': 'FrontPort[1-4]',
            'label': 'Port[1-4]',
            'type': PortTypeChoices.TYPE_8P8C,
            'positions': 1,
            'rear_ports': [f'{rear_port.pk}:1' for rear_port in self.rear_ports],
        }
        form = FrontPortCreateForm(front_port_data)

        self.assertTrue(form.is_valid())

    def test_front_port_label_count_mismatch(self):
        """
        Check that attempting to generate a differing number of names and labels results in a validation error.
        """
        bad_front_port_data = {
            'device': self.device.pk,
            'name': 'FrontPort[1-4]',
            'label': 'Port[1-2]',
            'type': PortTypeChoices.TYPE_8P8C,
            'positions': 1,
            'rear_ports': [f'{rear_port.pk}:1' for rear_port in self.rear_ports],
        }
        form = FrontPortCreateForm(bad_front_port_data)

        self.assertFalse(form.is_valid())
        self.assertIn('label', form.errors)

    def test_front_port_position_count_valid(self):
        """
        Test that generating front ports with multiple positions each passes form validation.
        """
        front_port_data = {
            'device': self.device.pk,
            'name': 'FrontPort[1-2]',
            'type': PortTypeChoices.TYPE_8P8C,
            'positions': 2,
            'rear_ports': [f'{rear_port.pk}:1' for rear_port in self.rear_ports],
        }
        form = FrontPortCreateForm(front_port_data)

        self.assertTrue(form.is_valid(), form.errors)

    def test_front_port_position_count_mismatch(self):
        """
        Check that the mismatch error reports the total number of front port positions, not the port count.
        """
        bad_front_port_data = {
            'device': self.device.pk,
            'name': 'FrontPort[1-2]',
            'type': PortTypeChoices.TYPE_8P8C,
            'positions': 2,
            'rear_ports': [f'{rear_port.pk}:1' for rear_port in self.rear_ports[:2]],
        }
        form = FrontPortCreateForm(bad_front_port_data)

        self.assertFalse(form.is_valid())
        self.assertIn(
            'The total number of front port positions (4) must match the selected number of rear port '
            'positions (2).',
            form.errors['rear_ports']
        )

    def test_front_port_template_position_count_mismatch(self):
        """
        Check that the front port template form reports the same corrected position total.
        """
        bad_front_port_template_data = {
            'device_type': self.device.device_type.pk,
            'name': 'FrontPort[1-2]',
            'type': PortTypeChoices.TYPE_8P8C,
            'positions': 2,
            'rear_ports': [f'{rear_port_template.pk}:1' for rear_port_template in self.rear_port_templates[:2]],
        }
        form = FrontPortTemplateCreateForm(bad_front_port_template_data)

        self.assertFalse(form.is_valid())
        self.assertIn(
            'The total number of front port positions (4) must match the selected number of rear port '
            'positions (2).',
            form.errors['rear_ports']
        )

    def test_front_port_missing_rear_ports(self):
        """
        Check that omitting the rear port selection reports a field error rather than raising an exception.
        """
        bad_front_port_data = {
            'device': self.device.pk,
            'name': 'FrontPort[1-2]',
            'type': PortTypeChoices.TYPE_8P8C,
            'positions': 1,
        }
        form = FrontPortCreateForm(bad_front_port_data)

        self.assertFalse(form.is_valid())
        self.assertIn('rear_ports', form.errors)

    def test_front_port_invalid_positions(self):
        """
        Check that a non-numeric position count reports a field error rather than raising an exception.
        """
        bad_front_port_data = {
            'device': self.device.pk,
            'name': 'FrontPort[1-2]',
            'type': PortTypeChoices.TYPE_8P8C,
            'positions': 'two',
            'rear_ports': [f'{rear_port.pk}:1' for rear_port in self.rear_ports[:2]],
        }
        form = FrontPortCreateForm(bad_front_port_data)

        self.assertFalse(form.is_valid())
        self.assertIn('positions', form.errors)

    def test_front_port_template_missing_rear_ports(self):
        """
        Check that the front port template form also reports a field error rather than raising an exception.
        """
        bad_front_port_template_data = {
            'device_type': self.device.device_type.pk,
            'name': 'FrontPort[1-2]',
            'type': PortTypeChoices.TYPE_8P8C,
            'positions': 1,
        }
        form = FrontPortTemplateCreateForm(bad_front_port_template_data)

        self.assertFalse(form.is_valid())
        self.assertIn('rear_ports', form.errors)

    def test_front_port_invalid_label_range(self):
        """
        Check that an inverted label range reports a field error rather than raising an exception.
        """
        bad_front_port_data = {
            'device': self.device.pk,
            'name': 'FrontPort[1-2]',
            'label': 'Port[2-1]',
            'type': PortTypeChoices.TYPE_8P8C,
            'positions': 1,
            'rear_ports': [f'{rear_port.pk}:1' for rear_port in self.rear_ports[:2]],
        }
        form = FrontPortCreateForm(bad_front_port_data)

        self.assertFalse(form.is_valid())
        self.assertIn('label', form.errors)


class InterfaceTestCase(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.device = create_test_device('Device 1')
        cls.vlans = (
            VLAN(name='VLAN 1', vid=1),
            VLAN(name='VLAN 2', vid=2),
            VLAN(name='VLAN 3', vid=3),
        )
        VLAN.objects.bulk_create(cls.vlans)
        cls.interface = Interface.objects.create(
            device=cls.device,
            name='Interface 1',
            type=InterfaceTypeChoices.TYPE_1GE_GBIC,
            mode=InterfaceModeChoices.MODE_TAGGED,
        )

    def test_interface_label_count_valid(self):
        """
        Test that generating an equal number of names and labels passes form validation.
        """
        interface_data = {
            'device': self.device.pk,
            'name': 'eth[0-9]',
            'label': 'Interface[0-9]',
            'type': InterfaceTypeChoices.TYPE_1GE_GBIC,
        }
        form = InterfaceCreateForm(interface_data)

        self.assertTrue(form.is_valid())

    def test_interface_label_count_mismatch(self):
        """
        Check that attempting to generate a differing number of names and labels results in a validation error.
        """
        bad_interface_data = {
            'device': self.device.pk,
            'name': 'eth[0-9]',
            'label': 'Interface[0-1]',
            'type': InterfaceTypeChoices.TYPE_1GE_GBIC,
        }
        form = InterfaceCreateForm(bad_interface_data)

        self.assertFalse(form.is_valid())
        self.assertIn('label', form.errors)

    def test_create_interface_mode_valid_data(self):
        """
        Test that saving valid interface mode and tagged/untagged vlans works properly
        """

        # Validate access mode
        data = {
            'device': self.device.pk,
            'name': 'ethernet1/1',
            'type': InterfaceTypeChoices.TYPE_1GE_GBIC,
            'mode': InterfaceModeChoices.MODE_ACCESS,
            'untagged_vlan': self.vlans[0].pk
        }
        form = InterfaceCreateForm(data)

        self.assertTrue(form.is_valid())

        # Validate tagged vlans
        data = {
            'device': self.device.pk,
            'name': 'ethernet1/2',
            'type': InterfaceTypeChoices.TYPE_1GE_GBIC,
            'mode': InterfaceModeChoices.MODE_TAGGED,
            'untagged_vlan': self.vlans[0].pk,
            'tagged_vlans': [self.vlans[1].pk, self.vlans[2].pk]
        }
        form = InterfaceCreateForm(data)
        self.assertTrue(form.is_valid())

        # Validate tagged vlans
        data = {
            'device': self.device.pk,
            'name': 'ethernet1/3',
            'type': InterfaceTypeChoices.TYPE_1GE_GBIC,
            'mode': InterfaceModeChoices.MODE_TAGGED_ALL,
            'untagged_vlan': self.vlans[0].pk,
        }
        form = InterfaceCreateForm(data)
        self.assertTrue(form.is_valid())

    def test_create_interface_mode_access_invalid_data(self):
        """
        Test that saving invalid interface mode and tagged/untagged vlans works properly
        """
        data = {
            'device': self.device.pk,
            'name': 'ethernet1/4',
            'type': InterfaceTypeChoices.TYPE_1GE_GBIC,
            'mode': InterfaceModeChoices.MODE_ACCESS,
            'untagged_vlan': self.vlans[0].pk,
            'tagged_vlans': [self.vlans[1].pk, self.vlans[2].pk]
        }
        form = InterfaceCreateForm(data)

        self.assertTrue(form.is_valid())
        self.assertIn('untagged_vlan', form.cleaned_data.keys())
        self.assertNotIn('tagged_vlans', form.cleaned_data.keys())
        self.assertNotIn('qinq_svlan', form.cleaned_data.keys())

    def test_edit_interface_mode_access_invalid_data(self):
        """
        Test that saving invalid interface mode and tagged/untagged vlans works properly
        """
        data = {
            'device': self.device.pk,
            'name': 'Ethernet 1/5',
            'type': InterfaceTypeChoices.TYPE_1GE_GBIC,
            'mode': InterfaceModeChoices.MODE_ACCESS,
            'tagged_vlans': [self.vlans[0].pk, self.vlans[1].pk, self.vlans[2].pk]
        }
        form = InterfaceForm(data, instance=self.interface)

        self.assertTrue(form.is_valid())
        self.assertIn('untagged_vlan', form.cleaned_data.keys())
        self.assertNotIn('tagged_vlans', form.cleaned_data.keys())
        self.assertNotIn('qinq_svlan', form.cleaned_data.keys())

    def test_create_interface_mode_tagged_all_invalid_data(self):
        """
        Test that saving invalid interface mode and tagged/untagged vlans works properly
        """
        data = {
            'device': self.device.pk,
            'name': 'ethernet1/6',
            'type': InterfaceTypeChoices.TYPE_1GE_GBIC,
            'mode': InterfaceModeChoices.MODE_TAGGED_ALL,
            'tagged_vlans': [self.vlans[0].pk, self.vlans[1].pk, self.vlans[2].pk]
        }
        form = InterfaceCreateForm(data)

        self.assertTrue(form.is_valid())
        self.assertIn('untagged_vlan', form.cleaned_data.keys())
        self.assertNotIn('tagged_vlans', form.cleaned_data.keys())
        self.assertNotIn('qinq_svlan', form.cleaned_data.keys())

    def test_edit_interface_mode_tagged_all_invalid_data(self):
        """
        Test that saving invalid interface mode and tagged/untagged vlans works properly
        """
        data = {
            'device': self.device.pk,
            'name': 'Ethernet 1/7',
            'type': InterfaceTypeChoices.TYPE_1GE_GBIC,
            'mode': InterfaceModeChoices.MODE_TAGGED_ALL,
            'tagged_vlans': [self.vlans[0].pk, self.vlans[1].pk, self.vlans[2].pk]
        }
        form = InterfaceForm(data)
        self.assertTrue(form.is_valid())
        self.assertIn('untagged_vlan', form.cleaned_data.keys())
        self.assertNotIn('tagged_vlans', form.cleaned_data.keys())
        self.assertNotIn('qinq_svlan', form.cleaned_data.keys())

    def test_create_interface_mode_routed_invalid_data(self):
        """
        Test that saving invalid interface mode (routed) and tagged/untagged vlans works properly
        """
        data = {
            'device': self.device.pk,
            'name': 'ethernet1/6',
            'type': InterfaceTypeChoices.TYPE_1GE_GBIC,
            'mode': None,
            'untagged_vlan': self.vlans[0].pk,
            'tagged_vlans': [self.vlans[0].pk, self.vlans[1].pk, self.vlans[2].pk]
        }
        form = InterfaceCreateForm(data)

        self.assertTrue(form.is_valid())
        self.assertNotIn('untagged_vlan', form.cleaned_data.keys())
        self.assertNotIn('tagged_vlans', form.cleaned_data.keys())
        self.assertNotIn('qinq_svlan', form.cleaned_data.keys())

    def test_edit_interface_mode_routed_invalid_data(self):
        """
        Test that saving invalid interface mode (routed) and tagged/untagged vlans works properly
        """
        data = {
            'device': self.device.pk,
            'name': 'Ethernet 1/7',
            'type': InterfaceTypeChoices.TYPE_1GE_GBIC,
            'mode': None,
            'untagged_vlan': self.vlans[0].pk,
            'tagged_vlans': [self.vlans[0].pk, self.vlans[1].pk, self.vlans[2].pk]
        }
        form = InterfaceForm(data)
        self.assertTrue(form.is_valid())
        self.assertNotIn('untagged_vlan', form.cleaned_data.keys())
        self.assertNotIn('tagged_vlans', form.cleaned_data.keys())
        self.assertNotIn('qinq_svlan', form.cleaned_data.keys())

    def test_lag_hash_policy_hidden_for_non_hash_mode(self):
        """A LAG hash policy is offered only for hashing LAG modes, and is cleared when switching away from one."""
        lag = Interface.objects.create(
            device=self.device,
            name='bond0',
            type=InterfaceTypeChoices.TYPE_LAG,
            lag_mode=InterfaceLAGModeChoices.MODE_LACP,
            lag_hash_policy=InterfaceLAGHashPolicyChoices.POLICY_LAYER3_4,
        )
        self.assertIn('lag_hash_policy', InterfaceForm(instance=lag).fields)

        data = {
            'device': self.device.pk,
            'name': 'bond0',
            'type': InterfaceTypeChoices.TYPE_LAG,
            'lag_mode': InterfaceLAGModeChoices.MODE_ACTIVE_BACKUP,
            'lag_hash_policy': InterfaceLAGHashPolicyChoices.POLICY_LAYER3_4,
        }
        form = InterfaceForm(data, instance=lag)
        self.assertNotIn('lag_hash_policy', form.fields)
        self.assertTrue(form.is_valid(), form.errors)
        form.save()

        lag.refresh_from_db()
        self.assertEqual(lag.lag_mode, InterfaceLAGModeChoices.MODE_ACTIVE_BACKUP)
        self.assertIsNone(lag.lag_hash_policy)

    def test_lag_mode_cleared(self):
        """Clearing the LAG mode of a LAG interface also clears its hash policy."""
        lag = Interface.objects.create(
            device=self.device,
            name='bond0',
            type=InterfaceTypeChoices.TYPE_LAG,
            lag_mode=InterfaceLAGModeChoices.MODE_LACP,
            lag_hash_policy=InterfaceLAGHashPolicyChoices.POLICY_LAYER3_4,
        )
        data = {
            'device': self.device.pk,
            'name': 'bond0',
            'type': InterfaceTypeChoices.TYPE_LAG,
            'lag_mode': '',
            'lag_hash_policy': InterfaceLAGHashPolicyChoices.POLICY_LAYER3_4,
        }
        form = InterfaceForm(data, instance=lag)
        self.assertNotIn('lag_hash_policy', form.fields)
        self.assertTrue(form.is_valid(), form.errors)
        form.save()

        lag.refresh_from_db()
        self.assertFalse(lag.lag_mode)
        self.assertIsNone(lag.lag_hash_policy)

    def test_lag_attributes_cleared_when_changing_from_lag_type(self):
        """Changing a LAG interface to another type clears its LAG mode and hash policy."""
        lag = Interface.objects.create(
            device=self.device,
            name='bond0',
            type=InterfaceTypeChoices.TYPE_LAG,
            lag_mode=InterfaceLAGModeChoices.MODE_LACP,
            lag_hash_policy=InterfaceLAGHashPolicyChoices.POLICY_LAYER3_4,
        )
        data = {
            'device': self.device.pk,
            'name': 'bond0',
            'type': InterfaceTypeChoices.TYPE_1GE_FIXED,
            'lag_mode': InterfaceLAGModeChoices.MODE_LACP,
            'lag_hash_policy': InterfaceLAGHashPolicyChoices.POLICY_LAYER3_4,
        }
        form = InterfaceForm(data, instance=lag)
        self.assertTrue(form.is_valid(), form.errors)
        form.save()

        lag.refresh_from_db()
        self.assertEqual(lag.type, InterfaceTypeChoices.TYPE_1GE_FIXED)
        self.assertIsNone(lag.lag_mode)
        self.assertIsNone(lag.lag_hash_policy)

    def test_lag_attributes_only_for_lag_interfaces(self):
        """LAG attributes are offered only for LAG interfaces, and are not saved for any other type."""
        self.assertIn('lag_mode', InterfaceForm(initial={'type': InterfaceTypeChoices.TYPE_LAG}).fields)

        data = {
            'device': self.device.pk,
            'name': 'eth9',
            'type': InterfaceTypeChoices.TYPE_1GE_FIXED,
            'lag_mode': InterfaceLAGModeChoices.MODE_LACP,
        }
        form = InterfaceForm(data)
        self.assertNotIn('lag_mode', form.fields)
        self.assertNotIn('lag_hash_policy', form.fields)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertIsNone(form.save().lag_mode)

    def test_child_interface_preselects_every_parent_vdc(self):
        """A child interface's form pre-selects every virtual device context of its parent."""
        vdcs = (
            VirtualDeviceContext(
                device=self.device,
                name='VDC 1',
                identifier=1,
                status=VirtualDeviceContextStatusChoices.STATUS_ACTIVE
            ),
            VirtualDeviceContext(
                device=self.device,
                name='VDC 2',
                identifier=2,
                status=VirtualDeviceContextStatusChoices.STATUS_ACTIVE
            ),
        )
        VirtualDeviceContext.objects.bulk_create(vdcs)
        self.interface.vdcs.set(vdcs)

        form = InterfaceForm(initial={'device': self.device.pk, 'parent': self.interface.pk})

        self.assertCountEqual([vdc.pk for vdc in form['vdcs'].field.queryset], [vdc.pk for vdc in vdcs])


class CableTestCase(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.site = Site.objects.create(name='Site 1', slug='site-1')
        cls.device_a = create_test_device('Device A', site=cls.site)
        cls.device_b = create_test_device('Device B', site=cls.site)
        cls.device_c = create_test_device('Device C', site=cls.site)

        cls.interfaces_a = (
            Interface(device=cls.device_a, name='et-0/0/0', type=InterfaceTypeChoices.TYPE_1GE_FIXED),
            Interface(device=cls.device_a, name='et-0/0/1', type=InterfaceTypeChoices.TYPE_1GE_FIXED),
        )
        cls.interfaces_b = (
            Interface(device=cls.device_b, name='et-0/0/0', type=InterfaceTypeChoices.TYPE_1GE_FIXED),
            Interface(device=cls.device_b, name='et-0/0/1', type=InterfaceTypeChoices.TYPE_1GE_FIXED),
            Interface(device=cls.device_b, name='et-0/0/2', type=InterfaceTypeChoices.TYPE_1GE_FIXED),
        )
        cls.interface_c = Interface(device=cls.device_c, name='et-0/0/1', type=InterfaceTypeChoices.TYPE_1GE_FIXED)
        Interface.objects.bulk_create([*cls.interfaces_a, *cls.interfaces_b, cls.interface_c])

        cls.power_panel = PowerPanel.objects.create(site=cls.site, name='Power Panel 1')
        cls.power_feeds = (
            PowerFeed(power_panel=cls.power_panel, name='Power Feed 1'),
            PowerFeed(power_panel=cls.power_panel, name='Power Feed 2'),
        )
        PowerFeed.objects.bulk_create(cls.power_feeds)
        cls.power_ports = (
            PowerPort(device=cls.device_b, name='Power Port 1'),
            PowerPort(device=cls.device_b, name='Power Port 2'),
        )
        PowerPort.objects.bulk_create(cls.power_ports)

    def _make_edit_form(self):
        cable = Cable(
            a_terminations=[self.interfaces_a[0]],
            b_terminations=[self.interfaces_b[1], self.interface_c],
        )
        cable.save()
        return get_cable_form(Interface, Interface)(instance=Cable.objects.get(pk=cable.pk))

    def test_invalid_side_designation_raises_value_error(self):
        """_clean_side rejects a side other than 'a' or 'b' with ValueError."""
        form = CableImportForm.__new__(CableImportForm)
        with self.assertRaisesMessage(ValueError, "Invalid side designation: c"):
            form._clean_side('c')

    def test_import_single_termination_cable(self):
        """A single-value cell per side resolves one termination per side."""
        form = CableImportForm(data={
            'side_a_site': 'Site 1',
            'side_a_device': 'Device A',
            'side_a_type': 'dcim.interface',
            'side_a_name': 'et-0/0/0',
            'side_b_site': 'Site 1',
            'side_b_device': 'Device B',
            'side_b_type': 'dcim.interface',
            'side_b_name': 'et-0/0/0',
            'status': LinkStatusChoices.STATUS_CONNECTED,
        })
        self.assertTrue(form.is_valid(), form.errors)
        cable = form.save()
        self.assertEqual(cable.a_terminations, [self.interfaces_a[0]])
        self.assertEqual(cable.b_terminations, [self.interfaces_b[0]])

    def test_import_multiple_terminations_single_parent(self):
        """A single parent value is reused for all comma-separated termination names."""
        form = CableImportForm(data={
            'side_a_device': 'Device A',
            'side_a_type': 'dcim.interface',
            'side_a_name': 'et-0/0/0',
            'side_b_device': 'Device B',
            'side_b_type': 'dcim.interface',
            'side_b_name': 'et-0/0/1, et-0/0/2',
            'status': LinkStatusChoices.STATUS_CONNECTED,
            'profile': CableProfileChoices.BREAKOUT_1C2P_2C1P,
        })
        self.assertTrue(form.is_valid(), form.errors)
        cable = form.save()
        self.assertEqual(cable.a_terminations, [self.interfaces_a[0]])
        self.assertEqual(cable.b_terminations, [self.interfaces_b[1], self.interfaces_b[2]])

    def test_import_multiple_terminations_multiple_parents_preserves_order(self):
        """Pairwise parent/name lists resolve in submitted order, driving connector assignment."""
        form = CableImportForm(data={
            'side_a_device': 'Device A',
            'side_a_type': 'dcim.interface',
            'side_a_name': 'et-0/0/0',
            'side_b_device': 'Device C,Device B',
            'side_b_type': 'dcim.interface',
            'side_b_name': 'et-0/0/1,et-0/0/1',
            'status': LinkStatusChoices.STATUS_CONNECTED,
            'profile': CableProfileChoices.BREAKOUT_1C2P_2C1P,
        })
        self.assertTrue(form.is_valid(), form.errors)
        cable = form.save()
        self.assertEqual(cable.b_terminations, [self.interface_c, self.interfaces_b[1]])

        cable_terminations = CableTermination.objects.filter(
            cable=cable, cable_end=CableEndChoices.SIDE_B
        ).order_by('connector')
        self.assertEqual([ct.termination for ct in cable_terminations], [self.interface_c, self.interfaces_b[1]])
        self.assertEqual([ct.connector for ct in cable_terminations], [1, 2])

    def test_import_multiple_terminations_parent_count_mismatch(self):
        """A parent list that is neither one value nor one per termination name is rejected."""
        form = CableImportForm(data={
            'side_a_device': 'Device A',
            'side_a_type': 'dcim.interface',
            'side_a_name': 'et-0/0/0',
            'side_b_device': 'Device B,Device C',
            'side_b_type': 'dcim.interface',
            'side_b_name': 'et-0/0/1,et-0/0/1,et-0/0/2',
            'status': LinkStatusChoices.STATUS_CONNECTED,
        })
        self.assertFalse(form.is_valid())
        self.assertIn('Must specify either one device', str(form.errors.get('side_b_name')))

    def test_import_multiple_terminations_duplicate_termination(self):
        """The same termination cannot be listed twice on one cable end."""
        form = CableImportForm(data={
            'side_a_device': 'Device A',
            'side_a_type': 'dcim.interface',
            'side_a_name': 'et-0/0/0',
            'side_b_device': 'Device B',
            'side_b_type': 'dcim.interface',
            'side_b_name': 'et-0/0/1,et-0/0/1',
            'status': LinkStatusChoices.STATUS_CONNECTED,
        })
        self.assertFalse(form.is_valid())
        self.assertIn('Duplicate termination', str(form.errors.get('side_b_name')))

    def test_import_terminations_exceeding_profile_capacity(self):
        """A side carrying more terminations than its profile permits reports against that side's column."""
        form = CableImportForm(data={
            'side_a_device': 'Device A',
            'side_a_type': 'dcim.interface',
            'side_a_name': 'et-0/0/0',
            'side_b_device': 'Device B',
            'side_b_type': 'dcim.interface',
            'side_b_name': 'et-0/0/0,et-0/0/1,et-0/0/2',
            'status': LinkStatusChoices.STATUS_CONNECTED,
            'profile': CableProfileChoices.BREAKOUT_1C2P_2C1P,
        })
        self.assertFalse(form.is_valid())
        self.assertIn('only 2 are permitted', str(form.errors.get('side_b_name')))

    def test_import_terminations_exceeding_profile_capacity_side_a(self):
        """The same applies to side A, whose profile capacity is often lower than side B's."""
        form = CableImportForm(data={
            'side_a_device': 'Device A',
            'side_a_type': 'dcim.interface',
            'side_a_name': 'et-0/0/0,et-0/0/1',
            'side_b_device': 'Device B',
            'side_b_type': 'dcim.interface',
            'side_b_name': 'et-0/0/0',
            'status': LinkStatusChoices.STATUS_CONNECTED,
            'profile': CableProfileChoices.BREAKOUT_1C2P_2C1P,
        })
        self.assertFalse(form.is_valid())
        self.assertIn('only 1 are permitted', str(form.errors.get('side_a_name')))

    def test_import_multiple_terminations_empty_name(self):
        """A trailing comma produces an empty termination name and is rejected."""
        form = CableImportForm(data={
            'side_a_device': 'Device A',
            'side_a_type': 'dcim.interface',
            'side_a_name': 'et-0/0/0',
            'side_b_device': 'Device B',
            'side_b_type': 'dcim.interface',
            'side_b_name': 'et-0/0/1,',
            'status': LinkStatusChoices.STATUS_CONNECTED,
        })
        self.assertFalse(form.is_valid())
        self.assertIn('Empty termination names', str(form.errors.get('side_b_name')))

    def test_import_multiple_terminations_connected_termination(self):
        """An already-cabled termination in a multi-value list is rejected."""
        cable = Cable(a_terminations=[self.interfaces_a[1]], b_terminations=[self.interfaces_b[1]])
        cable.save()

        form = CableImportForm(data={
            'side_a_device': 'Device A',
            'side_a_type': 'dcim.interface',
            'side_a_name': 'et-0/0/0',
            'side_b_device': 'Device B',
            'side_b_type': 'dcim.interface',
            'side_b_name': 'et-0/0/1,et-0/0/2',
            'status': LinkStatusChoices.STATUS_CONNECTED,
        })
        self.assertFalse(form.is_valid())
        self.assertIn('already connected', str(form.errors.get('side_b_name')))

    def test_import_multiple_terminations_power_feeds(self):
        """Multiple power feeds import from a single broadcast power panel."""
        form = CableImportForm(data={
            'side_a_power_panel': 'Power Panel 1',
            'side_a_type': 'dcim.powerfeed',
            'side_a_name': 'Power Feed 1,Power Feed 2',
            'side_b_device': 'Device B',
            'side_b_type': 'dcim.powerport',
            'side_b_name': 'Power Port 1,Power Port 2',
            'status': LinkStatusChoices.STATUS_CONNECTED,
        })
        self.assertTrue(form.is_valid(), form.errors)
        cable = form.save()
        self.assertEqual(cable.a_terminations, list(self.power_feeds))
        self.assertEqual(cable.b_terminations, list(self.power_ports))

    def test_import_multiple_terminations_repeated_parent_values(self):
        """A repeated parent in a pairwise list resolves per position, not deduplicated."""
        form = CableImportForm(data={
            'side_a_device': 'Device A',
            'side_a_type': 'dcim.interface',
            'side_a_name': 'et-0/0/0',
            'side_b_device': 'Device B,Device C,Device B',
            'side_b_type': 'dcim.interface',
            'side_b_name': 'et-0/0/1,et-0/0/1,et-0/0/2',
            'status': LinkStatusChoices.STATUS_CONNECTED,
        })
        self.assertTrue(form.is_valid(), form.errors)
        cable = form.save()
        self.assertEqual(
            cable.b_terminations,
            [self.interfaces_b[1], self.interface_c, self.interfaces_b[2]]
        )

    def test_import_multiple_terminations_native_lists(self):
        """Native list values (JSON/YAML import) resolve like comma-separated cells."""
        form = CableImportForm(data={
            'side_a_device': 'Device A',
            'side_a_type': 'dcim.interface',
            'side_a_name': 'et-0/0/0',
            'side_b_device': ['Device C', 'Device B'],
            'side_b_type': 'dcim.interface',
            'side_b_name': ['et-0/0/1', 'et-0/0/1'],
            'status': LinkStatusChoices.STATUS_CONNECTED,
            'profile': CableProfileChoices.BREAKOUT_1C2P_2C1P,
        })
        self.assertTrue(form.is_valid(), form.errors)
        cable = form.save()
        self.assertEqual(cable.b_terminations, [self.interface_c, self.interfaces_b[1]])

    def test_import_multiple_terminations_unknown_parent(self):
        """An unknown parent in a multi-value cell errors on the parent field only."""
        form = CableImportForm(data={
            'side_a_device': 'Device A',
            'side_a_type': 'dcim.interface',
            'side_a_name': 'et-0/0/0',
            'side_b_device': 'Device B,Device X',
            'side_b_type': 'dcim.interface',
            'side_b_name': 'et-0/0/1,et-0/0/2',
            'status': LinkStatusChoices.STATUS_CONNECTED,
        })
        self.assertFalse(form.is_valid())
        self.assertIn('Object not found: Device X', str(form.errors.get('side_b_device')))
        self.assertNotIn('side_b_name', form.errors)

    def test_import_multiple_terminations_missing_parent(self):
        """A device component termination type without a device value is rejected."""
        form = CableImportForm(data={
            'side_a_device': 'Device A',
            'side_a_type': 'dcim.interface',
            'side_a_name': 'et-0/0/0',
            'side_b_type': 'dcim.interface',
            'side_b_name': 'et-0/0/1,et-0/0/2',
            'status': LinkStatusChoices.STATUS_CONNECTED,
        })
        self.assertFalse(form.is_valid())
        self.assertIn('Must specify a device', str(form.errors.get('side_b_name')))

    def test_import_unsupported_termination_type(self):
        """Termination types without a supported parent field are rejected."""
        form = CableImportForm(data={
            'side_a_device': 'Device A',
            'side_a_type': 'dcim.interface',
            'side_a_name': 'et-0/0/0',
            'side_b_device': 'Device B',
            'side_b_type': 'circuits.circuittermination',
            'side_b_name': 'Termination X',
            'status': LinkStatusChoices.STATUS_CONNECTED,
        })
        self.assertFalse(form.is_valid())
        self.assertIn('Bulk import does not support', str(form.errors.get('side_b_name')))

    def test_import_unknown_termination_type(self):
        """An unresolvable termination type errors on the type field only."""
        form = CableImportForm(data={
            'side_a_device': 'Device A',
            'side_a_type': 'dcim.interface',
            'side_a_name': 'et-0/0/0',
            'side_b_device': 'Device B',
            'side_b_type': 'dcim.nosuchmodel',
            'side_b_name': 'et-0/0/1',
            'status': LinkStatusChoices.STATUS_CONNECTED,
        })
        self.assertFalse(form.is_valid())
        self.assertIn('side_b_type', form.errors)
        self.assertNotIn('side_b_name', form.errors)

    def test_import_multiple_terminations_unknown_name(self):
        """An unknown termination name in a multi-value list is rejected."""
        form = CableImportForm(data={
            'side_a_device': 'Device A',
            'side_a_type': 'dcim.interface',
            'side_a_name': 'et-0/0/0',
            'side_b_device': 'Device B',
            'side_b_type': 'dcim.interface',
            'side_b_name': 'et-0/0/1,et-0/0/9',
            'status': LinkStatusChoices.STATUS_CONNECTED,
        })
        self.assertFalse(form.is_valid())
        self.assertIn('side termination not found', str(form.errors.get('side_b_name')))

    def test_import_multiple_terminations_ambiguous_parent(self):
        """A parent name matching multiple objects errors on the parent field."""
        site_2 = Site.objects.create(name='Site 2', slug='site-2')
        create_test_device('Device D', site=self.site)
        create_test_device('Device D', site=site_2)

        form = CableImportForm(data={
            'side_a_device': 'Device A',
            'side_a_type': 'dcim.interface',
            'side_a_name': 'et-0/0/0',
            'side_b_device': 'Device D',
            'side_b_type': 'dcim.interface',
            'side_b_name': 'et-0/0/1',
            'status': LinkStatusChoices.STATUS_CONNECTED,
        })
        self.assertFalse(form.is_valid())
        self.assertIn('is not a unique value', str(form.errors.get('side_b_device')))
        self.assertNotIn('side_b_name', form.errors)

    def test_import_multiple_terminations_site_filtered_parent_queryset(self):
        """Parent resolution honors side_x_site queryset filtering for multi-value parents."""
        site_2 = Site.objects.create(name='Site 2', slug='site-2')
        device_x = create_test_device('Device X', site=site_2)
        Interface.objects.create(device=device_x, name='et-0/0/1', type=InterfaceTypeChoices.TYPE_1GE_FIXED)

        form = CableImportForm(data={
            'side_a_site': 'Site 1',
            'side_a_device': 'Device A',
            'side_a_type': 'dcim.interface',
            'side_a_name': 'et-0/0/0',
            'side_b_site': 'Site 1',
            'side_b_device': 'Device B,Device X',
            'side_b_type': 'dcim.interface',
            'side_b_name': 'et-0/0/1,et-0/0/1',
            'status': LinkStatusChoices.STATUS_CONNECTED,
        })
        self.assertFalse(form.is_valid())
        self.assertIn('Object not found: Device X', str(form.errors.get('side_b_device')))
        self.assertNotIn('side_b_name', form.errors)

    def test_import_ambiguous_vc_component(self):
        """A component name found on multiple VC members produces a form error."""
        vc = VirtualChassis.objects.create(name='Virtual Chassis 1')
        master = create_test_device('VC Master', site=self.site, virtual_chassis=vc, vc_position=1)
        member_2 = create_test_device('VC Member 2', site=self.site, virtual_chassis=vc, vc_position=2)
        member_3 = create_test_device('VC Member 3', site=self.site, virtual_chassis=vc, vc_position=3)
        vc.master = master
        vc.save()
        Interface.objects.create(device=member_2, name='vc-eth0', type=InterfaceTypeChoices.TYPE_1GE_FIXED)
        Interface.objects.create(device=member_3, name='vc-eth0', type=InterfaceTypeChoices.TYPE_1GE_FIXED)

        form = CableImportForm(data={
            'side_a_device': 'Device A',
            'side_a_type': 'dcim.interface',
            'side_a_name': 'et-0/0/0',
            'side_b_device': 'VC Master',
            'side_b_type': 'dcim.interface',
            'side_b_name': 'vc-eth0',
            'status': LinkStatusChoices.STATUS_CONNECTED,
        })
        self.assertFalse(form.is_valid())
        self.assertIn('side termination not unique', str(form.errors.get('side_b_name')))

    def test_edit_form_selects_every_device_terminating_an_end(self):
        """The edit form selects every device terminating an end of the cable."""
        form = self._make_edit_form()

        self.assertCountEqual(
            [device.pk for device in form['termination_b_device'].field.queryset],
            [self.device_b.pk, self.device_c.pk]
        )

    def test_edit_form_names_the_device_of_each_termination(self):
        """Each termination option names its device, so identically named interfaces stay distinct."""
        html = str(self._make_edit_form()['b_terminations'])

        for interface in (self.interfaces_b[1], self.interface_c):
            self.assertInHTML(
                f'<option value="{interface.pk}" data-parent="{interface.device}" selected>et-0/0/1</option>', html
            )

    def test_termination_fields_preserve_their_selection(self):
        """Only the termination fields keep their selection when a parent selector changes."""
        for termination_type, parent in (
            (Interface, 'device'),
            (PowerFeed, 'powerpanel'),
            (CircuitTermination, 'circuit'),
        ):
            fields = get_cable_form(termination_type, termination_type)().fields
            with self.subTest(termination_type=termination_type.__name__):
                self.assertIn('data-preserve-selection', fields['b_terminations'].widget.attrs)
                self.assertNotIn('data-preserve-selection', fields[f'termination_b_{parent}'].widget.attrs)

    def test_edit_form_saves_terminations_outside_the_device_filter(self):
        """Saving keeps every selected termination and its row, even when its device is not in the Device filter."""
        cable = self._make_edit_form().instance
        rows = CableTermination.objects.filter(cable=cable, cable_end=CableEndChoices.SIDE_B)
        existing_rows = set(rows.values_list('pk', flat=True))
        device_d = create_test_device('Device D', site=self.site)
        interface_d = Interface.objects.create(
            device=device_d, name='et-0/0/1', type=InterfaceTypeChoices.TYPE_1GE_FIXED
        )
        b_terminations = [self.interfaces_b[1], self.interface_c, interface_d]

        form = get_cable_form(Interface, Interface)(instance=Cable.objects.get(pk=cable.pk), data={
            'a_terminations_type': 'dcim.interface',
            'b_terminations_type': 'dcim.interface',
            'termination_a_device': [self.device_a.pk],
            'termination_b_device': [device_d.pk],
            'a_terminations': [self.interfaces_a[0].pk],
            'b_terminations': [interface.pk for interface in b_terminations],
            'status': LinkStatusChoices.STATUS_CONNECTED,
        })
        self.assertTrue(form.is_valid(), form.errors)
        form.save()

        self.assertCountEqual(Cable.objects.get(pk=cable.pk).b_terminations, b_terminations)
        self.assertTrue(existing_rows.issubset(rows.values_list('pk', flat=True)))


class SiteFormTestCase(TestCase):
    """
    Tests for M2MAddRemoveFields using Site ASN assignments as the test case.
    Covers both simple mode (single multi-select field) and add/remove mode (dual fields).
    """

    @classmethod
    def setUpTestData(cls):
        cls.rir = RIR.objects.create(name='RIR 1', slug='rir-1')
        # Create 110 ASNs: 100 to pre-assign (triggering add/remove mode) plus 10 extras
        ASN.objects.bulk_create([ASN(asn=i, rir=cls.rir) for i in range(1, 111)])
        cls.asns = list(ASN.objects.order_by('asn'))

    def _site_data(self, **kwargs):
        data = {'name': 'Test Site', 'slug': 'test-site', 'status': 'active'}
        data.update(kwargs)
        return data

    def test_new_site_uses_simple_mode(self):
        """A form for a new site uses the single 'asns' field (simple mode)."""
        form = SiteForm(data=self._site_data())
        self.assertIn('asns', form.fields)
        self.assertNotIn('add_asns', form.fields)
        self.assertNotIn('remove_asns', form.fields)

    def test_existing_site_below_threshold_uses_simple_mode(self):
        """A form for an existing site with fewer than THRESHOLD ASNs uses simple mode."""
        site = Site.objects.create(name='Site 1', slug='site-1')
        site.asns.set(self.asns[:5])
        form = SiteForm(instance=site)
        self.assertIn('asns', form.fields)
        self.assertNotIn('add_asns', form.fields)
        self.assertNotIn('remove_asns', form.fields)

    def test_existing_site_at_threshold_uses_add_remove_mode(self):
        """A form for an existing site with THRESHOLD or more ASNs uses add/remove mode."""
        site = Site.objects.create(name='Site 2', slug='site-2')
        site.asns.set(self.asns[:M2MAddRemoveFields.THRESHOLD])
        form = SiteForm(instance=site)
        self.assertNotIn('asns', form.fields)
        self.assertIn('add_asns', form.fields)
        self.assertIn('remove_asns', form.fields)

    def test_simple_mode_assigns_asns_on_create(self):
        """Saving a new site via simple mode assigns the selected ASNs."""
        asn_pks = [asn.pk for asn in self.asns[:3]]
        form = SiteForm(data=self._site_data(asns=asn_pks))
        self.assertTrue(form.is_valid(), form.errors)
        site = form.save()
        self.assertEqual(set(site.asns.values_list('pk', flat=True)), set(asn_pks))

    def test_simple_mode_replaces_asns_on_edit(self):
        """Saving an existing site via simple mode replaces the current ASN assignments."""
        site = Site.objects.create(name='Site 3', slug='site-3')
        site.asns.set(self.asns[:3])
        new_asn_pks = [asn.pk for asn in self.asns[3:6]]
        form = SiteForm(
            data=self._site_data(name='Site 3', slug='site-3', asns=new_asn_pks),
            instance=site
        )
        self.assertTrue(form.is_valid(), form.errors)
        site = form.save()
        self.assertEqual(set(site.asns.values_list('pk', flat=True)), set(new_asn_pks))

    def test_add_remove_mode_adds_asns(self):
        """In add/remove mode, specifying 'add_asns' appends to current assignments."""
        site = Site.objects.create(name='Site 4', slug='site-4')
        site.asns.set(self.asns[:M2MAddRemoveFields.THRESHOLD])
        new_asn_pks = [asn.pk for asn in self.asns[M2MAddRemoveFields.THRESHOLD:]]
        form = SiteForm(
            data=self._site_data(name='Site 4', slug='site-4', add_asns=new_asn_pks),
            instance=site
        )
        self.assertTrue(form.is_valid(), form.errors)
        site = form.save()
        self.assertEqual(site.asns.count(), len(self.asns))

    def test_add_remove_mode_removes_asns(self):
        """In add/remove mode, specifying 'remove_asns' drops those assignments."""
        site = Site.objects.create(name='Site 5', slug='site-5')
        site.asns.set(self.asns[:M2MAddRemoveFields.THRESHOLD])
        remove_pks = [asn.pk for asn in self.asns[:5]]
        form = SiteForm(
            data=self._site_data(name='Site 5', slug='site-5', remove_asns=remove_pks),
            instance=site
        )
        self.assertTrue(form.is_valid(), form.errors)
        site = form.save()
        self.assertEqual(site.asns.count(), M2MAddRemoveFields.THRESHOLD - 5)
        self.assertFalse(site.asns.filter(pk__in=remove_pks).exists())

    def test_add_remove_mode_simultaneous_add_and_remove(self):
        """In add/remove mode, add and remove operations are applied together."""
        site = Site.objects.create(name='Site 6', slug='site-6')
        site.asns.set(self.asns[:M2MAddRemoveFields.THRESHOLD])
        add_pks = [asn.pk for asn in self.asns[M2MAddRemoveFields.THRESHOLD:M2MAddRemoveFields.THRESHOLD + 3]]
        remove_pks = [asn.pk for asn in self.asns[:3]]
        form = SiteForm(
            data=self._site_data(name='Site 6', slug='site-6', add_asns=add_pks, remove_asns=remove_pks),
            instance=site
        )
        self.assertTrue(form.is_valid(), form.errors)
        site = form.save()
        self.assertEqual(site.asns.count(), M2MAddRemoveFields.THRESHOLD)
        self.assertTrue(site.asns.filter(pk__in=add_pks).count() == 3)
        self.assertFalse(site.asns.filter(pk__in=remove_pks).exists())


class FailedFieldCleanTestCase(TestCase):
    """clean() must not read a field that failed validation."""

    @classmethod
    def setUpTestData(cls):
        cls.device = create_test_device('Device 1')
        cls.device_type = cls.device.device_type

        interface_template = InterfaceTemplate.objects.create(
            device_type=cls.device_type, name='eth0', type=InterfaceTypeChoices.TYPE_1GE_FIXED
        )
        cls.deleted_interface_template_pk = interface_template.pk
        interface_template.delete()

        interface = Interface.objects.create(device=cls.device, name='eth0', type=InterfaceTypeChoices.TYPE_1GE_FIXED)
        cls.deleted_interface_pk = interface.pk
        interface.delete()

    def assertOnlyInvalidChoice(self, form, field):
        self.assertFalse(form.is_valid())
        self.assertEqual(list(form.errors), [field])
        self.assertEqual([error.code for error in form.errors.as_data()[field]], ['invalid_choice'])

    @tag('regression')  # Ref: #23919
    def test_inventory_item_template_form(self):
        form = InventoryItemTemplateForm(data={
            'device_type': self.device_type.pk,
            'name': 'Optic',
            'interfacetemplate': self.deleted_interface_template_pk,
        })
        self.assertOnlyInvalidChoice(form, 'interfacetemplate')

    @tag('regression')  # Ref: #23919
    def test_inventory_item_form(self):
        form = InventoryItemForm(data={
            'device': self.device.pk,
            'name': 'Optic',
            'status': InventoryItemStatusChoices.STATUS_ACTIVE,
            'interface': self.deleted_interface_pk,
        })
        self.assertOnlyInvalidChoice(form, 'interface')

    @tag('regression')  # Ref: #23919
    def test_mac_address_form(self):
        form = MACAddressForm(data={
            'mac_address': '00:11:22:33:44:55',
            'interface': self.deleted_interface_pk,
        })
        self.assertOnlyInvalidChoice(form, 'interface')


class InventoryItemTemplateFormTestCase(TestCase):

    @classmethod
    def setUpTestData(cls):
        manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1')
        cls.device_type = DeviceType.objects.create(
            manufacturer=manufacturer, model='Device Type 1', slug='device-type-1'
        )
        other_device_type = DeviceType.objects.create(
            manufacturer=manufacturer, model='Device Type 2', slug='device-type-2'
        )
        cls.own_interface = InterfaceTemplate.objects.create(
            device_type=cls.device_type, name='eth0', type=InterfaceTypeChoices.TYPE_1GE_FIXED
        )
        cls.foreign_interface = InterfaceTemplate.objects.create(
            device_type=other_device_type, name='eth1', type=InterfaceTypeChoices.TYPE_1GE_FIXED
        )

    def create_foreign_template(self):
        # Saved without validation, as the REST API allowed before #23748
        return InventoryItemTemplate.objects.create(
            device_type=self.device_type, name='Optic', component=self.foreign_interface
        )

    @tag('regression')  # Ref: #23748
    def test_foreign_component_rejected(self):
        data = {'device_type': self.device_type.pk, 'name': 'Optic', 'interfacetemplate': self.foreign_interface.pk}

        for instance in (None, self.create_foreign_template()):
            with self.subTest(editing=instance is not None):
                form = InventoryItemTemplateForm(data=data, instance=instance)
                self.assertFalse(form.is_valid())
                self.assertEqual(
                    form.non_field_errors(),
                    ['Component template (eth1) must belong to the same device type.']
                )

    @tag('regression')  # Ref: #23748
    def test_multiple_components_ignore_saved_component(self):
        """
        Selecting two components reports only that error, not a mismatch for the saved component being replaced.
        """
        console_port = ConsolePortTemplate.objects.create(device_type=self.device_type, name='Console')
        data = {
            'device_type': self.device_type.pk,
            'name': 'Optic',
            'interfacetemplate': self.own_interface.pk,
            'consoleporttemplate': console_port.pk,
        }

        form = InventoryItemTemplateForm(data=data, instance=self.create_foreign_template())
        self.assertFalse(form.is_valid())
        self.assertEqual(
            form.non_field_errors(),
            ['An inventory item template can only be assigned to a single component template.']
        )

    @tag('regression')  # Ref: #23748
    def test_existing_foreign_component_can_be_fixed(self):
        """
        A template saved with a foreign component before #23748 can be saved once its component is cleared or
        replaced.
        """
        for component_field, component in ((None, None), ('interfacetemplate', self.own_interface)):
            with self.subTest(component=component):
                template = self.create_foreign_template()
                data = {'device_type': self.device_type.pk, 'name': 'Optic'}
                if component_field:
                    data[component_field] = component.pk
                form = InventoryItemTemplateForm(data=data, instance=template)
                self.assertTrue(form.is_valid(), form.errors)
                form.save()
                template.refresh_from_db()
                self.assertEqual(template.component, component)

    @tag('regression')  # Ref: #23896
    def test_foreign_parent_rejected(self):
        foreign_parent = InventoryItemTemplate.objects.create(
            device_type=self.foreign_interface.device_type, name='Chassis'
        )
        data = {'device_type': self.device_type.pk, 'name': 'Optic', 'parent': foreign_parent.pk}

        form = InventoryItemTemplateForm(data=data)
        self.assertFalse(form.is_valid())
        self.assertEqual(
            form.errors['parent'],
            ['The parent of inventory item template Optic (Chassis) must belong to the same device type.']
        )
