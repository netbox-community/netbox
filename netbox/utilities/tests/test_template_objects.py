import datetime
import json
import uuid
from enum import Enum
from unittest.mock import patch

import netaddr
from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.test import SimpleTestCase, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils.safestring import mark_safe
from jinja2 import TemplateRuntimeError, UndefinedError
from jinja2.sandbox import SecurityError
from rest_framework.renderers import JSONRenderer

from circuits.models import Provider
from core.choices import ObjectChangeActionChoices
from core.models import ObjectChange, ObjectType
from dcim.models import Cable, Device, Interface, Location, Site
from extras.choices import CustomFieldTypeChoices
from extras.models import CustomField, SavedFilter, Tag
from ipam.api.serializers import IPAddressSerializer
from ipam.models import ASN, RIR, VLAN, IPAddress
from tenancy.models import Tenant, TenantGroup
from users.models import ObjectPermission, User
from utilities.jinja2 import RestrictedRenderState, render_jinja2
from utilities.template_objects import (
    TemplateObjectList,
    _Batch,
    _get_related_objects,
    _load_objects,
    get_template_context_data,
    get_template_object,
    get_template_objects,
    to_template_data,
)
from utilities.testing import create_test_device


def grant_view(user, model, constraints=None):
    permission = ObjectPermission.objects.create(
        name=f'View {model._meta.model_name}', actions=['view'], constraints=constraints
    )
    permission.users.add(user)
    permission.object_types.add(ObjectType.objects.get_for_model(model))


