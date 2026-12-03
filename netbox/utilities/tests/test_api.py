from unittest.mock import patch

from django.contrib.contenttypes.prefetch import GenericPrefetch
from django.db.models import Prefetch
from django.test import Client, RequestFactory, TestCase, override_settings, tag
from django.urls import reverse, set_script_prefix
from drf_spectacular.drainage import GENERATOR_STATS
from drf_spectacular.generators import SchemaGenerator
from drf_spectacular.openapi import AutoSchema
from rest_framework import status
from rest_framework.serializers import Serializer

from core.api.schema import NetBoxAutoSchema
from core.models import ObjectType
from dcim.api.serializers import DeviceSerializer, SiteSerializer
from dcim.api.views import InterfaceViewSet
from dcim.models import Interface, Region, Site
from extras.choices import CustomFieldTypeChoices
from extras.models import CustomField
from ipam.api.serializers import VLANSerializer
from ipam.models import VLAN, IPAddress
from netbox.api.fields import SerializedPKRelatedField
from netbox.api.serializers import BaseModelSerializer
from netbox.config import get_config
from netbox.plugins import register_serializer_resolver
from netbox.registry import registry
from users.api.serializers import UserSerializer
from users.models import Group, ObjectPermission, User
from utilities.api import (
    _get_viewset_for_model,
    get_field_path_error,
    get_fields_for_serializer,
    get_prefetches_for_serializer,
    get_serializer_for_model,
    get_view_name,
    is_api_request,
    is_graphql_request,
    parse_field_paths,
)
from utilities.testing import APITestCase, create_test_device, disable_warnings


