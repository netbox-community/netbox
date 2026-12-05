import datetime
import json
from enum import Enum
from unittest.mock import patch

import netaddr
from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.test import SimpleTestCase, TestCase
from django.test.utils import CaptureQueriesContext
from django.utils.safestring import mark_safe
from jinja2 import TemplateRuntimeError, UndefinedError
from jinja2.sandbox import SecurityError

from core.models import ObjectType
from dcim.models import Cable, Device, Interface, Location, Site
from extras.models import SavedFilter
from ipam.models import IPAddress
from tenancy.models import Tenant, TenantGroup
from users.models import ObjectPermission, User
from utilities.jinja2 import RestrictedRenderState, render_jinja2
from utilities.template_objects import (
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
        with self.assertNumQueries(0):
            data = get_template_context_data(context)
        self.assertEqual(data['device']['name'], 'Device 1')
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

    def test_truthiness_does_not_fetch(self):
        state = RestrictedRenderState(self.superuser)
        context = {'object': get_template_object(self.device, state)}
        with CaptureQueriesContext(connection) as queries:
            output = render_jinja2(
                '{% if object.tenant %}{{ object.tenant.name }}{% endif %}', context, restricted=state
            )
        self.assertEqual(output, 'Tenant 1')
        self.assertEqual(len(queries), 0)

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
        with self.assertRaises(UndefinedError):
            self.render('{{ object.tenant.group.slug }}', user=user, object=self.device)

        grant_view(user, Tenant)
        user = User.objects.get(pk=user.pk)  # Clear the cached permissions
        self.assertEqual(self.render('{{ object.tenant.group.slug }}', user=user, object=self.device), 'corp')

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
        render_jinja2('{% for i in object.interfaces %}{% endfor %}', {
            'object': get_template_object(self.device, state),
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
        )
        for template_code, expected in cases:
            with self.subTest(template_code=template_code):
                self.assertEqual(self.render(template_code), expected)

    def test_results_are_restricted(self):
        user = User.objects.create_user(username='user')
        grant_view(user, Site, {'slug': 'site-2'})
        self.assertEqual(self.render('{{ query("dcim.site") | map(attribute="name") | join(",") }}', user), 'Site 2')
        self.assertEqual(self.render('{{ query("dcim.site").count() }}', user), '1')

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