class TemplateObjectTest(TestCase):

    @classmethod
    def setUpTestData(cls):
        tenant_group = TenantGroup.objects.create(name='Tenant Group 1', slug='corp')
        cls.tenant = Tenant.objects.create(name='Tenant 1', slug='tenant-1', group=tenant_group)
        cls.device = create_test_device('Device 1', tenant=cls.tenant)
        interfaces = (
            Interface(device=cls.device, name='eth0', type='1000base-t', mtu=1500),
            Interface(device=cls.device, name='eth1', type='1000base-t', mtu=9000),
        )
        Interface.objects.bulk_create(interfaces)
        cls.ip_address = IPAddress.objects.create(address='192.0.2.1/24', assigned_object=interfaces[0])
        cls.superuser = User.objects.create_user(username='superuser', is_superuser=True)

    def render(self, template_code, user=None, **objects):
        state = RestrictedRenderState(user or self.superuser)
        context = {name: get_template_object(obj, state) for name, obj in objects.items()}
        return render_jinja2(template_code, context, restricted=state)

    def test_repr_does_not_load(self):
        template_object = get_template_object(self.device, RestrictedRenderState(self.superuser))
        with self.assertNumQueries(0):
            self.assertEqual(repr(template_object), f'<TemplateObject dcim.Device id={self.device.pk}>')

    def test_fields(self):
        cases = (
            ('{{ object.name }}', 'Device 1'),
            ('{{ object.status.value }}/{{ object.status.label }}', 'active/Active'),
            ('{{ object.site.slug }}', 'site-1'),
            ('{{ object.site }}', 'Site 1'),
            ('{{ object.custom_fields }}', '{}'),
            ('{{ object.missing is defined }}', 'False'),
            ('{{ object.get("name") }}', 'Device 1'),
            ('{{ "name" in object }}', 'True'),
            ('{{ object.site == object.site }}', 'True'),
        )
        for template_code, expected in cases:
            with self.subTest(template_code=template_code):
                self.assertEqual(self.render(template_code, object=self.device), expected)

    def test_choice_fields(self):
        """
        A choice field renders as its value and is equal to it.
        """
        self.device.primary_ip4 = self.ip_address
        self.device.save()
        cases = (
            ('{{ object.status }}', 'active'),
            ('{{ object.status == "active" }} {{ object.status != "active" }}', 'True False'),
            ('{{ "active" == object.status }} {{ object.status in ["planned", "active"] }}', 'True True'),
            ('{{ object.status.value }}/{{ object.status.label }}', 'active/Active'),
            ('{{ object.status | upper }}', 'ACTIVE'),
            ('{{ object.status | tojson }}', '{"label": "Active", "value": "active"}'),
            ('{{ object.status == {"value": "active", "label": "Active"} }}', 'True'),
            # In a related object's brief representation
            ('{{ object.primary_ip4.family }} {{ object.primary_ip4.family == 4 }}', '4 True'),
            ('{{ object.get("status") }}', 'active'),
        )
        for template_code, expected in cases:
            with self.subTest(template_code=template_code):
                self.assertEqual(self.render(template_code, object=self.device), expected)

        # Choices sort, group and compare as their values
        Device.objects.filter(pk=create_test_device('Device 2').pk).update(status='planned')
        state = RestrictedRenderState(self.superuser)
        context = {'devices': get_template_objects(Device.objects.all(), state)}
        for template_code, expected in (
            ('{{ devices | map(attribute="status") | sort | join(",") }}', 'active,planned'),
            ('{{ devices | sort(attribute="status", reverse=true) | map(attribute="name") | join(",") }}',
             'Device 2,Device 1'),
            ('{% for g in devices | groupby("status") %}{{ g.grouper.label }}{% endfor %}', 'ActivePlanned'),
            ('{{ devices | map(attribute="status") | unique | list | length }}', '2'),
            ('{{ devices[0].status < "planned" }}', 'True'),
        ):
            with self.subTest(template_code=template_code):
                self.assertEqual(render_jinja2(template_code, context, restricted=state), expected)

    def test_related_object_lists(self):
        """
        A list of related objects provides all(), count() and first(), as a reverse relation does.
        """
        tags = (Tag.objects.create(name='Tag 1', slug='tag-1'), Tag.objects.create(name='Tag 2', slug='tag-2'))
        self.device.tags.set(tags)
        cases = (
            ('{% for t in object.tags.all() %}{{ t.slug }} {% endfor %}', 'tag-1 tag-2 '),
            ('{{ object.tags.count() }} {{ object.tags | length }}', '2 2'),
            ('{{ object.tags.first().name }}', 'Tag 1'),
            ('{{ object.tags.count(object.tags.first()) }}', '1'),
            ('{{ object.interfaces.first().tags.first() }}', 'None'),
        )
        for template_code, expected in cases:
            with self.subTest(template_code=template_code):
                self.assertEqual(self.render(template_code, object=self.device), expected)

    def test_native_values(self):
        """
        IP addresses, dates and times are native objects, whose attributes and methods are available.
        """
        created = self.ip_address.created
        cases = (
            ('{{ object.address }}', '192.0.2.1/24'),
            ('{{ object.address.ip }} {{ object.address.netmask }}', '192.0.2.1 255.255.255.0'),
            ('{{ object.address.prefixlen }} {{ object.address.version }}', '24 4'),
            ('{{ object.address.ip + 1 }} {{ object.address.ip in object.address }}', '192.0.2.2 True'),
            ('{{ object.created.year }}', str(created.year)),
            ("{{ object.created.strftime('%Y-%m-%d') }}", f'{created:%Y-%m-%d}'),
            ('{{ (object.created - object.created).days }}', '0'),
            ('{{ (object.created - object.created) | tojson }}', '"0.0"'),
            ('{{ object.address | tojson }}', '"192.0.2.1/24"'),
            ('{{ object.created | tojson }}', f'"{created.isoformat().replace("+00:00", "Z")}"'),
        )
        for template_code, expected in cases:
            with self.subTest(template_code=template_code):
                self.assertEqual(self.render(template_code, object=self.ip_address), expected)

        # Class methods, and objects returned which aren't of an allowed type, remain inaccessible
        for template_code in ('{{ object.created.now() }}', '{{ object.address.info.IPv4 }}'):
            with self.subTest(template_code=template_code), self.assertRaises(SecurityError):
                self.render(template_code, object=self.ip_address)

    def test_context_data(self):
        state = RestrictedRenderState(self.superuser)
        device = get_template_object(self.device, state)
        context = {
            'device': device,
            'interfaces': get_template_objects(Interface.objects.all(), state),
            'extra': {'items': [device, 1]},
        }
        # Resolving a related object doesn't change the representation shown
        render_jinja2('{{ device.tenant.group.slug }}', context, restricted=state)
        data = get_template_context_data(context)
        self.assertEqual(data['device']['name'], 'Device 1')
        self.assertEqual(data['device']['status'], {'value': 'active', 'label': 'Active'})
        self.assertNotIn('group', data['device']['tenant'])
        self.assertEqual(data['interfaces'], '<TemplateObjectList dcim.Interface>')
        self.assertEqual(data['extra']['items'][1], 1)
        self.assertEqual(data['extra']['items'][0]['name'], 'Device 1')
        # The data is a copy
        data['device']['name'] = 'Changed'
        self.assertEqual(device['name'], 'Device 1')

    def test_urls(self):
        site = self.device.site
        tenant_group = self.tenant.group
        cases = (
            ('{{ object.url }}', f'/api/dcim/devices/{self.device.pk}/'),
            ('{{ object.display_url }}', f'/dcim/devices/{self.device.pk}/'),
            ('{{ object.site.url }}', f'/api/dcim/sites/{site.pk}/'),
            ('{{ object.tenant.group.display_url }}', f'/tenancy/tenant-groups/{tenant_group.pk}/'),
            ('{{ object.interfaces.first().url }}', f'/api/dcim/interfaces/{self.ip_address.assigned_object_id}/'),
            ('{{ object.interfaces.first().ip_addresses.first().assigned_object.url }}',
             f'/api/dcim/interfaces/{self.ip_address.assigned_object_id}/'),
        )
        for template_code, expected in cases:
            with self.subTest(template_code=template_code):
                self.assertEqual(self.render(template_code, object=self.device), expected)
        self.assertEqual(
            type(get_template_object(self.device, RestrictedRenderState(self.superuser))['url']), str
        )

    def test_related_objects_resolve_lazily(self):
        self.assertEqual(self.render('{{ object.tenant.group.slug }}', object=self.device), 'corp')

    def test_values_are_read_only(self):
        output = self.render(
            '{{ object.custom_fields.update({"a": 1}) }}{{ object.custom_fields }} {{ object | tojson }}',
            object=self.device,
        )
        self.assertTrue(output.startswith('None{} '))
        self.assertEqual(json.loads(output[len('None{} '):])['custom_fields'], {})

        # Lists of related objects, which are retained, are copied too
        self.device.tags.add(Tag.objects.create(name='Tag 1', slug='tag-1'))
        output = self.render('{{ object.tags.clear() }}{{ object.tags | length }}', object=self.device)
        self.assertEqual(output, 'None1')

    def test_truthiness_does_not_fetch(self):
        state = RestrictedRenderState(self.superuser)
        context = {'object': get_template_object(self.device, state)}
        render_jinja2('{{ object.tenant is none }}', context, restricted=state)
        with CaptureQueriesContext(connection) as queries:
            output = render_jinja2(
                '{% if object.tenant %}{{ object.tenant.name }}{% endif %}', context, restricted=state
            )
        self.assertEqual(output, 'Tenant 1')
        self.assertEqual(len(queries), 0)

    def test_fields_load_on_demand(self):
        state = RestrictedRenderState(self.superuser)
        device = get_template_object(self.device, state)
        with self.assertNumQueries(0):
            self.assertEqual(device['id'], self.device.pk)
        # The object is loaded when a field is first read, and related objects when a field representing them is
        with self.assertNumQueries(1):
            self.assertEqual(device['name'], 'Device 1')
        with self.assertNumQueries(0):
            self.assertEqual(device['status'], {'value': 'active', 'label': 'Active'})
        with self.assertNumQueries(1):
            self.assertEqual(device['tenant']['name'], 'Tenant 1')

    def test_deleted_object(self):
        site = Site.objects.create(name='Site 2', slug='site-2')
        state = RestrictedRenderState(self.superuser)
        context = {'object': get_template_object(site, state)}
        site.delete()
        self.assertEqual(render_jinja2('{{ object.name }} {{ object }}', context, restricted=state), 'Site 2 Site 2')
        # Its relations, which needed its primary key to be read, are now empty
        output = render_jinja2('{{ object.tags | length }} {{ object | tojson }}', context, restricted=state)
        self.assertEqual(output.split(' ', 1)[0], '0')
        self.assertEqual(json.loads(output.split(' ', 1)[1])['tags'], [])

    def test_fields_match_full_representation(self):
        """
        A field loaded on demand has the same value as in the object's full representation.
        """
        interface = Interface.objects.get(device=self.device, name='eth0')
        for instance in (self.device, self.device.site, self.tenant, interface, self.ip_address):
            full = get_template_object(instance, RestrictedRenderState(self.superuser))._get_full_data()
            obj = get_template_object(instance, RestrictedRenderState(self.superuser))
            for name, value in full.items():
                with self.subTest(model=instance._meta.label, field=name):
                    self.assertEqual(obj._batch.get(instance.pk, name), value)
            # The fields were each loaded on their own
            self.assertIsNone(obj._batch._rows)

    def test_generic_object_references(self):
        device = create_test_device('Device 2')
        interface = Interface.objects.create(device=device, name='eth0', type='1000base-t', mtu=1400)
        cable = Cable(a_terminations=[self.ip_address.assigned_object], b_terminations=[interface])
        cable.save()
        self.assertEqual(
            self.render(
                '{{ cable.a_terminations[0].object.mtu }} {{ cable.b_terminations[0].object.device.name }}',
                cable=cable,
            ),
            '1500 Device 2'
        )

        # A template can't alter the cached representation through a wrapped reference
        output = self.render('{{ cable.a_terminations[0].update({"x": 1}) }}{{ cable | tojson }}', cable=cable)
        self.assertNotIn('x', json.loads(output.removeprefix('None'))['a_terminations'][0])

    def test_unsupported_models(self):
        state = RestrictedRenderState(self.superuser)
        with self.assertRaises(ValueError):
            get_template_object(ContentType.objects.first(), state)
        with self.assertRaises(ValueError):
            get_template_objects(ContentType.objects.all(), state)

    def test_related_objects_are_cached(self):
        state = RestrictedRenderState(self.superuser)
        context = {'object': get_template_object(self.device, state)}
        render_jinja2('{{ object.tenant.group.slug }}', context, restricted=state)
        with CaptureQueriesContext(connection) as queries:
            output = render_jinja2('{{ object.tenant.group.slug }}', context, restricted=state)
        self.assertEqual(output, 'corp')
        self.assertEqual(len(queries), 0)

    def test_related_objects_are_restricted(self):
        user = User.objects.create_user(username='user')
        grant_view(user, Tenant, {'slug': 'other'})
        grant_view(user, TenantGroup)

        # The brief representation remains available
        self.assertEqual(self.render('{{ object.tenant.name }}', user=user, object=self.device), 'Tenant 1')
        self.assertEqual(self.render('{{ object.tenant.group is defined }}', user=user, object=self.device), 'False')
        with self.assertRaisesMessage(UndefinedError, "doesn't exist or the rendering user isn't permitted to view it"):
            self.render('{{ object.tenant.group.slug }}', user=user, object=self.device)

        grant_view(user, Tenant)
        user = User.objects.get(pk=user.pk)  # Clear the cached permissions
        self.assertEqual(self.render('{{ object.tenant.group.slug }}', user=user, object=self.device), 'corp')

    def test_missing_field_messages(self):
        cases = (
            ('{{ object.cf.foo }}', "dcim.device has no field 'cf'. Custom field values are under custom_fields"),
            ('{{ object.get_status_display() }}', 'Use status.label'),
            ('{{ object.get_absolute_url() }}', 'Use display_url'),
            ('{{ object.get_config_context() }}', 'Use config_context'),
            ('{{ object.consoleports }}', 'Fetch the related dcim.consoleport objects with query()'),
            ('{{ object.images }}', 'Fetch the related extras.imageattachment objects with query()'),
            # A model which query() can't fetch isn't suggested
            ('{{ object.port_mappings }}', "dcim.device has no field 'port_mappings'."),
            ('{{ object.get_vc_master() }}', "Model methods and properties aren't available"),
            ('{{ object.seriall }}', "Did you mean 'serial'?"),
            ('{{ object["cf"] }}', "dcim.device has no field 'cf'"),
            ('{{ object.interfaces.filter(name="eth0") }}', "A list of objects has no attribute 'filter'"),
            ('{{ object.tags.filter() }}', "A list of objects has no attribute 'filter'"),
        )
        for template_code, message in cases:
            with self.subTest(template_code=template_code):
                with self.assertRaisesMessage(UndefinedError, message):
                    self.render(template_code, object=self.device)
        # A missing field can still be tested for
        self.assertEqual(
            self.render('{{ object.cf is defined }} {{ object.cf | default("-") }}', object=self.device), 'False -'
        )

    def test_viewset_annotations(self):
        location = Location.objects.create(name='Location 1', slug='location-1', site=self.device.site)
        Device.objects.filter(pk=self.device.pk).update(location=location)
        self.device.refresh_from_db()
        self.assertEqual(
            self.render(
                '{{ object.location.device_count }} {{ object.site.locations.first().device_count }}',
                object=self.device,
            ),
            '1 1'
        )
        self.assertEqual(self.render('{{ object.device_count }}', object=location), '1')

    def test_generic_foreign_key(self):
        self.assertEqual(self.render('{{ ip.assigned_object.device.name }}', ip=self.ip_address), 'Device 1')

    def test_reverse_relations(self):
        cases = (
            ('{% for i in object.interfaces %}{{ i.name }}:{{ i.mtu }} {% endfor %}', 'eth0:1500 eth1:9000 '),
            ('{% for i in object.interfaces.all() %}{{ i.name }} {% endfor %}', 'eth0 eth1 '),
            ('{{ object.interfaces | length }}', '2'),
            ('{{ object.interfaces.count() }}', '2'),
            ('{{ object.interfaces.first().name }}', 'eth0'),
            ('{{ object.interfaces[1].name }}', 'eth1'),
            ('{{ object.interfaces | map(attribute="name") | join(",") }}', 'eth0,eth1'),
            ('{{ object.interfaces.first().ip_addresses.first().address }}', '192.0.2.1/24'),
            ('{{ object.console_ports.first() is none }}', 'True'),
        )
        for template_code, expected in cases:
            with self.subTest(template_code=template_code):
                self.assertEqual(self.render(template_code, object=self.device), expected)

    def test_reverse_relation_slices(self):
        cases = (
            ('{{ object.interfaces[:1] | map(attribute="name") | join(",") }}', 'eth0'),
            ('{{ object.interfaces[1:2] | map(attribute="name") | join(",") }}', 'eth1'),
            ('{{ object.interfaces[-1:] | map(attribute="name") | join(",") }}', 'eth1'),
            ('{{ object.interfaces[::-1] | map(attribute="name") | join(",") }}', 'eth1,eth0'),
            ('{{ object.interfaces[1].name }}', 'eth1'),
            ('{{ object.interfaces[-1].name }}', 'eth1'),
            ('{{ object.interfaces[5] is defined }}', 'False'),
            ('{{ object.interfaces | reverse | map(attribute="name") | join(",") }}', 'eth1,eth0'),
            ('{{ (object.interfaces | last).name }}', 'eth1'),
        )
        for template_code, expected in cases:
            with self.subTest(template_code=template_code):
                self.assertEqual(self.render(template_code, object=self.device), expected)

    def test_short_lists_are_retained(self):
        state = RestrictedRenderState(self.superuser)
        interfaces = get_template_object(self.device, state)['interfaces']
        self.assertEqual([interface['name'] for interface in interfaces], ['eth0', 'eth1'])
        with CaptureQueriesContext(connection) as queries:
            self.assertEqual([interface['name'] for interface in interfaces], ['eth0', 'eth1'])
            self.assertEqual(len(interfaces), 2)
            self.assertEqual(interfaces.count(), 2)
            self.assertEqual(interfaces[1]['name'], 'eth1')
            # A slice of a loaded list is also a TemplateObjectList
            self.assertEqual(interfaces[1:].first()['name'], 'eth1')
            self.assertEqual(interfaces[1:].count(), 1)
        self.assertEqual(len(queries), 0)

    def test_loaded_objects_are_cached(self):
        state = RestrictedRenderState(self.superuser)
        context = {'ip': get_template_object(self.ip_address, state)}
        render_jinja2('{% for i in object.interfaces %}{{ i.mtu }}{% endfor %}{{ ip.assigned_object }}', {
            'object': get_template_object(self.device, state),
            **context,
        }, restricted=state)
        with CaptureQueriesContext(connection) as queries:
            output = render_jinja2('{{ ip.assigned_object.mtu }}', context, restricted=state)
        self.assertEqual(output, '1500')
        self.assertEqual(len(queries), 0)

    def test_first_is_cached(self):
        state = RestrictedRenderState(self.superuser)
        interfaces = get_template_object(self.device, state)['interfaces']
        self.assertEqual(interfaces.first()['name'], 'eth0')
        with CaptureQueriesContext(connection) as queries:
            self.assertEqual(interfaces.first()['name'], 'eth0')
        self.assertEqual(len(queries), 0)

    def test_many_to_many_relations(self):
        interfaces = list(Interface.objects.filter(device=self.device).order_by('name'))
        vlans = (VLAN.objects.create(vid=1, name='VLAN 1'), VLAN.objects.create(vid=2, name='VLAN 2'))
        interfaces[0].tagged_vlans.set(vlans)
        interfaces[1].tagged_vlans.set(vlans[:1])

        # From the model declaring the field, and from the model it relates to
        queryset, parent = _get_related_objects(Interface, [interface.pk for interface in interfaces], 'tagged_vlans')
        self.assertEqual(queryset.model, VLAN)
        self.assertCountEqual(queryset.values_list(parent, 'pk'), [
            (interfaces[0].pk, vlans[0].pk), (interfaces[0].pk, vlans[1].pk), (interfaces[1].pk, vlans[0].pk),
        ])
        queryset, parent = _get_related_objects(VLAN, [vlans[1].pk], 'interfaces_as_tagged')
        self.assertEqual(queryset.model, Interface)
        self.assertCountEqual(queryset.values_list(parent, 'pk'), [(vlans[1].pk, interfaces[0].pk)])

    def test_writable_optional_relations(self):
        """
        A writable related field rendered only on request (e.g. a site's ASNs) is loaded when a template reads it,
        limited to the objects the user may view. Like other optional fields, it's absent from the full representation.
        """
        rir = RIR.objects.create(name='RIR 1', slug='rir-1')
        asns = (ASN.objects.create(asn=65001, rir=rir), ASN.objects.create(asn=65002, rir=rir))
        site = self.device.site
        site.asns.set(asns)
        provider = Provider.objects.create(name='Provider 1', slug='provider-1')
        provider.asns.set(asns[:1])
        template_code = '{% for asn in object.asns %}{{ asn.asn }}{{ asn.rir.slug }} {% endfor %}'
        self.assertEqual(self.render(template_code, object=site), '65001rir-1 65002rir-1 ')
        self.assertEqual(self.render(template_code, object=provider), '65001rir-1 ')
        self.assertNotIn('asns', json.loads(self.render('{{ object | tojson }}', object=site)))

        user = User.objects.create_user(username='user1')
        grant_view(user, Site)
        grant_view(user, ASN, constraints={'asn': 65002})
        output = self.render('{{ object.asns | map(attribute="asn") | join }}', user=user, object=site)
        self.assertEqual(output, '65002')

    def test_reverse_relations_are_restricted(self):
        user = User.objects.create_user(username='user')
        grant_view(user, Interface, {'name': 'eth1'})
        self.assertEqual(
            self.render(
                '{{ object.interfaces | map(attribute="name") | join(",") }} {{ object.interfaces.count() }}',
                user=user,
                object=self.device,
            ),
            'eth1 1'
        )

    def test_tojson(self):
        data = json.loads(self.render('{{ object | tojson }}', object=self.device))
        self.assertEqual(data['name'], 'Device 1')
        self.assertEqual(data['site']['slug'], 'site-1')

        # A nested object serializes to its full representation
        data = json.loads(self.render('{{ object.tenant | tojson }}', object=self.device))
        self.assertEqual(data['group']['slug'], 'corp')

        data = json.loads(self.render('{{ object.interfaces | tojson }}', object=self.device))
        self.assertEqual([interface['mtu'] for interface in data], [1500, 9000])

    @override_settings(TIME_ZONE='America/New_York')
    def test_tojson_matches_rest_api(self):
        """
        An object's JSON matches its REST API representation, including IP addresses and dates and times with and
        without a time zone (e.g. created, and a datetime custom field).
        """
        custom_field = CustomField.objects.create(name='checked', type=CustomFieldTypeChoices.TYPE_DATETIME)
        custom_field.object_types.set([ObjectType.objects.get_for_model(IPAddress)])
        ip_address = IPAddress.objects.get(pk=self.ip_address.pk)
        ip_address.custom_field_data['checked'] = '2026-12-05T14:30:00.123456'
        ip_address.save()
        api_data = JSONRenderer().render(IPAddressSerializer(ip_address, context={'request': None}).data)
        output = self.render('{{ object | tojson }}', object=ip_address)
        self.assertEqual(json.loads(output), json.loads(api_data))
        self.assertEqual(json.loads(output)['custom_fields']['checked'], '2026-12-05T14:30:00.123456')

    def test_internals_are_inaccessible(self):
        for template_code in (
            '{{ object._model }}',
            '{{ object._state.user }}',
            '{{ object.interfaces._queryset }}',
        ):
            with self.subTest(template_code=template_code):
                with self.assertRaises(SecurityError):
                    self.render(template_code, object=self.device)

    def test_user_required(self):
        with self.assertRaises(ValueError):
            get_template_object(self.device, RestrictedRenderState())
        with self.assertRaises(ValueError):
            get_template_objects(Device.objects.all(), RestrictedRenderState())