class WritableNestedSerializerTestCase(APITestCase):
    """
    Test the operation of WritableNestedSerializer using VLANSerializer as our test subject.
    """

    def setUp(self):
        super().setUp()

        self.region_a = Region.objects.create(name='Region A', slug='region-a')
        self.site1 = Site.objects.create(region=self.region_a, name='Site 1', slug='site-1')
        self.site2 = Site.objects.create(region=self.region_a, name='Site 2', slug='site-2')

    def test_related_by_pk(self):
        data = {
            'vid': 100,
            'name': 'Test VLAN 100',
            'site': self.site1.pk,
        }
        url = reverse('ipam-api:vlan-list')
        self.add_permissions('ipam.add_vlan')

        response = self.client.post(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_201_CREATED)
        self.assertEqual(response.data['site']['id'], self.site1.pk)
        vlan = VLAN.objects.get(pk=response.data['id'])
        self.assertEqual(vlan.site, self.site1)

    def test_related_by_pk_no_match(self):
        data = {
            'vid': 100,
            'name': 'Test VLAN 100',
            'site': 999,
        }
        url = reverse('ipam-api:vlan-list')
        self.add_permissions('ipam.add_vlan')

        with disable_warnings('django.request'):
            response = self.client.post(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(VLAN.objects.count(), 0)
        self.assertTrue(response.data['site'][0].startswith("Related object not found"))

    def test_related_by_attributes(self):
        data = {
            'vid': 100,
            'name': 'Test VLAN 100',
            'site': {
                'name': 'Site 1'
            },
        }
        url = reverse('ipam-api:vlan-list')
        self.add_permissions('ipam.add_vlan', 'dcim.view_site')

        response = self.client.post(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_201_CREATED)
        self.assertEqual(response.data['site']['id'], self.site1.pk)
        vlan = VLAN.objects.get(pk=response.data['id'])
        self.assertEqual(vlan.site, self.site1)

    def test_related_by_attributes_no_match(self):
        data = {
            'vid': 100,
            'name': 'Test VLAN 100',
            'site': {
                'name': 'Site X'
            },
        }
        url = reverse('ipam-api:vlan-list')
        self.add_permissions('ipam.add_vlan', 'dcim.view_site')

        with disable_warnings('django.request'):
            response = self.client.post(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(VLAN.objects.count(), 0)
        self.assertTrue(response.data['site'][0].startswith("Related object not found"))

    def test_related_by_attributes_multiple_matches(self):
        data = {
            'vid': 100,
            'name': 'Test VLAN 100',
            'site': {
                'region': {
                    "name": "Region A",
                },
            },
        }
        url = reverse('ipam-api:vlan-list')
        self.add_permissions('ipam.add_vlan', 'dcim.view_site')

        with disable_warnings('django.request'):
            response = self.client.post(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(VLAN.objects.count(), 0)
        self.assertTrue(response.data['site'][0].startswith("Multiple objects match"))

    def test_related_by_pk_without_view_permission(self):
        """
        Referencing a related object by its numeric ID must be permitted even if the user has not been granted
        permission to view the object.
        """
        data = {
            'vid': 100,
            'name': 'Test VLAN 100',
            'site': self.site1.pk,
        }
        url = reverse('ipam-api:vlan-list')
        self.add_permissions('ipam.add_vlan')

        response = self.client.post(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_201_CREATED)
        self.assertEqual(response.data['site']['id'], self.site1.pk)
        vlan = VLAN.objects.get(pk=response.data['id'])
        self.assertEqual(vlan.site, self.site1)

    def test_related_by_id_attribute_without_view_permission(self):
        """
        Referencing a related object by a dictionary containing only its numeric ID is equivalent to referencing it
        by ID directly, and must be permitted even without view permission.
        """
        data = {
            'vid': 100,
            'name': 'Test VLAN 100',
            'site': {
                'id': self.site1.pk
            },
        }
        url = reverse('ipam-api:vlan-list')
        self.add_permissions('ipam.add_vlan')

        response = self.client.post(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_201_CREATED)
        self.assertEqual(response.data['site']['id'], self.site1.pk)
        vlan = VLAN.objects.get(pk=response.data['id'])
        self.assertEqual(vlan.site, self.site1)

    def test_related_by_attributes_without_view_permission(self):
        """
        Referencing a related object by a dictionary of attributes must enforce the user's view permissions,
        preventing enumeration of objects the user is not permitted to see.
        """
        data = {
            'vid': 100,
            'name': 'Test VLAN 100',
            'site': {
                'name': 'Site 1'
            },
        }
        url = reverse('ipam-api:vlan-list')
        self.add_permissions('ipam.add_vlan')

        with disable_warnings('django.request'):
            response = self.client.post(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(VLAN.objects.count(), 0)
        self.assertTrue(response.data['site'][0].startswith("Related object not found"))

    def test_related_by_attributes_constrained_view_permission(self):
        """
        When a user's view permission is constrained, only objects matching the constraint may be referenced by
        attributes.
        """
        data = {
            'vid': 100,
            'name': 'Test VLAN 100',
            'site': {
                'name': 'Site 2'
            },
        }
        url = reverse('ipam-api:vlan-list')
        # Grant view permission only for Site 1
        self.add_permissions('ipam.add_vlan')
        obj_perm = ObjectPermission(name='Constrained view', constraints={'name': 'Site 1'}, actions=['view'])
        obj_perm.save()
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(Site))

        # Referencing Site 2 by attributes must fail, as the user cannot view it
        with disable_warnings('django.request'):
            response = self.client.post(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(VLAN.objects.count(), 0)
        self.assertTrue(response.data['site'][0].startswith("Related object not found"))

        # Referencing Site 1 by attributes must succeed
        data['site'] = {'name': 'Site 1'}
        response = self.client.post(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_201_CREATED)
        self.assertEqual(response.data['site']['id'], self.site1.pk)

    def test_related_by_invalid(self):
        data = {
            'vid': 100,
            'name': 'Test VLAN 100',
            'site': 'XXX',
        }
        url = reverse('ipam-api:vlan-list')
        self.add_permissions('ipam.add_vlan')

        with disable_warnings('django.request'):
            response = self.client.post(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(VLAN.objects.count(), 0)


class APIPaginationTestCase(APITestCase):
    user_permissions = ('dcim.view_site',)

    @classmethod
    def setUpTestData(cls):
        cls.url = reverse('dcim-api:site-list')

        # Create a large number of Sites for testing
        Site.objects.bulk_create([
            Site(name=f'Site {i}', slug=f'site-{i}') for i in range(1, 101)
        ])

    def test_default_page_size(self):
        response = self.client.get(self.url, format='json', **self.header)
        page_size = get_config().PAGINATE_COUNT
        self.assertLess(page_size, 100, "Default page size not sufficient for data set")

        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(response.data['count'], 100)
        self.assertTrue(response.data['next'].endswith(f'?limit={page_size}&offset={page_size}'))
        self.assertIsNone(response.data['previous'])
        self.assertEqual(len(response.data['results']), page_size)

    @override_settings(MAX_PAGE_SIZE=30)
    def test_default_page_size_with_small_max_page_size(self):
        response = self.client.get(self.url, format='json', **self.header)
        page_size = get_config().MAX_PAGE_SIZE
        self.assertLess(page_size, 100, "Default page size not sufficient for data set")

        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(response.data['count'], 100)
        self.assertTrue(response.data['next'].endswith(f'?limit={page_size}&offset={page_size}'))
        self.assertIsNone(response.data['previous'])
        self.assertEqual(len(response.data['results']), page_size)

    def test_custom_page_size(self):
        response = self.client.get(f'{self.url}?limit=10', format='json', **self.header)

        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(response.data['count'], 100)
        self.assertTrue(response.data['next'].endswith('?limit=10&offset=10'))
        self.assertIsNone(response.data['previous'])
        self.assertEqual(len(response.data['results']), 10)

    @override_settings(MAX_PAGE_SIZE=80)
    def test_max_page_size(self):
        response = self.client.get(f'{self.url}?limit=0', format='json', **self.header)

        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(response.data['count'], 100)
        self.assertTrue(response.data['next'].endswith('?limit=80&offset=80'))
        self.assertIsNone(response.data['previous'])
        self.assertEqual(len(response.data['results']), 80)

    @override_settings(MAX_PAGE_SIZE=0)
    def test_max_page_size_disabled(self):
        response = self.client.get(f'{self.url}?limit=0', format='json', **self.header)

        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(response.data['count'], 100)
        self.assertIsNone(response.data['next'])
        self.assertIsNone(response.data['previous'])
        self.assertEqual(len(response.data['results']), 100)

    def test_cursor_pagination(self):
        """Basic cursor pagination returns results ordered by PK with correct next link."""
        first_pk = Site.objects.order_by('pk').values_list('pk', flat=True).first()
        response = self.client.get(f'{self.url}?start={first_pk}&limit=10', format='json', **self.header)

        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertIsNone(response.data['count'])
        self.assertIsNone(response.data['previous'])
        self.assertEqual(len(response.data['results']), 10)

        # Results should be ordered by PK
        pks = [r['id'] for r in response.data['results']]
        self.assertEqual(pks, sorted(pks))

        # Next link should use start parameter
        last_pk = pks[-1]
        self.assertIn(f'start={last_pk + 1}', response.data['next'])
        self.assertIn('limit=10', response.data['next'])

    def test_cursor_pagination_last_page(self):
        """Cursor pagination returns null next link when fewer results than limit."""
        last_pk = Site.objects.order_by('pk').values_list('pk', flat=True).last()
        response = self.client.get(f'{self.url}?start={last_pk}&limit=10', format='json', **self.header)

        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(len(response.data['results']), 1)
        self.assertIsNone(response.data['next'])
        self.assertIsNone(response.data['previous'])

    def test_cursor_pagination_no_results(self):
        """Cursor pagination beyond all PKs returns empty results."""
        max_pk = Site.objects.order_by('pk').values_list('pk', flat=True).last()
        response = self.client.get(f'{self.url}?start={max_pk + 1000}&limit=10', format='json', **self.header)

        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(len(response.data['results']), 0)
        self.assertIsNone(response.data['next'])

    def test_cursor_and_offset_conflict(self):
        """Specifying both start and offset returns a 400 error."""
        with disable_warnings('django.request'):
            response = self.client.get(f'{self.url}?start=1&offset=10', format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)

    def test_cursor_and_ordering_conflict(self):
        """Specifying both start and ordering returns a 400 error."""
        with disable_warnings('django.request'):
            response = self.client.get(f'{self.url}?start=1&ordering=name', format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)

    def test_cursor_negative_start(self):
        """Negative start value returns a 400 error."""
        with disable_warnings('django.request'):
            response = self.client.get(f'{self.url}?start=-1', format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)

    def test_cursor_with_filters(self):
        """Cursor pagination works alongside other query filters."""
        response = self.client.get(f'{self.url}?start=0&limit=10&name=Site 1', format='json', **self.header)

        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertIsNone(response.data['count'])
        results = response.data['results']
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]['name'], 'Site 1')

    def test_offset_multi_page_traversal(self):
        """Traverse all 100 objects using offset pagination and verify complete, non-overlapping coverage."""
        collected_pks = []
        url = f'{self.url}?limit=10'

        while url:
            response = self.client.get(url, format='json', **self.header)
            self.assertHttpStatus(response, status.HTTP_200_OK)
            self.assertEqual(response.data['count'], 100)
            collected_pks.extend(r['id'] for r in response.data['results'])
            url = response.data['next']

        # Should have collected exactly 100 unique objects
        self.assertEqual(len(set(collected_pks)), 100)

    def test_cursor_multi_page_traversal(self):
        """Traverse all 100 objects using cursor pagination and verify complete, non-overlapping coverage."""
        collected_pks = []
        first_pk = Site.objects.order_by('pk').values_list('pk', flat=True).first()
        url = f'{self.url}?start={first_pk}&limit=10'

        while url:
            response = self.client.get(url, format='json', **self.header)
            self.assertHttpStatus(response, status.HTTP_200_OK)
            self.assertIsNone(response.data['count'])
            self.assertIsNone(response.data['previous'])

            page_pks = [r['id'] for r in response.data['results']]

            # Each page should be ordered by PK
            self.assertEqual(page_pks, sorted(page_pks))

            # No overlap with previously collected PKs
            self.assertFalse(set(page_pks) & set(collected_pks))

            collected_pks.extend(page_pks)
            url = response.data['next']

        # Should have collected exactly 100 unique objects
        self.assertEqual(len(set(collected_pks)), 100)

        # Full result set should be in PK order
        self.assertEqual(collected_pks, sorted(collected_pks))


class APIOrderingTestCase(APITestCase):
    user_permissions = ('dcim.view_site',)

    @classmethod
    def setUpTestData(cls):
        cls.url = reverse('dcim-api:site-list')

        sites = (
            Site(name='Site 1', slug='site-1', facility='C', description='Z'),
            Site(name='Site 2', slug='site-2', facility='C', description='Y'),
            Site(name='Site 3', slug='site-3', facility='B', description='X'),
            Site(name='Site 4', slug='site-4', facility='B', description='W'),
            Site(name='Site 5', slug='site-5', facility='A', description='V'),
            Site(name='Site 6', slug='site-6', facility='A', description='U'),
        )
        Site.objects.bulk_create(sites)

    def test_default_order(self):
        response = self.client.get(self.url, format='json', **self.header)

        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(response.data['count'], 6)
        self.assertListEqual(
            [s['name'] for s in response.data['results']],
            ['Site 1', 'Site 2', 'Site 3', 'Site 4', 'Site 5', 'Site 6']
        )

    def test_order_single_field(self):
        response = self.client.get(f'{self.url}?ordering=description', format='json', **self.header)

        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(response.data['count'], 6)
        self.assertListEqual(
            [s['name'] for s in response.data['results']],
            ['Site 6', 'Site 5', 'Site 4', 'Site 3', 'Site 2', 'Site 1']
        )

    def test_order_reversed(self):
        response = self.client.get(f'{self.url}?ordering=-name', format='json', **self.header)

        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(response.data['count'], 6)
        self.assertListEqual(
            [s['name'] for s in response.data['results']],
            ['Site 6', 'Site 5', 'Site 4', 'Site 3', 'Site 2', 'Site 1']
        )

    def test_order_multiple_fields(self):
        response = self.client.get(f'{self.url}?ordering=facility,name', format='json', **self.header)

        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(response.data['count'], 6)
        self.assertListEqual(
            [s['name'] for s in response.data['results']],
            ['Site 5', 'Site 6', 'Site 3', 'Site 4', 'Site 1', 'Site 2']
        )


class APIDocsTestCase(TestCase):

    def setUp(self):
        self.client = Client()

        # Populate a CustomField to activate CustomFieldSerializer
        object_type = ObjectType.objects.get_for_model(Site)
        self.cf_text = CustomField(type=CustomFieldTypeChoices.TYPE_TEXT, name='test')
        self.cf_text.save()
        self.cf_text.object_types.set([object_type])
        self.cf_text.save()

    def test_api_docs(self):

        url = reverse('api_docs')
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)

        url = reverse('schema')
        with GENERATOR_STATS.silence():  # Suppress schema generator warnings
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200)

    def test_schema_optional_fields(self):
        with GENERATOR_STATS.silence():
            schema = SchemaGenerator().get_schema(request=None, public=True)
        components = schema['components']['schemas']

        # The include parameter is documented alongside fields, omit, and brief
        for path in ('/api/dcim/devices/', '/api/dcim/devices/{id}/'):
            parameters = [parameter['name'] for parameter in schema['paths'][path]['get']['parameters']]
            self.assertIn('include', parameters)

        # Optional fields are documented in response components only, and are never required
        self.assertEqual(components['Device']['properties']['interfaces'], {
            'type': 'array',
            'items': {'$ref': '#/components/schemas/BriefInterface'},
            'readOnly': True,
        })
        self.assertNotIn('interfaces', components['Device']['required'])
        self.assertIn('device_type', components['Device']['required'])
        self.assertNotIn('interfaces', components['BriefDevice']['properties'])
        self.assertNotIn('interfaces', components['WritableDeviceRequest']['properties'])

    def test_schema_optional_fields_keep_selected_fields(self):
        # A response serializer's own selection of fields is kept beside its optional fields
        with patch.object(AutoSchema, '_map_basic_serializer', return_value={}) as map_basic_serializer:
            NetBoxAutoSchema()._map_basic_serializer(DeviceSerializer(fields=['id', 'name']), 'response')
        fields = map_basic_serializer.call_args.args[0].fields
        self.assertEqual(set(fields), {'id', 'name', *DeviceSerializer.Meta.optional_fields})


class ParseFieldPathsTestCase(TestCase):

    def test_parse_field_paths(self):
        self.assertEqual(parse_field_paths([]), {})
        self.assertEqual(
            parse_field_paths(['a', 'b.c', 'b.d.e', 'b']),
            {'a': {}, 'b': {'c': {}, 'd': {'e': {}}}},
        )

    def test_parse_field_paths_pruned(self):
        # A path ending at a field supersedes any paths beneath it
        self.assertEqual(parse_field_paths(['b.c', 'b', 'a.b.c'], prune=True), {'a': {'b': {'c': {}}}, 'b': {}})
        self.assertEqual(parse_field_paths(['a.b', 'a.b.c', 'a.d'], prune=True), {'a': {'b': {}, 'd': {}}})

    def test_parse_field_tree(self):
        tree = {'a': {'b': {}}}
        self.assertIs(parse_field_paths(tree), tree)


class GetFieldPathErrorTestCase(TestCase):

    def test_valid_paths(self):
        for path in (
            'name',
            'interfaces',
            'interfaces.mtu',
            'interfaces.ip_addresses',
            'interfaces.ip_addresses.vrf',
        ):
            with self.subTest(path=path):
                self.assertIsNone(get_field_path_error(DeviceSerializer, path))
                self.assertIsNone(get_field_path_error(DeviceSerializer, path, omit=True))

    def test_valid_paths_to_omit(self):
        for path in ('site.slug', 'primary_ip4.vrf', 'tags.color', 'interfaces.device.name'):
            with self.subTest(path=path):
                self.assertIsNone(get_field_path_error(DeviceSerializer, path, omit=True))

    def test_invalid_paths(self):
        for path, error in (
            ('foo', 'Unknown field: foo'),
            ('interfaces.foo', 'Unknown field: foo'),
            ('interfaces..mtu', 'Unknown field: ""'),
            ('interfaces.ip_addresses.vrf.rd', 'Field paths may not exceed 3 segments.'),
            # Write-only fields are never rendered
            ('replicate_components', 'Unknown field: replicate_components'),
            # Only the objects of optional fields are restricted to those the user may view
            ('site.region', 'Cannot include fields beneath site.'),
            ('tags.color', 'Cannot include fields beneath tags.'),
            ('interfaces.device.name', 'Cannot include fields beneath device.'),
            ('config_context.foo', 'Cannot include fields beneath config_context.'),
        ):
            with self.subTest(path=path):
                self.assertEqual(get_field_path_error(DeviceSerializer, path), error)

    def test_invalid_paths_to_omit(self):
        for path, error in (
            ('site.foo', 'Unknown field: foo'),
            # Generic foreign keys and method fields have no fixed serializer
            ('services.parent.name', 'Cannot select fields beneath parent.'),
            ('config_context.foo', 'Cannot select fields beneath config_context.'),
            ('name.foo', 'Cannot select fields beneath name.'),
        ):
            with self.subTest(path=path):
                self.assertEqual(get_field_path_error(DeviceSerializer, path, omit=True), error)

    def test_annotated_fields_on_nested_objects(self):
        # Values which the viewset annotates only on its own responses (e.g. related object counts) are unavailable
        self.assertEqual(get_field_path_error(SiteSerializer, 'racks.device_count'), 'Unknown field: device_count')
        # Those its queryset annotates are loaded with included objects
        for path in ('locations.device_count', 'locations.rack_count'):
            with self.subTest(path=path):
                self.assertIsNone(get_field_path_error(SiteSerializer, path))
        self.assertEqual(
            get_field_path_error(DeviceSerializer, 'site.circuit_count', omit=True), 'Unknown field: circuit_count'
        )

    def test_write_only_fields(self):
        # Declared write-only, or made so in Meta.extra_kwargs
        self.assertEqual(get_field_path_error(UserSerializer, 'password'), 'Unknown field: password')


class AllFieldsSerializerTestCase(TestCase):
    """
    Field selection on a serializer which declares Meta.fields = '__all__'.
    """
    class RegionSerializer(BaseModelSerializer):
        class Meta:
            model = Region
            fields = '__all__'

    def test_field_paths(self):
        self.assertIsNone(get_field_path_error(self.RegionSerializer, 'name'))
        self.assertIsNone(get_field_path_error(self.RegionSerializer, 'display'))
        self.assertEqual(get_field_path_error(self.RegionSerializer, 'foo'), 'Unknown field: foo')

    def test_get_fields_for_serializer(self):
        fields = get_fields_for_serializer(self.RegionSerializer, omit=['slug'])
        self.assertIn('name', fields)
        self.assertNotIn('slug', fields)
        self.assertNotIn('n', fields)


class GetFieldsForSerializerTestCase(TestCase):

    def test_include_and_omit(self):
        self.assertNotIn('interfaces', get_fields_for_serializer(DeviceSerializer))
        self.assertEqual(
            get_fields_for_serializer(DeviceSerializer, fields=['id', 'name'], include=['interfaces.mtu', 'site']),
            ('id', 'name', 'site', 'interfaces'),
        )
        # A dotted path omits a nested field, not the field containing it
        self.assertEqual(
            get_fields_for_serializer(
                DeviceSerializer, fields=['id', 'name', 'site'], omit=['name', 'site.slug'], include=['interfaces']
            ),
            ('id', 'site', 'interfaces'),
        )


class GetViewNameTestCase(TestCase):

    @tag('regression')
    def test_get_view_name_with_none_queryset(self):
        from rest_framework.viewsets import ReadOnlyModelViewSet

        class MockViewSet(ReadOnlyModelViewSet):
            queryset = None

        view = MockViewSet()
        view.suffix = 'List'

        name = get_view_name(view)
        self.assertEqual(name, 'Mock List')


class GetPrefetchesForSerializerTestCase(TestCase):

    def test_nested_serializer_honors_explicit_fields(self):
        class RegionSerializer(BaseModelSerializer):
            class Meta:
                model = Region
                fields = ('id', 'name', 'parent')
                brief_fields = ('id', 'name')

        class SiteSerializer(BaseModelSerializer):
            region = RegionSerializer(nested=True, fields=('id', 'parent'))

            class Meta:
                model = Site
                fields = ('id', 'name', 'region')

        self.assertListEqual(
            get_prefetches_for_serializer(SiteSerializer),
            ['region', 'region__parent'],
        )

    def test_nested_serializer_honors_explicit_omit(self):
        class RegionSerializer(BaseModelSerializer):
            class Meta:
                model = Region
                fields = ('id', 'name', 'parent')
                brief_fields = ('id', 'name')

        class SiteSerializer(BaseModelSerializer):
            region = RegionSerializer(nested=True, omit=('name',))

            class Meta:
                model = Site
                fields = ('id', 'name', 'region')

        self.assertListEqual(
            get_prefetches_for_serializer(SiteSerializer),
            ['region', 'region__parent'],
        )

    def test_many_nested_serializer_honors_explicit_fields(self):
        class SiteSerializer(BaseModelSerializer):
            class Meta:
                model = Site
                fields = ('id', 'name', 'region')
                brief_fields = ('id', 'name')

        class RegionSerializer(BaseModelSerializer):
            sites = SiteSerializer(nested=True, many=True, fields=('id', 'region'))

            class Meta:
                model = Region
                fields = ('id', 'name', 'sites')

        self.assertListEqual(
            get_prefetches_for_serializer(RegionSerializer),
            ['sites', 'sites__region'],
        )

    def test_nested_serializer_uses_source_for_prefetch_path(self):
        class RegionSerializer(BaseModelSerializer):
            class Meta:
                model = Region
                fields = ('id', 'name', 'parent')
                brief_fields = ('id', 'name')

        class SiteSerializer(BaseModelSerializer):
            region_detail = RegionSerializer(source='region', nested=True, fields=('id', 'parent'))

            class Meta:
                model = Site
                fields = ('id', 'name', 'region_detail')

        self.assertListEqual(
            get_prefetches_for_serializer(SiteSerializer),
            ['region', 'region__parent'],
        )

    def test_serialized_pk_related_field(self):
        class RegionSerializer(BaseModelSerializer):
            class Meta:
                model = Region
                fields = ('id', 'name', 'parent', 'sites')
                brief_fields = ('id', 'parent')

        class SiteSerializer(BaseModelSerializer):
            region = SerializedPKRelatedField(
                queryset=Region.objects.all(),
                serializer=RegionSerializer,
                nested=True,
            )

            class Meta:
                model = Site
                fields = ('id', 'region')

        self.assertListEqual(
            get_prefetches_for_serializer(SiteSerializer),
            ['region', 'region__parent'],
        )

    def test_many_serialized_pk_related_field(self):
        class SiteSerializer(BaseModelSerializer):
            class Meta:
                model = Site
                fields = ('id', 'name', 'region', 'group')
                brief_fields = ('id', 'region')

        class RegionSerializer(BaseModelSerializer):
            sites = SerializedPKRelatedField(
                queryset=Site.objects.all(),
                serializer=SiteSerializer,
                nested=True,
                many=True,
            )

            class Meta:
                model = Region
                fields = ('id', 'sites')

        self.assertListEqual(
            get_prefetches_for_serializer(RegionSerializer),
            ['sites', 'sites__region'],
        )

        self.assertListEqual(
            get_prefetches_for_serializer(RegionSerializer, fields=('id',)),
            [],
        )

        self.assertListEqual(
            get_prefetches_for_serializer(RegionSerializer, omit=('sites',)),
            [],
        )

    def test_many_serialized_pk_related_field_not_nested(self):
        class SiteSerializer(BaseModelSerializer):
            class Meta:
                model = Site
                fields = ('id', 'name', 'region', 'group')
                brief_fields = ('id', 'region')

        class RegionSerializer(BaseModelSerializer):
            sites = SerializedPKRelatedField(
                queryset=Site.objects.all(),
                serializer=SiteSerializer,
                nested=False,
                many=True,
            )

            class Meta:
                model = Region
                fields = ('id', 'sites')

        self.assertListEqual(
            get_prefetches_for_serializer(RegionSerializer),
            ['sites', 'sites__region', 'sites__group'],
        )

    def test_self_referential_serialized_pk_related_field(self):
        class RegionSerializer(BaseModelSerializer):
            class Meta:
                model = Region
                fields = ('id', 'parent', 'children')

        # The field can only name its own serializer once the class exists.
        RegionSerializer._declared_fields['children'] = SerializedPKRelatedField(
            queryset=Region.objects.all(),
            serializer=RegionSerializer,
            many=True,
        )

        self.assertListEqual(
            get_prefetches_for_serializer(RegionSerializer),
            ['parent', 'children'],
        )

    def test_self_referential_serialized_pk_related_field_with_brief_fields(self):
        class RegionSerializer(BaseModelSerializer):
            class Meta:
                model = Region
                fields = ('id', 'sites', 'children')
                brief_fields = ('id', 'sites')

        RegionSerializer._declared_fields['children'] = SerializedPKRelatedField(
            queryset=Region.objects.all(),
            serializer=RegionSerializer,
            nested=True,
            many=True,
        )

        # Re-entering the serializer at brief depth is not a cycle, so brief_fields must expand.
        self.assertListEqual(
            get_prefetches_for_serializer(RegionSerializer),
            ['sites', 'children', 'children__sites'],
        )

    def test_mutually_referential_serialized_pk_related_fields(self):
        class RegionSerializer(BaseModelSerializer):
            class Meta:
                model = Region
                fields = ('id', 'sites')

        class SiteSerializer(BaseModelSerializer):
            region = SerializedPKRelatedField(
                queryset=Region.objects.all(),
                serializer=RegionSerializer,
            )

            class Meta:
                model = Site
                fields = ('id', 'region')

        RegionSerializer._declared_fields['sites'] = SerializedPKRelatedField(
            queryset=Site.objects.all(),
            serializer=SiteSerializer,
            many=True,
        )

        self.assertListEqual(
            get_prefetches_for_serializer(RegionSerializer),
            ['sites', 'sites__region'],
        )

    def test_serializer_class_reused_on_sibling_fields(self):
        class TargetRegionSerializer(BaseModelSerializer):
            class Meta:
                model = Region
                fields = ('id', 'sites')

        class RegionSerializer(BaseModelSerializer):
            parent = SerializedPKRelatedField(
                queryset=Region.objects.all(),
                serializer=TargetRegionSerializer,
            )
            children = SerializedPKRelatedField(
                queryset=Region.objects.all(),
                serializer=TargetRegionSerializer,
                many=True,
            )

            class Meta:
                model = Region
                fields = ('id', 'parent', 'children')

        self.assertListEqual(
            get_prefetches_for_serializer(RegionSerializer),
            ['parent', 'parent__sites', 'children', 'children__sites'],
        )

    def test_reverse_many_to_many_relation_is_prefetched(self):
        class ObjectPermissionSerializer(BaseModelSerializer):
            class Meta:
                model = ObjectPermission
                fields = ('groups',)

        self.assertListEqual(
            get_prefetches_for_serializer(ObjectPermissionSerializer),
            ['groups'],
        )

    def test_reverse_many_to_many_serialized_related_field_is_prefetched(self):
        class GroupSerializer(BaseModelSerializer):
            class Meta:
                model = Group
                fields = ('id', 'name')

        class ObjectPermissionSerializer(BaseModelSerializer):
            groups = SerializedPKRelatedField(
                queryset=Group.objects.all(),
                serializer=GroupSerializer,
                nested=True,
                required=False,
                many=True
            )

            class Meta:
                model = ObjectPermission
                fields = ('id', 'groups')

        self.assertListEqual(
            get_prefetches_for_serializer(ObjectPermissionSerializer),
            ['groups'],
        )


class GetPrefetchesForIncludedFieldsTestCase(APITestCase):

    @staticmethod
    def describe(lookups):
        return [
            (lookup.prefetch_through, lookup.to_attr) if isinstance(lookup, Prefetch) else lookup
            for lookup in lookups
        ]

    def test_related_objects_field(self):
        lookups = get_prefetches_for_serializer(
            DeviceSerializer,
            fields=['id'],
            include=['interfaces.ip_addresses'],
            omit=['interfaces.cable'],
            user=self.user,
        )
        self.assertEqual(self.describe(lookups), [
            # The related objects are prefetched to their own attribute, ahead of the lookups beneath them
            ('interfaces', '_included_interfaces'),
            '_included_interfaces__device',
            ('_included_interfaces__ip_addresses', '_included_ip_addresses'),
        ])

    def test_path_through_forward_relation(self):
        lookups = get_prefetches_for_serializer(DeviceSerializer, fields=['id', 'site'], include=['site.region'])
        self.assertEqual(self.describe(lookups), ['site', 'site__region'])

    def test_declared_prefetches(self):
        # Included objects load the lookups their own viewset declares for the fields they render, ahead of the rest
        lookups = get_prefetches_for_serializer(SiteSerializer, fields=['id'], include=['devices'], user=self.user)
        self.assertEqual(self.describe(lookups), [
            ('devices', '_included_devices'),
            '_included_devices__device_type__manufacturer',
            '_included_devices__virtual_chassis',
        ])

        # A declared Prefetch is copied beneath the included path, keeping its class
        declared = InterfaceViewSet.field_prefetches[('link_peers', 'link_peers_type')][0]
        lookups = get_prefetches_for_serializer(
            DeviceSerializer, fields=['id'], include=['interfaces.link_peers'], user=self.user
        )
        lookup = next(lookup for lookup in lookups if isinstance(lookup, GenericPrefetch))
        self.assertEqual(lookup.prefetch_through, '_included_interfaces__cable__terminations__termination')
        self.assertEqual([qs.model for qs in lookup.querysets], [qs.model for qs in declared.querysets])
        self.assertEqual(declared.prefetch_through, 'cable__terminations__termination')

    def test_restricted_to_viewable_objects(self):
        site = Site.objects.create(name='Site 1', slug='site-1')
        device = create_test_device('Device 1', site=site)
        for i, name in enumerate(('eth0', 'eth1'), start=1):
            interface = Interface.objects.create(device=device, name=name, type='1000base-t')
            IPAddress.objects.create(address=f'192.0.2.{i}/24', assigned_object=interface)

        def get_querysets():
            # Re-fetch the user so that its permissions are re-evaluated
            user = User.objects.get(pk=self.user.pk)
            lookups = get_prefetches_for_serializer(
                DeviceSerializer, fields=['id'], include=['interfaces.ip_addresses'], user=user
            )
            # Clone each queryset, as copying a Prefetch (to prefix its path) leaves an empty result cache
            return {lookup.to_attr: lookup.queryset.all() for lookup in lookups if isinstance(lookup, Prefetch)}

        # Without view permission, nothing is prefetched, including beneath a related object
        for queryset in get_querysets().values():
            self.assertFalse(queryset.exists())

        # With constrained view permission, only the permitted objects are prefetched
        for model, name in ((Interface, 'eth1'), (IPAddress, '')):
            obj_perm = ObjectPermission(name=f'{model.__name__} permission', actions=['view'])
            if name:
                obj_perm.constraints = {'name': name}
            obj_perm.save()
            obj_perm.users.add(self.user)
            obj_perm.object_types.add(ObjectType.objects.get_for_model(model))
        querysets = get_querysets()
        self.assertEqual(list(querysets['_included_interfaces'].values_list('name', flat=True)), ['eth1'])
        self.assertEqual(querysets['_included_ip_addresses'].count(), 2)

    def test_declared_prefetches_with_script_prefix(self):
        # The viewset declaring them is found when NetBox is served beneath a script prefix (e.g. a WSGI SCRIPT_NAME)
        _get_viewset_for_model.cache_clear()
        set_script_prefix('/netbox/')
        try:
            lookups = get_prefetches_for_serializer(SiteSerializer, fields=['id'], include=['devices'], user=self.user)
        finally:
            set_script_prefix('/')
            _get_viewset_for_model.cache_clear()
        self.assertIn('_included_devices__device_type__manufacturer', lookups)

    def test_no_user(self):
        # Without a user to restrict them to, the objects of a RelatedObjectsField are not prefetched
        lookups = get_prefetches_for_serializer(
            DeviceSerializer, fields=['id', 'site'], include=['interfaces', 'site.devices']
        )
        self.assertEqual(lookups, ['site'])


class _ResolvedSerializerA(Serializer):
    pass


class _ResolvedSerializerB(Serializer):
    pass


class SerializerResolverRegistryTestCase(TestCase):
    """
    Verify that a registered serializer resolver is consulted before the
    default import-path lookup in get_serializer_for_model(), scoped to
    the app for which it was registered.
    """

    def setUp(self):
        # Snapshot and clear the resolver mapping so each test starts from a
        # known state and can't leak resolvers into the rest of the suite.
        self._saved_resolvers = dict(registry['serializer_resolvers'])
        registry['serializer_resolvers'].clear()

    def tearDown(self):
        registry['serializer_resolvers'].clear()
        registry['serializer_resolvers'].update(self._saved_resolvers)

    def test_default_lookup_when_no_resolvers_registered(self):
        self.assertIs(get_serializer_for_model(Site), SiteSerializer)

    def test_registered_resolver_overrides_default(self):
        register_serializer_resolver('dcim', lambda model, prefix='': _ResolvedSerializerA)

        self.assertIs(get_serializer_for_model(Site), _ResolvedSerializerA)

    def test_resolver_returning_none_falls_through_to_default(self):
        register_serializer_resolver('dcim', lambda model, prefix='': None)

        self.assertIs(get_serializer_for_model(Site), SiteSerializer)

    def test_resolver_scoped_to_registered_app(self):
        # A resolver registered for dcim must not affect lookups for other apps (e.g. ipam).
        register_serializer_resolver('dcim', lambda model, prefix='': _ResolvedSerializerA)

        self.assertIs(get_serializer_for_model(Site), _ResolvedSerializerA)
        self.assertIs(get_serializer_for_model(VLAN), VLANSerializer)

    def test_per_app_resolvers_are_independent(self):
        register_serializer_resolver('dcim', lambda model, prefix='': _ResolvedSerializerA)
        register_serializer_resolver('ipam', lambda model, prefix='': _ResolvedSerializerB)

        self.assertIs(get_serializer_for_model(Site), _ResolvedSerializerA)
        self.assertIs(get_serializer_for_model(VLAN), _ResolvedSerializerB)

    def test_resolver_receives_prefix(self):
        seen = {}

        def resolver(model, prefix=''):
            seen['prefix'] = prefix
            return _ResolvedSerializerA

        register_serializer_resolver('dcim', resolver)
        get_serializer_for_model(Site, prefix='Nested')

        self.assertEqual(seen['prefix'], 'Nested')

    def test_register_rejects_non_callable(self):
        with self.assertRaises(TypeError):
            register_serializer_resolver('dcim', 'not a callable')

    def test_register_rejects_duplicate_app_registration(self):
        register_serializer_resolver('dcim', lambda model, prefix='': _ResolvedSerializerA)
        with self.assertRaises(ValueError):
            register_serializer_resolver('dcim', lambda model, prefix='': _ResolvedSerializerB)

    def test_raising_resolver_falls_through_to_default(self):
        def broken_resolver(model, prefix=''):
            raise RuntimeError("intentional failure")

        register_serializer_resolver('dcim', broken_resolver)

        with self.assertLogs('netbox.utilities.api', level='ERROR'):
            self.assertIs(get_serializer_for_model(Site), SiteSerializer)

    def test_resolver_returning_non_serializer_falls_through_to_default(self):
        register_serializer_resolver('dcim', lambda model, prefix='': object())

        with self.assertLogs('netbox.utilities.api', level='WARNING'):
            self.assertIs(get_serializer_for_model(Site), SiteSerializer)


class APITrailingSlashTestCase(APITestCase):
    """
    Verify behavior for REST API requests sent to a URL without a trailing slash.

    GET requests should continue to be redirected to the trailing-slash URL (Django's default
    APPEND_SLASH behavior). Write methods (POST/PUT/PATCH/DELETE) should instead receive a 404
    so that the request body is not silently dropped by a redirect.
    """
    model = Site
    user_permissions = ('dcim.view_site', 'dcim.add_site', 'dcim.change_site', 'dcim.delete_site')

    @classmethod
    def setUpTestData(cls):
        cls.site = Site.objects.create(name='Site 1', slug='site-1')

    def _strip_slash(self, url):
        return url.rstrip('/')

    def test_get_redirects(self):
        url = self._strip_slash(reverse('dcim-api:site-list'))
        response = self.client.get(url, **self.header)
        self.assertIn(response.status_code, (301, 302))
        self.assertTrue(response['Location'].endswith('/'))

    def test_post_returns_404(self):
        url = self._strip_slash(reverse('dcim-api:site-list'))
        data = {'name': 'Site 2', 'slug': 'site-2'}
        with disable_warnings('django.request'):
            response = self.client.post(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_404_NOT_FOUND)

    def test_patch_returns_404(self):
        url = self._strip_slash(self._get_detail_url(self.site))
        with disable_warnings('django.request'):
            response = self.client.patch(url, {'name': 'Renamed'}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_404_NOT_FOUND)

    def test_put_returns_404(self):
        url = self._strip_slash(self._get_detail_url(self.site))
        data = {'name': 'Renamed', 'slug': 'renamed'}
        with disable_warnings('django.request'):
            response = self.client.put(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_404_NOT_FOUND)

    def test_delete_returns_404(self):
        url = self._strip_slash(self._get_detail_url(self.site))
        with disable_warnings('django.request'):
            response = self.client.delete(url, **self.header)
        self.assertHttpStatus(response, status.HTTP_404_NOT_FOUND)
        self.assertTrue(Site.objects.filter(pk=self.site.pk).exists())


class IsApiRequestTestCase(TestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def test_returns_true_for_api_path(self):
        request = self.factory.get(reverse('api-root'))
        self.assertTrue(is_api_request(request))

    def test_returns_false_for_non_api_path(self):
        request = self.factory.get('/dcim/interfaces/')
        self.assertFalse(is_api_request(request))

    def test_returns_false_for_path_merely_containing_api(self):
        """
        A path that contains 'api' as a substring, but does not start with the
        API root, must not be classified as an API request.
        """
        request = self.factory.get('/dcim/api-widget/')
        self.assertFalse(is_api_request(request))


class IsGraphqlRequestTestCase(TestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def test_returns_true_for_graphql_json_request(self):
        request = self.factory.post(
            reverse('graphql'),
            data='{"query": "{ __typename }"}',
            content_type='application/json',
        )
        self.assertTrue(is_graphql_request(request))

    def test_returns_false_for_graphql_non_json_request(self):
        """
        The GraphiQL browser UI hits the same path with a non-JSON content
        type; it must not be classified as a GraphQL API request.
        """
        request = self.factory.get(reverse('graphql'))
        self.assertFalse(is_graphql_request(request))

    def test_returns_false_for_non_graphql_path(self):
        request = self.factory.get(reverse('api-root'))
        self.assertFalse(is_graphql_request(request))
