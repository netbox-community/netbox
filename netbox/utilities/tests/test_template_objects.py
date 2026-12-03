import json

from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from jinja2 import UndefinedError
from jinja2.sandbox import SecurityError

from core.models import ObjectType
from dcim.models import Cable, Device, Interface, Location, Site
from ipam.models import IPAddress
from tenancy.models import Tenant, TenantGroup
from users.models import ObjectPermission, User
from utilities.jinja2 import RestrictedRenderState, render_jinja2
from utilities.template_objects import get_template_object, get_template_objects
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
        )
        for template_code, expected in cases:
            with self.subTest(template_code=template_code):
                self.assertEqual(self.render(template_code, object=self.device), expected)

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
