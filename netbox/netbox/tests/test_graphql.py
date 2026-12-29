import functools
import hashlib
import json
import logging
import re
import warnings
from types import SimpleNamespace
from unittest import mock, skipIf

import strawberry
import strawberry_django
from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ImproperlyConfigured
from django.db import connection
from django.db.models import prefetch_related_objects
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from graphql import parse
from rest_framework import status
from strawberry.extensions import QueryDepthLimiter
from strawberry.schema.config import StrawberryConfig
from strawberry.types import Info
from strawberry_django import StrFilterLookup
from strawberry_django.optimizer import DjangoOptimizerExtension

from core.models import DataFile, DataSource, ObjectType
from dcim.choices import LocationStatusChoices
from dcim.graphql.filters import RegionFilter
from dcim.graphql.types import CableTerminationType
from dcim.models import (
    Cable,
    CableTermination,
    CoolingIntake,
    Device,
    DeviceBay,
    DeviceRole,
    DeviceType,
    Interface,
    InventoryItem,
    InventoryItemTemplate,
    Location,
    MACAddress,
    Manufacturer,
    Module,
    ModuleBay,
    ModuleType,
    Platform,
    Rack,
    RackReservation,
    Region,
    Site,
    SiteGroup,
    VirtualChassis,
)
from extras.choices import CustomFieldTypeChoices
from extras.models import ConfigTemplate, CustomField, Dashboard, ExportTemplate, JournalEntry, TableConfig, Tag
from ipam.choices import FHRPGroupProtocolChoices, VLANQinQRoleChoices
from ipam.graphql.types import PrefixType
from ipam.models import ASN, RIR, VLAN, Aggregate, FHRPGroup, FHRPGroupAssignment, IPAddress, Prefix, Service
from netbox.graphql import optimization
from netbox.graphql.extensions import (
    MAX_LOGGED_LENGTH,
    _normalize_query_text,
    _normalized_queries,
    normalize_query,
)
from netbox.graphql.filters import BaseModelFilter, UnrestrictedFilterWarning, warn_unrestricted_filters
from netbox.graphql.optimization import build_gfk_prefetch, optimize_prefetch_queryset
from netbox.graphql.pagination import apply_distinct_window_pagination
from netbox.graphql.scalars import BigInt, BigIntScalar
from netbox.graphql.schema import Query, get_schema_extensions, schema
from netbox.graphql.types import PrimaryObjectType
from netbox.graphql.utils import register_model_graphql_type, splice_extension_bases, validate_extension_final_names
from netbox.registry import registry
from netbox.tests.dummy_plugin.models import DummySiteAttachment
from tenancy.models import Contact, ContactAssignment, ContactRole
from users.models import ObjectPermission, User
from utilities.tables import get_table_for_model
from utilities.testing import APITestCase, APIViewTestCases, TestCase, create_test_device, disable_warnings
from virtualization.models import VirtualMachine, VMInterface
from vpn.choices import L2VPNTypeChoices
from vpn.models import L2VPN, L2VPNTermination


def count_primary_table_queries(queries, table):
    """Count queries that read from `table` as the primary relation (not only as a join)."""
    pattern = re.compile(rf'FROM "{re.escape(table)}"')
    return sum(1 for query_record in queries if pattern.search(query_record['sql']))


@functools.cache
def get_unoptimized_schema():
    """
    Return the NetBox schema without the query optimizer extension.
    """
    return strawberry.Schema(
        query=Query,
        config=StrawberryConfig(auto_camel_case=False, scalar_map={BigInt: BigIntScalar}),
    )


@functools.cache
def get_non_prefetching_schema():
    """
    Return the NetBox schema with a query optimizer that does not prefetch related objects.
    """
    return strawberry.Schema(
        query=Query,
        config=StrawberryConfig(auto_camel_case=False, scalar_map={BigInt: BigIntScalar}),
        extensions=[lambda: DjangoOptimizerExtension(
            prefetch_custom_queryset=True,
            enable_prefetch_related_optimization=False,
        )],
    )


def execute_without_prefetching(query, user):
    """
    Execute a query with the query optimizer disabled, absent, or running without prefetching.
    """
    def context():
        return SimpleNamespace(request=SimpleNamespace(user=user))

    with DjangoOptimizerExtension.disabled():
        disabled = schema.execute_sync(query, context_value=context())
    return {
        'disabled': disabled,
        'absent': get_unoptimized_schema().execute_sync(query, context_value=context()),
        'no_prefetch': get_non_prefetching_schema().execute_sync(query, context_value=context()),
    }


class GraphQLTestCase(TestCase):

    def _schema_extension_instances(self):
        return [factory() for factory in get_schema_extensions()]

    @override_settings(GRAPHQL_ENABLED=False)
    def test_graphql_enabled(self):
        """
        The /graphql URL should return a 404 when GRAPHQL_ENABLED=False
        """
        url = reverse('graphql')
        response = self.client.get(url)
        self.assertHttpStatus(response, 404)

    def test_graphql_max_query_depth_disabled_by_default(self):
        """
        QueryDepthLimiter should not be installed when GRAPHQL_MAX_QUERY_DEPTH is unset.
        """
        self.assertFalse(any(isinstance(ext, QueryDepthLimiter) for ext in self._schema_extension_instances()))

    @override_settings(GRAPHQL_MAX_QUERY_DEPTH=0)
    def test_graphql_max_query_depth_disabled_when_zero(self):
        """
        QueryDepthLimiter should not be installed when GRAPHQL_MAX_QUERY_DEPTH is zero.
        """
        self.assertFalse(any(isinstance(ext, QueryDepthLimiter) for ext in self._schema_extension_instances()))

    @override_settings(GRAPHQL_MAX_QUERY_DEPTH=-1)
    def test_graphql_max_query_depth_disabled_when_negative(self):
        """
        QueryDepthLimiter should not be installed when GRAPHQL_MAX_QUERY_DEPTH is negative.
        """
        self.assertFalse(any(isinstance(ext, QueryDepthLimiter) for ext in self._schema_extension_instances()))

    @override_settings(GRAPHQL_MAX_QUERY_DEPTH=3)
    def test_graphql_max_query_depth_enforced(self):
        """
        Queries exceeding GRAPHQL_MAX_QUERY_DEPTH should be rejected.
        """
        extensions = get_schema_extensions()
        self.assertTrue(any(isinstance(ext, QueryDepthLimiter) for ext in self._schema_extension_instances()))

        # Build a temporary schema with the configured extension factories and execute a deep query
        test_schema = strawberry.Schema(
            query=Query,
            config=StrawberryConfig(auto_camel_case=False, scalar_map={BigInt: BigIntScalar}),
            extensions=extensions,
        )
        deep_query = '{ site_list { tenant { group { parent { parent { parent { name } } } } } } }'
        result = test_schema.execute_sync(deep_query)
        self.assertIsNotNone(result.errors)
        self.assertIn('exceeds maximum operation depth', str(result.errors[0]))

    @override_settings(LOGIN_REQUIRED=True)
    def test_graphiql_interface(self):
        """
        Test rendering of the GraphiQL interactive web interface
        """
        url = reverse('graphql')
        header = {
            'HTTP_ACCEPT': 'text/html',
        }

        # Authenticated request
        response = self.client.get(url, **header)
        self.assertHttpStatus(response, 200)

        # Non-authenticated request
        self.client.logout()
        response = self.client.get(url, **header)
        with disable_warnings('django.request'):
            self.assertHttpStatus(response, 302)  # Redirect to login page

    def test_json_lookup_schema_is_string_backed(self):
        """JSONLookup date/time lookups keep the legacy string-backed input types and fields."""
        sdl = schema.as_str()

        def input_block(name):
            match = re.search(rf'^input {re.escape(name)}\b.*?^\}}', sdl, re.DOTALL | re.MULTILINE)
            self.assertIsNotNone(match, f'{name} not found in schema')
            return match.group(0)

        # JSONLookup points at the legacy string-backed lookup type names
        json_lookup = input_block('JSONLookup')
        self.assertIn('date_lookup: StrDateFilterLookup', json_lookup)
        self.assertIn('datetime_lookup: StrDatetimeFilterLookup', json_lookup)
        self.assertIn('time_lookup: StrTimeFilterLookup', json_lookup)

        # Value fields are string-backed, not Date/DateTime/Time scalars
        self.assertIn('exact: String', input_block('StrDateFilterLookup'))

        # Legacy date/time sub-lookups remain integer comparison lookups
        for name in ('StrTimeFilterLookup', 'StrDatetimeFilterLookup'):
            block = input_block(name)
            self.assertIn('date: IntComparisonFilterLookup', block)
            self.assertIn('time: IntComparisonFilterLookup', block)


