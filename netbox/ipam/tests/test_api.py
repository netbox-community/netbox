import json
import logging
from unittest.mock import patch

from django.db import connection
from django.test import override_settings, tag
from django.urls import reverse
from netaddr import IPNetwork
from rest_framework import status

from core.choices import JobStatusChoices
from core.models import Job, ObjectType
from dcim.models import Device, DeviceRole, DeviceType, Interface, Manufacturer, Site
from ipam.api.serializers import RIRSerializer, VLANGroupSerializer, VRFSerializer
from ipam.choices import *
from ipam.models import *
from netbox.constants import ADVISORY_LOCK_KEYS
from tenancy.models import Tenant
from users.models import ObjectPermission
from utilities.data import string_to_ranges
from utilities.testing import (
    APITestCase,
    APIViewTestCases,
    GraphQLFilterTest,
    create_tags,
    create_test_device,
    disable_logging,
)
from utilities.testing.mixins import RQQueueTestMixin


class AppTestCase(APITestCase):

    def test_root(self):

        url = reverse('ipam-api:api-root')
        response = self.client.get('{}?format=api'.format(url), **self.header)

        self.assertEqual(response.status_code, 200)


class ASNRangeTestCase(APIViewTestCases.APIViewTestCase):
    model = ASNRange
    brief_fields = ['description', 'display', 'id', 'name', 'url']
    bulk_update_data = {
        'description': 'New description',
    }
    bulk_update_invalid_data = {
        'owner': 99999,
    }

    @classmethod
    def setUpTestData(cls):
        rirs = (
            RIR(name='RIR 1', slug='rir-1', is_private=True),
            RIR(name='RIR 2', slug='rir-2', is_private=True),
        )
        RIR.objects.bulk_create(rirs)

        tenants = (
            Tenant(name='Tenant 1', slug='tenant-1'),
            Tenant(name='Tenant 2', slug='tenant-2'),
        )
        Tenant.objects.bulk_create(tenants)

        asn_ranges = (
            ASNRange(name='ASN Range 1', slug='asn-range-1', rir=rirs[0], tenant=tenants[0], start=100, end=199),
            ASNRange(name='ASN Range 2', slug='asn-range-2', rir=rirs[0], tenant=tenants[0], start=200, end=299),
            ASNRange(name='ASN Range 3', slug='asn-range-3', rir=rirs[0], tenant=tenants[0], start=300, end=399),
        )
        ASNRange.objects.bulk_create(asn_ranges)

        cls.create_data = [
            {
                'name': 'ASN Range 4',
                'slug': 'asn-range-4',
                'rir': rirs[1].pk,
                'start': 400,
                'end': 499,
                'tenant': tenants[1].pk,
            },
            {
                'name': 'ASN Range 5',
                'slug': 'asn-range-5',
                'rir': rirs[1].pk,
                'start': 500,
                'end': 599,
                'tenant': tenants[1].pk,
            },
            {
                'name': 'ASN Range 6',
                'slug': 'asn-range-6',
                'rir': rirs[1].pk,
                'start': 600,
                'end': 699,
                'tenant': tenants[1].pk,
            },
        ]

    def test_asn_count_matches_registered_asns(self):
        rir = RIR.objects.first()

        asns = (
            ASN(asn=110, rir=rir),
            ASN(asn=120, rir=rir),
            ASN(asn=250, rir=rir),
            ASN(asn=65000, rir=rir),
        )
        ASN.objects.bulk_create(asns)

        self.add_permissions('ipam.view_asnrange')

        url = reverse('ipam-api:asnrange-list')
        response = self.client.get(url, **self.header)

        self.assertHttpStatus(response, status.HTTP_200_OK)

        counts = {
            item['name']: item['asn_count']
            for item in response.data['results']
        }

        self.assertEqual(counts['ASN Range 1'], 2)
        self.assertEqual(counts['ASN Range 2'], 1)

    def test_cursor_pagination(self):
        """
        The cursor pagination parameter (`start`) must not be applied as a filter on ASNRange.start (#23897).
        """
        self.add_permissions('ipam.view_asnrange')
        url = reverse('ipam-api:asnrange-list')

        response = self.client.get(f'{url}?start=0', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(len(response.data['results']), ASNRange.objects.count())

        # Lookups on the `start` field remain available
        response = self.client.get(f'{url}?start__gte=200&start__lte=200', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual([r['name'] for r in response.data['results']], ['ASN Range 2'])

    def test_asn_count_in_list_response(self):
        self.add_permissions('ipam.view_asnrange')

        url = reverse('ipam-api:asnrange-list')
        response = self.client.get(url, **self.header)

        self.assertHttpStatus(response, status.HTTP_200_OK)

        results = response.data['results']

        self.assertGreater(len(results), 0)

        for asn_range in results:
            self.assertIn('asn_count', asn_range)

    def test_asn_count_in_detail_response(self):
        asn_range = ASNRange.objects.get(slug='asn-range-1')

        ASN.objects.bulk_create([
            ASN(asn=110, rir=asn_range.rir),
            ASN(asn=120, rir=asn_range.rir),
        ])

        self.add_permissions('ipam.view_asnrange')

        url = reverse(
            'ipam-api:asnrange-detail',
            kwargs={'pk': asn_range.pk}
        )

        response = self.client.get(url, **self.header)

        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertIn('asn_count', response.data)
        self.assertEqual(response.data['asn_count'], 2)

    def test_list_available_asns(self):
        """
        Test retrieval of all available ASNs within a parent range.
        """
        rir = RIR.objects.first()
        asnrange = ASNRange.objects.create(name='Range 1', slug='range-1', rir=rir, start=101, end=110)
        url = reverse('ipam-api:asnrange-available-asns', kwargs={'pk': asnrange.pk})
        self.add_permissions('ipam.view_asnrange', 'ipam.view_asn')

        response = self.client.get(url, **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 10)

    def test_list_available_asns_reuse_rir_serializer(self):
        """Available ASNs share one nested RIR serializer per request."""
        rir = RIR.objects.first()
        asnrange = ASNRange.objects.create(name='Range 1', slug='range-1', rir=rir, start=101, end=110)
        url = reverse('ipam-api:asnrange-available-asns', kwargs={'pk': asnrange.pk})
        self.add_permissions('ipam.view_asnrange', 'ipam.view_asn')

        def get(limit, host):
            with patch.object(RIRSerializer, '__init__', autospec=True, side_effect=RIRSerializer.__init__) as init:
                response = self.client.get(url, {'limit': limit}, HTTP_HOST=host, **self.header)
            self.assertHttpStatus(response, status.HTTP_200_OK)
            return init.call_count, response.data

        one, _ = get(1, 'a.example.com')
        ten, asns = get(10, 'b.example.com')
        self.assertEqual(one, ten)
        self.assertEqual([asn['asn'] for asn in asns], list(range(101, 111)))
        for asn in asns:
            self.assertEqual(asn['rir']['id'], rir.pk)
            self.assertTrue(asn['rir']['url'].startswith('http://b.example.com/'))
            self.assertNotIn('custom_fields', asn['rir'])

    def test_create_single_available_asn(self):
        """
        Test creation of the first available ASN within a range.
        """
        rir = RIR.objects.first()
        asnrange = ASNRange.objects.create(name='Range 1', slug='range-1', rir=rir, start=101, end=110)
        url = reverse('ipam-api:asnrange-available-asns', kwargs={'pk': asnrange.pk})
        self.add_permissions('ipam.view_asnrange', 'ipam.add_asn')

        data = {
            'description': 'New ASN'
        }
        response = self.client.post(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_201_CREATED)
        self.assertEqual(response.data['rir']['id'], asnrange.rir.pk)
        self.assertEqual(response.data['description'], data['description'])

    def test_create_multiple_available_asns(self):
        """
        Test the creation of several available ASNs within a parent range.
        """
        rir = RIR.objects.first()
        asnrange = ASNRange.objects.create(name='Range 1', slug='range-1', rir=rir, start=101, end=110)
        url = reverse('ipam-api:asnrange-available-asns', kwargs={'pk': asnrange.pk})
        self.add_permissions('ipam.view_asnrange', 'ipam.add_asn')

        # Try to create eleven ASNs (only ten are available)
        data = [
            {'description': f'New ASN {i}'}
            for i in range(1, 12)
        ]
        assert len(data) == 11
        response = self.client.post(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_409_CONFLICT)
        self.assertIn('detail', response.data)

        # Create all ten available ASNs in a single request
        data.pop()
        assert len(data) == 10
        response = self.client.post(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_201_CREATED)
        self.assertEqual(len(response.data), 10)


class ASNTestCase(APIViewTestCases.APIViewTestCase):
    model = ASN
    brief_fields = ['asn', 'description', 'display', 'id', 'url']
    bulk_update_data = {
        'description': 'New description',
    }
    bulk_update_invalid_data = {
        'owner': 99999,
    }

    @classmethod
    def setUpTestData(cls):
        rirs = (
            RIR(name='RIR 1', slug='rir-1', is_private=True),
            RIR(name='RIR 2', slug='rir-2', is_private=True),
        )
        RIR.objects.bulk_create(rirs)

        roles = (
            Role(name='Role 1', slug='role-1'),
            Role(name='Role 2', slug='role-2'),
        )
        Role.objects.bulk_create(roles)

        sites = (
            Site(name='Site 1', slug='site-1'),
            Site(name='Site 2', slug='site-2')
        )
        Site.objects.bulk_create(sites)

        tenants = (
            Tenant(name='Tenant 1', slug='tenant-1'),
            Tenant(name='Tenant 2', slug='tenant-2'),
        )
        Tenant.objects.bulk_create(tenants)

        asns = (
            ASN(asn=65000, rir=rirs[0], role=roles[0], tenant=tenants[0]),
            ASN(asn=65001, rir=rirs[0], role=roles[0], tenant=tenants[1]),
            ASN(asn=4200000000, rir=rirs[1], role=roles[1], tenant=tenants[0]),
            ASN(asn=4200000001, rir=rirs[1], role=roles[1], tenant=tenants[1]),
        )
        ASN.objects.bulk_create(asns)

        asns[0].sites.set([sites[0]])
        asns[1].sites.set([sites[1]])
        asns[2].sites.set([sites[0]])
        asns[3].sites.set([sites[1]])

        cls.create_data = [
            {
                'asn': 64512,
                'rir': rirs[0].pk,
                'role': roles[0].pk,
            },
            {
                'asn': 65002,
                'rir': rirs[0].pk,
                'role': roles[1].pk,
            },
            {
                'asn': 4200000002,
                'rir': rirs[1].pk,
            },
        ]


class VRFTestCase(APIViewTestCases.APIViewTestCase):
    model = VRF
    brief_fields = ['description', 'display', 'id', 'name', 'prefix_count', 'rd', 'url']
    create_data = [
        {
            'name': 'VRF 4',
            'rd': '65000:4',
        },
        {
            'name': 'VRF 5',
            'rd': '65000:5',
        },
        {
            'name': 'VRF 6',
            'rd': '65000:6',
        },
    ]
    bulk_update_data = {
        'description': 'New description',
    }
    bulk_update_invalid_data = {
        'owner': 99999,
    }

    @classmethod
    def setUpTestData(cls):

        tenant = Tenant.objects.create(name='Tenant 1', slug='tenant-1')

        route_targets = (
            RouteTarget(name='65000:1001', tenant=tenant),
            RouteTarget(name='65000:1002', tenant=tenant),
            RouteTarget(name='65000:1003', tenant=tenant),
        )
        RouteTarget.objects.bulk_create(route_targets)

        vrfs = (
            VRF(name='VRF 1', rd='65000:1'),
            VRF(name='VRF 2', rd='65000:2'),
            VRF(name='VRF 3'),  # No RD
        )
        VRF.objects.bulk_create(vrfs)

        # Assigned so the query count baseline covers the non-nested route target expansion.
        for vrf in vrfs:
            vrf.import_targets.set(route_targets)
            vrf.export_targets.set(route_targets)


class RouteTargetTestCase(APIViewTestCases.APIViewTestCase):
    model = RouteTarget
    brief_fields = ['description', 'display', 'id', 'name', 'url']
    create_data = [
        {
            'name': '65000:1004',
        },
        {
            'name': '65000:1005',
        },
        {
            'name': '65000:1006',
        },
    ]
    bulk_update_data = {
        'description': 'New description',
    }
    bulk_update_invalid_data = {
        'owner': 99999,
    }

    @classmethod
    def setUpTestData(cls):

        route_targets = (
            RouteTarget(name='65000:1001'),
            RouteTarget(name='65000:1002'),
            RouteTarget(name='65000:1003'),
        )
        RouteTarget.objects.bulk_create(route_targets)


class RIRTestCase(APIViewTestCases.APIViewTestCase):
    model = RIR
    brief_fields = ['aggregate_count', 'description', 'display', 'id', 'name', 'slug', 'url']
    create_data = [
        {
            'name': 'RIR 4',
            'slug': 'rir-4',
        },
        {
            'name': 'RIR 5',
            'slug': 'rir-5',
        },
        {
            'name': 'RIR 6',
            'slug': 'rir-6',
        },
    ]
    bulk_update_data = {
        'description': 'New description',
    }
    bulk_update_invalid_data = {
        'owner': 99999,
    }

    @classmethod
    def setUpTestData(cls):

        rirs = (
            RIR(name='RIR 1', slug='rir-1'),
            RIR(name='RIR 2', slug='rir-2'),
            RIR(name='RIR 3', slug='rir-3'),
        )
        RIR.objects.bulk_create(rirs)


class AggregateTestCase(APIViewTestCases.APIViewTestCase):
    model = Aggregate
    brief_fields = ['description', 'display', 'family', 'id', 'prefix', 'url']
    bulk_update_data = {
        'description': 'New description',
    }
    bulk_update_invalid_data = {
        'rir': 99999,
    }

    @classmethod
    def setUpTestData(cls):

        rirs = (
            RIR(name='RIR 1', slug='rir-1'),
            RIR(name='RIR 2', slug='rir-2'),
        )
        RIR.objects.bulk_create(rirs)

        aggregates = (
            Aggregate(prefix=IPNetwork('10.0.0.0/8'), rir=rirs[0]),
            Aggregate(prefix=IPNetwork('172.16.0.0/12'), rir=rirs[0]),
            Aggregate(prefix=IPNetwork('192.168.0.0/16'), rir=rirs[0]),
        )
        Aggregate.objects.bulk_create(aggregates)

        cls.create_data = [
            {
                'prefix': '100.0.0.0/8',
                'rir': rirs[1].pk,
            },
            {
                'prefix': '101.0.0.0/8',
                'rir': rirs[1].pk,
            },
            {
                'prefix': '102.0.0.0/8',
                'rir': rirs[1].pk,
            },
        ]

    @tag('regression')
    def test_graphql_aggregate_prefix_exact(self):
        """
        Test case to verify aggregate prefix equality via field lookup in GraphQL API.
        """

        self.add_permissions('ipam.view_aggregate', 'ipam.view_rir')

        rir = RIR.objects.create(name='RFC6598', slug='rfc6598', is_private=True)
        aggregate1 = Aggregate.objects.create(prefix='100.64.0.0/10', rir=rir)
        Aggregate.objects.create(prefix='203.0.113.0/24', rir=rir)

        url = reverse('graphql')
        query = """{
            aggregate_list(filters: { prefix: { exact: "100.64.0.0/10" } }) { prefix }
        }"""
        response = self.client.post(url, data={'query': query}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = response.json()
        self.assertNotIn('errors', data)

        prefixes = {row['prefix'] for row in data['data']['aggregate_list']}
        self.assertIn(str(aggregate1.prefix), prefixes)

    @tag('regression')
    def test_graphql_aggregate_contains_skips_invalid(self):
        """
        Test the GraphQL API Aggregate `contains` filter skips invalid input.
        """

        self.add_permissions('ipam.view_aggregate', 'ipam.view_rir')

        rir = RIR.objects.create(name='RIR 3', slug='rir-3', is_private=False)
        aggregate1 = Aggregate.objects.create(prefix='100.64.0.0/10', rir=rir)
        Aggregate.objects.create(prefix='203.0.113.0/24', rir=rir)

        url = reverse('graphql')
        query = """{
            aggregate_list(filters: { contains: ["100.64.16.0/24", "not-a-cidr", ""] }) { prefix }
        }"""
        response = self.client.post(url, data={'query': query}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = response.json()
        self.assertNotIn('errors', data)

        prefixes = {row['prefix'] for row in data['data']['aggregate_list']}
        self.assertIn(str(aggregate1.prefix), prefixes)
        # No exception occurred; invalid entries were ignored


class RoleTestCase(APIViewTestCases.APIViewTestCase):
    model = Role
    brief_fields = ['asn_count', 'description', 'display', 'id', 'name', 'prefix_count', 'slug', 'url', 'vlan_count']
    create_data = [
        {
            'name': 'Role 4',
            'slug': 'role-4',
        },
        {
            'name': 'Role 5',
            'slug': 'role-5',
        },
        {
            'name': 'Role 6',
            'slug': 'role-6',
        },
    ]
    bulk_update_data = {
        'description': 'New description',
    }
    bulk_update_invalid_data = {
        'owner': 99999,
    }

    @classmethod
    def setUpTestData(cls):

        roles = (
            Role(name='Role 1', slug='role-1'),
            Role(name='Role 2', slug='role-2'),
            Role(name='Role 3', slug='role-3'),
        )
        Role.objects.bulk_create(roles)

        rirs = (
            RIR(name='RIR 1', slug='rir-1', is_private=True),
        )
        RIR.objects.bulk_create(rirs)

        asns = (
            ASN(asn=65000, rir=rirs[0], role=roles[0]),
            ASN(asn=65001, rir=rirs[0], role=roles[0]),
        )
        ASN.objects.bulk_create(asns)


class PrefixTestCase(APIViewTestCases.APIViewTestCase):
    model = Prefix
    brief_fields = ['_depth', 'description', 'display', 'family', 'id', 'prefix', 'url']
    create_data = [
        {
            'prefix': '192.168.4.0/24',
        },
        {
            'prefix': '192.168.5.0/24',
        },
        {
            'prefix': '192.168.6.0/24',
        },
    ]
    bulk_update_data = {
        'description': 'New description',
    }
    bulk_update_invalid_data = {
        'status': 'not-a-valid-status',
    }
    graphql_filter_tests = (
        GraphQLFilterTest(
            name='classification',
            filters='classification: {exact: CLASSIFICATION_PUBLIC}',
            expected=lambda qs: qs.filter(prefix='2001:4860::/32'),
        ),
    )

    @classmethod
    def setUpTestData(cls):

        prefixes = (
            Prefix(prefix=IPNetwork('192.168.1.0/24')),
            Prefix(prefix=IPNetwork('192.168.2.0/24')),
            Prefix(prefix=IPNetwork('192.168.3.0/24')),
            Prefix(prefix=IPNetwork('2001:4860::/32')),
        )
        Prefix.objects.bulk_create(prefixes)

    @tag('regression')
    def test_create_with_invalid_prefix(self):
        """
        POST of a malformed prefix value returns a 400 validation error.
        """
        self.add_permissions('ipam.add_prefix')
        url = reverse('ipam-api:prefix-list')

        response = self.client.post(url, {'prefix': 'invalid'}, format='json', **self.header)

        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data['prefix'][0], 'Invalid IP prefix format: invalid')

    @tag('regression')
    def test_clean_validates_scope(self):
        prefix = Prefix.objects.first()
        site = Site.objects.create(name='Test Site', slug='test-site')

        data = {'scope_type': 'dcim.site', 'scope_id': site.id}
        url = reverse('ipam-api:prefix-detail', kwargs={'pk': prefix.pk})
        self.add_permissions('ipam.change_prefix')

        response = self.client.patch(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)

    def test_classification_is_read_only(self):
        """The classification follows the prefix and ignores a submitted value."""
        self.add_permissions('ipam.add_prefix', 'ipam.change_prefix')
        url = reverse('ipam-api:prefix-list')
        data = {'prefix': '10.10.0.0/16', 'classification': PrefixClassificationChoices.CLASSIFICATION_PUBLIC}
        response = self.client.post(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_201_CREATED)
        self.assertEqual(response.data['classification']['value'], PrefixClassificationChoices.CLASSIFICATION_PRIVATE)

        url = reverse('ipam-api:prefix-detail', kwargs={'pk': response.data['id']})
        response = self.client.patch(url, {'prefix': '8.8.8.0/24'}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(response.data['classification']['value'], PrefixClassificationChoices.CLASSIFICATION_PUBLIC)

    def test_graphql_classification(self):
        """GraphQL returns the classification of each prefix."""
        self.add_permissions('ipam.view_prefix')
        url = reverse('graphql')
        query = '{ prefix_list { prefix classification } }'
        response = self.client.post(url, data={'query': query}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = response.json()
        self.assertNotIn('errors', data)
        self.assertEqual(
            {row['prefix']: row['classification'] for row in data['data']['prefix_list']},
            {
                '192.168.1.0/24': PrefixClassificationChoices.CLASSIFICATION_PRIVATE,
                '192.168.2.0/24': PrefixClassificationChoices.CLASSIFICATION_PRIVATE,
                '192.168.3.0/24': PrefixClassificationChoices.CLASSIFICATION_PRIVATE,
                '2001:4860::/32': PrefixClassificationChoices.CLASSIFICATION_PUBLIC,
            },
        )

    def test_list_available_prefixes(self):
        """
        Test retrieval of all available prefixes within a parent prefix.
        """
        vrf = VRF.objects.create(name='VRF 1')
        prefix = Prefix.objects.create(prefix=IPNetwork('192.0.2.0/24'), vrf=vrf)
        Prefix.objects.create(prefix=IPNetwork('192.0.2.64/26'), vrf=vrf)
        Prefix.objects.create(prefix=IPNetwork('192.0.2.192/27'), vrf=vrf)
        url = reverse('ipam-api:prefix-available-prefixes', kwargs={'pk': prefix.pk})
        self.add_permissions('ipam.view_prefix')

        # Retrieve all available IPs
        response = self.client.get(url, **self.header)
        available_prefixes = ['192.0.2.0/26', '192.0.2.128/26', '192.0.2.224/27']
        for i, p in enumerate(response.data):
            self.assertEqual(p['prefix'], available_prefixes[i])

    def test_list_available_prefixes_reuse_vrf_serializer(self):
        """Available prefixes share one nested VRF serializer per request."""
        vrf = VRF.objects.create(name='VRF 1')
        parents = {
            1: Prefix.objects.create(prefix=IPNetwork('198.51.100.0/24'), vrf=vrf),
            3: Prefix.objects.create(prefix=IPNetwork('192.0.2.0/24'), vrf=vrf),
        }
        Prefix.objects.create(prefix=IPNetwork('198.51.100.0/25'), vrf=vrf)
        Prefix.objects.create(prefix=IPNetwork('192.0.2.64/26'), vrf=vrf)
        Prefix.objects.create(prefix=IPNetwork('192.0.2.192/27'), vrf=vrf)
        self.add_permissions('ipam.view_prefix')

        def get(size, host):
            url = reverse('ipam-api:prefix-available-prefixes', kwargs={'pk': parents[size].pk})
            with patch.object(VRFSerializer, '__init__', autospec=True, side_effect=VRFSerializer.__init__) as init:
                response = self.client.get(url, HTTP_HOST=host, **self.header)
            self.assertHttpStatus(response, status.HTTP_200_OK)
            return init.call_count, response.data

        one, _ = get(1, 'a.example.com')
        three, prefixes = get(3, 'b.example.com')
        self.assertEqual(one, three)
        self.assertEqual(
            [prefix['prefix'] for prefix in prefixes], ['192.0.2.0/26', '192.0.2.128/26', '192.0.2.224/27']
        )
        for prefix in prefixes:
            self.assertEqual(prefix['vrf']['id'], vrf.pk)
            self.assertTrue(prefix['vrf']['url'].startswith('http://b.example.com/'))
            self.assertNotIn('custom_fields', prefix['vrf'])

    def test_create_single_available_prefix(self):
        """
        Test retrieval of the first available prefix within a parent prefix.
        """
        vrf = VRF.objects.create(name='VRF 1')
        tenant = Tenant.objects.create(name='Tenant 1', slug='tenant-1')
        role = Role.objects.create(name='Role 1', slug='role-1')
        prefix = Prefix.objects.create(prefix=IPNetwork('192.0.2.0/28'), vrf=vrf, is_pool=True)
        url = reverse('ipam-api:prefix-available-prefixes', kwargs={'pk': prefix.pk})
        self.add_permissions('ipam.view_prefix', 'ipam.add_prefix')

        # Create four available prefixes with individual requests
        prefixes_to_be_created = [
            '192.0.2.0/30',
            '192.0.2.4/30',
            '192.0.2.8/30',
            '192.0.2.12/30',
        ]
        for i in range(4):
            data = {
                'prefix_length': 30,
                'description': 'Test Prefix {}'.format(i + 1),
                'status': 'reserved',
                'is_pool': True,
                'tenant': tenant.pk,
                'role': role.pk,
            }
            response = self.client.post(url, data, format='json', **self.header)
            self.assertHttpStatus(response, status.HTTP_201_CREATED)
            self.assertEqual(response.data['prefix'], prefixes_to_be_created[i])
            self.assertEqual(response.data['vrf']['id'], vrf.pk)
            self.assertEqual(response.data['description'], data['description'])
            # Verify that additional writable fields advertised by the schema are accepted and persisted
            self.assertEqual(response.data['status']['value'], 'reserved')
            self.assertEqual(response.data['is_pool'], True)
            self.assertEqual(response.data['tenant']['id'], tenant.pk)
            self.assertEqual(response.data['role']['id'], role.pk)
            self.assertEqual(
                response.data['classification']['value'], PrefixClassificationChoices.CLASSIFICATION_DOCUMENTATION
            )

        # Try to create one more prefix
        response = self.client.post(url, {'prefix_length': 30}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_409_CONFLICT)
        self.assertIn('detail', response.data)

        # Try to create invalid prefix type
        response = self.client.post(url, {'prefix_length': '30'}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertIn('prefix_length', response.data[0])

    def test_create_available_prefix_inherits_parent_vrf(self):
        """
        A caller-supplied VRF is ignored: a prefix created from the available-prefixes endpoint always inherits
        the parent prefix's VRF. This is why `vrf` is not advertised as a writable field on the request.
        """
        parent_vrf = VRF.objects.create(name='VRF 1')
        other_vrf = VRF.objects.create(name='VRF 2')
        prefix = Prefix.objects.create(prefix=IPNetwork('192.0.2.0/28'), vrf=parent_vrf, is_pool=True)
        url = reverse('ipam-api:prefix-available-prefixes', kwargs={'pk': prefix.pk})
        self.add_permissions('ipam.view_prefix', 'ipam.add_prefix')

        response = self.client.post(url, {'prefix_length': 30, 'vrf': other_vrf.pk}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_201_CREATED)
        self.assertEqual(response.data['vrf']['id'], parent_vrf.pk)

    def test_create_multiple_available_prefixes(self):
        """
        Test the creation of available prefixes within a parent prefix.
        """
        vrf = VRF.objects.create(name='VRF 1')
        tenant = Tenant.objects.create(name='Tenant 1', slug='tenant-1')
        prefix = Prefix.objects.create(prefix=IPNetwork('192.0.2.0/28'), vrf=vrf, is_pool=True)
        url = reverse('ipam-api:prefix-available-prefixes', kwargs={'pk': prefix.pk})
        self.add_permissions('ipam.view_prefix', 'ipam.add_prefix')

        # Try to create five /30s (only four are available)
        data = [
            {'prefix_length': 30, 'description': 'Prefix 1', 'status': 'reserved', 'tenant': tenant.pk},
            {'prefix_length': 30, 'description': 'Prefix 2', 'status': 'reserved', 'tenant': tenant.pk},
            {'prefix_length': 30, 'description': 'Prefix 3'},
            {'prefix_length': 30, 'description': 'Prefix 4'},
            {'prefix_length': 30, 'description': 'Prefix 5'},
        ]
        response = self.client.post(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_409_CONFLICT)
        self.assertIn('detail', response.data)

        # Verify that no prefixes were created (the entire /28 is still available)
        response = self.client.get(url, **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(response.data[0]['prefix'], '192.0.2.0/28')

        # Create four /30s in a single request
        response = self.client.post(url, data[:4], format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_201_CREATED)
        self.assertEqual(len(response.data), 4)
        # Verify that additional writable fields advertised by the schema round-trip in list mode
        self.assertEqual(response.data[0]['status']['value'], 'reserved')
        self.assertEqual(response.data[0]['tenant']['id'], tenant.pk)
        self.assertEqual(response.data[1]['status']['value'], 'reserved')
        self.assertEqual(response.data[1]['tenant']['id'], tenant.pk)

    def test_list_available_ips(self):
        """
        Test retrieval of all available IP addresses within a parent prefix.
        """
        vrf = VRF.objects.create(name='VRF 1')
        prefix = Prefix.objects.create(prefix=IPNetwork('192.0.2.0/29'), vrf=vrf, is_pool=True)
        url = reverse('ipam-api:prefix-available-ips', kwargs={'pk': prefix.pk})
        self.add_permissions('ipam.view_prefix', 'ipam.view_ipaddress')

        # Retrieve all available IPs
        response = self.client.get(url, **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 8)  # 8 because prefix.is_pool = True

        # Change the prefix to not be a pool and try again
        prefix.is_pool = False
        prefix.save()
        response = self.client.get(url, **self.header)
        self.assertEqual(len(response.data), 6)  # 8 - 2 because prefix.is_pool = False

    def test_list_available_ips_reuse_vrf_serializer(self):
        """Available IP addresses share one nested VRF serializer per request."""
        vrf = VRF.objects.create(name='VRF 1')
        prefix = Prefix.objects.create(prefix=IPNetwork('192.0.2.0/29'), vrf=vrf, is_pool=True)
        url = reverse('ipam-api:prefix-available-ips', kwargs={'pk': prefix.pk})
        self.add_permissions('ipam.view_prefix', 'ipam.view_ipaddress')

        def get(limit, host):
            with patch.object(VRFSerializer, '__init__', autospec=True, side_effect=VRFSerializer.__init__) as init:
                response = self.client.get(url, {'limit': limit}, HTTP_HOST=host, **self.header)
            self.assertHttpStatus(response, status.HTTP_200_OK)
            return init.call_count, response.data

        one, _ = get(1, 'a.example.com')
        eight, addresses = get(8, 'b.example.com')
        self.assertEqual(one, eight)
        self.assertEqual(len(addresses), 8)
        for address in addresses:
            self.assertEqual(address['vrf']['id'], vrf.pk)
            self.assertTrue(address['vrf']['url'].startswith('http://b.example.com/'))
            self.assertNotIn('custom_fields', address['vrf'])

    def test_create_single_available_ip(self):
        """
        Test retrieval of the first available IP address within a parent prefix.
        """
        vrf = VRF.objects.create(name='VRF 1')
        prefix = Prefix.objects.create(prefix=IPNetwork('192.0.2.0/30'), vrf=vrf, is_pool=True)
        url = reverse('ipam-api:prefix-available-ips', kwargs={'pk': prefix.pk})
        self.add_permissions('ipam.view_prefix', 'ipam.add_ipaddress')

        # Create all four available IPs with individual requests
        for i in range(1, 5):
            data = {
                'description': 'Test IP {}'.format(i)
            }
            response = self.client.post(url, data, format='json', **self.header)
            self.assertHttpStatus(response, status.HTTP_201_CREATED)
            self.assertEqual(response.data['vrf']['id'], vrf.pk)
            self.assertEqual(response.data['description'], data['description'])

        # Try to create one more IP
        response = self.client.post(url, {}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_409_CONFLICT)
        self.assertIn('detail', response.data)

    def test_create_multiple_available_ips(self):
        """
        Test the creation of available IP addresses within a parent prefix.
        """
        vrf = VRF.objects.create(name='VRF 1')
        prefix = Prefix.objects.create(prefix=IPNetwork('192.0.2.0/29'), vrf=vrf, is_pool=True)
        url = reverse('ipam-api:prefix-available-ips', kwargs={'pk': prefix.pk})
        self.add_permissions('ipam.view_prefix', 'ipam.add_ipaddress')

        # Try to create nine IPs (only eight are available)
        data = [{'description': f'Test IP {i}'} for i in range(1, 10)]  # 9 IPs
        response = self.client.post(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_409_CONFLICT)
        self.assertIn('detail', response.data)

        # Create all eight available IPs in a single request
        data = [{'description': 'Test IP {}'.format(i)} for i in range(1, 9)]  # 8 IPs
        response = self.client.post(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_201_CREATED)
        self.assertEqual(len(response.data), 8)

    def test_create_available_ip_with_mask(self):
        """
        Test the creation of an available IP address with a specific prefix length.
        """
        prefix = Prefix.objects.create(prefix=IPNetwork('192.0.2.0/24'))
        url = reverse('ipam-api:prefix-available-ips', kwargs={'pk': prefix.pk})
        self.add_permissions('ipam.view_prefix', 'ipam.add_ipaddress')

        # Create an available IP with a specific prefix length
        data = {
            'prefix_length': 32,
            'description': 'Test IP 1',
        }
        response = self.client.post(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_201_CREATED)
        self.assertEqual(response.data['address'], '192.0.2.1/32')
        self.assertEqual(response.data['description'], data['description'])

        # Attempt to create an available IP with a prefix length less than its parent prefix
        data = {
            'prefix_length': 23,  # Prefix is a /24
        }
        response = self.client.post(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)

    @tag('regression')
    def test_create_available_ips_errors_by_position(self):
        """
        Test that the errors for a request creating multiple IP addresses are correlated to the
        positions of the entries which failed validation.
        """
        prefix = Prefix.objects.create(prefix=IPNetwork('192.0.2.0/24'))
        url = reverse('ipam-api:prefix-available-ips', kwargs={'pk': prefix.pk})
        self.add_permissions('ipam.view_prefix', 'ipam.add_ipaddress')

        # An invalid request attribute, rejected before any address has been allocated
        data = [
            {'description': 'Test IP 1'},
            {'prefix_length': 23},  # Parent prefix is a /24
        ]
        response = self.client.post(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(len(response.data), 2)
        self.assertEqual(response.data[0], {})
        self.assertIn('prefix_length', response.data[1])

        # An invalid object attribute, rejected after the addresses have been allocated
        data = [
            {'description': 'Test IP 1'},
            {'status': 'not-a-valid-status'},
        ]
        response = self.client.post(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(len(response.data), 2)
        self.assertEqual(response.data[0], {})
        self.assertIn('status', response.data[1])

        # A single object is wrapped in a list, so its errors are reported in the same form
        response = self.client.post(url, {'prefix_length': 23}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(len(response.data), 1)
        self.assertIn('prefix_length', response.data[0])

    @tag('regression')  # Ref: #23765
    @override_settings(DEBUG=False)
    def test_create_available_ips_save_error(self):
        """
        Test that an error raised while saving the new IP addresses is reported as a server error.
        """
        vrf = VRF.objects.create(name='VRF 1')
        prefix = Prefix.objects.create(prefix=IPNetwork('192.0.2.0/29'), vrf=vrf, is_pool=True)
        url = reverse('ipam-api:prefix-available-ips', kwargs={'pk': prefix.pk})
        self.add_permissions('ipam.view_prefix', 'ipam.add_ipaddress')
        self.client.raise_request_exception = False
        ipaddress_save = IPAddress.save

        def save(ipaddress, *args, **kwargs):
            ipaddress_save(ipaddress, *args, **kwargs)
            if ipaddress.description == 'Test IP 2':
                raise VRF.DoesNotExist('Simulated save error')

        with patch.object(IPAddress, 'save', autospec=True, side_effect=save):
            # Create a single IP
            response = self.client.post(url, {'description': 'Test IP 2'}, format='json', **self.header)
            self.assertHttpStatus(response, status.HTTP_500_INTERNAL_SERVER_ERROR)
            self.assertEqual(response.json()['exception'], 'DoesNotExist')

            # Create multiple IPs (only the second fails)
            data = [{'description': 'Test IP 1'}, {'description': 'Test IP 2'}]
            response = self.client.post(url, data, format='json', **self.header)
            self.assertHttpStatus(response, status.HTTP_500_INTERNAL_SERVER_ERROR)
            self.assertEqual(response.json()['exception'], 'DoesNotExist')

        self.assertFalse(IPAddress.objects.filter(vrf=vrf).exists())

    @tag('regression')  # Ref: #23765
    def test_create_multiple_available_ips_constrained_permission(self):
        """
        Test that no IP addresses are created if any of them falls outside the user's object-level permissions.
        """
        vrf = VRF.objects.create(name='VRF 1')
        prefix = Prefix.objects.create(prefix=IPNetwork('192.0.2.0/29'), vrf=vrf, is_pool=True)
        url = reverse('ipam-api:prefix-available-ips', kwargs={'pk': prefix.pk})
        self.add_permissions('ipam.view_prefix')
        obj_perm = ObjectPermission(
            name='Test permission',
            actions=['add'],
            constraints={'status': IPAddressStatusChoices.STATUS_ACTIVE},
        )
        obj_perm.save()
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(IPAddress))

        data = [
            {'description': 'Test IP 1'},
            {'description': 'Test IP 2', 'status': IPAddressStatusChoices.STATUS_RESERVED},
        ]
        response = self.client.post(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_403_FORBIDDEN)
        self.assertFalse(IPAddress.objects.filter(vrf=vrf).exists())

    @tag('regression')
    def test_graphql_tenant_prefixes_contains_nested_skips_invalid(self):
        """
        Test the GraphQL API Tenant nested Prefix `contains` filter skips invalid input.
        """

        self.add_permissions('ipam.view_prefix', 'ipam.view_vrf', 'tenancy.view_tenant')

        tenant = Tenant.objects.create(name='Tenant 1', slug='tenant-1')
        vrf = VRF.objects.create(name='Test VRF 1', rd='64512:1')
        Prefix.objects.create(prefix='10.20.0.0/16', vrf=vrf, tenant=tenant)
        Prefix.objects.create(prefix='198.51.100.0/24', vrf=vrf)  # non-tenant

        url = reverse('graphql')
        query = """{
            tenant_list(filters: { prefixes: { contains: ["10.20.1.0/24", "not-a-cidr"] } }) { id }
        }"""
        response = self.client.post(url, data={'query': query}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = response.json()
        self.assertNotIn('errors', data)

        self.assertTrue(data['data']['tenant_list'])  # tenant returned


class PrefixUniquenessLockTestCase(RQQueueTestMixin, APITestCase):
    """
    Writes which may introduce a duplicate prefix must hold the available-prefixes advisory lock from
    the uniqueness check until the change is committed (#23817).
    """
    @classmethod
    def setUpTestData(cls):
        cls.vrf = VRF.objects.create(name='VRF 1', enforce_unique=True)
        cls.prefixes = (
            Prefix.objects.create(prefix=IPNetwork('10.77.1.0/24'), vrf=cls.vrf),
            Prefix.objects.create(prefix=IPNetwork('10.77.2.0/24'), vrf=cls.vrf),
        )

    def setUp(self):
        super().setUp()
        self.add_permissions('ipam.add_prefix', 'ipam.change_prefix', 'ipam.view_prefix', 'ipam.view_vrf')
        self.url = reverse('ipam-api:prefix-list')

        # Record whether the advisory lock is held each time prefix uniqueness is checked
        self.lock_states = []
        get_duplicates = Prefix.get_duplicates

        def check_lock(prefix):
            self.lock_states.append(self.lock_is_held())
            return get_duplicates(prefix)

        patcher = patch.object(Prefix, 'get_duplicates', autospec=True, side_effect=check_lock)
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def lock_is_held():
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND pid = pg_backend_pid() "
                "AND classid = 0 AND objid = %s",
                [ADVISORY_LOCK_KEYS['available-prefixes']]
            )
            return bool(cursor.fetchone()[0])

    def assertLockHeld(self, checks):
        """
        Assert that the lock was held for each uniqueness check, and has since been released.
        """
        self.assertEqual(self.lock_states, [True] * checks)
        self.assertFalse(self.lock_is_held())

    def send_background_request(self, method, data):
        """
        Send a background request, then run the enqueued job once the request has released its lock.
        """
        with (
            patch('netbox.api.viewsets.mixins.any_workers_for_queue', return_value=True),
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = method(f'{self.url}?background=true', data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_202_ACCEPTED)

        # Nothing has been validated yet, and the request's own lock is gone
        self.assertEqual(self.lock_states, [])
        self.assertFalse(self.lock_is_held())

        self.run_rq_jobs()
        job = Job.objects.get(pk=response.data['job']['id'])
        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)

    def test_create_holds_lock(self):
        data = {'prefix': '10.77.0.0/24', 'vrf': self.vrf.pk}
        response = self.client.post(self.url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_201_CREATED)
        self.assertLockHeld(1)

        # The duplicate is still rejected
        response = self.client.post(self.url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(Prefix.objects.filter(prefix='10.77.0.0/24', vrf=self.vrf).count(), 1)

    def test_bulk_create_holds_lock(self):
        data = [
            {'prefix': '10.77.3.0/24', 'vrf': self.vrf.pk},
            {'prefix': '10.77.4.0/24', 'vrf': self.vrf.pk},
        ]
        response = self.client.post(self.url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_201_CREATED)
        self.assertLockHeld(2)

    def test_update_holds_lock(self):
        url = reverse('ipam-api:prefix-detail', kwargs={'pk': self.prefixes[0].pk})
        response = self.client.patch(url, {'prefix': '10.77.5.0/24'}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertLockHeld(1)

    def test_bulk_update_holds_lock(self):
        data = [
            {'id': self.prefixes[0].pk, 'prefix': '10.77.6.0/24'},
            {'id': self.prefixes[1].pk, 'prefix': '10.77.7.0/24'},
        ]
        response = self.client.patch(self.url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertLockHeld(2)

    def test_put_holds_lock(self):
        url = reverse('ipam-api:prefix-detail', kwargs={'pk': self.prefixes[0].pk})
        response = self.client.put(url, {'prefix': '10.77.12.0/24', 'vrf': self.vrf.pk}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertLockHeld(1)

    def test_bulk_put_holds_lock(self):
        data = [
            {'id': self.prefixes[0].pk, 'prefix': '10.77.13.0/24', 'vrf': self.vrf.pk},
            {'id': self.prefixes[1].pk, 'prefix': '10.77.14.0/24', 'vrf': self.vrf.pk},
        ]
        response = self.client.put(self.url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertLockHeld(2)

    @override_settings(ENFORCE_GLOBAL_UNIQUE=True)
    def test_global_table_create_holds_lock(self):
        data = {'prefix': '10.77.15.0/24'}
        response = self.client.post(self.url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_201_CREATED)
        self.assertLockHeld(1)

        response = self.client.post(self.url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(Prefix.objects.filter(prefix='10.77.15.0/24', vrf=None).count(), 1)

    def test_background_bulk_create_holds_lock(self):
        data = [
            {'prefix': '10.77.8.0/24', 'vrf': self.vrf.pk},
            {'prefix': '10.77.9.0/24', 'vrf': self.vrf.pk},
        ]
        self.send_background_request(self.client.post, data)
        self.assertEqual(Prefix.objects.filter(prefix__in=['10.77.8.0/24', '10.77.9.0/24']).count(), 2)
        self.assertLockHeld(2)

    def test_background_bulk_update_holds_lock(self):
        data = [
            {'id': self.prefixes[0].pk, 'prefix': '10.77.10.0/24'},
            {'id': self.prefixes[1].pk, 'prefix': '10.77.11.0/24'},
        ]
        self.send_background_request(self.client.patch, data)
        self.assertEqual(Prefix.objects.filter(prefix__in=['10.77.10.0/24', '10.77.11.0/24']).count(), 2)
        self.assertLockHeld(2)


class IPRangeTestCase(APIViewTestCases.APIViewTestCase):
    model = IPRange
    brief_fields = ['description', 'display', 'end_address', 'family', 'id', 'start_address', 'url']
    create_data = [
        {
            'start_address': '192.168.4.10/24',
            'end_address': '192.168.4.50/24',
        },
        {
            'start_address': '192.168.5.10/24',
            'end_address': '192.168.5.50/24',
        },
        {
            'start_address': '192.168.6.10/24',
            'end_address': '192.168.6.50/24',
        },
        {
            # Single-address range (start == end)
            'start_address': '192.168.7.10/24',
            'end_address': '192.168.7.10/24',
        },
    ]
    bulk_update_data = {
        'description': 'New description',
    }
    bulk_update_invalid_data = {
        'status': 'not-a-valid-status',
    }

    @classmethod
    def setUpTestData(cls):

        ip_ranges = (
            IPRange(start_address=IPNetwork('192.168.1.10/24'), end_address=IPNetwork('192.168.1.50/24'), size=51),
            IPRange(start_address=IPNetwork('192.168.2.10/24'), end_address=IPNetwork('192.168.2.50/24'), size=51),
            IPRange(start_address=IPNetwork('192.168.3.10/24'), end_address=IPNetwork('192.168.3.50/24'), size=51),
        )
        IPRange.objects.bulk_create(ip_ranges)

    def test_list_available_ips(self):
        """
        Test retrieval of all available IP addresses within a parent IP range.
        """
        iprange = IPRange.objects.create(
            start_address=IPNetwork('192.0.2.10/24'),
            end_address=IPNetwork('192.0.2.19/24')
        )
        url = reverse('ipam-api:iprange-available-ips', kwargs={'pk': iprange.pk})
        self.add_permissions('ipam.view_iprange', 'ipam.view_ipaddress')

        # Retrieve all available IPs
        response = self.client.get(url, **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 10)

    def test_create_single_available_ip(self):
        """
        Test retrieval of the first available IP address within a parent IP range.
        """
        vrf = VRF.objects.create(name='Test VRF 1', rd='1234')
        iprange = IPRange.objects.create(
            start_address=IPNetwork('192.0.2.1/24'),
            end_address=IPNetwork('192.0.2.3/24'),
            vrf=vrf
        )
        url = reverse('ipam-api:iprange-available-ips', kwargs={'pk': iprange.pk})
        self.add_permissions('ipam.view_iprange', 'ipam.add_ipaddress')

        # Create all three available IPs with individual requests
        for i in range(1, 4):
            data = {
                'description': f'Test IP #{i}'
            }
            response = self.client.post(url, data, format='json', **self.header)
            self.assertHttpStatus(response, status.HTTP_201_CREATED)
            self.assertEqual(response.data['vrf']['id'], vrf.pk)
            self.assertEqual(response.data['description'], data['description'])

        # Try to create one more IP
        response = self.client.post(url, {}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_409_CONFLICT)
        self.assertIn('detail', response.data)

    def test_create_multiple_available_ips(self):
        """
        Test the creation of available IP addresses within a parent IP range.
        """
        iprange = IPRange.objects.create(
            start_address=IPNetwork('192.0.2.1/24'),
            end_address=IPNetwork('192.0.2.8/24')
        )
        url = reverse('ipam-api:iprange-available-ips', kwargs={'pk': iprange.pk})
        self.add_permissions('ipam.view_iprange', 'ipam.add_ipaddress')

        # Try to create nine IPs (only eight are available)
        data = [{'description': f'Test IP #{i}'} for i in range(1, 10)]  # 9 IPs
        response = self.client.post(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_409_CONFLICT)
        self.assertIn('detail', response.data)

        # Create all eight available IPs in a single request
        data = [{'description': f'Test IP #{i}'} for i in range(1, 9)]  # 8 IPs
        response = self.client.post(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_201_CREATED)
        self.assertEqual(len(response.data), 8)

    @tag('regression')
    def test_graphql_tenant_ip_ranges_parent_nested_skips_invalid(self):
        """
        Test the GraphQL API Tenant nested IP Range `parent` filter skips invalid input.
        """

        self.add_permissions('tenancy.view_tenant', 'ipam.view_iprange', 'ipam.view_vrf')

        tenant = Tenant.objects.create(name='Tenant 1', slug='tenant-1')
        vrf = VRF.objects.create(name='Test VRF 1', rd='64512:1')
        IPRange.objects.create(
            start_address=IPNetwork('10.30.0.1/24'), end_address=IPNetwork('10.30.0.255/24'), vrf=vrf, tenant=tenant
        )
        IPRange.objects.create(
            start_address=IPNetwork('10.31.0.1/24'), end_address=IPNetwork('10.31.0.255/24'), vrf=vrf, tenant=tenant
        )

        url = reverse('graphql')
        query = """{
            tenant_list(filters: {
                name: { exact: "Tenant 1" }
                ip_ranges: { parent: ["10.30.0.0/24", "bogus"] }
            }) { id }
        }"""
        response = self.client.post(url, data={'query': query}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = response.json()
        self.assertNotIn('errors', data)
        self.assertTrue(data['data']['tenant_list'])  # tenant returned
        # No exception occurred; invalid entries were ignored

    @tag('regression')
    def test_graphql_tenant_ip_ranges_contains_nested_skips_invalid(self):
        """
        Test the GraphQL API Tenant nested IP Range `contains` filter skips invalid input.
        """

        self.add_permissions('tenancy.view_tenant', 'ipam.view_iprange', 'ipam.view_vrf')

        tenant = Tenant.objects.create(name='Tenant 2', slug='tenant-2')
        vrf = VRF.objects.create(name='Test VRF 1', rd='64512:2')
        IPRange.objects.create(
            start_address=IPNetwork('10.40.0.1/24'), end_address=IPNetwork('10.40.0.255/24'), vrf=vrf, tenant=tenant
        )

        url = reverse('graphql')
        query = """{
            tenant_list(filters: {
                name: { exact: "Tenant 2" }
                ip_ranges: { contains: ["10.40.0.128/25", "###"] }
            }) { id }
        }"""
        response = self.client.post(url, data={'query': query}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = response.json()
        self.assertNotIn('errors', data)
        self.assertTrue(data['data']['tenant_list'])  # tenant returned
        # No exception occurred; invalid entries were ignored


class IPAddressTestCase(APIViewTestCases.APIViewTestCase):
    model = IPAddress
    brief_fields = ['address', 'description', 'display', 'family', 'id', 'url']
    create_data = [
        {
            'address': '192.168.0.4/24',
        },
        {
            'address': '192.168.0.5/24',
        },
        {
            'address': '192.168.0.6/24',
        },
    ]
    bulk_update_data = {
        'description': 'New description',
    }
    bulk_update_invalid_data = {
        'status': 'not-a-valid-status',
    }
    graphql_filter = {
        'address': {'lookup': 'i_exact', 'value': '192.168.0.1/24'},
    }

    @classmethod
    def setUpTestData(cls):

        ip_addresses = (
            IPAddress(address=IPNetwork('192.168.0.1/24')),
            IPAddress(address=IPNetwork('192.168.0.2/24')),
            IPAddress(address=IPNetwork('192.168.0.3/24')),
        )
        IPAddress.objects.bulk_create(ip_addresses)

    @tag('regression')
    def test_create_with_invalid_address(self):
        """
        POST of a malformed address value returns a 400 validation error.
        """
        self.add_permissions('ipam.add_ipaddress')
        url = reverse('ipam-api:ipaddress-list')

        response = self.client.post(url, {'address': 'invalid'}, format='json', **self.header)

        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data['address'][0], 'Invalid IP address format: invalid')

    def test_assign_object(self):
        """
        Test the creation of available IP addresses within a parent IP range.
        """
        site = Site.objects.create(name='Site 1')
        manufacturer = Manufacturer.objects.create(name='Manufacturer 1')
        device_type = DeviceType.objects.create(model='Device Type 1', manufacturer=manufacturer)
        role = DeviceRole.objects.create(name='Switch')
        device1 = Device.objects.create(
            name='Device 1',
            site=site,
            device_type=device_type,
            role=role,
            status='active'
        )
        interface1 = Interface.objects.create(name='Interface 1', device=device1, type='1000baset')
        interface2 = Interface.objects.create(name='Interface 2', device=device1, type='1000baset')
        device2 = Device.objects.create(
            name='Device 2',
            site=site,
            device_type=device_type,
            role=role,
            status='active'
        )
        interface3 = Interface.objects.create(name='Interface 3', device=device2, type='1000baset')

        ip_addresses = (
            IPAddress(address=IPNetwork('192.168.0.4/24'), assigned_object=interface1),
            IPAddress(address=IPNetwork('192.168.1.4/24')),
        )
        IPAddress.objects.bulk_create(ip_addresses)

        ip1 = ip_addresses[0]
        ip1.assigned_object = interface1
        device1.primary_ip4 = ip_addresses[0]
        device1.save()

        url = reverse('ipam-api:ipaddress-detail', kwargs={'pk': ip1.pk})
        self.add_permissions('ipam.change_ipaddress')

        # assign to same parent
        data = {
            'assigned_object_id': interface2.pk
        }
        response = self.client.patch(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)

        # assign to same different parent - should error
        data = {
            'assigned_object_id': interface3.pk
        }
        response = self.client.patch(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)

    @tag('regression')
    def test_graphql_device_primary_ip4_assigned_nested(self):
        """
        Test the GraphQL API Device nested IP Address `primary_ip4` filter.
        """

        self.add_permissions('dcim.view_device', 'dcim.view_interface', 'ipam.view_ipaddress')

        site = Site.objects.create(name='Site 1')
        manufacturer = Manufacturer.objects.create(name='Manufacturer 1')
        device_type = DeviceType.objects.create(model='Device Type 1', manufacturer=manufacturer)
        role = DeviceRole.objects.create(name='Switch')

        device1 = Device.objects.create(name='Device 1', site=site, device_type=device_type, role=role, status='active')
        interface1 = Interface.objects.create(name='Interface 1', device=device1, type='1000baset')
        ip1 = IPAddress.objects.create(address='10.0.0.1/24')
        ip1.assigned_object = interface1
        ip1.save()
        device1.primary_ip4 = ip1
        device1.save()

        device2 = Device.objects.create(name='Device 2', site=site, device_type=device_type, role=role, status='active')

        url = reverse('graphql')
        query = """{
            device_list(filters: { primary_ip4: { assigned: true } }) { id name }
        }"""
        response = self.client.post(url, data={'query': query}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = response.json()
        self.assertNotIn('errors', data)

        ids = {row['id'] for row in data['data']['device_list']}
        self.assertIn(str(device1.pk), ids)
        self.assertNotIn(str(device2.pk), ids)

    @tag('regression')
    def test_graphql_device_primary_ip4_parent_nested_skips_invalid(self):
        """
        Test the GraphQL API Device nested IP Address `parent` filter skips invalid input.
        """

        self.add_permissions('dcim.view_device', 'dcim.view_interface', 'ipam.view_ipaddress')

        site = Site.objects.create(name='Site 1')
        manufacturer = Manufacturer.objects.create(name='Manufacturer 1')
        device_type = DeviceType.objects.create(model='Device Type 1', manufacturer=manufacturer)
        role = DeviceRole.objects.create(name='Switch')

        device1 = Device.objects.create(name='Device 1', site=site, device_type=device_type, role=role, status='active')
        interface1 = Interface.objects.create(name='Interface 1', device=device1, type='1000baset')
        ip1 = IPAddress.objects.create(address='192.0.2.10/24')
        ip1.assigned_object = interface1
        ip1.save()
        device1.primary_ip4 = ip1
        device1.save()

        url = reverse('graphql')
        query = """{
            device_list(filters: { primary_ip4: { parent: ["192.0.2.0/24", "bad-cidr"] } }) { id }
        }"""
        response = self.client.post(url, data={'query': query}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = response.json()
        self.assertNotIn('errors', data)

        ids = {row['id'] for row in data['data']['device_list']}
        self.assertIn(str(device1.pk), ids)


class FHRPGroupTestCase(APIViewTestCases.APIViewTestCase):
    model = FHRPGroup
    brief_fields = ['description', 'display', 'group_id', 'id', 'protocol', 'url']
    bulk_update_data = {
        'protocol': FHRPGroupProtocolChoices.PROTOCOL_GLBP,
        'group_id': 200,
        'auth_type': FHRPGroupAuthTypeChoices.AUTHENTICATION_MD5,
        'auth_key': 'foobarbaz999',
        'name': 'foobar-999',
        'description': 'New description',
    }
    bulk_update_invalid_data = {
        'protocol': 'not-a-valid-protocol',
    }

    @classmethod
    def setUpTestData(cls):
        fhrp_groups = (
            FHRPGroup(
                protocol=FHRPGroupProtocolChoices.PROTOCOL_VRRP2,
                group_id=10,
                auth_type=FHRPGroupAuthTypeChoices.AUTHENTICATION_PLAINTEXT,
                auth_key='foobar123',
            ),
            FHRPGroup(
                protocol=FHRPGroupProtocolChoices.PROTOCOL_VRRP3,
                group_id=20,
                auth_type=FHRPGroupAuthTypeChoices.AUTHENTICATION_MD5,
                auth_key='foobar123',
            ),
            FHRPGroup(protocol=FHRPGroupProtocolChoices.PROTOCOL_HSRP, group_id=30),
        )
        FHRPGroup.objects.bulk_create(fhrp_groups)

        cls.create_data = [
            {
                'protocol': FHRPGroupProtocolChoices.PROTOCOL_VRRP2,
                'group_id': 110,
                'auth_type': FHRPGroupAuthTypeChoices.AUTHENTICATION_PLAINTEXT,
                'auth_key': 'foobar123',
            },
            {
                'protocol': FHRPGroupProtocolChoices.PROTOCOL_VRRP3,
                'group_id': 120,
                'auth_type': FHRPGroupAuthTypeChoices.AUTHENTICATION_MD5,
                'auth_key': 'barfoo456',
            },
            {
                'protocol': FHRPGroupProtocolChoices.PROTOCOL_GLBP,
                'group_id': 130,
            },
        ]


class FHRPGroupAssignmentTestCase(APIViewTestCases.APIViewTestCase):
    model = FHRPGroupAssignment
    brief_fields = ['display', 'group', 'id', 'interface_id', 'interface_type', 'priority', 'url']
    bulk_update_data = {
        'priority': 100,
    }
    bulk_update_invalid_data = {
        'group': 99999,
    }
    user_permissions = ('ipam.view_fhrpgroup', )

    @classmethod
    def setUpTestData(cls):

        device1 = create_test_device('device1')
        device2 = create_test_device('device2')
        device3 = create_test_device('device3')

        interfaces = (
            Interface(device=device1, name='eth0', type='other'),
            Interface(device=device1, name='eth1', type='other'),
            Interface(device=device1, name='eth2', type='other'),
            Interface(device=device2, name='eth0', type='other'),
            Interface(device=device2, name='eth1', type='other'),
            Interface(device=device2, name='eth2', type='other'),
            Interface(device=device3, name='eth0', type='other'),
            Interface(device=device3, name='eth1', type='other'),
            Interface(device=device3, name='eth2', type='other'),
        )
        Interface.objects.bulk_create(interfaces)

        ip_addresses = (
            IPAddress(address=IPNetwork('192.168.0.2/24'), assigned_object=interfaces[0]),
            IPAddress(address=IPNetwork('192.168.1.2/24'), assigned_object=interfaces[1]),
            IPAddress(address=IPNetwork('192.168.2.2/24'), assigned_object=interfaces[2]),
            IPAddress(address=IPNetwork('192.168.0.3/24'), assigned_object=interfaces[3]),
            IPAddress(address=IPNetwork('192.168.1.3/24'), assigned_object=interfaces[4]),
            IPAddress(address=IPNetwork('192.168.2.3/24'), assigned_object=interfaces[5]),
            IPAddress(address=IPNetwork('192.168.0.4/24'), assigned_object=interfaces[6]),
            IPAddress(address=IPNetwork('192.168.1.4/24'), assigned_object=interfaces[7]),
            IPAddress(address=IPNetwork('192.168.2.4/24'), assigned_object=interfaces[8]),
        )
        IPAddress.objects.bulk_create(ip_addresses)

        fhrp_groups = (
            FHRPGroup(protocol=FHRPGroupProtocolChoices.PROTOCOL_VRRP2, group_id=10),
            FHRPGroup(protocol=FHRPGroupProtocolChoices.PROTOCOL_VRRP2, group_id=20),
            FHRPGroup(protocol=FHRPGroupProtocolChoices.PROTOCOL_VRRP2, group_id=30),
        )
        FHRPGroup.objects.bulk_create(fhrp_groups)

        fhrp_group_assignments = (
            FHRPGroupAssignment(group=fhrp_groups[0], interface=interfaces[0], priority=10),
            FHRPGroupAssignment(group=fhrp_groups[1], interface=interfaces[1], priority=10),
            FHRPGroupAssignment(group=fhrp_groups[2], interface=interfaces[2], priority=10),
            FHRPGroupAssignment(group=fhrp_groups[0], interface=interfaces[3], priority=20),
            FHRPGroupAssignment(group=fhrp_groups[1], interface=interfaces[4], priority=20),
            FHRPGroupAssignment(group=fhrp_groups[2], interface=interfaces[5], priority=20),
        )
        FHRPGroupAssignment.objects.bulk_create(fhrp_group_assignments)

        cls.create_data = [
            {
                'group': fhrp_groups[0].pk,
                'interface_type': 'dcim.interface',
                'interface_id': interfaces[6].pk,
                'priority': 30,
            },
            {
                'group': fhrp_groups[1].pk,
                'interface_type': 'dcim.interface',
                'interface_id': interfaces[7].pk,
                'priority': 30,
            },
            {
                'group': fhrp_groups[2].pk,
                'interface_type': 'dcim.interface',
                'interface_id': interfaces[8].pk,
                'priority': 30,
            },
        ]


class VLANGroupTestCase(APIViewTestCases.APIViewTestCase):
    model = VLANGroup
    brief_fields = ['description', 'display', 'id', 'name', 'slug', 'url', 'vlan_count']
    create_data = [
        {
            'name': 'VLAN Group 4',
            'slug': 'vlan-group-4',
            'vid_ranges': [[1, 4094]]
        },
        {
            'name': 'VLAN Group 5',
            'slug': 'vlan-group-5',
            'vid_ranges': [[1, 4094]]
        },
        {
            'name': 'VLAN Group 6',
            'slug': 'vlan-group-6',
            'vid_ranges': [[1, 4094]]
        },
    ]
    bulk_update_data = {
        'description': 'New description',
    }
    bulk_update_invalid_data = {
        'owner': 99999,
    }

    @classmethod
    def setUpTestData(cls):

        vlan_groups = (
            VLANGroup(name='VLAN Group 1', slug='vlan-group-1'),
            VLANGroup(name='VLAN Group 2', slug='vlan-group-2'),
            VLANGroup(name='VLAN Group 3', slug='vlan-group-3'),
        )
        VLANGroup.objects.bulk_create(vlan_groups)

    def test_list_available_vlans(self):
        """
        Test retrieval of all available VLANs within a group.
        """
        MIN_VID = 100
        MAX_VID = 199

        self.add_permissions('ipam.view_vlangroup', 'ipam.view_vlan')
        vlangroup = VLANGroup.objects.create(
            name='VLAN Group X',
            slug='vlan-group-x',
            vid_ranges=string_to_ranges(f"{MIN_VID}-{MAX_VID}")
        )

        # Create a set of VLANs within the group
        vlans = (
            VLAN(vid=10, name='VLAN 10', group=vlangroup),
            VLAN(vid=20, name='VLAN 20', group=vlangroup),
            VLAN(vid=30, name='VLAN 30', group=vlangroup),
        )
        VLAN.objects.bulk_create(vlans)

        # Retrieve all available VLANs
        url = reverse('ipam-api:vlangroup-available-vlans', kwargs={'pk': vlangroup.pk})
        response = self.client.get(f'{url}?limit=0', **self.header)
        self.assertEqual(len(response.data), MAX_VID - MIN_VID + 1)
        available_vlans = {vlan['vid'] for vlan in response.data}
        for vlan in vlans:
            self.assertNotIn(vlan.vid, available_vlans)

        # Retrieve a maximum number of available VLANs
        url = reverse('ipam-api:vlangroup-available-vlans', kwargs={'pk': vlangroup.pk})
        response = self.client.get(f'{url}?limit=10', **self.header)
        self.assertEqual(len(response.data), 10)

    def test_list_available_vlans_reuse_group_serializer(self):
        """Available VLANs share one nested VLAN group serializer per request."""
        self.add_permissions('ipam.view_vlangroup', 'ipam.view_vlan')
        vlangroup = VLANGroup.objects.create(
            name='VLAN Group X', slug='vlan-group-x', vid_ranges=string_to_ranges('100-199')
        )
        url = reverse('ipam-api:vlangroup-available-vlans', kwargs={'pk': vlangroup.pk})

        def get(limit, host):
            with patch.object(
                VLANGroupSerializer, '__init__', autospec=True, side_effect=VLANGroupSerializer.__init__
            ) as init:
                response = self.client.get(url, {'limit': limit}, HTTP_HOST=host, **self.header)
            self.assertHttpStatus(response, status.HTTP_200_OK)
            return init.call_count, response.data

        one, _ = get(1, 'a.example.com')
        ten, vlans = get(10, 'b.example.com')
        self.assertEqual(one, ten)
        self.assertEqual([vlan['vid'] for vlan in vlans], list(range(100, 110)))
        for vlan in vlans:
            self.assertEqual(vlan['group']['id'], vlangroup.pk)
            self.assertTrue(vlan['group']['url'].startswith('http://b.example.com/'))
            self.assertNotIn('custom_fields', vlan['group'])

    def test_create_single_available_vlan(self):
        """
        Test the creation of a single available VLAN.
        """
        self.add_permissions('ipam.view_vlangroup', 'ipam.view_vlan', 'ipam.add_vlan')
        vlangroup = VLANGroup.objects.first()
        VLAN.objects.create(vid=1, name='VLAN 1', group=vlangroup)

        data = {
            "name": "First VLAN",
        }
        url = reverse('ipam-api:vlangroup-available-vlans', kwargs={'pk': vlangroup.pk})
        response = self.client.post(url, data, format='json', **self.header)

        self.assertHttpStatus(response, status.HTTP_201_CREATED)
        self.assertEqual(response.data['name'], data['name'])
        self.assertEqual(response.data['group']['id'], vlangroup.pk)
        self.assertEqual(response.data['vid'], 2)

    def test_create_multiple_available_vlans(self):
        """
        Test the creation of multiple available VLANs.
        """
        self.add_permissions('ipam.view_vlangroup', 'ipam.view_vlan', 'ipam.add_vlan')
        vlangroup = VLANGroup.objects.first()

        vlans = (
            VLAN(vid=1, name='VLAN 1', group=vlangroup),
            VLAN(vid=3, name='VLAN 3', group=vlangroup),
            VLAN(vid=5, name='VLAN 5', group=vlangroup),
        )
        VLAN.objects.bulk_create(vlans)

        data = (
            {"name": "First VLAN"},
            {"name": "Second VLAN"},
            {"name": "Third VLAN"},
        )
        url = reverse('ipam-api:vlangroup-available-vlans', kwargs={'pk': vlangroup.pk})
        response = self.client.post(url, data, format='json', **self.header)

        self.assertHttpStatus(response, status.HTTP_201_CREATED)
        self.assertEqual(len(response.data), 3)
        self.assertEqual(response.data[0]['name'], data[0]['name'])
        self.assertEqual(response.data[0]['group']['id'], vlangroup.pk)
        self.assertEqual(response.data[0]['vid'], 2)
        self.assertEqual(response.data[1]['name'], data[1]['name'])
        self.assertEqual(response.data[1]['group']['id'], vlangroup.pk)
        self.assertEqual(response.data[1]['vid'], 4)
        self.assertEqual(response.data[2]['name'], data[2]['name'])
        self.assertEqual(response.data[2]['group']['id'], vlangroup.pk)
        self.assertEqual(response.data[2]['vid'], 6)


class VLANTestCase(APIViewTestCases.APIViewTestCase):
    model = VLAN
    brief_fields = ['description', 'display', 'id', 'name', 'url', 'vid']
    bulk_update_data = {
        'description': 'New description',
    }
    bulk_update_invalid_data = {
        'status': 'not-a-valid-status',
    }

    @classmethod
    def setUpTestData(cls):

        vlan_groups = (
            VLANGroup(name='VLAN Group 1', slug='vlan-group-1'),
            VLANGroup(name='VLAN Group 2', slug='vlan-group-2'),
        )
        VLANGroup.objects.bulk_create(vlan_groups)

        vlans = (
            VLAN(name='VLAN 1', vid=1, group=vlan_groups[0]),
            VLAN(name='VLAN 2', vid=2, group=vlan_groups[0]),
            VLAN(name='VLAN 3', vid=3, group=vlan_groups[0]),
            VLAN(name='SVLAN 1', vid=1001, qinq_role=VLANQinQRoleChoices.ROLE_SERVICE),
        )
        VLAN.objects.bulk_create(vlans)

        cls.create_data = [
            {
                'vid': 4,
                'name': 'VLAN 4',
                'group': vlan_groups[1].pk,
            },
            {
                'vid': 5,
                'name': 'VLAN 5',
                'group': vlan_groups[1].pk,
            },
            {
                'vid': 6,
                'name': 'VLAN 6',
                'group': vlan_groups[1].pk,
            },
            {
                'vid': 2001,
                'name': 'CVLAN 1',
                'qinq_role': VLANQinQRoleChoices.ROLE_CUSTOMER,
                'qinq_svlan': vlans[3].pk,
            },
        ]

    def test_delete_vlan_with_prefix(self):
        """
        Attempt and fail to delete a VLAN with a Prefix assigned to it.
        """
        vlan = VLAN.objects.first()
        Prefix.objects.create(prefix=IPNetwork('192.0.2.0/24'), vlan=vlan)

        self.add_permissions('ipam.delete_vlan')
        url = reverse('ipam-api:vlan-detail', kwargs={'pk': vlan.pk})
        with disable_logging(level=logging.WARNING):
            response = self.client.delete(url, **self.header)

        self.assertHttpStatus(response, status.HTTP_409_CONFLICT)

        content = json.loads(response.content.decode('utf-8'))
        self.assertIn('detail', content)
        self.assertTrue(content['detail'].startswith('Unable to delete object.'))


class VLANTranslationPolicyTestCase(APIViewTestCases.APIViewTestCase):
    model = VLANTranslationPolicy
    brief_fields = ['description', 'display', 'id', 'name', 'url',]
    bulk_update_data = {
        'description': 'New description',
    }
    bulk_update_invalid_data = {
        'owner': 99999,
    }

    @classmethod
    def setUpTestData(cls):

        vlan_translation_policies = (
            VLANTranslationPolicy(
                name='Policy 1',
                description='foobar1',
            ),
            VLANTranslationPolicy(
                name='Policy 2',
                description='foobar2',
            ),
            VLANTranslationPolicy(
                name='Policy 3',
                description='foobar3',
            ),
        )
        VLANTranslationPolicy.objects.bulk_create(vlan_translation_policies)

        cls.create_data = [
            {
                'name': 'Policy 4',
                'description': 'foobar4',
            },
            {
                'name': 'Policy 5',
                'description': 'foobar5',
            },
            {
                'name': 'Policy 6',
                'description': 'foobar6',
            },
        ]

    def test_standard_fields_in_representation(self):
        """The standard URL, tag, custom-field and change-tracking names appear in the representation."""
        policy = VLANTranslationPolicy.objects.first()
        self.add_permissions('ipam.view_vlantranslationpolicy')

        response = self.client.get(self._get_detail_url(policy), **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        expected = {'display_url', 'tags', 'custom_fields', 'created', 'last_updated'}
        self.assertEqual(expected - set(response.data), set())

    def test_nested_rules_are_brief(self):
        """Rules nested in a policy representation carry only the rule serializer's brief fields."""
        policy = VLANTranslationPolicy.objects.first()
        VLANTranslationRule.objects.create(policy=policy, local_vid=100, remote_vid=200)
        self.add_permissions('ipam.view_vlantranslationpolicy')

        response = self.client.get(self._get_detail_url(policy), **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(sorted(response.data['rules'][0]), VLANTranslationRuleTestCase.brief_fields)

    def test_update_tags(self):
        """Tags supplied on update are assigned and rendered in the response."""
        policy = VLANTranslationPolicy.objects.first()
        create_tags('Alpha')
        self.add_permissions('ipam.change_vlantranslationpolicy', 'extras.view_tag')

        data = {'tags': [{'slug': 'alpha'}]}
        response = self.client.patch(self._get_detail_url(policy), data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertIn('tags', response.data)
        self.assertEqual([tag['slug'] for tag in response.data['tags']], ['alpha'])
        self.assertEqual(list(policy.tags.values_list('slug', flat=True)), ['alpha'])


class VLANTranslationRuleTestCase(APIViewTestCases.APIViewTestCase):
    model = VLANTranslationRule
    brief_fields = ['description', 'display', 'id', 'local_vid', 'policy', 'remote_vid', 'url']

    @classmethod
    def setUpTestData(cls):

        vlan_translation_policies = (
            VLANTranslationPolicy(
                name='Policy 1',
                description='foobar1',
            ),
            VLANTranslationPolicy(
                name='Policy 2',
                description='foobar2',
            ),
            VLANTranslationPolicy(
                name='Policy 3',
                description='foobar2',
            ),
        )
        VLANTranslationPolicy.objects.bulk_create(vlan_translation_policies)

        vlan_translation_rules = (
            VLANTranslationRule(
                policy=vlan_translation_policies[0],
                local_vid=100,
                remote_vid=200,
                description='foo',
            ),
            VLANTranslationRule(
                policy=vlan_translation_policies[0],
                local_vid=101,
                remote_vid=201,
                description='bar',
            ),
            VLANTranslationRule(
                policy=vlan_translation_policies[1],
                local_vid=102,
                remote_vid=202,
                description='baz',
            ),
        )
        VLANTranslationRule.objects.bulk_create(vlan_translation_rules)

        cls.create_data = [
            {
                'policy': vlan_translation_policies[0].pk,
                'local_vid': 300,
                'remote_vid': 400,
            },
            {
                'policy': vlan_translation_policies[0].pk,
                'local_vid': 301,
                'remote_vid': 401,
            },
            {
                'policy': vlan_translation_policies[1].pk,
                'local_vid': 302,
                'remote_vid': 402,
            },
        ]

        cls.bulk_update_data = {
            'policy': vlan_translation_policies[2].pk,
            'description': 'New description',
        }
        cls.bulk_update_invalid_data = {
            'policy': 99999,
        }

    def test_standard_fields_in_representation(self):
        """The standard URL, tag, custom-field and change-tracking names appear in the representation."""
        rule = VLANTranslationRule.objects.first()
        self.add_permissions('ipam.view_vlantranslationrule')

        response = self.client.get(self._get_detail_url(rule), **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        expected = {'display_url', 'tags', 'custom_fields', 'created', 'last_updated'}
        self.assertEqual(expected - set(response.data), set())

    def test_update_tags(self):
        """Tags supplied on update are assigned and rendered in the response."""
        rule = VLANTranslationRule.objects.first()
        create_tags('Alpha')
        self.add_permissions('ipam.change_vlantranslationrule', 'extras.view_tag')

        data = {'tags': [{'slug': 'alpha'}]}
        response = self.client.patch(self._get_detail_url(rule), data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertIn('tags', response.data)
        self.assertEqual([tag['slug'] for tag in response.data['tags']], ['alpha'])
        self.assertEqual(list(rule.tags.values_list('slug', flat=True)), ['alpha'])


class ServiceTemplateTestCase(APIViewTestCases.APIViewTestCase):
    model = ServiceTemplate
    brief_fields = ['description', 'display', 'id', 'name', 'port_mappings', 'url']
    bulk_update_data = {
        'description': 'New description',
    }
    bulk_update_invalid_data = {
        'owner': 99999,
    }
    graphql_base_name = 'service_template'

    @classmethod
    def setUpTestData(cls):
        ServiceTemplate.objects.bulk_create([
            ServiceTemplate(name='Service Template 1', port_mappings=['tcp/1', 'tcp/2']),
            ServiceTemplate(name='Service Template 2', port_mappings=['tcp/3', 'tcp/4']),
            ServiceTemplate(name='Service Template 3', port_mappings=['tcp/5', 'tcp/6']),
        ])

        cls.create_data = [
            {
                'name': 'Service Template 4',
                'port_mappings': ['tcp/7', 'tcp/8'],
            },
            {
                'name': 'Service Template 5',
                'port_mappings': ['tcp/53', 'udp/53'],
            },
            {
                'name': 'Service Template 6',
                'port_mappings': ['tcp/11', 'tcp/12'],
            },
        ]

    def test_graphql_port_mappings(self):
        """port_mappings is exposed over GraphQL as a flat list of protocol/port strings."""
        self.add_permissions('ipam.view_servicetemplate')
        template = ServiceTemplate.objects.create(name='GQL Mappings', port_mappings=['tcp/80', 'udp/53'])
        url = reverse('graphql')
        query = f'{{ service_template(id: {template.pk}) {{ port_mappings }} }}'
        response = self.client.post(url, data={'query': query}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = json.loads(response.content)
        self.assertNotIn('errors', data)
        self.assertEqual(data['data']['service_template']['port_mappings'], ['tcp/80', 'udp/53'])

    def test_graphql_protocol_and_port_filter(self):
        """Combined protocol+port filtering works for ServiceTemplate over GraphQL."""
        self.add_permissions('ipam.view_servicetemplate')
        url = reverse('graphql')
        query = '{ service_template_list(filters: {protocol: [TCP], port: [1]}) { name } }'
        response = self.client.post(url, data={'query': query}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = json.loads(response.content)
        self.assertNotIn('errors', data)
        # Only Service Template 1 exposes tcp/1.
        self.assertEqual([t['name'] for t in data['data']['service_template_list']], ['Service Template 1'])

    def test_graphql_port_only_filter(self):
        """A port-only GraphQL filter (no protocol) works for ServiceTemplate."""
        self.add_permissions('ipam.view_servicetemplate')
        url = reverse('graphql')
        query = '{ service_template_list(filters: {port: [3]}) { name } }'
        response = self.client.post(url, data={'query': query}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = json.loads(response.content)
        self.assertNotIn('errors', data)
        # Only Service Template 2 exposes port 3 (tcp/3).
        self.assertEqual([t['name'] for t in data['data']['service_template_list']], ['Service Template 2'])

    def test_graphql_port_mappings_filter(self):
        """The whole-mapping GraphQL filter matches an exact protocol/port pair for ServiceTemplate."""
        self.add_permissions('ipam.view_servicetemplate')
        url = reverse('graphql')
        query = '{ service_template_list(filters: {port_mappings: ["tcp/3"]}) { name } }'
        response = self.client.post(url, data={'query': query}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = json.loads(response.content)
        self.assertNotIn('errors', data)
        self.assertEqual([t['name'] for t in data['data']['service_template_list']], ['Service Template 2'])

        # udp/3 does not exist, though tcp/3 does
        query = '{ service_template_list(filters: {port_mappings: ["udp/3"]}) { name } }'
        response = self.client.post(url, data={'query': query}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = json.loads(response.content)
        self.assertNotIn('errors', data)
        self.assertEqual(data['data']['service_template_list'], [])

    def test_graphql_port_range_lookups(self):
        """The port range lookups are available on ServiceTemplate too, and stay correlated."""
        self.add_permissions('ipam.view_servicetemplate')
        url = reverse('graphql')

        # Templates 1-3 expose tcp/1-2, tcp/3-4 and tcp/5-6 respectively
        query = '{ service_template_list(filters: {port__gte: [3], port__lte: [4]}) { name } }'
        response = self.client.post(url, data={'query': query}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = json.loads(response.content)
        self.assertNotIn('errors', data)
        self.assertEqual([t['name'] for t in data['data']['service_template_list']], ['Service Template 2'])

        # A protocol which no template exposes narrows the same range to nothing
        query = '{ service_template_list(filters: {protocol: [UDP], port__gte: [3], port__lte: [4]}) { name } }'
        response = self.client.post(url, data={'query': query}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = json.loads(response.content)
        self.assertNotIn('errors', data)
        self.assertEqual(data['data']['service_template_list'], [])

    def test_create_duplicate_mapping_rejected(self):
        """A duplicate protocol/port entry is rejected with a clean 400 (not a 500)."""
        self.add_permissions('ipam.add_servicetemplate')
        data = {'name': 'Duplicate', 'port_mappings': ['tcp/80', 'tcp/80']}
        response = self.client.post(self._get_list_url(), data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)

    def test_create_port_out_of_range_rejected(self):
        """Ports outside SERVICE_PORT_MIN..SERVICE_PORT_MAX are rejected with a 400."""
        self.add_permissions('ipam.add_servicetemplate')
        data = {'name': 'OutOfRange', 'port_mappings': ['tcp/70000']}
        response = self.client.post(self._get_list_url(), data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)

    def test_create_without_port_mappings_rejected(self):
        """A service (template) must define at least one port mapping (400, not a portless object)."""
        self.add_permissions('ipam.add_servicetemplate')
        data = {'name': 'Portless', 'port_mappings': []}
        response = self.client.post(self._get_list_url(), data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)

    def test_create_normalizes_port_mappings(self):
        """Input is normalized (e.g. leading zeros stripped) into the model's canonical form."""
        self.add_permissions('ipam.add_servicetemplate')
        data = {'name': 'Normalized', 'port_mappings': ['tcp/443', 'tcp/080']}
        response = self.client.post(self._get_list_url(), data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_201_CREATED)
        template = ServiceTemplate.objects.get(name='Normalized')
        self.assertEqual(template.port_mappings, ['tcp/443', 'tcp/80'])

    def test_port_mappings_read(self):
        """port_mappings reads back as the stored flat list of protocol/port strings."""
        self.add_permissions('ipam.view_servicetemplate')
        template = ServiceTemplate.objects.create(name='Mappings', port_mappings=['tcp/443', 'tcp/80', 'udp/53'])
        response = self.client.get(self._get_detail_url(template), **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(response.data['port_mappings'], ['tcp/443', 'tcp/80', 'udp/53'])

    def test_legacy_read_single_protocol(self):
        """A single-protocol service reports the deprecated protocol/ports fields for compatibility."""
        self.add_permissions('ipam.view_servicetemplate')
        template = ServiceTemplate.objects.create(name='Legacy Single', port_mappings=['tcp/80', 'tcp/443'])
        response = self.client.get(self._get_detail_url(template), **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        # The legacy protocol field keeps the standard choice-field {value, label} read shape.
        self.assertEqual(response.data['protocol'], {'value': 'tcp', 'label': 'TCP'})
        self.assertEqual(response.data['ports'], [80, 443])
        self.assertEqual(response.data['port_mappings'], ['tcp/80', 'tcp/443'])

    def test_legacy_read_multiple_protocols_null(self):
        """A multi-protocol service can't be expressed in the old format, so protocol/ports are null."""
        self.add_permissions('ipam.view_servicetemplate')
        template = ServiceTemplate.objects.create(name='Legacy Multi', port_mappings=['tcp/53', 'udp/53'])
        response = self.client.get(self._get_detail_url(template), **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertIsNone(response.data['protocol'])
        self.assertIsNone(response.data['ports'])
        self.assertEqual(response.data['port_mappings'], ['tcp/53', 'udp/53'])

    def test_legacy_read_empty_distinct_from_multiple(self):
        """An empty service is distinguishable from a multi-protocol one: ports=[] vs ports=null."""
        self.add_permissions('ipam.view_servicetemplate')
        # A mapping-less template is normally prevented by validation, but can exist via migrated data;
        # objects.create() bypasses full_clean() so we can exercise the read path here.
        template = ServiceTemplate.objects.create(name='Legacy Empty', port_mappings=[])
        response = self.client.get(self._get_detail_url(template), **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertIsNone(response.data['protocol'])
        self.assertEqual(response.data['ports'], [])
        self.assertEqual(response.data['port_mappings'], [])

    def test_create_via_legacy_format(self):
        """The deprecated protocol/ports format is accepted on write and translated to port_mappings."""
        self.add_permissions('ipam.add_servicetemplate')
        data = {'name': 'Legacy Create', 'protocol': 'tcp', 'ports': [80, 443]}
        response = self.client.post(self._get_list_url(), data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_201_CREATED)
        template = ServiceTemplate.objects.get(name='Legacy Create')
        self.assertEqual(template.port_mappings, ['tcp/80', 'tcp/443'])

    def test_legacy_empty_ports_reports_at_least_one(self):
        """
        A legacy write with an explicitly-empty ports list (allowed by the old API) is rejected with the
        at-least-one-mapping message keyed to ports, not the misleading "both are required" error.
        """
        self.add_permissions('ipam.add_servicetemplate')
        data = {'name': 'Legacy Empty', 'protocol': 'tcp', 'ports': []}
        response = self.client.post(self._get_list_url(), data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertIn('ports', response.data)

    def test_create_port_mappings_case_insensitive(self):
        """port_mappings accepts protocols in any case (e.g. 'TCP/80') and stores the canonical value."""
        self.add_permissions('ipam.add_servicetemplate')
        data = {'name': 'Case Insensitive', 'port_mappings': ['TCP/80', 'UDP/53']}
        response = self.client.post(self._get_list_url(), data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_201_CREATED)
        template = ServiceTemplate.objects.get(name='Case Insensitive')
        self.assertEqual(template.port_mappings, ['tcp/80', 'udp/53'])

    def test_both_formats_rejected(self):
        """Supplying both port_mappings and the legacy protocol/ports is ambiguous and must 400."""
        self.add_permissions('ipam.add_servicetemplate')
        # port_mappings is a well-formed flat list so it passes field-level parsing and actually reaches
        # the validate() mutual-exclusion guard (rather than 400ing on a malformed value first).
        data = {
            'name': 'Both Formats',
            'port_mappings': ['udp/53'],
            'protocol': 'tcp',
            'ports': [80],
        }
        response = self.client.post(self._get_list_url(), data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(ServiceTemplate.objects.filter(name='Both Formats').exists())

    def test_create_legacy_port_out_of_range_rejected(self):
        """A legacy ports value outside the permitted range is rejected with a 400 (not a 500)."""
        self.add_permissions('ipam.add_servicetemplate')
        data = {'name': 'Legacy OOR', 'protocol': 'tcp', 'ports': [70000]}
        response = self.client.post(self._get_list_url(), data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)

    def test_create_legacy_protocol_without_ports_rejected(self):
        """One half of the legacy pair is ambiguous and must 400, not silently drop the input."""
        self.add_permissions('ipam.add_servicetemplate')
        data = {'name': 'Legacy Half', 'protocol': 'tcp'}
        response = self.client.post(self._get_list_url(), data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)

    def test_update_legacy_ports_only(self):
        """A partial update supplying only legacy 'ports' keeps the existing single protocol."""
        self.add_permissions('ipam.change_servicetemplate')
        template = ServiceTemplate.objects.create(name='Legacy Patch', port_mappings=['tcp/80'])
        response = self.client.patch(
            self._get_detail_url(template), {'ports': [8080]}, format='json', **self.header
        )
        self.assertHttpStatus(response, status.HTTP_200_OK)
        template.refresh_from_db()
        self.assertEqual(template.port_mappings, ['tcp/8080'])

    def test_update_legacy_protocol_only(self):
        """A partial update supplying only legacy 'protocol' keeps the existing ports."""
        self.add_permissions('ipam.change_servicetemplate')
        template = ServiceTemplate.objects.create(name='Legacy Patch', port_mappings=['tcp/80', 'tcp/443'])
        response = self.client.patch(
            self._get_detail_url(template), {'protocol': 'udp'}, format='json', **self.header
        )
        self.assertHttpStatus(response, status.HTTP_200_OK)
        template.refresh_from_db()
        self.assertEqual(template.port_mappings, ['udp/80', 'udp/443'])

    def test_update_legacy_single_field_multiprotocol_rejected(self):
        """A single legacy field can't patch a multi-protocol service (no single-protocol form)."""
        self.add_permissions('ipam.change_servicetemplate')
        template = ServiceTemplate.objects.create(name='Legacy Patch', port_mappings=['tcp/80', 'udp/53'])
        response = self.client.patch(
            self._get_detail_url(template), {'ports': [8080]}, format='json', **self.header
        )
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        template.refresh_from_db()
        self.assertEqual(template.port_mappings, ['tcp/80', 'udp/53'])

    def test_read_malformed_port_mapping_degrades(self):
        """A malformed stored mapping (validation bypassed) must degrade on API read, not raise a 500."""
        self.add_permissions('ipam.view_servicetemplate')
        # objects.create bypasses full_clean, simulating a raw-DB/plugin write of a non-numeric port
        template = ServiceTemplate.objects.create(name='Malformed', port_mappings=['tcp/80', 'tcp/abc'])
        response = self.client.get(self._get_detail_url(template), **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        # port_mappings echoes the stored values verbatim (no reformatting). The legacy view can't
        # faithfully represent a mapping that fails integer coercion, so rather than silently returning
        # a subset it reports ports=null — the same "not representable" signal used for multi-protocol.
        self.assertEqual(response.data['port_mappings'], ['tcp/80', 'tcp/abc'])
        self.assertIsNone(response.data['ports'])
        self.assertIsNone(response.data['protocol'])


class ServiceTestCase(APIViewTestCases.APIViewTestCase):
    model = Service
    brief_fields = ['description', 'display', 'id', 'name', 'port_mappings', 'url']
    bulk_update_data = {
        'description': 'New description',
    }
    bulk_update_invalid_data = {
        'owner': 99999,
    }
    graphql_base_name = 'service'

    @classmethod
    def setUpTestData(cls):
        site = Site.objects.create(name='Site 1', slug='site-1')
        manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1')
        devicetype = DeviceType.objects.create(manufacturer=manufacturer, model='Device Type 1')
        role = DeviceRole.objects.create(name='Device Role 1', slug='device-role-1')

        devices = (
            Device(name='Device 1', site=site, device_type=devicetype, role=role),
            Device(name='Device 2', site=site, device_type=devicetype, role=role),
        )
        Device.objects.bulk_create(devices)

        Service.objects.bulk_create([
            Service(parent=devices[0], name='Service 1', port_mappings=['tcp/1']),
            Service(parent=devices[0], name='Service 2', port_mappings=['tcp/2']),
            Service(parent=devices[0], name='Service 3', port_mappings=['tcp/3']),
        ])

        cls.create_data = [
            {
                'parent_object_id': devices[1].pk,
                'parent_object_type': 'dcim.device',
                'name': 'Service 4',
                'port_mappings': ['tcp/4'],
            },
            {
                'parent_object_id': devices[1].pk,
                'parent_object_type': 'dcim.device',
                'name': 'dns',
                'port_mappings': ['tcp/53', 'udp/53'],
            },
            {
                'parent_object_id': devices[1].pk,
                'parent_object_type': 'dcim.device',
                'name': 'Service 6',
                'port_mappings': ['tcp/6'],
            },
        ]

    def test_graphql_protocol_and_port_filter(self):
        """Combined protocol + port filtering works over GraphQL (port mappings live in an array)."""
        self.add_permissions('ipam.view_service')
        url = reverse('graphql')
        query = '{ service_list(filters: {protocol: [TCP], port: [1]}) { id name } }'
        response = self.client.post(url, data={'query': query}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = json.loads(response.content)
        self.assertNotIn('errors', data)
        self.assertEqual(len(data['data']['service_list']), 1)
        self.assertEqual(data['data']['service_list'][0]['name'], 'Service 1')

    def test_graphql_protocol_and_port_filter_multiprotocol(self):
        """
        A combined protocol+port filter must match a single mapping, not protocol and port matched
        independently across different mappings on the same object (GraphQL parity with the FilterSet).
        """
        self.add_permissions('ipam.view_service')
        device = Device.objects.first()
        Service.objects.create(parent=device, name='dns-multi', port_mappings=['tcp/8080', 'udp/53'])
        url = reverse('graphql')

        # tcp/8080 exists on the service -> matches
        query = '{ service_list(filters: {protocol: [TCP], port: [8080]}) { name } }'
        response = self.client.post(url, data={'query': query}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = json.loads(response.content)
        self.assertNotIn('errors', data)
        self.assertEqual([s['name'] for s in data['data']['service_list']], ['dns-multi'])

        # udp/8080 does not exist, even though the service has udp (on 53) and 8080 (on tcp)
        query = '{ service_list(filters: {protocol: [UDP], port: [8080]}) { name } }'
        response = self.client.post(url, data={'query': query}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = json.loads(response.content)
        self.assertNotIn('errors', data)
        self.assertEqual(data['data']['service_list'], [])

    def test_graphql_port_mappings(self):
        """port_mappings is exposed over GraphQL as a flat list of protocol/port strings."""
        self.add_permissions('ipam.view_service')
        device = Device.objects.first()
        service = Service.objects.create(parent=device, name='GQL Mappings', port_mappings=['tcp/80', 'udp/53'])
        url = reverse('graphql')
        query = f'{{ service(id: {service.pk}) {{ port_mappings }} }}'
        response = self.client.post(url, data={'query': query}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = json.loads(response.content)
        self.assertNotIn('errors', data)
        self.assertEqual(data['data']['service']['port_mappings'], ['tcp/80', 'udp/53'])

    def test_graphql_port_only_filter(self):
        """A port-only GraphQL filter (no protocol) matches the port across any protocol."""
        self.add_permissions('ipam.view_service')
        device = Device.objects.first()
        Service.objects.create(parent=device, name='udp-on-1', port_mappings=['udp/1'])
        url = reverse('graphql')
        query = '{ service_list(filters: {port: [1]}) { name } }'
        response = self.client.post(url, data={'query': query}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = json.loads(response.content)
        self.assertNotIn('errors', data)
        # Service 1 (tcp/1) and the new udp-on-1 both expose port 1, on different protocols.
        self.assertEqual({s['name'] for s in data['data']['service_list']}, {'Service 1', 'udp-on-1'})

    def test_graphql_port_mappings_filter(self):
        """The whole-mapping GraphQL filter matches an exact protocol/port pair, OR'd across values."""
        self.add_permissions('ipam.view_service')
        device = Device.objects.first()
        Service.objects.create(parent=device, name='udp-on-1', port_mappings=['udp/1'])
        url = reverse('graphql')

        # tcp/1 must not match the udp-only service, even though both expose port 1
        query = '{ service_list(filters: {port_mappings: ["tcp/1"]}) { name } }'
        response = self.client.post(url, data={'query': query}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = json.loads(response.content)
        self.assertNotIn('errors', data)
        self.assertEqual([s['name'] for s in data['data']['service_list']], ['Service 1'])

        # Multiple values are OR'd, and input is normalized ('UDP/001' -> 'udp/1')
        query = '{ service_list(filters: {port_mappings: ["tcp/1", "UDP/001"]}) { name } }'
        response = self.client.post(url, data={'query': query}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = json.loads(response.content)
        self.assertNotIn('errors', data)
        self.assertEqual({s['name'] for s in data['data']['service_list']}, {'Service 1', 'udp-on-1'})

    def test_graphql_protocol_only_filter(self):
        """A protocol-only GraphQL filter matches services exposing that protocol on any port."""
        self.add_permissions('ipam.view_service')
        device = Device.objects.first()
        Service.objects.create(parent=device, name='udp-svc', port_mappings=['udp/9'])
        url = reverse('graphql')
        query = '{ service_list(filters: {protocol: [UDP]}) { name } }'
        response = self.client.post(url, data={'query': query}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = json.loads(response.content)
        self.assertNotIn('errors', data)
        # Only the udp service matches; the seeded Service 1-3 are all tcp.
        self.assertEqual([s['name'] for s in data['data']['service_list']], ['udp-svc'])

    def test_graphql_port_range_lookups(self):
        """The port__gt/gte/lt/lte GraphQL lookups mirror their identically-named REST counterparts."""
        self.add_permissions('ipam.view_service')
        url = reverse('graphql')

        # Seeded services expose tcp/1, tcp/2 and tcp/3 respectively
        for filters, expected in (
            ('{port__gt: [2]}', {'Service 3'}),
            ('{port__gte: [2]}', {'Service 2', 'Service 3'}),
            ('{port__lt: [2]}', {'Service 1'}),
            ('{port__lte: [2]}', {'Service 1', 'Service 2'}),
        ):
            query = f'{{ service_list(filters: {filters}) {{ name }} }}'
            response = self.client.post(url, data={'query': query}, format='json', **self.header)
            self.assertHttpStatus(response, status.HTTP_200_OK)
            data = json.loads(response.content)
            self.assertNotIn('errors', data)
            self.assertEqual({s['name'] for s in data['data']['service_list']}, expected, msg=filters)

    def test_graphql_port_range_bounds_correlated(self):
        """
        Combined range bounds must be satisfied by a *single* mapping, so a service straddling the range
        without any port inside it does not match (GraphQL parity with the FilterSet).
        """
        self.add_permissions('ipam.view_service')
        device = Device.objects.first()
        Service.objects.create(parent=device, name='straddles', port_mappings=['tcp/500', 'tcp/5000'])
        Service.objects.create(parent=device, name='inside', port_mappings=['tcp/1500'])
        url = reverse('graphql')

        query = '{ service_list(filters: {port__gte: [1000], port__lte: [2000]}) { name } }'
        response = self.client.post(url, data={'query': query}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = json.loads(response.content)
        self.assertNotIn('errors', data)
        self.assertEqual([s['name'] for s in data['data']['service_list']], ['inside'])

    def test_graphql_protocol_and_port_range_correlated(self):
        """A protocol combined with a range lookup must also be satisfied by a single mapping."""
        self.add_permissions('ipam.view_service')
        device = Device.objects.first()
        Service.objects.create(parent=device, name='mixed', port_mappings=['tcp/80', 'udp/9999'])
        Service.objects.create(parent=device, name='tcp-high', port_mappings=['tcp/9999'])
        url = reverse('graphql')

        # 'mixed' has a tcp mapping and a mapping above 1000, but no tcp mapping above 1000
        query = '{ service_list(filters: {protocol: [TCP], port__gt: [1000]}) { name } }'
        response = self.client.post(url, data={'query': query}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = json.loads(response.content)
        self.assertNotIn('errors', data)
        self.assertEqual([s['name'] for s in data['data']['service_list']], ['tcp-high'])

    def test_update_full_body_roundtrip(self):
        """
        A full-object round-trip (GET then PUT of the same body, including the legacy protocol/ports the
        read emitted alongside port_mappings) succeeds; only a genuine conflict is rejected.
        """
        self.add_permissions('ipam.view_service', 'ipam.change_service')
        service = Service.objects.get(name='Service 1')  # tcp/1
        read = self.client.get(self._get_detail_url(service), **self.header).data
        put_data = {
            'parent_object_type': 'dcim.device',
            'parent_object_id': service.parent_object_id,
            'name': service.name,
            'port_mappings': read['port_mappings'],
            # The legacy protocol field reads as {value, label}; on write NetBox choice fields take the
            # raw value, so a well-behaved round-trip resubmits read['protocol']['value'].
            'protocol': read['protocol']['value'],
            'ports': read['ports'],
        }
        response = self.client.put(self._get_detail_url(service), put_data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)

        # A legacy field that disagrees with port_mappings is still rejected as a conflict.
        put_data['protocol'] = 'udp'
        response = self.client.put(self._get_detail_url(service), put_data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)

    def test_legacy_read_single_protocol(self):
        """A single-protocol service reports the deprecated protocol/ports fields for compatibility."""
        self.add_permissions('ipam.view_service')
        service = Service.objects.get(name='Service 1')  # port_mappings=['tcp/1']
        response = self.client.get(self._get_detail_url(service), **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        # The legacy protocol field keeps the standard choice-field {value, label} read shape.
        self.assertEqual(response.data['protocol'], {'value': 'tcp', 'label': 'TCP'})
        self.assertEqual(response.data['ports'], [1])

    def test_create_via_legacy_format(self):
        """The deprecated protocol/ports format is accepted on write and translated to port_mappings."""
        self.add_permissions('ipam.add_service')
        device = Device.objects.first()
        data = {
            'parent_object_type': 'dcim.device',
            'parent_object_id': device.pk,
            'name': 'Legacy Service',
            'protocol': 'udp',
            'ports': [53, 67],
        }
        response = self.client.post(self._get_list_url(), data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_201_CREATED)
        service = Service.objects.get(name='Legacy Service')
        self.assertEqual(service.port_mappings, ['udp/53', 'udp/67'])