class TemplateObjectListTest(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.sites = (
            Site.objects.create(name='Site 1', slug='site-1'),
            Site.objects.create(name='Site 2', slug='site-2'),
        )
        cls.superuser = User.objects.create_user(username='superuser', is_superuser=True)

    def render(self, template_code, queryset, user=None):
        state = RestrictedRenderState(user or self.superuser)
        return render_jinja2(template_code, {'objects': get_template_objects(queryset, state)}, restricted=state)

    def test_objects(self):
        template_code = '{% for d in objects %}{{ d.name }}/{{ d.site.name }}/{{ d.role.slug }} {% endfor %}'
        create_test_device('Device 1', site=self.sites[0])
        create_test_device('Device 2', site=self.sites[1])
        self.assertEqual(
            self.render(template_code, Device.objects.order_by('name')),
            'Device 1/Site 1/device-role-1 Device 2/Site 2/device-role-1 '
        )

    def test_objects_are_restricted(self):
        user = User.objects.create_user(username='user')
        grant_view(user, Site, {'slug': 'site-2'})
        output = self.render('{{ objects | map(attribute="name") | join(",") }}', Site.objects.all(), user)
        self.assertEqual(output, 'Site 2')

    def test_duplicate_keys(self):
        """
        Indexing and slicing agree with iteration where the queryset yields an object more than once (e.g. a distinct
        queryset ordered by a many-to-many field).
        """
        tags = [Tag.objects.create(name=f'Tag {i}', slug=f'tag-{i}') for i in range(1, 4)]
        self.sites[0].tags.set(tags[:2])
        self.sites[1].tags.set(tags[2:])
        queryset = Site.objects.distinct().order_by('tags__name')
        self.assertEqual(list(queryset.values_list('pk', flat=True))[:2], [self.sites[0].pk] * 2)
        for template_code, expected in (
            ('{{ objects | map(attribute="name") | join(",") }}', 'Site 1,Site 2'),
            ('{{ objects[1].name }}', 'Site 2'),
            ('{{ objects[:2] | map(attribute="name") | join(",") }}', 'Site 1,Site 2'),
            ('{{ objects.first().name }}', 'Site 1'),
        ):
            with self.subTest(template_code=template_code):
                self.assertEqual(self.render(template_code, queryset), expected)

        # A limit counts each object once
        state = RestrictedRenderState(self.superuser)
        objects = TemplateObjectList(queryset, state, limit=2)
        self.assertEqual([site['name'] for site in objects], ['Site 1', 'Site 2'])

    def test_max_results_does_not_apply(self):
        state = RestrictedRenderState(self.superuser, max_results=1)
        output = render_jinja2(
            '{{ objects | map(attribute="name") | join(",") }}',
            {'objects': get_template_objects(Site.objects.all(), state)},
            restricted=state,
        )
        self.assertEqual(output, 'Site 1,Site 2')

    def test_batch_serialization(self):
        """
        The number of queries does not depend on the number of objects.
        """
        template_code = '{% for d in objects %}{{ d.name }}{{ d.site.name }}{{ d.config_context }}{% endfor %}'
        create_test_device('Device 1', site=self.sites[0])
        with CaptureQueriesContext(connection) as queries:
            self.render(template_code, Device.objects.all())
        query_count = len(queries)

        for i in range(2, 5):
            create_test_device(f'Device {i}', site=self.sites[i % 2])
        with CaptureQueriesContext(connection) as queries:
            self.render(template_code, Device.objects.all())
        self.assertEqual(len(queries), query_count)

    def test_custom_field_objects_load_together(self):
        """
        The targets of object and multi-object custom fields are loaded for all of the objects at once.
        """
        device_type = ObjectType.objects.get_for_model(Device)
        site_type = ObjectType.objects.get_for_model(Site)
        for name, cf_type in (('cf_site', CustomFieldTypeChoices.TYPE_OBJECT),
                              ('cf_sites', CustomFieldTypeChoices.TYPE_MULTIOBJECT)):
            cf = CustomField.objects.create(name=name, type=cf_type, related_object_type=site_type)
            cf.object_types.set([device_type])

        def create_device(i):
            device = create_test_device(f'Device {i}', site=self.sites[0])
            device.custom_field_data = {
                'cf_site': self.sites[i % 2].pk,
                'cf_sites': [site.pk for site in self.sites],
            }
            device.save()

        # Read the custom_fields field alone, and the full representation
        template_codes = (
            '{% for d in objects %}{{ d.custom_fields.cf_site.slug }}'
            '{% for s in d.custom_fields.cf_sites %}{{ s.slug }}{% endfor %} {% endfor %}',
            '{% for d in objects %}{{ d | tojson | length > 0 }}{% endfor %}',
        )
        create_device(1)
        query_counts = []
        for template_code in template_codes:
            with CaptureQueriesContext(connection) as queries:
                output = self.render(template_code, Device.objects.order_by('name'))
            query_counts.append(len(queries))
        self.assertEqual(output, 'True')

        for i in range(2, 5):
            create_device(i)
        self.assertEqual(
            self.render(template_codes[0], Device.objects.order_by('name')),
            'site-2site-1site-2 site-1site-1site-2 site-2site-1site-2 site-1site-1site-2 ',
        )
        for template_code, query_count in zip(template_codes, query_counts):
            with CaptureQueriesContext(connection) as queries:
                self.render(template_code, Device.objects.order_by('name'))
            self.assertEqual(len(queries), query_count)

    def test_related_objects_load_together(self):
        """
        Related objects and reverse relations are loaded for all of the objects at once.
        """
        template_code = (
            '{% for d in objects %}{{ d.tenant.group.slug }}{{ d.site.status.value }}'
            '{% for i in d.interfaces %}{{ i.name }}{{ i.mtu }}{{ i.device.role.color }}{% endfor %}'
            '{{ d.interfaces.count() }}{{ d.interfaces.first().type.value }}{% endfor %}'
        )

        def create_device(i):
            group = TenantGroup.objects.create(name=f'Tenant Group {i}', slug=f'tenant-group-{i}')
            tenant = Tenant.objects.create(name=f'Tenant {i}', slug=f'tenant-{i}', group=group)
            device = create_test_device(f'Device {i}', site=self.sites[i % 2], tenant=tenant)
            Interface.objects.bulk_create([
                Interface(device=device, name=f'eth{n}', type='1000base-t', mtu=1500) for n in range(i)
            ])

        create_device(1)
        with CaptureQueriesContext(connection) as queries:
            output = self.render(template_code, Device.objects.order_by('name'))
        self.assertEqual(output, 'tenant-group-1activeeth015009e9e9e11000base-t')
        query_count = len(queries)

        for i in range(2, 5):
            create_device(i)
        with CaptureQueriesContext(connection) as queries:
            self.render(template_code, Device.objects.order_by('name'))
        self.assertEqual(len(queries), query_count)

    def test_only_fields_read_are_loaded(self):
        create_test_device('Device 1', site=self.sites[0])
        # The primary keys of the objects, then the objects themselves
        with self.assertNumQueries(2):
            output = self.render('{% for d in objects %}{{ d.name }}{% endfor %}', Device.objects.all())
        self.assertEqual(output, 'Device 1')

    @patch('utilities.template_objects.TEMPLATE_OBJECTS_CHUNK_SIZE', 2)
    def test_reverse_relations_are_grouped_as_read(self):
        devices = [create_test_device(f'Device {i}', site=self.sites[0]) for i in range(1, 4)]
        interfaces = [Interface.objects.create(device=device, name='eth0', type='1000base-t') for device in devices]
        state = RestrictedRenderState(self.superuser)
        batch = _Batch(Device, [device.pk for device in devices], state, state.cache)

        # Reading a list groups its objects with those of the lists which follow, up to one chunk
        batch.get_related(devices[0].pk, 'interfaces')
        self.assertEqual(set(state.cache), {(Interface, interfaces[0].pk), (Interface, interfaces[1].pk)})
        self.assertIs(state.cache[(Interface, interfaces[0].pk)], state.cache[(Interface, interfaces[1].pk)])
        batch.get_related(devices[2].pk, 'interfaces')
        self.assertIn((Interface, interfaces[2].pk), state.cache)

    @patch('utilities.template_objects.TEMPLATE_OBJECTS_CHUNK_SIZE', 2)
    def test_long_lists_retain_nothing(self):
        for i in range(1, 4):
            device = create_test_device(f'Device {i}', site=self.sites[i % 2])
            Interface.objects.create(device=device, name='eth0', type='1000base-t')
        state = RestrictedRenderState(self.superuser)
        output = render_jinja2(
            '{% for d in objects %}{{ d.site.status.value }}{{ d.interfaces.first().name }} {% endfor %}',
            {'objects': get_template_objects(Device.objects.all(), state)},
            restricted=state,
        )
        self.assertEqual(output, 'activeeth0 activeeth0 activeeth0 ')
        self.assertEqual(state.cache, {})


class QueryTest(TestCase):

    @classmethod
    def setUpTestData(cls):
        Site.objects.bulk_create([Site(name=f'Site {i}', slug=f'site-{i}') for i in range(1, 4)])
        site = Site.objects.get(slug='site-1')
        location = Location.objects.create(name='Location 1', slug='location-1', site=site)
        device = create_test_device('Device 1', site=site, location=location)
        interface = Interface.objects.create(device=device, name='Bu1', type='lag')
        IPAddress.objects.create(address='192.0.2.1/24', assigned_object=interface)
        IPAddress.objects.create(address='192.0.2.2/24')
        cls.superuser = User.objects.create_user(username='superuser', is_superuser=True)

    def render(self, template_code, user=None, max_results=None):
        state = RestrictedRenderState(user or self.superuser, max_results=max_results)
        return render_jinja2(template_code, {}, restricted=state)

    def test_query(self):
        cases = (
            ('{{ query("dcim.site") | map(attribute="name") | join(",") }}', 'Site 1,Site 2,Site 3'),
            ('{{ query("dcim.site", slug="site-2") | map(attribute="name") | join(",") }}', 'Site 2'),
            ('{{ query("dcim.site", slug=["site-1", "site-3"]) | map(attribute="slug") | join }}', 'site-1site-3'),
            ('{{ query("dcim.site", ordering="-name") | map(attribute="name") | join(",") }}', 'Site 3,Site 2,Site 1'),
            ('{{ query("dcim.site", ordering=["-name"]).first().name }}', 'Site 3'),
            ('{{ query("DCIM.Site", q="Site 2").first().slug }}', 'site-2'),
            ('{{ query("ipam.ipaddress", parent="192.0.2.0/24", interface="Bu1").first().address }}', '192.0.2.1/24'),
            ('{{ query("ipam.ipaddress", parent="192.0.2.0/24").count() }}', '2'),
            ('{{ query("ipam.ipaddress", assigned_to_interface=False).first().address }}', '192.0.2.2/24'),
            # IP addresses and dates are passed as they appear in a REST API query string
            ('{{ query("ipam.ipaddress", parent=query("ipam.ipaddress").first().address.cidr).count() }}', '2'),
            ('{{ query("ipam.ipaddress", created__gte=query("ipam.ipaddress").first().created).count() }}', '2'),
            ('{{ query("dcim.device").first().site.name }}', 'Site 1'),
            ('{{ query("dcim.site", slug="none") | length }}', '0'),
            ('{{ query("dcim.site", slug=[]) | length }}/{{ query("dcim.site", slug=[]).count() }}', '0/0'),
            ('{{ query("dcim.site", slug="site-2" | e).first().name }}', 'Site 2'),
            ('{{ query("dcim.devicetype", model="Device Type 1").first().model }}', 'Device Type 1'),
            ('{{ query("dcim.location").first().device_count }}', '1'),
            ('{{ query("dcim.site", status=query("dcim.site").first().status).count() }}', '3'),
        )
        for template_code, expected in cases:
            with self.subTest(template_code=template_code):
                self.assertEqual(self.render(template_code), expected)

    def test_results_are_restricted(self):
        user = User.objects.create_user(username='user')
        grant_view(user, Site, {'slug': 'site-2'})
        self.assertEqual(self.render('{{ query("dcim.site") | map(attribute="name") | join(",") }}', user), 'Site 2')
        self.assertEqual(self.render('{{ query("dcim.site").count() }}', user), '1')

    def test_results_respect_sharing(self):
        user = User.objects.create_user(username='user')
        other = User.objects.create_user(username='other')
        grant_view(user, SavedFilter)
        for name, owner, shared in (('Own', user, False), ('Shared', other, True), ('Private', other, False)):
            SavedFilter.objects.create(name=name, slug=name.lower(), user=owner, shared=shared, parameters={})
        template_code = '{{ query("extras.savedfilter", ordering="name") | map(attribute="name") | join(",") }}'
        self.assertEqual(self.render(template_code, user), 'Own,Shared')
        self.assertEqual(self.render(template_code), 'Own,Private,Shared')

        state = RestrictedRenderState(user)
        private = SavedFilter.objects.get(slug='private')
        self.assertEqual(list(get_template_objects(SavedFilter.objects.filter(pk=private.pk), state)), [])

    def test_limit(self):
        self.assertEqual(self.render('{{ query("dcim.site", limit=2) | length }}'), '2')
        self.assertEqual(self.render('{{ query("dcim.site", limit=2).count() }}'), '3')
        self.assertEqual(self.render('{{ query("dcim.site", limit=2)[:3] | length }}'), '2')
        self.assertEqual(self.render('{{ query("dcim.site", limit=2)[1:3] | map(attribute="name") | join }}'), 'Site 2')

    def test_max_results(self):
        # Counting doesn't load the objects, so the maximum doesn't apply
        self.assertEqual(self.render('{{ query("dcim.site").count() }}', max_results=2), '3')
        self.assertEqual(self.render('{{ query("dcim.site") | length }}', max_results=2), '3')
        self.assertEqual(self.render('{{ query("dcim.site", limit=2) | join }}', max_results=2), 'Site 1Site 2')
        # An index, a slice or first() within the maximum loads only the objects it needs
        self.assertEqual(self.render('{{ query("dcim.site")[:2] | length }}', max_results=2), '2')
        self.assertEqual(self.render('{{ query("dcim.site")[1].name }}', max_results=2), 'Site 2')
        self.assertEqual(self.render('{{ query("dcim.site").first().name }}', max_results=2), 'Site 1')
        for template_code in (
            '{{ query("dcim.site") | join }}',
            '{% for site in query("dcim.site") %}{% endfor %}',
            '{{ query("dcim.site")[:3] | join }}',
            '{{ query("dcim.site")[2] }}',
            '{{ query("dcim.site")[-1] }}',
        ):
            with self.subTest(template_code=template_code):
                with self.assertRaisesMessage(TemplateRuntimeError, 'more than 2 objects'):
                    self.render(template_code, max_results=2)
        with self.assertRaisesMessage(TemplateRuntimeError, 'no greater than 2'):
            self.render('{{ query("dcim.site", limit=3) }}', max_results=2)

        # Without a maximum, any number of objects can be loaded
        self.assertEqual(self.render('{{ query("dcim.site", limit=5) | length }}'), '3')
        self.assertEqual(self.render('{{ query("dcim.site")[-1].name }}'), 'Site 3')

    def test_slices(self):
        cases = (
            ('{{ query("dcim.site")[1:] | map(attribute="name") | join(",") }}', 'Site 2,Site 3'),
            ('{{ query("dcim.site")[::2] | map(attribute="name") | join(",") }}', 'Site 1,Site 3'),
            ('{{ query("dcim.site")[1:].count() }}', '2'),
            ('{{ query("dcim.site")[5:] | length }}', '0'),
            ('{{ query("dcim.site")[5] is defined }}', 'False'),
        )
        for template_code, expected in cases:
            with self.subTest(template_code=template_code):
                self.assertEqual(self.render(template_code), expected)

    @patch('utilities.template_objects.TEMPLATE_OBJECTS_CHUNK_SIZE', 2)
    def test_chunked_iteration(self):
        state = RestrictedRenderState(self.superuser)
        objects = get_template_objects(Site.objects.order_by('-name'), state)
        with patch('utilities.template_objects._load_objects', wraps=_load_objects) as load_objects:
            self.assertEqual([site['name'] for site in objects], ['Site 3', 'Site 2', 'Site 1'])
            self.assertEqual([len(call.args[1]) for call in load_objects.call_args_list], [2, 1])
            # A list longer than one chunk isn't retained, so iterating it again loads it again
            self.assertEqual(len([site for site in objects]), 3)
            self.assertEqual(load_objects.call_count, 4)
        self.assertEqual(state.cache, {})

    @patch('utilities.template_objects.TEMPLATE_OBJECTS_CHUNK_SIZE', 2)
    def test_reverse_iteration(self):
        state = RestrictedRenderState(self.superuser)
        objects = get_template_objects(Site.objects.order_by('name'), state)
        with patch('utilities.template_objects._load_objects', wraps=_load_objects) as load_objects:
            self.assertEqual([site['name'] for site in reversed(objects)], ['Site 3', 'Site 2', 'Site 1'])
            self.assertEqual([len(call.args[1]) for call in load_objects.call_args_list], [1, 2])
        self.assertEqual(
            self.render('{{ query("dcim.site") | reverse | map(attribute="name") | join(",") }}'),
            'Site 3,Site 2,Site 1'
        )

    def test_filters_using_the_request(self):
        SavedFilter.objects.create(name='Filter 1', slug='filter-1', user=self.superuser, shared=False, parameters={})
        self.assertEqual(self.render('{{ query("extras.savedfilter", usable=True) | length }}'), '1')

    def test_saved_filters(self):
        saved_filter = SavedFilter.objects.create(
            name='Filter 1', slug='filter-1', user=self.superuser, shared=True, parameters={'slug': ['site-2']}
        )
        self.assertEqual(self.render('{{ query("dcim.site", filter="filter-1").first().name }}'), 'Site 2')
        template_code = f'{{{{ query("dcim.site", filter_id={saved_filter.pk}) | map(attribute="name") | join }}}}'
        self.assertEqual(self.render(template_code), 'Site 2')

    def test_iterable_filter_values(self):
        cases = (
            ('{{ query("dcim.site", id=query("dcim.site", ordering="-name") | map(attribute="id")) | length }}', '3'),
            ('{{ query("dcim.site", slug=query("dcim.site", slug="none") | map(attribute="slug")) | length }}', '0'),
        )
        for template_code, expected in cases:
            with self.subTest(template_code=template_code):
                self.assertEqual(self.render(template_code), expected)

    def test_max_results_counts_objects(self):
        """
        The maximum applies to objects rather than rows, which repeat an object ordered by a many-to-many field.
        """
        tags = [Tag.objects.create(name=f'Tag {i}', slug=f'tag-{i}') for i in range(1, 3)]
        for site in Site.objects.all():
            site.tags.set(tags)
        template_code = '{{ query("dcim.site", ordering="tags") | map(attribute="name") | sort | join(",") }}'
        self.assertEqual(self.render(template_code, max_results=3), 'Site 1,Site 2,Site 3')
        with self.assertRaisesMessage(TemplateRuntimeError, 'more than 2 objects'):
            self.render(template_code, max_results=2)

    def test_change_records_for_uninstalled_models(self):
        site = Site.objects.get(slug='site-1')
        object_type = ObjectType.objects.get_for_model(Site)
        uninstalled_type = ContentType.objects.create(app_label='uninstalled', model='thing')
        for changed_object_type in (object_type, uninstalled_type):
            ObjectChange.objects.create(
                user_name='user', request_id=uuid.uuid4(), action=ObjectChangeActionChoices.ACTION_CREATE,
                changed_object_type=changed_object_type, changed_object_id=site.pk, object_repr='Site 1',
            )
        output = self.render('{{ query("core.objectchange") | map(attribute="changed_object.name") | join(",") }}')
        self.assertEqual(output, 'Site 1')

    def test_invalid_queries(self):
        for template_code in (
            '{{ query("dcim.nonexistent") }}',
            '{{ query("nonexistent") }}',
            '{{ query(5) }}',
            '{{ query("dcim.site", slug="") }}',
            '{{ query("dcim.cablepath") }}',
            '{{ query("dcim.site", nonexistent="x") }}',
            '{{ query("dcim.site", id="abc") }}',
            '{{ query("dcim.site", ordering="nonexistent") }}',
            '{{ query("dcim.site", ordering=5) }}',
            '{{ query("dcim.site", ordering=[none]) }}',
            '{{ query("dcim.site", limit=0) }}',
            '{{ query("dcim.site", limit="1") }}',
            '{{ query("dcim.site", slug={"a": 1}) }}',
            '{{ query("dcim.site", id=query("dcim.site").first()) }}',
        ):
            with self.subTest(template_code=template_code):
                with self.assertRaises(TemplateRuntimeError):
                    self.render(template_code)

    def test_requires_user(self):
        with self.assertRaises(UndefinedError):
            render_jinja2('{{ query("dcim.site") }}', {}, restricted=RestrictedRenderState())
        with self.assertRaises(UndefinedError):
            render_jinja2('{{ query("dcim.site") }}', {})

    def test_internals_are_inaccessible(self):
        with self.assertRaises(SecurityError):
            self.render('{{ query.__closure__ }}')


class ToTemplateDataTest(SimpleTestCase):

    def test_native_values(self):
        values = (
            netaddr.IPNetwork('192.0.2.1/24'),
            netaddr.IPAddress('192.0.2.1'),
            datetime.datetime(2026, 12, 5, 14, 30, tzinfo=datetime.UTC),
            datetime.date(2026, 12, 5),
            datetime.time(14, 30),
            datetime.timedelta(days=1),
        )
        for value in values:
            with self.subTest(value=value):
                self.assertIs(to_template_data(value), value)

    def test_str_subclasses(self):
        # Unlike a StrEnum, str() of this member gives 'Status.ACTIVE'
        class Status(str, Enum):  # noqa: UP042
            ACTIVE = 'active'

        for value, expected in ((mark_safe('safe'), 'safe'), (Status.ACTIVE, 'active')):
            with self.subTest(value=value):
                result = to_template_data(value)
                self.assertIs(type(result), str)
                self.assertEqual(result, expected)