class GraphQLAPITestCase(APITestCase):

    @classmethod
    def setUpTestData(cls):
        sites = (
            Site(name='Site 1', slug='site-1'),
            Site(name='Site 2', slug='site-2'),
            Site(name='Site 3', slug='site-3'),
            Site(name='Site 4', slug='site-4'),
            Site(name='Site 5', slug='site-5'),
            Site(name='Site 6', slug='site-6'),
            Site(name='Site 7', slug='site-7'),
        )
        Site.objects.bulk_create(sites)

    @skipIf('netbox.tests.dummy_plugin' not in settings.PLUGINS, "dummy_plugin not in settings.PLUGINS")
    @override_settings(LOGIN_REQUIRED=True)
    def test_graphql_plugin_extensions_execute(self):
        """
        A plugin-provided filter extension and field extension execute end-to-end against a live query,
        exercising the custom filter method's prefix plumbing and the type extension's resolver.
        """
        self.add_permissions('dcim.view_site')
        url = reverse('graphql')

        query = '{ site_list(filters: {dummy_plugin_filter: "Site 1"}) { name dummy_plugin_field } }'
        response = self.client.post(url, data={'query': query}, format="json", **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = json.loads(response.content)
        self.assertNotIn('errors', data)
        sites = data['data']['site_list']
        self.assertEqual(len(sites), 1)
        self.assertEqual(sites[0]['name'], 'Site 1')
        self.assertEqual(sites[0]['dummy_plugin_field'], 'dummy-plugin-value')

    @skipIf('netbox.tests.dummy_plugin' not in settings.PLUGINS, "dummy_plugin not in settings.PLUGINS")
    @override_settings(LOGIN_REQUIRED=True)
    def test_graphql_plugin_extension_preserves_get_queryset(self):
        """
        An extended core type keeps its own get_queryset() hook working, including its zero-argument super()
        call and the unit_count annotation.
        """
        site = Site.objects.create(name='Reservation Site', slug='reservation-site')
        rack = Rack.objects.create(name='Rack 1', site=site)
        RackReservation.objects.create(rack=rack, units=[1, 2, 3], user=self.user, description='Test')

        self.add_permissions('dcim.view_rackreservation')
        url = reverse('graphql')
        query = '{ rack_reservation_list { description units unit_count dummy_reservation_note } }'
        response = self.client.post(url, data={'query': query}, format="json", **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = json.loads(response.content)
        self.assertNotIn('errors', data)
        reservation = next(r for r in data['data']['rack_reservation_list'] if r['description'] == 'Test')
        self.assertEqual(reservation['unit_count'], 3)
        self.assertEqual(reservation['dummy_reservation_note'], 'dummy-reservation-note')

    @skipIf('netbox.tests.dummy_plugin' not in settings.PLUGINS, "dummy_plugin not in settings.PLUGINS")
    @override_settings(LOGIN_REQUIRED=True)
    def test_graphql_plugin_reverse_relation_scoped(self):
        """
        A plugin-provided reverse relation resolves through RestrictedPrefetch and returns only related objects
        the requesting user may view.
        """
        site = Site.objects.create(name='Attachment Site', slug='attachment-site')
        DummySiteAttachment.objects.create(site=site, name='Attachment A')
        DummySiteAttachment.objects.create(site=site, name='Attachment B')

        self.add_permissions('dcim.view_site')
        obj_perm = ObjectPermission(name='Attachment view', actions=['view'], constraints={'name': 'Attachment A'})
        obj_perm.save()
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(DummySiteAttachment))

        url = reverse('graphql')
        query = (
            '{ site_list(filters: {name: {exact: "Attachment Site"}}) '
            '{ name dummy_site_attachments { name } } }'
        )
        response = self.client.post(url, data={'query': query}, format="json", **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = json.loads(response.content)
        self.assertNotIn('errors', data)
        attachments = data['data']['site_list'][0]['dummy_site_attachments']
        self.assertEqual([a['name'] for a in attachments], ['Attachment A'])

    @skipIf('netbox.tests.dummy_plugin' not in settings.PLUGINS, "dummy_plugin not in settings.PLUGINS")
    @override_settings(LOGIN_REQUIRED=True)
    def test_graphql_plugin_schema_query_executes(self):
        """
        A plugin-provided top-level query field returning a core type executes, proving plugin schemas load
        at assembly time with extensions applied.
        """
        self.add_permissions('dcim.view_site')
        url = reverse('graphql')
        query = '{ dummy_plugin_site_list { name dummy_plugin_field } }'
        response = self.client.post(url, data={'query': query}, format="json", **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = json.loads(response.content)
        self.assertNotIn('errors', data)
        site = next(s for s in data['data']['dummy_plugin_site_list'] if s['name'] == 'Site 1')
        self.assertEqual(site['dummy_plugin_field'], 'dummy-plugin-value')

    @skipIf('netbox.tests.dummy_plugin_b' not in settings.PLUGINS, "dummy_plugin_b not in settings.PLUGINS")
    @override_settings(LOGIN_REQUIRED=True)
    def test_graphql_cross_plugin_extension_applies(self):
        """
        An extension registered by a later plugin applies to a core type that an earlier plugin's schema
        module imports, proving later plugin extensions are registered before earlier plugin schemas load.
        """
        self.add_permissions('dcim.view_site')
        url = reverse('graphql')
        query = '{ dummy_plugin_site_list { name dummy_plugin_b_field } }'
        response = self.client.post(url, data={'query': query}, format="json", **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = json.loads(response.content)
        self.assertNotIn('errors', data)
        site = next(s for s in data['data']['dummy_plugin_site_list'] if s['name'] == 'Site 1')
        self.assertEqual(site['dummy_plugin_b_field'], 'dummy-plugin-b-value')

    @override_settings(LOGIN_REQUIRED=True)
    def test_graphql_filter_objects(self):
        """
        Test the operation of filters for GraphQL API requests.
        """
        self.add_permissions('dcim.view_site', 'dcim.view_location')
        url = reverse('graphql')

        sites = Site.objects.all()[:3]
        Location.objects.create(
            site=sites[0],
            name='Location 1',
            slug='location-1',
            status=LocationStatusChoices.STATUS_PLANNED
        ),
        Location.objects.create(
            site=sites[1],
            name='Location 2',
            slug='location-2',
            status=LocationStatusChoices.STATUS_STAGING
        ),
        Location.objects.create(
            site=sites[1],
            name='Location 3',
            slug='location-3',
            status=LocationStatusChoices.STATUS_ACTIVE
        ),

        # A valid request should return the filtered list
        query = '{location_list(filters: {site_id: "' + str(sites[0].pk) + '"}) {id site {id}}}'
        response = self.client.post(url, data={'query': query}, format="json", **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = json.loads(response.content)
        self.assertNotIn('errors', data)
        self.assertEqual(len(data['data']['location_list']), 1)
        self.assertIsNotNone(data['data']['location_list'][0]['site'])

        # Test OR and exact logic
        query = """{
            location_list( filters: {
                status: {exact: STATUS_PLANNED},
                OR: {status: {exact: STATUS_STAGING}}
            }) {
                id site {id}
            }
        }"""
        response = self.client.post(url, data={'query': query}, format="json", **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = json.loads(response.content)
        self.assertNotIn('errors', data)
        self.assertEqual(len(data['data']['location_list']), 2)

        # Test in_list logic
        query = """{
            location_list( filters: {
                status: {in_list: [STATUS_PLANNED, STATUS_STAGING]}
            }) {
                id site {id}
            }
        }"""
        response = self.client.post(url, data={'query': query}, format="json", **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = json.loads(response.content)
        self.assertNotIn('errors', data)
        self.assertEqual(len(data['data']['location_list']), 2)

        # An invalid request should return an empty list
        query = '{location_list(filters: {site_id: "99999"}) {id site {id}}}'  # Invalid site ID
        response = self.client.post(url, data={'query': query}, format="json", **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = json.loads(response.content)
        self.assertEqual(len(data['data']['location_list']), 0)

        # Removing the permissions from location should result in an empty locations list
        self.remove_permissions('dcim.view_location')
        query = '{site(id: ' + str(sites[0].pk) + ') {id locations {id}}}'
        response = self.client.post(url, data={'query': query}, format="json", **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = json.loads(response.content)
        self.assertNotIn('errors', data)
        self.assertEqual(len(data['data']['site']['locations']), 0)

    @override_settings(LOGIN_REQUIRED=True)
    def test_graphql_nested_filter_objects(self):
        """
        Test filtering of nested GraphQL object lists.
        """
        self.add_permissions('dcim.view_site', 'dcim.view_location', 'extras.view_tag')

        site = Site.objects.create(
            name='Nested Filter Site',
            slug='nested-filter-site'
        )

        # Location is MPTT-managed; bulk_create skips tree-init hooks. Use per-instance create.
        Location.objects.create(
            site=site,
            name='Nested Active 1',
            slug='nested-active-1',
            status=LocationStatusChoices.STATUS_ACTIVE,
        )
        Location.objects.create(
            site=site,
            name='Nested Active 2',
            slug='nested-active-2',
            status=LocationStatusChoices.STATUS_ACTIVE,
        )
        Location.objects.create(
            site=site,
            name='Nested Planned',
            slug='nested-planned',
            status=LocationStatusChoices.STATUS_PLANNED,
        )

        planned = Tag.objects.create(name='Planned', slug='planned')
        production = Tag.objects.create(name='Production', slug='production')
        staging = Tag.objects.create(name='Staging', slug='staging')
        site.tags.add(planned, production, staging)

        url = reverse('graphql')
        query = f"""
        {{
          site(id: {site.pk}) {{
            locations(filters: {{status: {{exact: STATUS_ACTIVE}}}}) {{
              name
            }}
            tags(filters: {{name: {{i_starts_with: "P"}}}}) {{
              name
            }}
          }}
        }}
        """

        response = self.client.post(url, data={'query': query}, format="json", **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)

        data = json.loads(response.content)
        self.assertNotIn('errors', data)

        self.assertEqual(
            {location['name'] for location in data['data']['site']['locations']},
            {'Nested Active 1', 'Nested Active 2'}
        )
        self.assertEqual(
            {tag['name'] for tag in data['data']['site']['tags']},
            {'Planned', 'Production'}
        )

    def test_graphql_integer_range_lookup(self):
        """
        Test that range_lookup works for integer fields (e.g. vc_position). Regression test for #20468.
        """
        self.add_permissions('dcim.view_device')
        url = reverse('graphql')

        manufacturer = Manufacturer.objects.create(name='Test Manufacturer', slug='test-manufacturer')
        device_type = DeviceType.objects.create(manufacturer=manufacturer, model='Test Device', slug='test-device')
        device_role = DeviceRole.objects.create(name='Test Role', slug='test-role')
        site = Site.objects.first()
        vc = VirtualChassis.objects.create(name='Test VC')

        devices = [
            Device(name=f'Device {i}', device_type=device_type, role=device_role, site=site,
                   virtual_chassis=vc, vc_position=i)
            for i in range(1, 6)
        ]
        Device.objects.bulk_create(devices)

        # range_lookup should return devices with vc_position between 2 and 4 inclusive
        query = """
        {
            device_list(filters: {vc_position: {range_lookup: {start: 2, end: 4}}}) {
                id name
            }
        }
        """
        response = self.client.post(url, data={'query': query}, format="json", **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = json.loads(response.content)
        self.assertNotIn('errors', data)
        self.assertEqual(len(data['data']['device_list']), 3)

    def test_graphql_64bit_object_ids(self):
        """
        Object IDs beyond the 32-bit range must be accepted by GraphQL output fields and filters. Regression test
        for #23423.
        """
        self.add_permissions(
            'extras.view_journalentry',
            'extras.view_exporttemplate',
            'vpn.view_l2vpntermination',
        )
        url = reverse('graphql')
        object_id = 3_000_000_000

        site = Site.objects.create(id=object_id, name='Site 64-bit', slug='site-64-bit')
        JournalEntry.objects.create(assigned_object=site, comments='Test')
        vlan = VLAN.objects.create(id=object_id, vid=100, name='VLAN 100')
        l2vpn = L2VPN.objects.create(name='L2VPN 1', slug='l2vpn-1', type=L2VPNTypeChoices.TYPE_VXLAN)
        L2VPNTermination.objects.create(l2vpn=l2vpn, assigned_object=vlan)
        data_source = DataSource.objects.create(id=object_id, name='Data Source 1', type='local', source_url='/tmp')
        export_template = ExportTemplate.objects.create(
            name='Export Template 1',
            template_code='{{ queryset }}',
            data_source=data_source,
        )
        export_template.object_types.set([ObjectType.objects.get_for_model(Site)])

        # Output field (PositiveBigIntegerField)
        query = '{ journal_entry_list { assigned_object_id } }'
        response = self.client.post(url, data={'query': query}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = json.loads(response.content)
        self.assertNotIn('errors', data)
        self.assertEqual(data['data']['journal_entry_list'], [{'assigned_object_id': object_id}])

        # Filter on a generic object ID
        query = f'{{ l2vpn_termination_list(filters: {{assigned_object_id: "{object_id}"}}) {{ id }} }}'
        response = self.client.post(url, data={'query': query}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = json.loads(response.content)
        self.assertNotIn('errors', data)
        self.assertEqual(len(data['data']['l2vpn_termination_list']), 1)

        # Filter on a related object ID
        query = f'{{ export_template_list(filters: {{data_source_id: "{object_id}"}}) {{ id }} }}'
        response = self.client.post(url, data={'query': query}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = json.loads(response.content)
        self.assertNotIn('errors', data)
        self.assertEqual(data['data']['export_template_list'], [{'id': str(export_template.pk)}])

    def test_graphql_bigint_filter_validation(self):
        """
        BigInt filter values must be validated as 64-bit integers before the query is executed.
        """
        self.add_permissions('ipam.view_asn')
        url = reverse('graphql')
        rir = RIR.objects.create(name='RIR 1', slug='rir-1')
        asn = ASN.objects.create(asn=4_200_000_000, rir=rir)

        # Integers and numeric strings beyond the 32-bit range are accepted
        for value in ('4200000000', '"4200000000"'):
            query = f'{{ asn_list(filters: {{asn: {{filter_lookup: {{exact: {value}}}}}}}) {{ id }} }}'
            response = self.client.post(url, data={'query': query}, format='json', **self.header)
            self.assertHttpStatus(response, status.HTTP_200_OK)
            data = json.loads(response.content)
            self.assertNotIn('errors', data)
            self.assertEqual(data['data']['asn_list'], [{'id': str(asn.pk)}])

        # Non-integer and out-of-range values are rejected
        for value in ('1.5', '"abc"', 'true', str(2**63)):
            query = f'{{ asn_list(filters: {{asn: {{filter_lookup: {{exact: {value}}}}}}}) {{ id }} }}'
            response = self.client.post(url, data={'query': query}, format='json', **self.header)
            data = json.loads(response.content)
            self.assertIn('errors', data, msg=f'{value} was not rejected')
            self.assertIn('BigInt cannot represent', data['errors'][0]['message'])

        # Values passed as variables are validated the same way
        query = 'query ($asn: BigInt) { asn_list(filters: {asn: {filter_lookup: {exact: $asn}}}) { id } }'
        for value in (4_200_000_000, '4200000000'):
            response = self.client.post(
                url, data={'query': query, 'variables': {'asn': value}}, format='json', **self.header
            )
            self.assertHttpStatus(response, status.HTTP_200_OK)
            data = json.loads(response.content)
            self.assertNotIn('errors', data)
            self.assertEqual(data['data']['asn_list'], [{'id': str(asn.pk)}])
        response = self.client.post(
            url, data={'query': query, 'variables': {'asn': 'abc'}}, format='json', **self.header
        )
        data = json.loads(response.content)
        self.assertIn('errors', data)
        self.assertIn('BigInt cannot represent', data['errors'][0]['message'])

    def test_graphql_array_length_lookup(self):
        """
        The public GraphQL ``length`` array lookup must map to Django's ``len`` transform.
        Regression test for #22766 using a standard array field (RackReservation.units).
        """
        self.add_permissions('dcim.view_rackreservation')
        url = reverse('graphql')

        site = Site.objects.first()
        rack = Rack.objects.create(name='Reservation Rack', site=site)
        RackReservation.objects.create(rack=rack, units=[1, 2], user=self.user, description='Two units')
        RackReservation.objects.create(rack=rack, units=[3, 4, 5], user=self.user, description='Three units')

        query = """
        {
            rack_reservation_list(filters: {units: {length: 2}}) {
                id units
            }
        }
        """
        response = self.client.post(url, data={'query': query}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = json.loads(response.content)
        self.assertNotIn('errors', data)
        self.assertEqual(len(data['data']['rack_reservation_list']), 1)
        self.assertEqual(data['data']['rack_reservation_list'][0]['units'], [1, 2])

    def test_graphql_array_lookups(self):
        """
        The ``contains``, ``contained_by``, and ``overlap`` array lookups share their name with the
        corresponding ORM transform. Verify they still resolve after #22766 replaced the auto-generated
        filter fields with a manual ``filter()`` method.
        """
        self.add_permissions('dcim.view_rackreservation')
        url = reverse('graphql')

        site = Site.objects.first()
        rack = Rack.objects.create(name='Array Lookup Rack', site=site)
        RackReservation.objects.create(rack=rack, units=[1, 2], user=self.user, description='Low units')
        RackReservation.objects.create(rack=rack, units=[3, 4, 5], user=self.user, description='High units')

        def run(lookup):
            query = f"""
            {{
                rack_reservation_list(filters: {{units: {lookup}}}) {{
                    id units
                }}
            }}
            """
            response = self.client.post(url, data={'query': query}, format='json', **self.header)
            self.assertHttpStatus(response, status.HTTP_200_OK)
            data = json.loads(response.content)
            self.assertNotIn('errors', data)
            return [r['units'] for r in data['data']['rack_reservation_list']]

        # contains: arrays that include all of the given elements
        self.assertEqual(run('{contains: [1]}'), [[1, 2]])
        # contained_by: arrays whose elements all fall within the given set
        self.assertEqual(run('{contained_by: [1, 2, 3]}'), [[1, 2]])
        # overlap: arrays sharing at least one element with the given set
        self.assertCountEqual(run('{overlap: [2, 3]}'), [[1, 2], [3, 4, 5]])

    def test_graphql_tableconfig_object_type_exposes_id(self):
        """TableConfigType.object_type must expose ContentType fields (e.g. id)."""
        self.add_permissions('extras.view_tableconfig')
        url = reverse('graphql')

        site_ct = ContentType.objects.get_for_model(Site)
        table_config = TableConfig.objects.create(
            object_type=site_ct,
            table=get_table_for_model(Site).__name__,
            name='Test config',
            columns=['name'],
        )

        query = '{ table_config(id: ' + str(table_config.pk) + ') { object_type { id } } }'
        response = self.client.post(url, data={'query': query}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = json.loads(response.content)
        self.assertNotIn('errors', data)
        self.assertEqual(int(data['data']['table_config']['object_type']['id']), site_ct.pk)

    def test_graphql_custom_fields_include_unset_fields(self):
        """
        CustomFieldsMixin.custom_fields must emit a key for every custom field assigned to the model,
        as the REST API does, rather than returning the stored data verbatim. A key is materialized
        only once a value is assigned, so an object predating a field carries none; without this such
        a field would be absent from the response instead of null. Stale data for a field which no
        longer applies is likewise omitted.
        """
        self.add_permissions('dcim.view_site')
        url = reverse('graphql')

        cf = CustomField.objects.create(name='cf1', type=CustomFieldTypeChoices.TYPE_TEXT)
        cf.object_types.set([ObjectType.objects.get_for_model(Site)])

        site = Site.objects.get(slug='site-1')
        self.assertNotIn('cf1', site.custom_field_data)
        Site.objects.filter(pk=site.pk).update(custom_field_data={'stale': 'value'})

        query = '{ site(id: ' + str(site.pk) + ') { custom_fields } }'
        response = self.client.post(url, data={'query': query}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = json.loads(response.content)
        self.assertNotIn('errors', data)
        self.assertEqual(data['data']['site']['custom_fields'], {'cf1': None})

    def test_graphql_custom_field_null_filter(self):
        self.add_permissions('ipam.view_ipaddress')
        missing, null, filled, empty = IPAddress.objects.bulk_create((
            IPAddress(address='192.0.2.1/32'),
            IPAddress(address='192.0.2.2/32', custom_field_data={'note': None, 'enabled': None}),
            IPAddress(address='192.0.2.3/32', custom_field_data={'note': 'test', 'enabled': True}),
            IPAddress(address='192.0.2.4/32', custom_field_data={'note': '', 'enabled': False}),
        ))
        query = """
            query ($filter: JSONFilter!) {
                ip_address_list(filters: {custom_field_data: $filter}) { id }
            }
        """
        for path, lookup, expected in (
            ('note', {'string_lookup': {'isnull': True}}, [missing, null]),
            ('note', {'string_lookup': {'isnull': False}}, [filled, empty]),
            ('enabled', {'boolean_lookup': {'is_null': True}}, [missing, null]),
            ('enabled', {'boolean_lookup': {'is_null': False}}, [filled, empty]),
            ('note', {'string_lookup': {'isnull': False, 'exact': 'test'}}, [filled]),
            ('note', {'string_lookup': {'isnull': True, 'exact': 'test'}}, []),
        ):
            with self.subTest(path=path, lookup=lookup):
                variables = {'filter': {'path': path, 'lookup': lookup}}
                response = self.client.post(
                    reverse('graphql'), {'query': query, 'variables': variables}, format='json', **self.header,
                )
                self.assertHttpStatus(response, status.HTTP_200_OK)
                data = response.json()
                self.assertNotIn('errors', data)
                self.assertCountEqual(
                    [int(row['id']) for row in data['data']['ip_address_list']], [obj.pk for obj in expected],
                )

    @override_settings(LOGIN_REQUIRED=True)
    def test_graphql_device_list_tags_are_prefetched(self):
        """
        Requesting tags on device_list must batch tag lookups (no N+1 per device).
        """
        self.add_permissions('dcim.view_device', 'dcim.view_devicerole', 'extras.view_tag')

        manufacturer = Manufacturer.objects.create(name='Prefetch Manufacturer', slug='prefetch-manufacturer')
        device_type = DeviceType.objects.create(
            manufacturer=manufacturer,
            model='Prefetch Model',
            slug='prefetch-model',
        )
        device_role = DeviceRole.objects.create(name='Prefetch Role', slug='prefetch-role')
        site = Site.objects.first()
        tag_alpha = Tag.objects.create(name='Prefetch Alpha', slug='prefetch-alpha')
        tag_beta = Tag.objects.create(name='Prefetch Beta', slug='prefetch-beta')

        devices = Device.objects.bulk_create([
            Device(
                name=f'Prefetch Device {index}',
                device_type=device_type,
                role=device_role,
                site=site,
            )
            for index in range(10)
        ])
        for device in devices:
            device.tags.set([tag_alpha, tag_beta])

        query = """
        {
            device_list(filters: {role: {slug: {exact: "prefetch-role"}}}) {
                name
                tags {
                    slug
                }
            }
        }
        """
        url = reverse('graphql')

        with CaptureQueriesContext(connection) as context:
            response = self.client.post(url, data={'query': query}, format='json', **self.header)

        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = json.loads(response.content)
        self.assertNotIn('errors', data)
        self.assertEqual(len(data['data']['device_list']), 10)

        tag_queries = sum(1 for query_record in context.captured_queries if 'extras_tag' in query_record['sql'])
        self.assertLessEqual(
            tag_queries,
            2,
            msg=f'Expected batched tag prefetch, got {tag_queries} tag queries for 10 devices',
        )

    def test_graphql_device_list_tags_pagination(self):
        """
        Pagination is applied independently to a prefetched list field (tags) for each object, without
        resorting to a query per object.
        """
        self.add_permissions('dcim.view_device', 'dcim.view_devicerole', 'extras.view_tag')

        manufacturer = Manufacturer.objects.create(name='Pagination Manufacturer', slug='pagination-manufacturer')
        device_type = DeviceType.objects.create(
            manufacturer=manufacturer,
            model='Pagination Model',
            slug='pagination-model',
        )
        device_role = DeviceRole.objects.create(name='Pagination Role', slug='pagination-role')
        site = Site.objects.first()
        devices = Device.objects.bulk_create([
            Device(name=f'Pagination Device {index}', device_type=device_type, role=device_role, site=site)
            for index in range(5)
        ])
        tags = [
            Tag.objects.create(name=f'Pagination Tag {index}', slug=f'pagination-tag-{index}')
            for index in range(8)
        ]
        devices[0].tags.set(tags[:5])
        devices[1].tags.set(tags[3:])
        url = reverse('graphql')

        def get_device_tags(tags_field):
            query = """
            {
                device_list(filters: {role: {slug: {exact: "pagination-role"}}}) {
                    name
                    TAGS_FIELD {
                        slug
                    }
                }
            }
            """.replace('TAGS_FIELD', tags_field)
            with CaptureQueriesContext(connection) as context:
                response = self.client.post(url, data={'query': query}, format='json', **self.header)
            self.assertHttpStatus(response, status.HTTP_200_OK)
            data = json.loads(response.content)
            self.assertNotIn('errors', data)
            tag_queries = sum(1 for record in context.captured_queries if 'extras_tag' in record['sql'])
            self.assertLessEqual(tag_queries, 2, msg=f'Expected batched tag prefetch, got {tag_queries} tag queries')
            return {
                device['name']: [tag['slug'] for tag in device['tags']]
                for device in data['data']['device_list']
                # The remaining devices have no tags, and exist only to detect a tag query per device
                if device['name'] in ('Pagination Device 0', 'Pagination Device 1')
            }

        # Explicit pagination
        self.assertEqual(get_device_tags('tags(pagination: {offset: 1, limit: 2})'), {
            'Pagination Device 0': ['pagination-tag-1', 'pagination-tag-2'],
            'Pagination Device 1': ['pagination-tag-4', 'pagination-tag-5'],
        })

        # No pagination: all tags are returned
        self.assertEqual(get_device_tags('tags'), {
            'Pagination Device 0': [tag.slug for tag in tags[:5]],
            'Pagination Device 1': [tag.slug for tag in tags[3:]],
        })

        # MAX_PAGE_SIZE is enforced when no pagination is specified
        with override_settings(MAX_PAGE_SIZE=3):
            self.assertEqual(get_device_tags('tags'), {
                'Pagination Device 0': [tag.slug for tag in tags[:3]],
                'Pagination Device 1': [tag.slug for tag in tags[3:6]],
            })

        # A negative offset is rejected
        query = """
        {
            device_list(filters: {role: {slug: {exact: "pagination-role"}}}) {
                tags(pagination: {offset: -2}) {
                    slug
                }
            }
        }
        """
        response = self.client.post(url, data={'query': query}, format='json', **self.header)
        data = json.loads(response.content)
        self.assertIn('errors', data)
        self.assertIn('Negative indexing is not supported', data['errors'][0]['message'])

    def test_graphql_ip_address_list_assigned_object(self):
        """
        Requesting assigned_object should batch prefetch related objects.
        """
        self.add_permissions('ipam.view_ipaddress', 'dcim.view_interface', 'dcim.view_device')

        site = Site.objects.first()
        manufacturer = Manufacturer.objects.create(name='Assigned Object Manufacturer', slug='assigned-object-mfg')
        device_type = DeviceType.objects.create(
            manufacturer=manufacturer,
            model='Assigned Object Model',
            slug='assigned-object-model',
        )
        device_role = DeviceRole.objects.create(name='Assigned Object Role', slug='assigned-object-role')
        device = Device.objects.create(
            name='Assigned Object Device',
            site=site,
            device_type=device_type,
            role=device_role,
        )
        interface = Interface.objects.create(name='eth0', device=device, type='1000baset')
        ip_addresses = IPAddress.objects.bulk_create([
            IPAddress(address=f'192.0.2.{index}/24', assigned_object=interface)
            for index in range(1, 6)
        ])
        ip_ids = json.dumps([str(ip.pk) for ip in ip_addresses])

        query = f"""
        {{
            ip_address_list(filters: {{id: {{in_list: {ip_ids}}}}}) {{
                address
                assigned_object {{
                    ... on InterfaceType {{
                        name
                        device {{
                            name
                        }}
                    }}
                }}
            }}
        }}
        """
        url = reverse('graphql')

        with CaptureQueriesContext(connection) as context:
            response = self.client.post(url, data={'query': query}, format='json', **self.header)

        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = json.loads(response.content)
        self.assertNotIn('errors', data)
        self.assertEqual(len(data['data']['ip_address_list']), len(ip_addresses))

        device_queries = count_primary_table_queries(context.captured_queries, 'dcim_device')
        self.assertLessEqual(
            device_queries,
            2,
            msg=f'Expected batched assigned_object prefetch, got {device_queries} device queries for 5 IP addresses',
        )

    def test_graphql_ip_address_list_assigned_object_nested_site(self):
        """
        Nested assigned_object selections should be optimized on the GFK prefetch queryset.
        """
        self.add_permissions(
            'ipam.view_ipaddress',
            'dcim.view_interface',
            'dcim.view_device',
            'dcim.view_site',
        )

        site = Site.objects.first()
        manufacturer = Manufacturer.objects.create(
            name='Nested Site Manufacturer',
            slug='nested-site-mfg',
        )
        device_type = DeviceType.objects.create(
            manufacturer=manufacturer,
            model='Nested Site Model',
            slug='nested-site-model',
        )
        device_role = DeviceRole.objects.create(name='Nested Site Role', slug='nested-site-role')
        interfaces = []
        for index in range(5):
            device = Device.objects.create(
                name=f'Nested Site Device {index}',
                site=site,
                device_type=device_type,
                role=device_role,
            )
            interfaces.append(Interface.objects.create(
                name=f'eth{index}',
                device=device,
                type='1000baset',
            ))
        ip_addresses = IPAddress.objects.bulk_create([
            IPAddress(address=f'192.0.2.{index}/24', assigned_object=interfaces[index - 1])
            for index in range(1, 6)
        ])
        ip_ids = json.dumps([str(ip.pk) for ip in ip_addresses])

        query = f"""
        {{
            ip_address_list(filters: {{id: {{in_list: {ip_ids}}}}}) {{
                address
                assigned_object {{
                    ... on InterfaceType {{
                        name
                        device {{
                            name
                            site {{
                                name
                            }}
                        }}
                    }}
                }}
            }}
        }}
        """
        url = reverse('graphql')

        with CaptureQueriesContext(connection) as context:
            response = self.client.post(url, data={'query': query}, format='json', **self.header)

        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = json.loads(response.content)
        self.assertNotIn('errors', data)
        self.assertEqual(len(data['data']['ip_address_list']), len(ip_addresses))
        for ip_data in data['data']['ip_address_list']:
            self.assertEqual(ip_data['assigned_object']['device']['site']['name'], site.name)

        device_queries = count_primary_table_queries(context.captured_queries, 'dcim_device')
        site_queries = count_primary_table_queries(context.captured_queries, 'dcim_site')
        self.assertLessEqual(
            device_queries,
            2,
            msg=f'Expected batched device prefetch, got {device_queries} device queries for 5 IP addresses',
        )
        self.assertLessEqual(
            site_queries,
            2,
            msg=f'Expected optimized site join, got {site_queries} site queries for 5 IP addresses',
        )

    def test_graphql_generic_relation_permissions(self):
        """
        A generic relation resolves only to an object the user may view, and so do the relations below it, whether
        the query optimizer is enabled, disabled, absent or not prefetching.
        """
        region = Region.objects.create(name='Region 1', slug='region-1')
        site = Site.objects.get(slug='site-1')
        site.region = region
        site.save()
        Prefix.objects.create(prefix='10.1.0.0/16', scope=site)
        Prefix.objects.create(prefix='10.2.0.0/16', scope=Site.objects.get(slug='site-2'))
        Prefix.objects.create(prefix='10.3.0.0/16')

        self.add_permissions('ipam.view_prefix')
        obj_perm = ObjectPermission(name='Site view', actions=['view'], constraints={'slug': 'site-1'})
        obj_perm.save()
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(Site))

        # The second alias asks for a relation of the same target that the first one did not load
        query = """
        {
            prefix_list {
                prefix
                a: scope { ... on SiteType { slug } }
                b: scope { ... on SiteType { region { name } } }
            }
        }
        """
        expected = {
            '10.1.0.0/16': ({'slug': 'site-1'}, {'region': None}),
            '10.2.0.0/16': (None, None),
            '10.3.0.0/16': (None, None),
        }

        response = self.client.post(reverse('graphql'), data={'query': query}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = json.loads(response.content)
        self.assertNotIn('errors', data)
        self.assertEqual({p['prefix']: (p['a'], p['b']) for p in data['data']['prefix_list']}, expected)

        for mode, result in execute_without_prefetching(query, self.user).items():
            self.assertIsNone(result.errors, msg=mode)
            self.assertEqual({p['prefix']: (p['a'], p['b']) for p in result.data['prefix_list']}, expected, msg=mode)

    def test_graphql_assignment_generic_relation_permissions(self):
        """
        The interface of an FHRP group assignment and the assigned object of an L2VPN termination resolve to null when
        the user may not view them, without leaving out the assignment or failing the query, whether listed directly
        or through a relation and whether the query optimizer is enabled, disabled, absent or not prefetching.
        """
        interfaces = [
            Interface.objects.create(device=create_test_device(f'Device {index}'), name='eth0', type='1000baset')
            for index in (1, 2)
        ]
        fhrp_group = FHRPGroup.objects.create(protocol=FHRPGroupProtocolChoices.PROTOCOL_VRRP2, group_id=1)
        for interface in interfaces:
            FHRPGroupAssignment.objects.create(group=fhrp_group, interface=interface, priority=100)
        vlans = [VLAN.objects.create(vid=vid, name=f'VLAN {vid}') for vid in (100, 200)]
        l2vpn = L2VPN.objects.create(name='L2VPN 1', slug='l2vpn-1', type=L2VPNTypeChoices.TYPE_VXLAN)
        for vlan in vlans:
            L2VPNTermination.objects.create(l2vpn=l2vpn, assigned_object=vlan)
        self.add_permissions(
            'ipam.view_fhrpgroup', 'ipam.view_fhrpgroupassignment', 'vpn.view_l2vpn', 'vpn.view_l2vpntermination',
        )

        sdl = schema.as_str()
        url = reverse('graphql')
        cases = (
            ('fhrp_group_list', 'fhrpgroupassignment_set', 'fhrp_group_assignment_list', 'FHRPGroupAssignmentType',
             'interface', 'FHRPGroupInterfaceType', 'InterfaceType { device { name } }', Interface,
             {'device__name': 'Device 1'}, {'device': {'name': 'Device 1'}}),
            ('l2vpn_list', 'terminations', 'l2vpn_termination_list', 'L2VPNTerminationType',
             'assigned_object', 'L2VPNAssignmentType', 'VLANType { name }', VLAN,
             {'vid': 100}, {'name': 'VLAN 100'}),
        )
        for (parent_list, nested_field, list_field, type_name, relation, union_name, fragment, target_model,
             constraints, visible_target) in cases:
            # The relation is nullable
            type_block = re.search(rf'^type {type_name}\b.*?^\}}', sdl, re.DOTALL | re.MULTILINE).group(0)
            self.assertIn(f'\n  {relation}: {union_name}\n', type_block)

            selection = f'{{ {relation} {{ ... on {fragment} }} }}'
            query = f'{{ {list_field} {selection} {parent_list} {{ {nested_field} {selection} }} }}'

            def assert_results(expected):
                response = self.client.post(url, data={'query': query}, format='json', **self.header)
                self.assertHttpStatus(response, status.HTTP_200_OK)
                data = json.loads(response.content)
                results = {'enabled': (data['data'], data.get('errors'))}
                for mode, result in execute_without_prefetching(query, User.objects.get(pk=self.user.pk)).items():
                    results[mode] = (result.data, result.errors)
                for mode, (data, errors) in results.items():
                    self.assertIsNone(errors, msg=mode)
                    for items in (data[list_field], data[parent_list][0][nested_field]):
                        self.assertCountEqual([item[relation] for item in items], expected, msg=mode)

            # No target may be viewed
            assert_results([None, None])

            # Only one target may be viewed
            obj_perm = ObjectPermission(name=f'{type_name} target', actions=['view'], constraints=constraints)
            obj_perm.save()
            obj_perm.users.add(self.user)
            obj_perm.object_types.add(ObjectType.objects.get_for_model(target_model))
            if target_model is Interface:
                self.add_permissions('dcim.view_device')
            assert_results([visible_target, None])

    def test_graphql_generic_relation_materialized_objects(self):
        """
        A generic relation stays restricted on objects a resolver returns outside the optimizer's prefetch, whether
        display, an earlier selection or another execution has already loaded its target.
        """
        interfaces = [
            Interface.objects.create(device=create_test_device(f'Device {index}'), name='eth0', type='1000baset')
            for index in (1, 2)
        ]
        Cable(a_terminations=[interfaces[0]], b_terminations=[interfaces[1]]).save()
        region = Region.objects.create(name='Region 1', slug='region-1')
        site = Site.objects.get(slug='site-1')
        site.region = region
        site.save()
        Prefix.objects.create(prefix='10.1.0.0/16', scope=site)
        Prefix.objects.create(prefix='10.2.0.0/16', scope=Site.objects.get(slug='site-2'))

        obj_perm = ObjectPermission(name='Site view', actions=['view'], constraints={'slug': 'site-1'})
        obj_perm.save()
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(Site))
        admin = User.objects.create_user(username='admin', is_superuser=True)
        reused = []

        @strawberry.type
        class PluginQuery:
            @strawberry.field
            def terminations(self) -> list[CableTerminationType]:
                return list(CableTermination.objects.all())

            @strawberry.field
            def prefixes(self, info: Info) -> list[PrefixType]:
                # The first execution loads the prefixes with the optimizer, later ones reuse the same objects
                if not reused:
                    reused.extend(optimize_prefetch_queryset(Prefix.objects.all(), info))
                return reused

        plugin_schema = strawberry.Schema(
            query=PluginQuery,
            extensions=[lambda: DjangoOptimizerExtension(prefetch_custom_queryset=True)],
        )

        def execute(query, user):
            context = SimpleNamespace(request=SimpleNamespace(user=user))
            result = plugin_schema.execute_sync(query, context_value=context)
            self.assertIsNone(result.errors)
            return result.data

        # display is resolved first, and __str__ loads the termination without restriction
        data = execute('{ terminations { display termination { ... on InterfaceType { name } } } }', self.user)
        self.assertEqual([t['termination'] for t in data['terminations']], [None, None])

        # The second alias asks for a relation of the same target that the first one did not load
        query = """
        {
            prefixes {
                prefix
                a: scope { ... on SiteType { slug } }
                b: scope { ... on SiteType { region { name } } }
            }
        }
        """
        data = execute(query, admin)
        self.assertEqual({p['prefix']: (p['a'], p['b']) for p in data['prefixes']}, {
            '10.1.0.0/16': ({'slug': 'site-1'}, {'region': {'name': 'Region 1'}}),
            '10.2.0.0/16': ({'slug': 'site-2'}, {'region': None}),
        })

        # Targets loaded by the first execution do not carry its permissions into this one
        data = execute(query, User.objects.get(pk=self.user.pk))
        self.assertEqual({p['prefix']: (p['a'], p['b']) for p in data['prefixes']}, {
            '10.1.0.0/16': ({'slug': 'site-1'}, {'region': None}),
            '10.2.0.0/16': (None, None),
        })

    def test_graphql_generic_prefetch_model_without_restrict(self):
        """
        build_gfk_prefetch() accepts target models without a restricted manager, as BaseObjectType.get_queryset() does.
        """
        dashboard = Dashboard.objects.create(user=self.user)
        entry = JournalEntry.objects.create(assigned_object=dashboard, comments='Entry 1')

        @strawberry.type
        class PluginQuery:
            @strawberry.field
            def target(self, info: Info) -> int:
                obj = JournalEntry.objects.get(pk=entry.pk)
                prefetch_related_objects([obj], build_gfk_prefetch('assigned_object', [Site, Dashboard])(info))
                return obj.assigned_object.pk

        context = SimpleNamespace(request=SimpleNamespace(user=self.user))
        result = strawberry.Schema(query=PluginQuery).execute_sync('{ target }', context_value=context)
        self.assertIsNone(result.errors)
        self.assertEqual(result.data, {'target': dashboard.pk})

    def test_graphql_plugin_display_does_not_inherit_other_model_columns(self):
        """Types decorated directly by plugins must not inherit another model's display hints."""
        platform = Platform.objects.create(name='Display Platform', slug='display-platform')

        @strawberry_django.type(Platform, fields=['name'])
        class PluginPlatformType(PrimaryObjectType):
            pass

        @strawberry.type
        class PluginQuery:
            platforms: list[PluginPlatformType] = strawberry_django.field()

        plugin_schema = strawberry.Schema(query=PluginQuery, extensions=[DjangoOptimizerExtension])
        self.user.is_superuser = True
        result = plugin_schema.execute_sync(
            '{ platforms { name display } }',
            context_value=SimpleNamespace(request=SimpleNamespace(user=self.user)),
        )
        self.assertIsNone(result.errors)
        self.assertEqual(result.data['platforms'], [{'name': platform.name, 'display': str(platform)}])

    @override_settings(LOGIN_REQUIRED=True)
    def test_graphql_datafile_display_does_not_load_binary_data(self):
        """Rendering a file path must not select the file's binary contents."""
        self.add_permissions('core.view_datafile')
        source = DataSource.objects.create(name='Display Source', type='local', source_url='file:///tmp/display/')
        datafile = DataFile.objects.create(
            source=source, path='display.txt', last_updated=timezone.now(),
            size=7, hash='0' * 64, data=b'content',
        )
        with CaptureQueriesContext(connection) as context:
            response = self.client.post(
                reverse('graphql'), data={'query': '{ data_file_list { display } }'}, format='json', **self.header,
            )
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = response.json()
        self.assertNotIn('errors', data)
        self.assertEqual(data['data']['data_file_list'], [{'display': datafile.path}])
        file_queries = [q['sql'] for q in context.captured_queries if 'FROM "core_datafile"' in q['sql']]
        self.assertTrue(file_queries)
        for sql in file_queries:
            self.assertNotIn('"core_datafile"."data"', sql)

    @override_settings(LOGIN_REQUIRED=True)
    def test_graphql_nested_display_is_batched(self):
        """
        Selecting `display` on a nested object must not reload each row to read deferred columns (no N+1).
        """
        self.add_permissions(
            'dcim.view_device', 'dcim.view_devicerole', 'dcim.view_interface', 'dcim.view_macaddress'
        )

        site = Site.objects.first()
        manufacturer = Manufacturer.objects.create(name='Display Manufacturer', slug='display-manufacturer')
        device_type = DeviceType.objects.create(manufacturer=manufacturer, model='Display Model', slug='display-model')
        device_role = DeviceRole.objects.create(name='Display Role', slug='display-role')
        devices = Device.objects.bulk_create([
            Device(name=f'Display Device {index}', device_type=device_type, role=device_role, site=site)
            for index in range(5)
        ])
        for index, device in enumerate(devices):
            interface = Interface.objects.create(name='eth0', device=device, type='1000baset')
            mac = MACAddress.objects.create(mac_address=f'00:00:00:00:00:{index:02x}', assigned_object=interface)
            interface.primary_mac_address = mac
            interface.save()

        query = """
        {
            device_list(filters: {role: {slug: {exact: "display-role"}}}) {
                name
                interfaces {
                    name
                    primary_mac_address {
                        display
                    }
                }
            }
        }
        """
        url = reverse('graphql')

        with CaptureQueriesContext(connection) as context:
            response = self.client.post(url, data={'query': query}, format='json', **self.header)

        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = json.loads(response.content)
        self.assertNotIn('errors', data)
        self.assertEqual(len(data['data']['device_list']), len(devices))
        for device_data in data['data']['device_list']:
            self.assertTrue(device_data['interfaces'][0]['primary_mac_address']['display'])

        mac_queries = count_primary_table_queries(context.captured_queries, 'dcim_macaddress')
        self.assertLessEqual(
            mac_queries,
            2,
            msg=f'Expected batched MAC address lookup, got {mac_queries} MAC address queries for 5 devices',
        )

    def test_graphql_deferred_fields_are_batched(self):
        """
        Deferred columns and relations read by a resolver the optimizer can't analyze (`link_peers` reads `cable`
        and `wireless_link`) must load with one query for all objects returned, not one query per object.
        """
        self.add_permissions('dcim.view_interface', 'dcim.view_device')

        manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1')
        device_type = DeviceType.objects.create(manufacturer=manufacturer, model='Device Type 1', slug='device-type-1')
        device_role = DeviceRole.objects.create(name='Device Role 1', slug='device-role-1')
        devices = Device.objects.bulk_create([
            Device(name=f'Device {index}', device_type=device_type, role=device_role, site=Site.objects.first())
            for index in range(1, 4)
        ])
        interfaces = {
            device.name: Interface.objects.bulk_create([
                Interface(device=device, name=f'eth{index}', type='1000baset') for index in range(5)
            ])
            for device in devices
        }
        # Device 1's interfaces have no cable; device 2's are each cabled to the interface of the same name on device 3
        for a_interface, b_interface in zip(interfaces['Device 2'], interfaces['Device 3']):
            Cable(a_terminations=[a_interface], b_terminations=[b_interface]).save()

        query = """
        {
            interface_list(filters: {device: {name: {exact: "%s"}}}, pagination: {limit: %d}) {
                name
                link_peers { ... on InterfaceType { name } }
            }
        }
        """
        url = reverse('graphql')

        def get_link_peers(device_name, limit):
            with CaptureQueriesContext(connection) as context:
                response = self.client.post(
                    url, data={'query': query % (device_name, limit)}, format='json', **self.header
                )
            self.assertHttpStatus(response, status.HTTP_200_OK)
            data = json.loads(response.content)
            self.assertNotIn('errors', data)
            link_peers = {
                interface['name']: [peer['name'] for peer in interface['link_peers']]
                for interface in data['data']['interface_list']
            }
            self.assertEqual(len(link_peers), limit)
            return link_peers, context.captured_queries

        # Deferred columns (cable, wireless_link) are loaded once, however many interfaces are returned
        interface_queries = {}
        for limit in (1, 5):
            link_peers, queries = get_link_peers('Device 1', limit)
            self.assertEqual(link_peers, {f'eth{index}': [] for index in range(limit)})
            interface_queries[limit] = count_primary_table_queries(queries, 'dcim_interface')
        self.assertEqual(interface_queries[5], interface_queries[1])

        # Cables are loaded once, however many interfaces are returned
        cable_queries = {}
        for limit in (1, 5):
            link_peers, queries = get_link_peers('Device 2', limit)
            self.assertEqual(link_peers, {f'eth{index}': [f'eth{index}'] for index in range(limit)})
            cable_queries[limit] = count_primary_table_queries(queries, 'dcim_cable')
        self.assertEqual(cable_queries[5], cable_queries[1])

    def test_graphql_link_peers_permissions(self):
        """
        Link peers and connected endpoints include only objects the user may view, in their original order, and the
        relations of those objects are restricted too, whether the query optimizer is enabled, disabled, absent or
        not prefetching.
        """
        interfaces = [
            Interface.objects.create(device=create_test_device(f'Device {index}'), name='eth0', type='1000baset')
            for index in (1, 2)
        ]
        Cable(a_terminations=[interfaces[0]], b_terminations=[interfaces[1]]).save()
        obj_perm = ObjectPermission(name='Interface view', actions=['view'], constraints={'device__name': 'Device 1'})
        obj_perm.save()
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(Interface))

        url = reverse('graphql')
        query = """
        {
            interface_list {
                id
                link_peers { ... on InterfaceType { id device { name } } }
                connected_endpoints { ... on InterfaceType { id device { name } } }
            }
        }
        """

        def get_results(query):
            response = self.client.post(url, data={'query': query}, format='json', **self.header)
            self.assertHttpStatus(response, status.HTTP_200_OK)
            data = json.loads(response.content)
            results = {'enabled': (data['data'], [(e['message'], e['path']) for e in data.get('errors', [])])}
            for mode, result in execute_without_prefetching(query, User.objects.get(pk=self.user.pk)).items():
                results[mode] = (result.data, [(e.message, e.path) for e in result.errors or []])
            return results

        # The peer is hidden
        for mode, (data, errors) in get_results(query).items():
            self.assertEqual(errors, [], msg=mode)
            self.assertEqual(data['interface_list'], [
                {'id': str(interfaces[0].pk), 'link_peers': [], 'connected_endpoints': []},
            ], msg=mode)

        # The peer is visible but its device is not, so the non-null device fails as it does at the top level. Each
        # field runs on its own, as the first failure can stop the other field from resolving.
        obj_perm.constraints = None
        obj_perm.save()
        for field in ('link_peers', 'connected_endpoints'):
            field_query = f'{{ interface_list {{ id {field} {{ ... on InterfaceType {{ id device {{ name }} }} }} }} }}'
            for mode, (data, errors) in get_results(field_query).items():
                self.assertIsNone(data, msg=f'{field} {mode}')
                self.assertTrue(any(
                    message == 'Cannot return null for non-nullable field InterfaceType.device.' and field in path
                    for message, path in errors
                ), msg=f'{field} {mode}: {errors}')

        self.add_permissions('dcim.view_device')
        response = self.client.post(url, data={'query': query}, format='json', **self.header)
        data = json.loads(response.content)
        self.assertNotIn('errors', data)
        for interface, peer, device in ((0, 1, 'Device 2'), (1, 0, 'Device 1')):
            result = next(i for i in data['data']['interface_list'] if i['id'] == str(interfaces[interface].pk))
            expected = [{'id': str(interfaces[peer].pk), 'device': {'name': device}}]
            self.assertEqual(result['link_peers'], expected)
            self.assertEqual(result['connected_endpoints'], expected)

        # Duplicates and order survive the reload
        peers = [interfaces[1], interfaces[0], interfaces[1]]
        with mock.patch.object(Interface, 'link_peers', new_callable=mock.PropertyMock, return_value=peers):
            response = self.client.post(url, data={'query': (
                f'{{ interface_list(filters: {{id: {{in_list: ["{interfaces[0].pk}"]}}}}) '
                '{ link_peers { ... on InterfaceType { id } } } }'
            )}, format='json', **self.header)
        data = json.loads(response.content)
        self.assertEqual(data['data']['interface_list'][0]['link_peers'], [{'id': str(peer.pk)} for peer in peers])

    def test_graphql_link_peers_reload_is_batched(self):
        """
        Reloaded link peers load the relations read by their own link_peers with one query for all peers.
        """
        devices = [create_test_device(f'Device {index}') for index in (1, 2, 3)]
        single_peer = Interface.objects.create(device=devices[0], name='eth0', type='1000baset')
        triple_peer = Interface.objects.create(device=devices[0], name='eth1', type='1000baset')
        peers = [
            Interface.objects.create(device=devices[index], name=f'eth{port}', type='1000baset')
            for index, port in ((1, 0), (2, 0), (2, 1), (2, 2))
        ]
        Cable(a_terminations=[single_peer], b_terminations=peers[:1]).save()
        Cable(a_terminations=[triple_peer], b_terminations=peers[1:]).save()
        self.add_permissions('dcim.view_interface')

        url = reverse('graphql')
        query = (
            '{ interface_list(filters: {id: {in_list: ["%s"]}}) '
            '{ link_peers { ... on InterfaceType { name link_peers { ... on InterfaceType { name } } } } } }'
        )
        cable_queries = {}
        for interface, count in ((single_peer, 1), (triple_peer, 3)):
            with CaptureQueriesContext(connection) as context:
                response = self.client.post(url, data={'query': query % interface.pk}, format='json', **self.header)
            self.assertHttpStatus(response, status.HTTP_200_OK)
            data = json.loads(response.content)
            self.assertNotIn('errors', data)
            link_peers = data['data']['interface_list'][0]['link_peers']
            self.assertEqual(len(link_peers), count)
            self.assertTrue(all(peer['link_peers'] == [{'name': interface.name}] for peer in link_peers))
            cable_queries[count] = count_primary_table_queries(context.captured_queries, 'dcim_cable')
        self.assertEqual(cable_queries[3], cable_queries[1])

    def test_graphql_link_peers_reload_is_batched_across_objects(self):
        """
        Link peers and connected endpoints are reloaded with one query for all objects in a list, rather than one per
        object. (Reading the model properties themselves is not batched.)
        """
        self.add_permissions('dcim.view_interface', 'dcim.view_device')
        device_a = create_test_device('Device A')
        device_b = create_test_device('Device B')
        for index in range(4):
            Cable(
                a_terminations=[Interface.objects.create(device=device_a, name=f'eth{index}', type='1000baset')],
                b_terminations=[Interface.objects.create(device=device_b, name=f'eth{index}', type='1000baset')],
            ).save()

        url = reverse('graphql')
        query = (
            '{ interface_list(filters: {device: {name: {exact: "Device A"}}}, pagination: {limit: %d}) '
            '{ link_peers { ... on InterfaceType { name device { name } } } '
            'connected_endpoints { ... on InterfaceType { name } } } }'
        )
        reloads = {}
        for limit in (1, 4):
            with mock.patch(
                'netbox.graphql.optimization._get_restricted_queryset', wraps=optimization._get_restricted_queryset
            ) as get_restricted_queryset:
                response = self.client.post(url, data={'query': query % limit}, format='json', **self.header)
            self.assertHttpStatus(response, status.HTTP_200_OK)
            data = json.loads(response.content)
            self.assertNotIn('errors', data)
            self.assertEqual(len(data['data']['interface_list']), limit)
            for interface in data['data']['interface_list']:
                self.assertEqual(len(interface['link_peers']), 1)
                self.assertEqual(interface['link_peers'][0]['device'], {'name': 'Device B'})
                self.assertEqual(len(interface['connected_endpoints']), 1)
            reloads[limit] = get_restricted_queryset.call_count
        # One reload for each field
        self.assertEqual(reloads, {1: 2, 4: 2})

    def test_graphql_generic_relation_unlisted_model(self):
        """
        A generic relation to a model which the field does not list resolves to null, rather than loading the object
        without restrictions, whether the query optimizer is enabled, disabled, absent or not prefetching.
        """
        device = create_test_device('Device 1')
        intake = CoolingIntake.objects.create(device=device, name='Intake 1')
        InventoryItem.objects.create(device=device, name='Item 1', component=intake)
        self.add_permissions('dcim.view_inventoryitem', 'dcim.view_device')

        url = reverse('graphql')
        query = '{ inventory_item_list { name component { __typename } } }'
        expected = [{'name': 'Item 1', 'component': None}]
        response = self.client.post(url, data={'query': query}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = json.loads(response.content)
        self.assertNotIn('errors', data)
        self.assertEqual(data['data']['inventory_item_list'], expected)
        for mode, result in execute_without_prefetching(query, User.objects.get(pk=self.user.pk)).items():
            self.assertIsNone(result.errors, msg=mode)
            self.assertEqual(result.data['inventory_item_list'], expected, msg=mode)

    def test_graphql_single_related_object_permissions(self):
        """
        Single related objects resolved by custom resolvers (parents, a VLAN's service VLAN, a device's parent bay and
        virtual chassis) resolve to null when the user may not view them, whether the query optimizer is enabled,
        disabled, absent or not prefetching.
        """
        parent_device = create_test_device('Parent device')
        device = create_test_device('Child device')
        DeviceBay.objects.create(device=parent_device, name='Bay 1', installed_device=device)
        VirtualChassis.objects.create(name='VC 1', master=device)
        region = Region.objects.create(name='Parent', slug='parent')
        Region.objects.create(name='Child', slug='child', parent=region)
        site_group = SiteGroup.objects.create(name='Parent', slug='parent')
        SiteGroup.objects.create(name='Child', slug='child', parent=site_group)
        item = InventoryItem.objects.create(device=device, name='Parent')
        InventoryItem.objects.create(device=device, name='Child', parent=item)
        item_template = InventoryItemTemplate.objects.create(device_type=device.device_type, name='Parent')
        InventoryItemTemplate.objects.create(device_type=device.device_type, name='Child', parent=item_template)
        module_bay = ModuleBay.objects.create(device=device, name='Parent')
        # A module bay's parent is the bay holding the module it belongs to
        module_type = ModuleType.objects.create(manufacturer=device.device_type.manufacturer, model='Module Type 1')
        module = Module.objects.create(device=device, module_bay=module_bay, module_type=module_type)
        ModuleBay.objects.create(device=device, name='Child', module=module)
        svlan = VLAN.objects.create(vid=100, name='Parent', qinq_role=VLANQinQRoleChoices.ROLE_SERVICE)
        VLAN.objects.create(vid=200, name='Child', qinq_role=VLANQinQRoleChoices.ROLE_CUSTOMER, qinq_svlan=svlan)

        url = reverse('graphql')
        # The listed object is named "Child" (or "Child device"); the related object is hidden until granted
        cases = (
            ('region_list', Region, 'parent', Region, {'name': 'Parent'}),
            ('site_group_list', SiteGroup, 'parent', SiteGroup, {'name': 'Parent'}),
            ('inventory_item_list', InventoryItem, 'parent', InventoryItem, {'name': 'Parent'}),
            ('inventory_item_template_list', InventoryItemTemplate, 'parent', InventoryItemTemplate,
             {'name': 'Parent'}),
            ('module_bay_list', ModuleBay, 'parent', ModuleBay, {'name': 'Parent'}),
            ('vlan_list', VLAN, 'qinq_svlan', VLAN, {'name': 'Parent'}),
            ('device_list', Device, 'parent_bay', DeviceBay, {'name': 'Bay 1'}),
            ('device_list', Device, 'vc_master_for', VirtualChassis, {'name': 'VC 1'}),
        )
        for list_field, model, relation, target_model, visible_target in cases:
            with self.cleanupSubTest(list_field=list_field, relation=relation):
                child_name = 'Child device' if model is Device else 'Child'
                query = f'{{ {list_field} {{ name {relation} {{ name }} }} }}'

                def grant(model, constraints=None):
                    obj_perm = ObjectPermission(
                        name=f'View {model.__name__}', actions=['view'], constraints=constraints
                    )
                    obj_perm.save()
                    obj_perm.users.add(self.user)
                    obj_perm.object_types.add(ObjectType.objects.get_for_model(model))
                    return obj_perm

                def get_child_relations():
                    response = self.client.post(url, data={'query': query}, format='json', **self.header)
                    self.assertHttpStatus(response, status.HTTP_200_OK)
                    data = json.loads(response.content)
                    results = {'enabled': (data['data'], data.get('errors'))}
                    # A fresh user, so its permission cache reflects the permissions granted so far
                    user = User.objects.get(pk=self.user.pk)
                    for mode, result in execute_without_prefetching(query, user).items():
                        results[mode] = (result.data, result.errors)
                    relations = {}
                    for mode, (data, errors) in results.items():
                        self.assertIsNone(errors, msg=mode)
                        child = next(obj for obj in data[list_field] if obj['name'] == child_name)
                        relations[mode] = child[relation]
                    return relations

                # Only the listed object may be viewed
                obj_perm = grant(model, {'name': child_name})
                for mode, value in get_child_relations().items():
                    self.assertIsNone(value, msg=mode)

                # The related object may be viewed too
                if target_model is model:
                    obj_perm.constraints = None
                    obj_perm.save()
                else:
                    grant(target_model)
                for mode, value in get_child_relations().items():
                    self.assertEqual(value, visible_target, msg=mode)

    def test_graphql_interface_l2vpn_termination_permissions(self):
        """
        An interface's L2VPN termination resolves only when the user may view it, and so do the relations below it,
        whether the query optimizer is enabled, disabled, absent or not prefetching.
        """
        device = create_test_device('Device 1')
        interface = Interface.objects.create(device=device, name='eth0', type='1000baset')
        Interface.objects.create(device=device, name='eth1', type='1000baset')
        l2vpn = L2VPN.objects.create(name='L2VPN 1', slug='l2vpn-1', type=L2VPNTypeChoices.TYPE_VXLAN)
        termination = L2VPNTermination.objects.create(l2vpn=l2vpn, assigned_object=interface)
        self.add_permissions('dcim.view_interface')

        url = reverse('graphql')
        query = '{ interface_list { name l2vpn_termination { id l2vpn { name } } } }'

        def get_results():
            response = self.client.post(url, data={'query': query}, format='json', **self.header)
            self.assertHttpStatus(response, status.HTTP_200_OK)
            data = json.loads(response.content)
            results = {'enabled': (data['data'], [error['message'] for error in data.get('errors', [])])}
            for mode, result in execute_without_prefetching(query, User.objects.get(pk=self.user.pk)).items():
                results[mode] = (result.data, [error.message for error in result.errors or []])
            return {
                mode: ({i['name']: i['l2vpn_termination'] for i in data['interface_list']}, errors)
                for mode, (data, errors) in results.items()
            }

        # The termination is hidden
        for mode, (terminations, errors) in get_results().items():
            self.assertEqual(errors, [], msg=mode)
            self.assertEqual(terminations, {'eth0': None, 'eth1': None}, msg=mode)

        # The termination is visible but its L2VPN is not, so the non-null L2VPN fails and nulls the termination
        self.add_permissions('vpn.view_l2vpntermination')
        for mode, (terminations, errors) in get_results().items():
            self.assertEqual(terminations, {'eth0': None, 'eth1': None}, msg=mode)
            self.assertIn('Cannot return null for non-nullable field L2VPNTerminationType.l2vpn.', errors, msg=mode)

        self.add_permissions('vpn.view_l2vpn')
        for mode, (terminations, errors) in get_results().items():
            self.assertEqual(errors, [], msg=mode)
            self.assertEqual(terminations, {
                'eth0': {'id': str(termination.pk), 'l2vpn': {'name': 'L2VPN 1'}},
                'eth1': None,
            }, msg=mode)

        # Each interface loads its termination with at most one query
        with CaptureQueriesContext(connection) as context:
            response = self.client.post(url, data={'query': query}, format='json', **self.header)
        self.assertLessEqual(count_primary_table_queries(context.captured_queries, 'vpn_l2vpntermination'), 2)
        self.assertNotIn('errors', json.loads(response.content))

    def test_offset_pagination(self):
        self.add_permissions('dcim.view_site')
        url = reverse('graphql')

        # Test `limit` only
        query = """
        {
            site_list(pagination: {limit: 3}) {
                id name
            }
        }
        """
        response = self.client.post(url, data={'query': query}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = json.loads(response.content)
        self.assertNotIn('errors', data)
        self.assertEqual(len(data['data']['site_list']), 3)
        self.assertEqual(data['data']['site_list'][0]['name'], 'Site 1')
        self.assertEqual(data['data']['site_list'][1]['name'], 'Site 2')
        self.assertEqual(data['data']['site_list'][2]['name'], 'Site 3')

        # Test `offset` only
        query = """
        {
            site_list(pagination: {offset: 3}) {
                id name
            }
        }
        """
        response = self.client.post(url, data={'query': query}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = json.loads(response.content)
        self.assertNotIn('errors', data)
        self.assertEqual(len(data['data']['site_list']), 4)
        self.assertEqual(data['data']['site_list'][0]['name'], 'Site 4')
        self.assertEqual(data['data']['site_list'][1]['name'], 'Site 5')
        self.assertEqual(data['data']['site_list'][2]['name'], 'Site 6')
        self.assertEqual(data['data']['site_list'][3]['name'], 'Site 7')

        # Test `offset` & `limit`
        query = """
        {
            site_list(pagination: {offset: 3, limit: 3}) {
                id name
            }
        }
        """
        response = self.client.post(url, data={'query': query}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = json.loads(response.content)
        self.assertNotIn('errors', data)
        self.assertEqual(len(data['data']['site_list']), 3)
        self.assertEqual(data['data']['site_list'][0]['name'], 'Site 4')
        self.assertEqual(data['data']['site_list'][1]['name'], 'Site 5')
        self.assertEqual(data['data']['site_list'][2]['name'], 'Site 6')

    def test_cursor_pagination(self):
        self.add_permissions('dcim.view_site')
        url = reverse('graphql')

        # Page 1
        query = """
        {
            site_list(pagination: {start: 0, limit: 3}) {
                id name
            }
        }
        """
        response = self.client.post(url, data={'query': query}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = json.loads(response.content)
        self.assertNotIn('errors', data)
        self.assertEqual(len(data['data']['site_list']), 3)
        self.assertEqual(data['data']['site_list'][0]['name'], 'Site 1')
        self.assertEqual(data['data']['site_list'][1]['name'], 'Site 2')
        self.assertEqual(data['data']['site_list'][2]['name'], 'Site 3')

        # Page 2
        start_id = int(data['data']['site_list'][-1]['id']) + 1
        query = """
        {
            site_list(pagination: {start: """ + str(start_id) + """, limit: 3}) {
                id name
            }
        }
        """
        response = self.client.post(url, data={'query': query}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = json.loads(response.content)
        self.assertNotIn('errors', data)
        self.assertEqual(len(data['data']['site_list']), 3)
        self.assertEqual(data['data']['site_list'][0]['name'], 'Site 4')
        self.assertEqual(data['data']['site_list'][1]['name'], 'Site 5')
        self.assertEqual(data['data']['site_list'][2]['name'], 'Site 6')

        # Page 3
        start_id = int(data['data']['site_list'][-1]['id']) + 1
        query = """
        {
            site_list(pagination: {start: """ + str(start_id) + """, limit: 3}) {
                id name
            }
        }
        """
        response = self.client.post(url, data={'query': query}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = json.loads(response.content)
        self.assertNotIn('errors', data)
        self.assertEqual(len(data['data']['site_list']), 1)
        self.assertEqual(data['data']['site_list'][0]['name'], 'Site 7')

    @override_settings(MAX_PAGE_SIZE=3)
    def test_max_page_size(self):
        self.add_permissions('dcim.view_site')
        url = reverse('graphql')

        # Request without explicit limit should be capped by MAX_PAGE_SIZE
        query = """
        {
            site_list {
                id name
            }
        }
        """
        response = self.client.post(url, data={'query': query}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = json.loads(response.content)
        self.assertNotIn('errors', data)
        self.assertEqual(len(data['data']['site_list']), 3)

        # Request with limit exceeding MAX_PAGE_SIZE should be capped
        query = """
        {
            site_list(pagination: {limit: 100}) {
                id name
            }
        }
        """
        response = self.client.post(url, data={'query': query}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = json.loads(response.content)
        self.assertNotIn('errors', data)
        self.assertEqual(len(data['data']['site_list']), 3)

        # Request with limit under MAX_PAGE_SIZE should be respected
        query = """
        {
            site_list(pagination: {limit: 2}) {
                id name
            }
        }
        """
        response = self.client.post(url, data={'query': query}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = json.loads(response.content)
        self.assertNotIn('errors', data)
        self.assertEqual(len(data['data']['site_list']), 2)

    def test_to_one_relation_prefetch(self):
        """
        A prefetched to-one relation should be fetched with a plain `WHERE id IN (...)` query, rather than
        with a window function partitioned by the parent ID (which returns every row sharing the related
        object, regardless of the requested page size).
        """
        self.add_permissions('dcim.view_device', 'dcim.view_site')
        url = reverse('graphql')

        site = Site.objects.first()
        manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1')
        device_type = DeviceType.objects.create(manufacturer=manufacturer, model='Device Type 1', slug='device-type-1')
        role = DeviceRole.objects.create(name='Device Role 1', slug='device-role-1')
        Device.objects.bulk_create([
            Device(name=f'Device {i}', site=site, device_type=device_type, role=role)
            for i in range(1, 21)
        ])

        # Request two of the twenty devices at the site
        query = """
        {
            device_list(pagination: {limit: 2}) {
                name
                site { name }
            }
        }
        """
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.post(url, data={'query': query}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = json.loads(response.content)
        self.assertNotIn('errors', data)
        self.assertEqual(len(data['data']['device_list']), 2)
        self.assertEqual(data['data']['device_list'][0]['site']['name'], site.name)

        # The site should have been fetched by exactly one query. (Asserting that it exists keeps the
        # assertions below from silently passing if the site is ever fetched some other way.)
        site_queries = [q['sql'] for q in ctx.captured_queries if 'FROM "dcim_site"' in q['sql']]
        self.assertEqual(len(site_queries), 1, msg=f'Expected one query against dcim_site, got {site_queries}')

        # That query should not apply window pagination, nor join back to the devices table (which would
        # return one row per device at the site)
        self.assertNotIn('ROW_NUMBER', site_queries[0])
        self.assertNotIn('dcim_device', site_queries[0])

    @override_settings(MAX_PAGE_SIZE=3)
    def test_max_page_size_nested_list(self):
        """
        MAX_PAGE_SIZE should still be enforced on a nested list relation.
        """
        self.add_permissions('dcim.view_device', 'dcim.view_site')
        url = reverse('graphql')

        site = Site.objects.first()
        manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1')
        device_type = DeviceType.objects.create(manufacturer=manufacturer, model='Device Type 1', slug='device-type-1')
        role = DeviceRole.objects.create(name='Device Role 1', slug='device-role-1')
        Device.objects.bulk_create([
            Device(name=f'Device {i}', site=site, device_type=device_type, role=role)
            for i in range(1, 6)
        ])

        query = """
        {
            site_list(pagination: {limit: 1}) {
                name
                devices { name }
            }
        }
        """
        response = self.client.post(url, data={'query': query}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = json.loads(response.content)
        self.assertNotIn('errors', data)
        self.assertEqual(len(data['data']['site_list'][0]['devices']), 3)

    def test_distinct_nested_list(self):
        """
        The `DISTINCT` filter should deduplicate a nested list field which is filtered across a to-many
        relation, just as it does for the equivalent top-level list field.
        """
        self.add_permissions('dcim.view_device', 'dcim.view_site', 'dcim.view_interface')
        url = reverse('graphql')

        site = Site.objects.get(slug='site-1')
        manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1')
        device_type = DeviceType.objects.create(manufacturer=manufacturer, model='Device Type 1', slug='device-type-1')
        role = DeviceRole.objects.create(name='Device Role 1', slug='device-role-1')
        devices = Device.objects.bulk_create([
            Device(name=f'Device {i}', site=site, device_type=device_type, role=role)
            for i in range(1, 3)
        ])
        Interface.objects.bulk_create([
            Interface(device=device, name=f'eth{i}', type='1000base-t')
            for device in devices
            for i in range(3)
        ])

        # Each device should be returned exactly once, despite having three matching interfaces
        query = """
        {
            site_list(filters: {slug: {exact: "site-1"}}) {
                name
                devices(filters: {DISTINCT: true, interfaces: {name: {starts_with: "eth"}}}) {
                    name
                }
            }
        }
        """
        response = self.client.post(url, data={'query': query}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = json.loads(response.content)
        self.assertNotIn('errors', data)
        self.assertEqual(
            [device['name'] for device in data['data']['site_list'][0]['devices']],
            ['Device 1', 'Device 2']
        )

        # The equivalent top-level query should return the same devices
        query = """
        {
            device_list(filters: {DISTINCT: true, interfaces: {name: {starts_with: "eth"}}}) {
                name
            }
        }
        """
        response = self.client.post(url, data={'query': query}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = json.loads(response.content)
        self.assertNotIn('errors', data)
        self.assertEqual(
            [device['name'] for device in data['data']['device_list']],
            ['Device 1', 'Device 2']
        )

    @override_settings(MAX_PAGE_SIZE=2)
    def test_distinct_nested_list_max_page_size(self):
        """
        MAX_PAGE_SIZE should still be enforced on a deduplicated nested list field, and should be applied
        to the number of distinct objects returned (not to the number of joined rows).
        """
        self.add_permissions('dcim.view_device', 'dcim.view_site', 'dcim.view_interface')
        url = reverse('graphql')

        site = Site.objects.get(slug='site-1')
        manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1')
        device_type = DeviceType.objects.create(manufacturer=manufacturer, model='Device Type 1', slug='device-type-1')
        role = DeviceRole.objects.create(name='Device Role 1', slug='device-role-1')
        devices = Device.objects.bulk_create([
            Device(name=f'Device {i}', site=site, device_type=device_type, role=role)
            for i in range(1, 5)
        ])
        Interface.objects.bulk_create([
            Interface(device=device, name=f'eth{i}', type='1000base-t')
            for device in devices
            for i in range(3)
        ])

        query = """
        {
            site_list(filters: {slug: {exact: "site-1"}}) {
                name
                devices(filters: {DISTINCT: true, interfaces: {name: {starts_with: "eth"}}}) {
                    name
                }
            }
        }
        """
        response = self.client.post(url, data={'query': query}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = json.loads(response.content)
        self.assertNotIn('errors', data)
        self.assertEqual(
            [device['name'] for device in data['data']['site_list'][0]['devices']],
            ['Device 1', 'Device 2']
        )

        # An explicit offset should likewise be applied to the distinct objects
        query = """
        {
            site_list(filters: {slug: {exact: "site-1"}}) {
                name
                devices(
                    pagination: {offset: 1, limit: 2},
                    filters: {DISTINCT: true, interfaces: {name: {starts_with: "eth"}}}
                ) {
                    name
                }
            }
        }
        """
        response = self.client.post(url, data={'query': query}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = json.loads(response.content)
        self.assertNotIn('errors', data)
        self.assertEqual(
            [device['name'] for device in data['data']['site_list'][0]['devices']],
            ['Device 2', 'Device 3']
        )

    def test_distinct_window_pagination_tied_ordering(self):
        """
        Two rows which represent *different* objects must never be assigned the same rank, even when they
        compare equal under the queryset's ordering. `DENSE_RANK()` ties such rows by definition, so the
        primary key is appended to the window ordering to separate them; without it every device below
        would be assigned rank 1 and the limit of two would return all four of them.
        """
        site = Site.objects.get(slug='site-1')
        manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1')
        device_type = DeviceType.objects.create(manufacturer=manufacturer, model='Device Type 1', slug='device-type-1')
        role = DeviceRole.objects.create(name='Device Role 1', slug='device-role-1')
        devices = Device.objects.bulk_create([
            Device(name=f'Device {i}', site=site, device_type=device_type, role=role)
            for i in range(1, 5)
        ])
        Interface.objects.bulk_create([
            Interface(device=device, name=f'eth{i}', type='1000base-t')
            for device in devices
            for i in range(3)
        ])

        # Order by a column whose value is identical for every device, so that the ordering alone cannot
        # distinguish them. Each device additionally matches three interfaces, so the join emits three
        # duplicate rows per device which DISTINCT must still collapse.
        queryset = Device.objects.filter(
            site=site, interfaces__name__startswith='eth'
        ).order_by('status').distinct()
        queryset = apply_distinct_window_pagination(queryset, related_field_id='site_id', limit=2)

        results = list(queryset)
        self.assertEqual(sorted(device.name for device in results), ['Device 1', 'Device 2'])
        self.assertEqual(sorted(device._strawberry_row_number for device in results), [1, 2])

    def test_pagination_conflict(self):
        url = reverse('graphql')
        query = """
        {
            site_list(pagination: {start: 1, offset: 1}) {
                id name
            }
        }
        """
        response = self.client.post(url, data={'query': query}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = json.loads(response.content)
        self.assertIn('errors', data)
        self.assertEqual(data['errors'][0]['message'], 'Cannot specify both `start` and `offset` in pagination.')

    def test_graphql_display_independent_of_selection(self):
        """
        An object's display value is its string representation, including related objects the user may not view,
        whichever of its relations the query selects and in whichever order, and whether the query optimizer is
        enabled, disabled, absent or not prefetching. The related objects themselves remain hidden.
        """
        site = Site.objects.create(name='Display site', slug='display-site')
        device = create_test_device('Device 1', site=site)
        interface = Interface.objects.create(device=device, name='eth0', type='1000baset')
        fhrp_group = FHRPGroup.objects.create(protocol=FHRPGroupProtocolChoices.PROTOCOL_VRRP2, group_id=1)
        assignment = FHRPGroupAssignment.objects.create(group=fhrp_group, interface=interface, priority=100)
        virtual_chassis = VirtualChassis.objects.create(name='VC 1')
        unnamed_device = create_test_device(None, site=site, virtual_chassis=virtual_chassis, vc_position=1)
        contact = Contact.objects.create(name='Contact 1')
        role = ContactRole.objects.create(name='Role 1', slug='role-1')
        contact_assignment = ContactAssignment.objects.create(contact=contact, object=site, role=role)
        # The user may not view the interface, virtual chassis or contact which the display values include
        self.add_permissions(
            'ipam.view_fhrpgroupassignment',
            'ipam.view_fhrpgroup',
            'dcim.view_device',
            'tenancy.view_contactassignment',
        )

        interface_selection = 'interface { ... on InterfaceType { name } }'
        group_selection = 'group { group_id }'
        # The listed object, the relations to select, and the response expected for them. The FHRP group assignment's
        # relations have restricted resolvers, so they stay restricted without the query optimizer as well. The others
        # are restricted by the optimizer, which the GraphQL API always runs.
        cases = (
            ('fhrp_group_assignment_list', assignment, '', {}),
            ('fhrp_group_assignment_list', assignment, interface_selection, {'interface': None}),
            ('fhrp_group_assignment_list', assignment, group_selection, {'group': {'group_id': 1}}),
            (
                'fhrp_group_assignment_list', assignment, f'{interface_selection} {group_selection}',
                {'interface': None, 'group': {'group_id': 1}},
            ),
            ('device_list', unnamed_device, '', {}),
            ('device_list', unnamed_device, 'virtual_chassis { name }', {'virtual_chassis': None}),
            ('contact_assignment_list', contact_assignment, '', {}),
            ('contact_assignment_list', contact_assignment, 'contact { name }', {'contact': None}),
        )

        url = reverse('graphql')
        user = User.objects.get(pk=self.user.pk)
        for list_field, obj, selection, related in cases:
            expected = {'display': str(type(obj).objects.get(pk=obj.pk)), **related}
            # Select the relations both after and before the display field
            for fields in (f'display {selection}', f'{selection} display') if selection else ('display',):
                with self.cleanupSubTest(list_field=list_field, fields=fields):
                    query = f'{{ {list_field}(filters: {{id: {{exact: "{obj.pk}"}}}}) {{ {fields} }} }}'
                    response = self.client.post(url, data={'query': query}, format='json', **self.header)
                    self.assertHttpStatus(response, status.HTTP_200_OK)
                    data = json.loads(response.content)
                    self.assertIsNone(data.get('errors'))
                    self.assertEqual(data['data'][list_field], [expected])
                    for mode, result in execute_without_prefetching(query, user).items():
                        self.assertIsNone(result.errors, msg=mode)
                        row = result.data[list_field][0]
                        if list_field == 'fhrp_group_assignment_list':
                            self.assertEqual(row, expected, msg=mode)
                        else:
                            self.assertEqual(row['display'], expected['display'], msg=mode)

    def test_graphql_display_related_objects_batched(self):
        """
        Display values load the related objects which they include with a fixed number of queries per list.
        """
        role = ContactRole.objects.create(name='Role 1', slug='role-1')
        self.add_permissions('tenancy.view_contactassignment')

        url = reverse('graphql')
        # Each display value includes a contact and a site, which the user may not view
        query = '{ contact_assignment_list { display contact { name } } }'

        def count_queries(assignment_count):
            for i in range(ContactAssignment.objects.count(), assignment_count):
                site = Site.objects.create(name=f'Display site {i}', slug=f'display-site-{i}')
                contact = Contact.objects.create(name=f'Contact {i}')
                ContactAssignment.objects.create(contact=contact, object=site, role=role)
            with CaptureQueriesContext(connection) as queries:
                response = self.client.post(url, data={'query': query}, format='json', **self.header)
            data = json.loads(response.content)
            self.assertIsNone(data.get('errors'))
            self.assertEqual(
                [row['display'] for row in data['data']['contact_assignment_list']],
                [str(assignment) for assignment in ContactAssignment.objects.order_by('pk')],
            )
            return len(queries)

        count_queries(1)
        self.assertEqual(count_queries(2), count_queries(5))

    def test_graphql_display_fhrp_ip_addresses_batched(self):
        """
        The display values of FHRP groups and their assignments include each group's first IP address, which is loaded
        with a fixed number of queries per list whether or not the query selects the group's IP addresses.
        """
        # The user may not view the IP addresses which the display values include
        self.add_permissions('ipam.view_fhrpgroup', 'ipam.view_fhrpgroupassignment')
        device = create_test_device('Device 1')
        cases = (
            (FHRPGroup, 'fhrp_group_list', ''),
            (FHRPGroup, 'fhrp_group_list', 'ip_addresses { address }'),
            (FHRPGroupAssignment, 'fhrp_group_assignment_list', ''),
            (FHRPGroupAssignment, 'fhrp_group_assignment_list', 'group { ip_addresses { address } }'),
        )
        url = reverse('graphql')

        def count_queries(model, list_field, selection, group_count):
            for i in range(FHRPGroup.objects.count(), group_count):
                group = FHRPGroup.objects.create(protocol=FHRPGroupProtocolChoices.PROTOCOL_VRRP2, group_id=i + 1)
                IPAddress.objects.create(address=f'192.0.2.{i + 1}/24', assigned_object=group)
                interface = Interface.objects.create(device=device, name=f'eth{i}', type='1000baset')
                FHRPGroupAssignment.objects.create(group=group, interface=interface, priority=100)
            query = f'{{ {list_field} {{ display {selection} }} }}'
            with CaptureQueriesContext(connection) as queries:
                response = self.client.post(url, data={'query': query}, format='json', **self.header)
            data = json.loads(response.content)
            self.assertIsNone(data.get('errors'))
            self.assertEqual(
                [row['display'] for row in data['data'][list_field]],
                [str(obj) for obj in model.objects.all()],
            )
            return len(queries)

        for model, list_field, selection in cases:
            with self.cleanupSubTest(list_field=list_field, selection=selection):
                count_queries(model, list_field, selection, 1)
                self.assertEqual(
                    count_queries(model, list_field, selection, 2),
                    count_queries(model, list_field, selection, 5),
                )


class GraphQLQueryLoggerTestCase(APITestCase):

    @classmethod
    def setUpTestData(cls):
        Site.objects.create(name='Site 1', slug='site-1')

    def setUp(self):
        super().setUp()
        self.add_permissions('dcim.view_site')

    def _post(self, data, **kwargs):
        return self.client.post(reverse('graphql'), data=data, format='json', **kwargs)

    def test_operation_logged(self):
        """
        Each operation is logged with the user, token, client, normalized query and result summary.
        """
        query = (
            'query SiteNames($limit: Int) { '
            'site_list(filters: {name: {exact: "Site 1"}}, pagination: {limit: $limit}) { name } }'
        )
        with self.assertLogs('netbox.graphql.query', level='INFO') as cm:
            response = self._post({'query': query, 'variables': {'limit': 5}}, **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)

        self.assertEqual(len(cm.records), 1)
        data = cm.records[0].graphql
        expected_query = (
            'query SiteNames($limit:Int){site_list(filters:{name:{exact:""}}pagination:{limit:$limit}){name}}'
        )
        self.assertEqual(data['user'], self.user.username)
        self.assertEqual(data['token_id'], self.token.pk)
        self.assertEqual(data['client_ip'], '127.0.0.1')
        self.assertEqual(data['operation_name'], 'SiteNames')
        self.assertEqual(data['query'], expected_query)
        self.assertEqual(data['query_hash'], hashlib.sha256(expected_query.encode()).hexdigest())
        self.assertEqual(data['variables'], {'limit': 5})
        self.assertEqual(data['error_count'], 0)
        self.assertEqual(data['response_size'], len(response.content))
        self.assertGreaterEqual(data['duration_ms'], 0)
        self.assertIn(f'user={json.dumps(self.user.username)}', cm.output[0])
        self.assertIn('operation_name="SiteNames"', cm.output[0])
        self.assertNotIn('Site 1', cm.output[0])

    def test_session_authentication_has_no_token(self):
        """
        Operations from a session-authenticated user are logged without a token ID.
        """
        self.client.force_login(self.user)
        with self.assertLogs('netbox.graphql.query', level='INFO') as cm:
            self._post({'query': '{ site_list { name } }'})

        data = cm.records[0].graphql
        self.assertEqual(data['user'], self.user.username)
        self.assertIsNone(data['token_id'])
        self.assertIsNone(data['operation_name'])

    def test_errors_counted(self):
        """
        Errors raised before execution (e.g. validation failures) are counted.
        """
        with self.assertLogs('netbox.graphql.query', level='INFO') as cm:
            response = self._post({'query': '{ site_list { name invalid_field } }'}, **self.header)

        data = cm.records[0].graphql
        self.assertEqual(data['error_count'], 1)
        self.assertEqual(data['response_size'], len(response.content))
        self.assertEqual(data['query'], '{site_list{name invalid_field}}')

    def test_unparseable_query(self):
        """
        A query which can't be parsed is logged without a normalized query.
        """
        with self.assertLogs('netbox.graphql.query', level='INFO') as cm:
            self._post({'query': '{ site_list {'}, **self.header)

        data = cm.records[0].graphql
        self.assertEqual(data['error_count'], 1)
        self.assertIsNone(data['query'])
        self.assertIsNone(data['query_hash'])

    def test_operation_name_encoded(self):
        """
        A client-supplied operation name can't inject additional lines into the log.
        """
        operation_name = 'x\nuser=admin token_id=1 operation_name=ok'
        with self.assertLogs('netbox.graphql.query', level='INFO') as cm:
            # The supplied operation name is reported as-is when the query can't be parsed
            self._post({'query': '{ site_list {', 'operationName': operation_name}, **self.header)

        self.assertEqual(cm.records[0].graphql['operation_name'], operation_name)
        self.assertNotIn('\n', cm.output[0])
        self.assertIn(f'operation_name={json.dumps(operation_name)}', cm.output[0])

    def test_unknown_operation_name(self):
        """
        An operation which can't be executed (here, because the named operation doesn't exist) is still logged.
        """
        with self.assertLogs('netbox.graphql.query', level='INFO') as cm:
            response = self._post({'query': 'query A { site_list { name } }', 'operationName': 'B'}, **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)

        data = cm.records[0].graphql
        self.assertEqual(data['operation_name'], 'B')
        self.assertEqual(data['query'], 'query A{site_list{name}}')
        self.assertEqual(data['error_count'], 1)
        self.assertEqual(data['response_size'], len(response.content))

    def test_long_values_truncated(self):
        """
        Long queries and variables are truncated in the log message.
        """
        name = 'x' * (MAX_LOGGED_LENGTH * 2)
        query = f'query ($name: [String!]) {{ site_list(filters: {{name: {{in_list: $name}}}}) {{ {name}: name }} }}'
        with self.assertLogs('netbox.graphql.query', level='INFO') as cm:
            self._post({'query': query, 'variables': {'name': [name]}}, **self.header)

        data = cm.records[0].graphql
        self.assertEqual(len(data['query']), MAX_LOGGED_LENGTH + 3)
        self.assertTrue(data['query'].endswith('...'))
        self.assertLess(len(cm.output[0]), MAX_LOGGED_LENGTH * 3)

    def test_normalization_cached(self):
        """
        Repeated queries are normalized once.
        """
        query = '{ site_list(filters: {name: {exact: "cache test"}}) { name } }'
        with self.assertLogs('netbox.graphql.query', level='INFO'):
            self._post({'query': query}, **self.header)
            with mock.patch('netbox.graphql.extensions.normalize_query') as normalize_query:
                self._post({'query': query}, **self.header)
        normalize_query.assert_not_called()

    def test_operation_without_request(self):
        """
        Operations executed without a request are logged immediately, without a response size.
        """
        with self.assertLogs('netbox.graphql.query', level='INFO') as cm:
            schema.execute_sync('{ __typename }', context_value=SimpleNamespace())

        data = cm.records[0].graphql
        self.assertEqual(data['query'], '{__typename}')
        self.assertIsNone(data['response_size'])
        self.assertIsNotNone(data['duration_ms'])

    def test_disabled_logger_does_nothing(self):
        """
        The extension does no work when the logger isn't enabled for INFO messages.
        """
        logger = logging.getLogger('netbox.graphql.query')
        level = logger.level
        logger.setLevel(logging.WARNING)
        try:
            with (
                mock.patch('netbox.graphql.extensions._normalize_query_text') as normalize_query_text,
                mock.patch('netbox.graphql.extensions.get_client_ip') as get_client_ip,
            ):
                response = self._post({'query': '{ site_list { name } }'}, **self.header)
        finally:
            logger.setLevel(level)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        normalize_query_text.assert_not_called()
        get_client_ip.assert_not_called()

    def test_logging_failure_does_not_affect_operation(self):
        """
        An error while logging an operation is logged, and doesn't affect the response.
        """
        with (
            self.assertLogs('netbox.graphql.query', level='INFO') as cm,
            mock.patch('netbox.graphql.extensions._normalize_query_text', side_effect=RuntimeError),
        ):
            response = self._post({'query': '{ site_list { name } }'}, **self.header)
            # An operation which fails keeps its own error
            failed_response = self._post(
                {'query': 'query A { site_list { name } }', 'operationName': 'B'}, **self.header
            )
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(response.json()['data'], {'site_list': [{'name': 'Site 1'}]})
        self.assertHttpStatus(failed_response, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            [record.getMessage() for record in cm.records],
            ['Failed to log GraphQL operation', 'Failed to log GraphQL operation'],
        )

    def test_emit_failure_does_not_affect_response(self):
        with (
            self.assertLogs('netbox.graphql.query', level='INFO') as cm,
            mock.patch('netbox.graphql.extensions._emit', side_effect=RuntimeError),
        ):
            response = self._post({'query': '{ site_list { name } }'}, **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(cm.records[0].getMessage(), 'Failed to log GraphQL operation')


class NormalizeQueryTestCase(TestCase):

    def test_literals_replaced(self):
        query = (
            '{ site_list(filters: {name: {exact: "Site 1"}, id: {in_list: [1, 2, 3]}, status: STATUS_ACTIVE}, '
            'pagination: {limit: 10, offset: 2}) { id } }'
        )
        self.assertEqual(
            normalize_query(parse(query)),
            '{site_list(filters:{name:{exact:""}id:{in_list:[]}status:STATUS_ACTIVE}'
            'pagination:{limit:0 offset:0}){id}}',
        )

    def test_values_do_not_affect_shape(self):
        query_a = '{ site_list(filters: {name: {exact: "Site 1"}, id: {in_list: [1, 2, 3]}}) { id } }'
        query_b = '{ site_list(filters: {name: {exact: "Site 2"}, id: {in_list: [4]}}) { id } }'
        self.assertEqual(normalize_query(parse(query_a)), normalize_query(parse(query_b)))

    def test_structure_affects_shape(self):
        query_a = '{ site_list(filters: {name: {exact: "Site 1"}}) { id } }'
        query_b = '{ site_list(filters: {slug: {exact: "Site 1"}}) { id } }'
        self.assertNotEqual(normalize_query(parse(query_a)), normalize_query(parse(query_b)))

    def test_lists_of_objects_kept(self):
        query = '{ site_list(filters: {OR: [{name: {exact: "a"}}, {slug: {exact: "b"}}]}) { id } }'
        self.assertEqual(
            normalize_query(parse(query)),
            '{site_list(filters:{OR:[{name:{exact:""}}{slug:{exact:""}}]}){id}}',
        )

    def test_lists_of_variables_and_enums_kept(self):
        query = (
            'query ($status: String) { site_list(filters: {status: {in_list: [$status]}}) { id } '
            'location_list(filters: {status: {in_list: [STATUS_ACTIVE, STATUS_PLANNED]}}) { id } }'
        )
        self.assertEqual(
            normalize_query(parse(query)),
            'query($status:String){site_list(filters:{status:{in_list:[$status]}}){id}'
            'location_list(filters:{status:{in_list:[STATUS_ACTIVE STATUS_PLANNED]}}){id}}',
        )

    def test_cache_bounded(self):
        queries = [f'{{ {alias}: site_list {{ id }} }}' for alias in ('a', 'b', 'c')]
        with (
            mock.patch('netbox.graphql.extensions.NORMALIZED_QUERY_CACHE_SIZE', 2),
            mock.patch.dict(_normalized_queries, clear=True),
        ):
            for query in queries:
                _normalize_query_text(query, parse(query))
            self.assertEqual(
                list(_normalized_queries), [hashlib.sha256(query.encode()).digest() for query in queries[1:]]
            )

    def test_cache_holds_truncated_query(self):
        """
        The cache holds the normalized query truncated for logging, and the hash of the full normalized query.
        """
        query = f'{{ site_list {{ {"x" * MAX_LOGGED_LENGTH * 2}: name }} }}'
        with mock.patch.dict(_normalized_queries, clear=True):
            normalized, query_hash = _normalize_query_text(query, parse(query))
            self.assertEqual(len(normalized), MAX_LOGGED_LENGTH + 3)
            self.assertEqual(query_hash, hashlib.sha256(normalize_query(parse(query)).encode()).hexdigest())
            self.assertEqual(list(_normalized_queries.values()), [(normalized, query_hash)])


class GraphQLDeferredColumnTestCase(APITestCase):
    """
    A GraphQL field backed by a custom resolver is opaque to the query optimizer, which narrows column
    selection with .only() based on the fields named in the GraphQL document. Any column such a resolver
    reads must therefore be declared via an `only` hint; otherwise the column is deferred and reading it
    costs an extra query (see #22813).

    Each test below asserts both that no single-row reload occurs and that the model's table is read
    exactly once per request, regardless of the number of objects returned.
    """
    OBJECT_COUNT = 10

    @classmethod
    def setUpTestData(cls):
        site = Site.objects.create(name='Site 1', slug='site-1')

        # Devices, for CustomFieldsMixin.custom_fields
        manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1')
        device_type = DeviceType.objects.create(manufacturer=manufacturer, model='Device Type 1', slug='device-type-1')
        device_role = DeviceRole.objects.create(name='Device Role 1', slug='device-role-1')
        custom_field = CustomField.objects.create(name='cf1', type=CustomFieldTypeChoices.TYPE_TEXT)
        custom_field.object_types.set([ObjectType.objects.get_for_model(Device)])
        Device.objects.bulk_create([
            Device(
                name=f'Device {i}',
                device_type=device_type,
                role=device_role,
                site=site,
                custom_field_data={'cf1': f'value {i}'},
            )
            for i in range(cls.OBJECT_COUNT)
        ])

        # Rack reservations, for RackReservationType.unit_count. Reservations within a rack may not claim
        # overlapping units, so each is allocated a distinct run of them. The length of each run varies so
        # that unit_count is asserted per object rather than against a single expected value.
        rack = Rack.objects.create(name='Rack 1', site=site)
        user = User.objects.create(username='Reservation user')
        reservations, next_unit = [], 1
        for i in range(cls.OBJECT_COUNT):
            unit_count = i % 3 + 1
            reservations.append(RackReservation(
                rack=rack,
                units=list(range(next_unit, next_unit + unit_count)),
                user=user,
                description=f'Reservation {i}',
            ))
            next_unit += unit_count
        cls.expected_unit_counts = {
            reservation.pk: len(reservation.units)
            for reservation in RackReservation.objects.bulk_create(reservations)
        }
        # IPAM objects, for the `family` field of each type which exposes one
        IPAddress.objects.bulk_create([
            IPAddress(address=f'10.0.0.{i + 1}/24') for i in range(cls.OBJECT_COUNT)
        ])
        Prefix.objects.bulk_create([
            Prefix(prefix=f'10.{i}.0.0/16') for i in range(cls.OBJECT_COUNT)
        ])
        rir = RIR.objects.create(name='RIR 1', slug='rir-1')
        Aggregate.objects.bulk_create([
            Aggregate(prefix=f'{i + 20}.0.0.0/8', rir=rir) for i in range(cls.OBJECT_COUNT)
        ])

    def _execute(self, query):
        url = reverse('graphql')
        with CaptureQueriesContext(connection) as context:
            response = self.client.post(url, data={'query': query}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = json.loads(response.content)
        self.assertNotIn('errors', data)
        return data['data'], context.captured_queries

    def assertNoDeferredColumnReloads(self, query_template, list_field, table, validate):
        """
        Execute `query_template` (which must accept a `limit` interpolation) for a single object and for
        OBJECT_COUNT objects, asserting that no row of `table` is re-fetched by primary key and that the
        table is read exactly once per request regardless of the number of objects returned. `validate`
        is called with the returned objects.

        Assert on the number of reads of `table` rather than on the total query count: the capture window
        also holds request processing queries which may be repeated when a cache key shared by the other
        parallel test workers is evicted mid-test, which would otherwise fail the test spuriously.
        """
        for limit in (1, self.OBJECT_COUNT):
            data, queries = self._execute(query_template % {'limit': limit})
            objects = data[list_field]
            self.assertEqual(len(objects), limit)
            validate(objects)

            reloads = [q['sql'] for q in queries if f'FROM "{table}" WHERE "{table}"."id" = ' in q['sql']]
            self.assertEqual(
                reloads, [], msg=f'{len(reloads)} deferred-column reload(s) for {limit} object(s): {reloads[:1]}'
            )

            reads = [q['sql'] for q in queries if f'FROM "{table}"' in q['sql']]
            self.assertEqual(
                len(reads), 1,
                msg=f'{table} must be read once for {limit} object(s), got {len(reads)} read(s): {reads}'
            )

    def test_custom_fields(self):
        """
        Regression test for #22813: CustomFieldsMixin.custom_fields must not defer `custom_field_data`.
        """
        self.add_permissions('dcim.view_device')
        query = """
        {
            device_list(pagination: {limit: %(limit)s}) {
                id
                custom_fields
            }
        }
        """

        expected_values = {f'value {i}' for i in range(self.OBJECT_COUNT)}

        def validate(devices):
            for device in devices:
                self.assertEqual(list(device['custom_fields']), ['cf1'])
                self.assertIn(device['custom_fields']['cf1'], expected_values)

        self.assertNoDeferredColumnReloads(query, 'device_list', 'dcim_device', validate)

    def test_rack_reservation_unit_count(self):
        """
        Regression test for #22822: RackReservationType.unit_count must not defer `units`.
        """
        self.add_permissions('dcim.view_rackreservation')
        query = """
        {
            rack_reservation_list(pagination: {limit: %(limit)s}) {
                id
                unit_count
            }
        }
        """

        def validate(reservations):
            for reservation in reservations:
                self.assertEqual(
                    reservation['unit_count'], self.expected_unit_counts[int(reservation['id'])]
                )

        self.assertNoDeferredColumnReloads(query, 'rack_reservation_list', 'dcim_rackreservation', validate)

    def test_ip_address_family(self):
        """
        Regression test for #22823: IPAddressType.family must not defer `address`.
        """
        self.add_permissions('ipam.view_ipaddress')
        query = """
        {
            ip_address_list(pagination: {limit: %(limit)s}) {
                id
                family { value label }
            }
        }
        """
        self.assertNoDeferredColumnReloads(
            query, 'ip_address_list', 'ipam_ipaddress', self._validate_ipv4_family
        )

    def test_prefix_family(self):
        """
        Regression test for #22823: PrefixType.family must not defer `prefix`.
        """
        self.add_permissions('ipam.view_prefix')
        query = """
        {
            prefix_list(pagination: {limit: %(limit)s}) {
                id
                family { value label }
            }
        }
        """
        self.assertNoDeferredColumnReloads(query, 'prefix_list', 'ipam_prefix', self._validate_ipv4_family)

    def test_aggregate_family(self):
        """
        Regression test for #22823: AggregateType.family must not defer `prefix`.
        """
        self.add_permissions('ipam.view_aggregate')
        query = """
        {
            aggregate_list(pagination: {limit: %(limit)s}) {
                id
                family { value label }
            }
        }
        """
        self.assertNoDeferredColumnReloads(query, 'aggregate_list', 'ipam_aggregate', self._validate_ipv4_family)

    def _validate_ipv4_family(self, objects):
        for obj in objects:
            self.assertEqual(obj['family'], {'value': 4, 'label': 'IPv4'})


class GraphQLNestedRelationFilterTestCase(APITestCase):
    """
    A filter nested under a relation matches only related objects the user may view.
    """

    @classmethod
    def setUpTestData(cls):
        data_source = DataSource.objects.create(
            name='Data Source 1',
            type='git',
            source_url='https://example.com/repo.git',
            parameters={'username': 'user1'},
        )
        config_template = ConfigTemplate.objects.create(
            name='Config Template 1', template_code='', data_source=data_source
        )
        site = Site.objects.create(name='Site 1', slug='site-1')
        manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1')
        device_type = DeviceType.objects.create(manufacturer=manufacturer, model='Device Type 1', slug='device-type-1')
        role = DeviceRole.objects.create(name='Device Role 1', slug='device-role-1')
        Device.objects.create(
            name='Device 1', site=site, device_type=device_type, role=role, config_template=config_template
        )
        author = User.objects.create_user(username='author1', email='author1@example.com')
        JournalEntry.objects.create(assigned_object=site, created_by=author, comments='Entry 1')

    def get_names(self, query):
        response = self.client.post(reverse('graphql'), data={'query': query}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = json.loads(response.content)
        self.assertNotIn('errors', data)
        [results] = data['data'].values()
        return [result['name'] for result in results]

    def get_devices_by_data_source_parameter(self, value):
        return self.get_names(
            '{ device_list(filters: {config_template: {data_source: {parameters: '
            f'{{path: "username", lookup: {{string_lookup: {{starts_with: "{value}"}}}}}}}}}}}}) {{ name }} }}'
        )

    def get_sites_by_journal_entry_author(self, value):
        return self.get_names(
            '{ site_list(filters: {journal_entries: {created_by: '
            f'{{email: {{starts_with: "{value}"}}}}}}}}) {{ name }} }}'
        )

    def test_related_custom_field_null_filter(self):
        self.add_permissions('dcim.view_device', 'dcim.view_site')
        query = """
            { device_list(filters: {site: {custom_field_data: {
                path: "info__count", lookup: {int_comparison_lookup: {is_null: %s}}
            }}}) { name } }
        """
        for info, unset in (({}, True), ({'count': None}, True), ({'count': 0}, False)):
            with self.subTest(info=info):
                Site.objects.update(custom_field_data={'info': info})
                self.assertEqual(self.get_names(query % 'true'), ['Device 1'] if unset else [])
                self.assertEqual(self.get_names(query % 'false'), [] if unset else ['Device 1'])

    def test_custom_field_null_filter_with_relation_prefix(self):
        from typing import cast

        from strawberry.types.base import WithStrawberryObjectDefinition

        from netbox.graphql.filter_lookups import JSONFilter, JSONLookup, JSONStringLookup

        Site.objects.update(custom_field_data={'info': {'note': None}})
        lookup = JSONLookup(string_lookup=JSONStringLookup(isnull=True))
        filters = JSONFilter(path='info__note', lookup=lookup)
        queryset, condition = strawberry_django.process_filters(
            cast(WithStrawberryObjectDefinition, filters), Device.objects.all(),
            info=mock.Mock(), prefix='site__custom_field_data__',
        )
        self.assertEqual(queryset.filter(condition).count(), 1)
        self.assertFalse(queryset.exclude(condition).exists())

    def test_nested_filter_of_object_without_view_permission(self):
        self.add_permissions('dcim.view_device', 'dcim.view_site')

        for value in ('user', 'xyz'):
            with self.subTest(value=value):
                self.assertEqual(self.get_devices_by_data_source_parameter(value), [])
                self.assertEqual(self.get_sites_by_journal_entry_author(value[0]), [])

        # View permission on the first object reached is not enough
        self.add_permissions('extras.view_configtemplate', 'extras.view_journalentry')
        self.assertEqual(self.get_devices_by_data_source_parameter('user'), [])
        self.assertEqual(self.get_sites_by_journal_entry_author('a'), [])

    def test_nested_filter_of_viewable_objects(self):
        self.add_permissions(
            'dcim.view_device', 'dcim.view_site', 'extras.view_configtemplate', 'core.view_datasource',
            'extras.view_journalentry', 'users.view_user',
        )

        self.assertEqual(self.get_devices_by_data_source_parameter('user'), ['Device 1'])
        self.assertEqual(self.get_devices_by_data_source_parameter('xyz'), [])
        self.assertEqual(self.get_sites_by_journal_entry_author('a'), ['Site 1'])
        self.assertEqual(self.get_sites_by_journal_entry_author('x'), [])

    def test_nested_filter_with_constrained_view_permission(self):
        self.add_permissions('dcim.view_device', 'extras.view_configtemplate')
        obj_perm = ObjectPermission.objects.create(
            name='Constrained view', constraints={'name': 'Data Source 2'}, actions=['view']
        )
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(DataSource))

        self.assertEqual(self.get_devices_by_data_source_parameter('user'), [])

        obj_perm.constraints = {'name': 'Data Source 1'}
        obj_perm.save()
        self.assertEqual(self.get_devices_by_data_source_parameter('user'), ['Device 1'])

    def test_nested_filter_with_logical_operators(self):
        self.add_permissions('dcim.view_device', 'extras.view_configtemplate', 'core.view_datasource')

        for query in (
            '{ device_list(filters: {config_template: {name: {exact: "X"}, '
            'OR: {name: {exact: "Config Template 1"}}}}) { name } }',
            '{ device_list(filters: {config_template: {name: {exact: "Config Template 1"}, '
            'AND: {data_source: {name: {exact: "Data Source 1"}}}}}) { name } }',
            '{ device_list(filters: {name: {exact: "X"}, '
            'OR: {config_template: {data_source: {name: {exact: "Data Source 1"}}}}}) { name } }',
            '{ device_list(filters: {config_template: {NOT: {name: {exact: "X"}}}}) { name } }',
        ):
            with self.subTest(query=query):
                self.assertEqual(self.get_names(query), ['Device 1'])

    def test_nested_filter_logical_operators_match_root_filter(self):
        """
        A nested filter combines its fields, NOT and OR the same way as the filter applied to the related objects.
        """
        device = Device.objects.get(name='Device 1')
        for name, slug, site_status in (('Site 2', 'site-2', 'active'), ('Site 3', 'site-3', 'planned')):
            site = Site.objects.create(name=name, slug=slug, status=site_status)
            Device.objects.create(
                name=f'Device {name[-1]}', site=site, device_type=device.device_type, role=device.role
            )
        self.user.is_superuser = True
        self.user.save()

        for site_filter in (
            'name: {exact: "Site 1"}, NOT: {status: {exact: STATUS_ACTIVE}}, OR: {name: {exact: "Site 2"}}',
            'NOT: {name: {exact: "Site 2"}}, OR: {name: {exact: "Site 2"}}',
            'status: {exact: STATUS_PLANNED}, OR: {name: {exact: "Site 1"}}',
            'name: {exact: "Site 3"}, AND: {NOT: {status: {exact: STATUS_ACTIVE}}}, OR: {name: {exact: "Site 1"}}',
        ):
            with self.subTest(site_filter=site_filter):
                site_names = self.get_names(f'{{ site_list(filters: {{{site_filter}}}) {{ name }} }}')
                expected = [f'Device {name[-1]}' for name in site_names]
                query = f'{{ device_list(filters: {{site: {{{site_filter}}}}}) {{ name }} }}'
                self.assertEqual(sorted(self.get_names(query)), sorted(expected))

    def test_nested_filter_logical_operators_with_constrained_view_permission(self):
        """
        OR and NOT in a nested filter never match through a related object which the user may not view.
        """
        device = Device.objects.get(name='Device 1')
        site = Site.objects.create(name='Site 2', slug='site-2')
        Device.objects.create(name='Device 2', site=site, device_type=device.device_type, role=device.role)
        self.add_permissions('dcim.view_device')
        obj_perm = ObjectPermission.objects.create(
            name='Constrained view', constraints={'name': 'Site 1'}, actions=['view']
        )
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(Site))

        for site_filter, expected in (
            ('name: {exact: "Site 1"}, OR: {name: {exact: "%s"}}', ['Device 1']),
            ('NOT: {name: {exact: "%s"}}', ['Device 1', 'Device 2']),
        ):
            for name in ('Site 2', 'X'):
                with self.subTest(site_filter=site_filter, name=name):
                    query = f'{{ device_list(filters: {{site: {{{site_filter % name}}}}}) {{ name }} }}'
                    self.assertEqual(self.get_names(query), expected)

    def test_nested_filter_negation(self):
        device = Device.objects.get(name='Device 1')
        Interface.objects.create(device=device, name='eth0', type='1000base-t')
        Interface.objects.create(device=device, name='eth1', type='1000base-t')
        Device.objects.create(
            name='Device 2', site=device.site, device_type=device.device_type, role=device.role
        )
        self.add_permissions('dcim.view_device', 'extras.view_configtemplate')

        # Negation excludes an object with any related object which matches
        query = '{ device_list(filters: {interfaces: {NOT: {name: {exact: "eth0"}}}}) { name } }'
        self.assertEqual(self.get_names(query), ['Device 1', 'Device 2'])
        self.add_permissions('dcim.view_interface')
        self.assertEqual(self.get_names(query), ['Device 2'])

        # Negation includes an object with no related object
        query = '{ device_list(filters: {config_template: {NOT: {name: {exact: "X"}}}}) { name } }'
        self.assertEqual(self.get_names(query), ['Device 1', 'Device 2'])

    def test_nested_filter_negation_with_multiple_fields(self):
        """
        Fields combined in a nested filter apply to the same related object, and negation excludes an object with
        any related object which matches, as it did before nested filters were restricted.
        """
        device = Device.objects.get(name='Device 1')
        Interface.objects.create(device=device, name='eth0', description='a', type='1000base-t')
        Interface.objects.create(device=device, name='eth1', description='b', type='1000base-t')
        Device.objects.create(
            name='Device 2', site=device.site, device_type=device.device_type, role=device.role
        )
        device_3 = Device.objects.create(
            name='Device 3', site=device.site, device_type=device.device_type, role=device.role
        )
        Interface.objects.create(device=device_3, name='eth0', description='b', type='1000base-t')
        Interface.objects.create(device=device_3, name='eth1', description='a', type='1000base-t')
        self.add_permissions('dcim.view_device', 'dcim.view_interface')

        for interface_filter, names in (
            # Both fields match the same interface, which only Device 1 has
            ('name: {exact: "eth0"}, description: {exact: "a"}', ['Device 1']),
            ('NOT: {name: {exact: "eth0"}, description: {exact: "a"}}', ['Device 2']),
            ('name: {exact: "eth0"}, NOT: {description: {exact: "a"}}', ['Device 3']),
        ):
            with self.subTest(interface_filter=interface_filter):
                query = f'{{ device_list(filters: {{interfaces: {{{interface_filter}}}}}) {{ name }} }}'
                self.assertEqual(self.get_names(query), names)

    def test_nested_filter_by_id(self):
        device = Device.objects.get(name='Device 1')
        Device.objects.create(
            name='Device 2', site=device.site, device_type=device.device_type, role=device.role
        )
        self.add_permissions('dcim.view_device')

        query = '{ device_list(filters: {config_template: {id: {is_null: true}}}) { name } }'
        self.assertEqual(self.get_names(query), ['Device 2'])
        id_filter = f'id: {{exact: "{device.config_template_id}"}}'
        query = f'{{ device_list(filters: {{config_template: {{{id_filter}}}}}) {{ name }} }}'
        self.assertEqual(self.get_names(query), ['Device 1'])

    def test_nested_filter_by_id_is_null_across_many_valued_relation(self):
        device = Device.objects.get(name='Device 1')
        Interface.objects.create(device=device, name='eth0', type='1000base-t')
        Device.objects.create(
            name='Device 2', site=device.site, device_type=device.device_type, role=device.role
        )
        self.add_permissions('dcim.view_device')
        is_null_query = '{ device_list(filters: {interfaces: {id: {is_null: true}}}) { name } }'
        not_null_query = '{ device_list(filters: {interfaces: {id: {is_null: false}}}) { name } }'

        # Only related objects which the user may view are considered
        self.assertEqual(self.get_names(is_null_query), ['Device 1', 'Device 2'])
        self.assertEqual(self.get_names(not_null_query), [])

        self.add_permissions('dcim.view_interface')
        self.assertEqual(self.get_names(is_null_query), ['Device 2'])
        self.assertEqual(self.get_names(not_null_query), ['Device 1'])

    def test_nested_filter_distinct(self):
        device = Device.objects.get(name='Device 1')
        Interface.objects.create(device=device, name='eth0', type='1000base-t')
        Interface.objects.create(device=device, name='eth1', type='1000base-t')
        self.add_permissions('dcim.view_device', 'dcim.view_interface')

        query = '{ device_list(filters: {interfaces: {DISTINCT: true, name: {starts_with: "eth"}}}) { name } }'
        self.assertEqual(self.get_names(query), ['Device 1'])

    def test_nested_service_port_mapping_filter(self):
        site = Site.objects.get(name='Site 1')
        ssh_vm = VirtualMachine.objects.create(name='VM 1', site=site)
        dns_vm = VirtualMachine.objects.create(name='VM 2', site=site)
        Service.objects.create(parent=ssh_vm, name='ssh', port_mappings=['tcp/22'])
        Service.objects.create(parent=dns_vm, name='dns', port_mappings=['udp/53'])
        self.add_permissions('virtualization.view_virtualmachine', 'ipam.view_service')

        for service_filter, expected in (('protocol: [TCP]', ['VM 1']), ('port__gt: [30]', ['VM 2'])):
            with self.subTest(service_filter=service_filter):
                query = f'{{ virtual_machine_list(filters: {{services: {{{service_filter}}}}}) {{ name }} }}'
                self.assertEqual(self.get_names(query), expected)

    def test_nested_service_port_mapping_filter_without_view_permission(self):
        site = Site.objects.get(name='Site 1')
        ssh_vm = VirtualMachine.objects.create(name='VM 1', site=site)
        Service.objects.create(parent=ssh_vm, name='ssh', port_mappings=['tcp/22'])
        self.add_permissions('virtualization.view_virtualmachine')
        obj_perm = ObjectPermission.objects.create(
            name='Constrained view', constraints={'name': 'dns'}, actions=['view']
        )
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(Service))

        for service_filter in ('protocol: [TCP]', 'port__gt: [10]'):
            with self.subTest(service_filter=service_filter):
                query = f'{{ virtual_machine_list(filters: {{services: {{{service_filter}}}}}) {{ name }} }}'
                self.assertEqual(self.get_names(query), [])

    def test_tree_node_filter_of_object_without_view_permission(self):
        region = Region.objects.create(name='Region 1', slug='region-1')
        Site.objects.filter(name='Site 1').update(region=region)
        self.add_permissions('dcim.view_device', 'dcim.view_site')
        region_filter = f'region_id: {{id: "{region.pk}", match_type: EXACT}}'
        site_query = f'{{ site_list(filters: {{{region_filter}}}) {{ name }} }}'
        device_query = f'{{ device_list(filters: {{site: {{{region_filter}}}}}) {{ name }} }}'

        for query in (site_query, device_query):
            with self.subTest(query=query):
                self.assertEqual(self.get_names(query), [])

        self.add_permissions('dcim.view_region')
        self.assertEqual(self.get_names(site_query), ['Site 1'])
        self.assertEqual(self.get_names(device_query), ['Device 1'])

    def test_fhrp_group_assignment_filter_by_device_or_virtual_machine(self):
        device = Device.objects.get(name='Device 1')
        interface = Interface.objects.create(device=device, name='eth0', type='1000base-t')
        virtual_machine = VirtualMachine.objects.create(name='VM 1', site=device.site)
        vm_interface = VMInterface.objects.create(virtual_machine=virtual_machine, name='vm-eth0')
        group = FHRPGroup.objects.create(protocol='vrrp2', group_id=1)
        device_assignment = FHRPGroupAssignment.objects.create(group=group, interface=interface, priority=10)
        vm_assignment = FHRPGroupAssignment.objects.create(group=group, interface=vm_interface, priority=20)
        self.add_permissions('ipam.view_fhrpgroupassignment')
        queries = {
            f'device: ["{device.name}"]': device_assignment,
            f'device_id: ["{device.pk}"]': device_assignment,
            f'virtual_machine: ["{virtual_machine.name}"]': vm_assignment,
            f'virtual_machine_id: ["{virtual_machine.pk}"]': vm_assignment,
        }

        def get_assignment_ids(assignment_filter):
            query = f'{{ fhrp_group_assignment_list(filters: {{{assignment_filter}}}) {{ id }} }}'
            response = self.client.post(reverse('graphql'), data={'query': query}, format='json', **self.header)
            self.assertHttpStatus(response, status.HTTP_200_OK)
            data = json.loads(response.content)
            self.assertNotIn('errors', data)
            return [int(result['id']) for result in data['data']['fhrp_group_assignment_list']]

        # A device or virtual machine which the user may not view matches nothing
        for assignment_filter in queries:
            with self.subTest(assignment_filter=assignment_filter):
                self.assertEqual(get_assignment_ids(assignment_filter), [])

        self.add_permissions(
            'dcim.view_device', 'dcim.view_interface', 'virtualization.view_virtualmachine',
            'virtualization.view_vminterface',
        )
        for assignment_filter, assignment in queries.items():
            with self.subTest(assignment_filter=assignment_filter):
                self.assertIn(assignment.pk, get_assignment_ids(assignment_filter))

    def test_every_model_filter_restricts_related_objects(self):
        """
        Every model filter type must use the hop restriction of BaseModelFilter.
        """
        for graphql_type in schema.schema_converter.type_map.values():
            origin = getattr(graphql_type.definition, 'origin', None)
            django_definition = getattr(origin, '__strawberry_django_definition__', None)
            is_input = getattr(graphql_type.definition, 'is_input', False)
            if not is_input or getattr(django_definition, 'model', None) is None:
                continue
            with self.subTest(filter=origin.__name__):
                self.assertTrue(issubclass(origin, BaseModelFilter))
                self.assertEqual(origin.filter.wrapped_func.__qualname__, 'BaseModelFilter.filter')

    def test_core_schema_has_no_unrestricted_filters(self):
        with warnings.catch_warnings():
            warnings.simplefilter('error')
            warn_unrestricted_filters(schema)

    def test_unrestricted_filter_check_executes_no_query(self):
        # The check runs at every startup, so it must not be logged as a GraphQL query
        with self.assertNoLogs('netbox.graphql.query', logging.INFO):
            warn_unrestricted_filters(schema)

    def test_plugin_filter_nesting_core_filter_is_restricted(self):
        """
        The restriction belongs to the nested filter, so a plugin filter which does not inherit BaseModelFilter still
        matches through a core filter only the objects which the user may view.
        """
        @strawberry_django.filter_type(Site)
        class PlainSiteFilter:
            region: RegionFilter | None = strawberry_django.filter_field()

        @strawberry_django.type(Site, filters=PlainSiteFilter)
        class PluginSiteType:
            name: str

        @strawberry.type
        class PluginQuery:
            plugin_site_list: list[PluginSiteType] = strawberry_django.field()

        region = Region.objects.create(name='Region 1', slug='region-1')
        Site.objects.filter(name='Site 1').update(region=region)
        plugin_schema = strawberry.Schema(query=PluginQuery, config=StrawberryConfig(auto_camel_case=False))
        query = '{ plugin_site_list(filters: {region: {name: {exact: "Region 1"}}}) { name } }'

        def get_names():
            # Load the user afresh, as a request would, so that newly granted permissions apply
            user = User.objects.get(pk=self.user.pk)
            context = SimpleNamespace(request=SimpleNamespace(user=user))
            result = plugin_schema.execute_sync(query, context_value=context)
            self.assertIsNone(result.errors)
            return [site['name'] for site in result.data['plugin_site_list']]

        self.assertEqual(get_names(), [])
        self.add_permissions('dcim.view_region')
        self.assertEqual(get_names(), ['Site 1'])

    def test_unrestricted_filter_warning(self):
        """
        PlainRegionFilter is reachable only through a relation, so the check must cover every filter in the schema,
        not only those of query fields. A model-bound mutation input is not a filter.
        """
        @strawberry_django.filter_type(Region)
        class PlainRegionFilter:
            name: StrFilterLookup | None = strawberry_django.filter_field()

        @strawberry_django.input(Region)
        class PlainRegionInput:
            name: str

        @strawberry_django.filter_type(Site)
        class PluginSiteFilter(BaseModelFilter):
            region: PlainRegionFilter | None = strawberry_django.filter_field()

        @strawberry_django.type(Site, filters=PluginSiteFilter)
        class PluginSiteType:
            name: str

        @strawberry.type
        class PluginQuery:
            plugin_site_list: list[PluginSiteType] = strawberry_django.field()

        @strawberry.type
        class PluginMutation:
            @strawberry.mutation
            def create_plugin_region(self, data: PlainRegionInput) -> bool:
                return True

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter('always')
            warn_unrestricted_filters(strawberry.Schema(query=PluginQuery, mutation=PluginMutation))
        self.assertEqual(len(caught), 1, [str(w.message) for w in caught])
        self.assertRegex(str(caught[0].message), r'PlainRegionFilter.*dcim\.region')
        self.assertIs(caught[0].category, UnrestrictedFilterWarning)

    def test_unrestricted_filter_check_failure_warns_once(self):
        """
        The check is a diagnostic, so a schema which cannot be inspected must not prevent NetBox from starting.
        """
        schema = mock.Mock()
        schema.as_str.side_effect = AttributeError('as_str')

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter('always')
            warn_unrestricted_filters(schema)
        self.assertEqual(len(caught), 1, [str(w.message) for w in caught])
        self.assertIs(caught[0].category, UnrestrictedFilterWarning)
        self.assertIn('Unable to check GraphQL filters', str(caught[0].message))


class GraphQLSchemaCoverageTestCase(APIViewTestCases.GraphQLSchemaCoverageTestCase):
    pass


class JSONPathValidationTestCase(TestCase):
    """Unit tests for _validate_json_path (VM-323 security fix)."""

    def setUp(self):
        from netbox.graphql.filter_lookups import _validate_json_path
        self.validate = _validate_json_path

    # --- Valid paths ---

    def test_single_key(self):
        self.assertEqual(self.validate('key'), 'key')

    def test_nested_key(self):
        self.assertEqual(self.validate('parent__child'), 'parent__child')

    def test_deeply_nested(self):
        self.assertEqual(self.validate('a__b__c'), 'a__b__c')

    def test_key_with_underscores(self):
        self.assertEqual(self.validate('my_key'), 'my_key')

    def test_key_with_hyphens(self):
        self.assertEqual(self.validate('my-key'), 'my-key')

    def test_numeric_array_index(self):
        self.assertEqual(self.validate('items__0'), 'items__0')

    def test_alphanumeric_segment(self):
        self.assertEqual(self.validate('key123'), 'key123')

    def test_key_with_leading_underscore(self):
        # JSON keys may start with underscore (e.g. _foo)
        self.assertEqual(self.validate('_key'), '_key')

    def test_orm_operator_name_as_key(self):
        # 'date', 'regex' etc. are valid JSON key names; the path validator
        # must not block them.  The ORM injection risk is neutralised by the
        # trailing __ that JSONFilter always appends before process_filters.
        self.assertEqual(self.validate('date'), 'date')
        self.assertEqual(self.validate('key__regex'), 'key__regex')
        self.assertEqual(self.validate('key__exact'), 'key__exact')

    # --- Invalid paths ---

    def test_rejects_empty_string(self):
        with self.assertRaises(ValueError):
            self.validate('')

    def test_rejects_all_underscores(self):
        # '___' splits into segments ['', '', ''] via '__' — empty segments rejected
        with self.assertRaises(ValueError):
            self.validate('___')

    def test_accepts_trailing_single_underscore(self):
        # A single trailing underscore is a valid JSON key character
        self.assertEqual(self.validate('key_'), 'key_')

    def test_rejects_trailing_double_underscore(self):
        with self.assertRaises(ValueError):
            self.validate('key__')

    def test_rejects_leading_double_underscore(self):
        with self.assertRaises(ValueError):
            self.validate('__key')

    def test_rejects_consecutive_double_underscores(self):
        with self.assertRaises(ValueError):
            self.validate('key1____key2')

    def test_rejects_segment_starting_with_special_char(self):
        with self.assertRaises(ValueError):
            self.validate('$secret')

    def test_rejects_path_with_spaces(self):
        with self.assertRaises(ValueError):
            self.validate('key one')

    def test_rejects_path_with_dot(self):
        with self.assertRaises(ValueError):
            self.validate('key.subkey')


class JSONStringLookupTestCase(TestCase):
    """Verify JSONStringLookup exposes the expected set of string operators."""

    def test_string_operators_present(self):
        from netbox.graphql.filter_lookups import JSONStringLookup
        field_names = {f.name for f in JSONStringLookup.__strawberry_definition__.fields}
        for expected in ('exact', 'i_exact', 'contains', 'i_contains',
                         'starts_with', 'i_starts_with', 'ends_with', 'i_ends_with',
                         'in_', 'isnull', 'regex', 'i_regex'):
            self.assertIn(expected, field_names, f"{expected!r} must be present on JSONStringLookup")


class SpliceExtensionBasesTestCase(TestCase):
    """Verify splice_extension_bases() composition and the strictly additive extension contract."""

    @staticmethod
    def _make_core():
        @strawberry.type
        class CoreBase:
            description: str  # inherited (non-protected) field

            @classmethod
            def get_queryset(cls, queryset, info, **kwargs):
                return queryset

        @strawberry.type
        class CoreType(CoreBase):
            name: str  # defined directly in the core type's own body

        return CoreType

    def test_no_extensions_is_passthrough(self):
        CoreType = self._make_core()
        self.assertIs(splice_extension_bases(CoreType, []), CoreType)
        self.assertIs(splice_extension_bases(CoreType, None), CoreType)

    def test_extension_spliced_into_bases(self):
        @strawberry.type
        class Extension:
            models = ['dcim.device']
            extra: str

        CoreType = self._make_core()
        result = splice_extension_bases(CoreType, [Extension])
        self.assertIsNot(result, CoreType)
        self.assertEqual(result.__name__, CoreType.__name__)
        self.assertIn(Extension, result.__mro__)
        self.assertTrue(issubclass(result, CoreType))
        # The extension is appended *after* the core bases in the MRO (additive, core wins collisions)
        self.assertGreater(result.__mro__.index(Extension), result.__mro__.index(CoreType.__bases__[0]))

    def test_extension_cannot_shadow_core_own_field(self):
        @strawberry.type
        class Extension:
            models = ['dcim.device']
            name: str

        with self.assertRaises(ImproperlyConfigured):
            splice_extension_bases(self._make_core(), [Extension])

    def test_extension_cannot_shadow_inherited_field(self):
        @strawberry.type
        class Extension:
            models = ['dcim.device']
            description: str

        with self.assertRaises(ImproperlyConfigured):
            splice_extension_bases(self._make_core(), [Extension])

    def test_extension_cannot_shadow_core_hook(self):
        @strawberry.type
        class Extension:
            models = ['dcim.device']

            @classmethod
            def get_queryset(cls, queryset, info, **kwargs):
                return queryset

        with self.assertRaises(ImproperlyConfigured):
            splice_extension_bases(self._make_core(), [Extension])

    def test_two_extensions_cannot_declare_same_new_field(self):
        @strawberry.type
        class ExtensionA:
            models = ['dcim.device']
            widgets: str

        @strawberry.type
        class ExtensionB:
            models = ['dcim.device']
            widgets: str

        with self.assertRaises(ImproperlyConfigured):
            splice_extension_bases(self._make_core(), [ExtensionA, ExtensionB])

    def test_extension_cannot_interleave_ahead_of_core_ancestor(self):
        """Shared ancestry is rejected because C3 could resolve an inherited hook to the extension side."""
        class CoreBase:
            @classmethod
            def get_queryset(cls, queryset, info, **kwargs):
                return 'core'

        class CoreType(CoreBase):
            pass

        class ExtensionBase(CoreBase):
            @classmethod
            def get_queryset(cls, queryset, info, **kwargs):
                return 'plugin'

        @strawberry.type
        class Extension(ExtensionBase):
            models = ['dcim.site']

        with self.assertRaises(ImproperlyConfigured):
            splice_extension_bases(CoreType, [Extension])

    def test_extension_cannot_inherit_core_hook_name(self):
        """An inherited plain method colliding with a core name fails instead of being silently ignored."""
        class PluginBase:
            @classmethod
            def get_queryset(cls, queryset, info, **kwargs):
                return queryset

        @strawberry.type
        class Extension(PluginBase):
            models = ['dcim.site']

        with self.assertRaises(ImproperlyConfigured):
            splice_extension_bases(self._make_core(), [Extension])

    def test_extensions_may_share_a_helper_base(self):
        """Two extensions inheriting the same helper method compose without a collision error."""
        class Helper:
            @classmethod
            def _helper(cls):
                return 'x'

        @strawberry.type
        class ExtensionA(Helper):
            models = ['dcim.site']
            field_a: str

        @strawberry.type
        class ExtensionB(Helper):
            models = ['dcim.site']
            field_b: str

        composed = splice_extension_bases(self._make_core(), [ExtensionA, ExtensionB])
        self.assertTrue(issubclass(composed, ExtensionA))

    def test_extension_may_inherit_annotation_only_name_from_plain_base(self):
        """An annotation on a plain base is neither a Strawberry field nor an attribute, so it shadows nothing."""
        class Helper:
            name: str

        @strawberry.type
        class Extension(Helper):
            models = ['dcim.site']
            plugin_field: str

        composed = splice_extension_bases(self._make_core(), [Extension])
        self.assertTrue(issubclass(composed, Extension))

    def test_extensions_may_share_a_plain_annotated_helper_base(self):
        """Two extensions inheriting one annotation-only helper base do not collide with each other."""
        class Helper:
            internal_state: str

        @strawberry.type
        class ExtensionA(Helper):
            models = ['dcim.site']
            field_a: str

        @strawberry.type
        class ExtensionB(Helper):
            models = ['dcim.site']
            field_b: str

        composed = splice_extension_bases(self._make_core(), [ExtensionA, ExtensionB])
        self.assertTrue(issubclass(composed, ExtensionA))
        self.assertTrue(issubclass(composed, ExtensionB))

    def test_two_extensions_cannot_bind_the_same_helper_function(self):
        """Sharing one base is legal, but two declarations of a name are not, even for the same function object."""
        def shared_helper(self):
            return 'x'

        @strawberry.type
        class ExtensionA:
            models = ['dcim.site']
            field_a: str
            helper = shared_helper

        @strawberry.type
        class ExtensionB:
            models = ['dcim.site']
            field_b: str
            helper = shared_helper

        with self.assertRaises(ImproperlyConfigured):
            splice_extension_bases(self._make_core(), [ExtensionA, ExtensionB])

    def test_extension_cannot_inherit_field_named_for_core_hook(self):
        """A field inherited from a decorated base still collides with a core name that is only a plain hook."""
        @strawberry.type
        class ExtensionBase:
            get_queryset: str

        @strawberry.type
        class Extension(ExtensionBase):
            models = ['dcim.site']

        with self.assertRaises(ImproperlyConfigured):
            splice_extension_bases(self._make_core(), [Extension])

    def test_extensions_cannot_collide_via_inherited_field_and_plain_method(self):
        """One extension's inherited Strawberry field collides with another's plain method of the same name."""
        @strawberry.type
        class BaseWithField:
            shared: str

        @strawberry.type
        class ExtensionA(BaseWithField):
            models = ['dcim.site']

        @strawberry.type
        class ExtensionB:
            models = ['dcim.site']

            def shared(self):
                return 'x'

        with self.assertRaises(ImproperlyConfigured):
            splice_extension_bases(self._make_core(), [ExtensionA, ExtensionB])

    def test_conflicting_extension_bases_raise_clear_error(self):
        class A:
            pass

        class B:
            pass

        class Core:
            name = 'core'

        @strawberry.type
        class Ext1(A, B):
            models = ['dcim.device']
            field_1: str

        @strawberry.type
        class Ext2(B, A):
            models = ['dcim.device']
            field_2: str

        with self.assertRaises(ImproperlyConfigured) as ctx:
            splice_extension_bases(Core, [Ext1, Ext2])
        self.assertIn('Failed to compose', str(ctx.exception))

    def test_zero_arg_super_and_own_fields_survive_composition(self):
        """Composition preserves the core class's own annotated fields and its zero-argument super() calls."""
        @strawberry.type
        class Extension:
            models = ['dcim.rackreservation']

            @strawberry_django.field
            def extension_field(self) -> str:
                return 'x'

        @strawberry.type
        class CoreBase:
            @classmethod
            def get_queryset(cls, queryset, info, **kwargs):
                return queryset

        class RackReservationProto(CoreBase):
            units: list[int]
            description: str

            @classmethod
            def get_queryset(cls, queryset, info, **kwargs):
                return super().get_queryset(queryset, info, **kwargs)

        core_type = strawberry_django.type(RackReservation, fields='__all__')(RackReservationProto)
        composed = splice_extension_bases(core_type, [Extension])
        self.assertTrue(issubclass(composed, RackReservationProto))
        result = strawberry_django.type(RackReservation, fields='__all__')(composed)
        names = {f.name for f in result.__strawberry_definition__.fields}
        self.assertIn('units', names)
        self.assertIn('description', names)
        self.assertIn('extension_field', names)
        self.assertIs(result.get_queryset('QS', None), 'QS')

    def test_extension_cannot_replace_generated_model_field(self):
        @strawberry.type
        class CoreBase:
            pass

        class CoreType(CoreBase):
            pass

        @strawberry.type
        class Extension:
            models = ['dcim.site']
            name: str

        core_type = strawberry_django.type(Site, fields='__all__')(CoreType)
        with self.assertRaises(ImproperlyConfigured):
            validate_extension_final_names(core_type, [Extension])

    def test_extension_cannot_alias_onto_existing_name(self):
        @strawberry.type
        class Extension:
            models = ['dcim.site']

            @strawberry.field(name='description')
            def plugin_description(self) -> str:
                return 'x'

        core_type = strawberry_django.type(Site, fields='__all__')(self._make_core())
        with self.assertRaises(ImproperlyConfigured):
            validate_extension_final_names(core_type, [Extension])

    def test_extension_cannot_alias_away_generated_model_field(self):
        """An aliased extension field still claims its python name, which would suppress the generated field."""
        @strawberry.type
        class Extension:
            models = ['dcim.site']
            slug: str = strawberry.field(name='plugin_slug')

        core_type = strawberry_django.type(Site, fields='__all__')(self._make_core())
        with self.assertRaises(ImproperlyConfigured):
            validate_extension_final_names(core_type, [Extension])

    def test_filter_extension_cannot_alias_away_core_filter_field(self):
        """The python-name check applies to the filter path as well."""
        class CoreFilter:
            name: str | None = strawberry_django.filter_field()

        @strawberry.type
        class Extension:
            models = ['dcim.site']
            name: str | None = strawberry_django.filter_field(name='plugin_name')

        core_filter = strawberry_django.filter_type(Site, lookups=True)(CoreFilter)
        with self.assertRaises(ImproperlyConfigured):
            validate_extension_final_names(core_filter, [Extension])

    def test_filter_extension_cannot_alias_away_logical_field(self):
        """A generated logical filter field is protected from python-name capture through an alias."""
        class CoreFilter:
            pass

        @strawberry.type
        class Extension:
            models = ['dcim.site']
            AND: str | None = strawberry_django.filter_field(name='plugin_and')

        core_filter = strawberry_django.filter_type(Site, lookups=True)(CoreFilter)
        with self.assertRaises(ImproperlyConfigured):
            validate_extension_final_names(core_filter, [Extension])

    def test_extension_cannot_alias_onto_core_filter_alias(self):
        class CoreFilter:
            _custom: str | None = strawberry_django.filter_field(name='custom')

        @strawberry.type
        class Extension:
            models = ['dcim.site']
            custom: str | None = strawberry_django.filter_field()

        core_filter = strawberry_django.filter_type(Site, lookups=True)(CoreFilter)
        with self.assertRaises(ImproperlyConfigured):
            validate_extension_final_names(core_filter, [Extension])

    def test_extension_cannot_redefine_filter_logical_fields(self):
        class CoreFilter:
            pass

        @strawberry.type
        class Extension:
            models = ['dcim.site']
            AND: str | None = None

        core_filter = strawberry_django.filter_type(Site, lookups=True)(CoreFilter)
        with self.assertRaises(ImproperlyConfigured):
            validate_extension_final_names(core_filter, [Extension])

    def test_two_extensions_cannot_inherit_same_python_name(self):
        """Inherited fields collide by python name even when their GraphQL aliases differ."""
        @strawberry.type
        class ExtensionBaseA:
            value: str = strawberry.field(name='plugin_a_value')

        @strawberry.type
        class ExtensionA(ExtensionBaseA):
            models = ['dcim.site']

        @strawberry.type
        class ExtensionBaseB:
            value: str = strawberry.field(name='plugin_b_value')

        @strawberry.type
        class ExtensionB(ExtensionBaseB):
            models = ['dcim.site']

        core_type = strawberry_django.type(Site, fields='__all__')(self._make_core())
        with self.assertRaises(ImproperlyConfigured):
            validate_extension_final_names(core_type, [ExtensionA, ExtensionB])

    def test_extension_composition_preserves_core_is_type_of(self):
        """A core-defined is_type_of survives composition instead of being shadowed by the injected default."""
        @strawberry.type
        class Extension:
            models = ['dcim.rackreservation']

            @strawberry_django.field
            def marker_field(self) -> str:
                return 'x'

        @strawberry.type
        class CoreBase:
            pass

        class Proto(CoreBase):
            @classmethod
            def is_type_of(cls, obj, info):
                return True

        custom = vars(Proto)['is_type_of']
        with mock.patch.dict(registry['plugins']['graphql_type_extensions'], {'dcim.rackreservation': [Extension]}):
            final = register_model_graphql_type(
                RackReservation, strawberry_django.type, 'graphql_type_extensions', fields='__all__'
            )(Proto)
        self.assertIs(vars(final).get('is_type_of'), custom)

    def test_defaulted_extension_field_composes_onto_required_core_fields(self):
        """Strawberry keyword-only fields let a defaulted extension field precede required core fields."""
        @strawberry.type
        class Extension:
            models = ['dcim.rackreservation']
            plugin_note: str = strawberry.field(default='note')

        @strawberry.type
        class Proto:
            pass

        with mock.patch.dict(registry['plugins']['graphql_type_extensions'], {'dcim.rackreservation': [Extension]}):
            final = register_model_graphql_type(
                RackReservation, strawberry_django.type, 'graphql_type_extensions', fields='__all__'
            )(Proto)
        names = {field.python_name for field in final.__strawberry_definition__.fields}
        self.assertIn('plugin_note', names)
        self.assertIn('units', names)

    def test_two_extensions_cannot_alias_same_final_name(self):
        @strawberry.type
        class ExtensionA:
            models = ['dcim.site']
            widgets: str

        @strawberry.type
        class ExtensionB:
            models = ['dcim.site']

            @strawberry.field(name='widgets')
            def other_name(self) -> str:
                return 'x'

        core_type = strawberry_django.type(Site, fields='__all__')(self._make_core())
        with self.assertRaises(ImproperlyConfigured):
            validate_extension_final_names(core_type, [ExtensionA, ExtensionB])
