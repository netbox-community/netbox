import copy
import json
import os
import tempfile
from collections import Counter
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.contrib.contenttypes.prefetch import GenericPrefetch
from django.db import connection
from django.db.models import FETCH_PEERS, Prefetch, prefetch_related_objects
from django.test import override_settings, tag
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils.translation import gettext as _
from rest_framework import status
from rest_framework.test import APIRequestFactory
from strawberry_django.optimizer import DjangoOptimizerExtension

from circuits.choices import VirtualCircuitTerminationRoleChoices
from circuits.models import Provider, ProviderNetwork, VirtualCircuit, VirtualCircuitTermination, VirtualCircuitType
from core.choices import ObjectChangeActionChoices
from core.models import ObjectChange, ObjectType
from dcim.api.serializers import InterfaceSerializer
from dcim.api.serializers_.nested import NestedDeviceBaySerializer, NestedDeviceSerializer
from dcim.api.views import (
    CableTerminationsPrefetch,
    ConsolePortViewSet,
    ConsoleServerPortViewSet,
    DeviceViewSet,
    InterfaceViewSet,
    PowerFeedViewSet,
    PowerOutletViewSet,
    PowerPortViewSet,
)
from dcim.choices import *
from dcim.constants import *
from dcim.graphql.types import _CABLE_TERMINATION_MODELS
from dcim.models import *
from extras.models import ConfigContext, ConfigTemplate, ExportTemplate, Tag
from ipam.choices import FHRPGroupProtocolChoices, VLANQinQRoleChoices
from ipam.models import ASN, RIR, VLAN, VRF, FHRPGroup, FHRPGroupAssignment, IPAddress
from netbox.api.serializers import GenericObjectSerializer
from netbox.config import get_config
from netbox.graphql.schema import schema
from tenancy.models import Tenant
from users.constants import TOKEN_PREFIX
from users.models import ObjectPermission, Token, User
from utilities.testing import (
    APITestCase,
    APIViewTestCases,
    GraphQLFilterTest,
    GraphQLQueryTest,
    create_test_device,
    create_test_image,
    create_test_nat_ip_pair,
    create_test_virtualmachine,
    disable_logging,
    disable_warnings,
)
from virtualization.models import Cluster, ClusterType, VMInterface
from vpn.choices import L2VPNTypeChoices
from vpn.models import L2VPN, L2VPNTermination
from wireless.choices import WirelessChannelChoices
from wireless.models import WirelessLAN


class AppTestCase(APITestCase):

    def test_root(self):

        url = reverse('dcim-api:api-root')
        response = self.client.get('{}?format=api'.format(url), **self.header)

        self.assertEqual(response.status_code, 200)


def assert_list_query_count_is_constant(test, url, get_params, objects, check_results):
    """
    Assert that listing the first of the given objects runs as many queries as listing all of them. `get_params`
    returns the query parameters selecting the given objects, and `check_results` validates the results listed.
    """
    def get_query_count(objs):
        with CaptureQueriesContext(connection) as queries:
            response = test.client.get(url, get_params(objs), **test.header)
        test.assertHttpStatus(response, status.HTTP_200_OK)
        check_results(objs, response.data['results'])
        # Token authentication refreshes last_used once a minute
        return sum('"users_token"' not in query['sql'] for query in queries.captured_queries)

    # Warm per-process caches (e.g. ContentType)
    get_query_count(objects)
    test.assertEqual(get_query_count(objects[:1]), get_query_count(objects))


class Mixins:

    class ComponentTraceMixin(APITestCase):
        peer_termination_type = None

        def test_trace(self):
            """
            Test tracing a device component's attached cable.
            """
            obj = self.model.objects.first()
            peer_device = Device.objects.create(
                site=Site.objects.first(),
                device_type=DeviceType.objects.first(),
                role=DeviceRole.objects.first(),
                name='Peer Device'
            )
            if self.peer_termination_type is None:
                raise NotImplementedError(_("Test case must set peer_termination_type"))
            peer_obj = self.peer_termination_type.objects.create(
                device=peer_device,
                name='Peer Termination'
            )
            cable = Cable(a_terminations=[obj], b_terminations=[peer_obj], label='Cable 1')
            cable.save()

            self.add_permissions(f'dcim.view_{self.model._meta.model_name}')
            url = reverse(f'dcim-api:{self.model._meta.model_name}-trace', kwargs={'pk': obj.pk})
            response = self.client.get(url, **self.header)

            self.assertHttpStatus(response, status.HTTP_200_OK)
            self.assertEqual(len(response.data), 1)
            segment1 = response.data[0]
            self.assertEqual(segment1[0][0]['name'], obj.name)
            self.assertEqual(segment1[1]['label'], cable.label)
            self.assertEqual(segment1[2][0]['name'], peer_obj.name)

    class LinkPeersMixin(APITestCase):
        peer_termination_type = None

        def test_list_objects_link_peers_query_count(self):
            """
            Listing cabled components loads their link peers, and the peers' devices and cables, with the same
            number of queries however many components are listed.
            """
            if self.peer_termination_type is None:
                raise NotImplementedError(_("Test case must set peer_termination_type"))
            self.add_permissions(f'dcim.view_{self.model._meta.model_name}')
            objects = list(self.model.objects.order_by('pk')[:3])
            peer_device = create_test_device('Peer Device', site=Site.objects.first())
            peer_names = {}
            for index, obj in enumerate(objects):
                peer = self.peer_termination_type.objects.create(device=peer_device, name=f'Peer {index}')
                Cable(a_terminations=[obj], b_terminations=[peer]).save()
                peer_names[obj.pk] = peer.name

            def check_results(objs, results):
                link_peers = {result['id']: [peer['name'] for peer in result['link_peers']] for result in results}
                self.assertEqual(link_peers, {obj.pk: [peer_names[obj.pk]] for obj in objs})

            assert_list_query_count_is_constant(
                self,
                self._get_list_url(),
                lambda objs: {'id': [obj.pk for obj in objs], 'fields': 'id,link_peers'},
                objects,
                check_results,
            )

    class FieldPrefetchMixin(APITestCase):
        viewset = None
        # Narrowed requests compared in addition to the default, brief and single-field ones
        field_prefetch_cases = ()
        # Literal reference lookups (the static prefetches before the declarations) loaded unconditionally
        eager_prefetches = ()

        @staticmethod
        def lookup_path(lookup):
            return getattr(lookup, 'prefetch_to', lookup)

        @contextmanager
        def capture_querysets(self, viewset):
            """Collect the querysets returned by the viewset's get_queryset()."""
            querysets = []
            get_queryset = viewset.get_queryset

            def spy(view):
                queryset = get_queryset(view)
                # Record the declared lookups applied, and those the queryset would carry without any
                queryset.declared_lookups = view.get_field_prefetches()
                with patch.object(view, 'field_prefetches', {}):
                    queryset.undeclared_lookups = get_queryset(view)._prefetch_related_lookups
                querysets.append(queryset)
                return queryset

            with patch.object(viewset, 'get_queryset', spy):
                yield querysets

        def assert_lookups(self, querysets, expected):
            """Assert each queryset leads with exactly these lookups, as these objects, and no other declared one."""
            self.assertTrue(querysets)
            for queryset in querysets:
                lookups = queryset._prefetch_related_lookups
                paths = [self.lookup_path(lookup) for lookup in lookups]
                self.assertEqual(paths[:len(expected)], [self.lookup_path(lookup) for lookup in expected], paths)
                self.assertTrue(all(a is b for a, b in zip(lookups, expected)), paths)
                self.assertTrue(all(any(d is e for e in expected) for d in queryset.declared_lookups), paths)
                # Each declared lookup is applied once, beside those the queryset carries without them
                self.assertEqual(
                    Counter(paths),
                    Counter(map(self.lookup_path, (*queryset.declared_lookups, *queryset.undeclared_lookups))),
                    paths,
                )

        def test_list_objects_field_prefetches(self):
            """Narrowed responses keep the reference content within its queries, and brief ones skip unread lookups."""
            field_prefetches = self.viewset.field_prefetches
            declared = [lookup for lookups in field_prefetches.values() for lookup in lookups]
            fields = self.viewset.serializer_class.Meta.fields
            # The map names serializer fields only, and its lookups no longer sit on the class queryset
            self.assertLessEqual(set().union(*field_prefetches), set(fields))
            static = {self.lookup_path(lookup) for lookup in self.viewset.queryset._prefetch_related_lookups}
            self.assertFalse(static.intersection(self.lookup_path(lookup) for lookup in declared))

            self.add_permissions(f'{self.model._meta.app_label}.view_{self.model._meta.model_name}')
            scopes = self._create_field_prefetch_scopes()
            url = self._get_list_url()
            # Runtime bound: skip fields named after model columns or forward relations that start no lookup
            heads = {self.lookup_path(lookup).split('__')[0] for lookup in (*self.eager_prefetches, *declared)}
            skipped = {
                field.name for field in self.model._meta.get_fields()
                if (field.concrete or (field.many_to_many and not field.auto_created)) and field.name not in heads
            }
            cases = (
                '', 'brief=1', *self.field_prefetch_cases,
                *(f'fields=id,{name}' for name in fields if name not in skipped),
            )

            def get(query, eager):
                queryset, prefetches = self.viewset.queryset, field_prefetches
                if eager:
                    queryset, prefetches = queryset.prefetch_related(*self.eager_prefetches), {}
                with (
                    patch.object(self.viewset, 'queryset', queryset),
                    patch.object(self.viewset, 'field_prefetches', prefetches),
                    CaptureQueriesContext(connection) as queries,
                ):
                    response = self.client.get(f'{url}?{query}', **self.header)
                # Token authentication refreshes last_used once a minute
                count = sum('"users_token"' not in entry['sql'] for entry in queries.captured_queries)
                self.assertHttpStatus(response, status.HTTP_200_OK)
                return response.json(), count

            # Warm per-process caches (e.g. ContentType) for every related type
            self.client.get(f'{url}?{scopes[-1]}', **self.header)
            for params in cases:
                with self.subTest(params=params):
                    # Some cases take paths of their own, such as config context without its annotation
                    self.client.get(f'{url}?{scopes[-1]}&{params}', **self.header)
                    savings = set()
                    for scope in scopes:
                        expected, eager_count = get(f'{scope}&{params}', eager=True)
                        data, count = get(f'{scope}&{params}', eager=False)
                        self.assertEqual(data, expected)
                        self.assertLessEqual(count, eager_count)
                        savings.add(eager_count - count)
                    self.assertEqual(len(savings), 1, f'A field reads a lookup it does not declare: {savings}')
                    if not params:
                        self.assertEqual(savings, {0})
                    elif params == 'brief=1':
                        self.assertGreater(savings.pop(), 0)

    class ConnectedEndpointsMixin(FieldPrefetchMixin):
        peer_termination_type = None
        field_prefetch_cases = (
            'omit=link_peers,link_peers_type', 'fields=id,link_peers&omit=link_peers',
            'omit=connected_endpoints,connected_endpoints_type',
        )
        # Each declared lookup, loaded statically as the reference
        eager_prefetches = (CableTerminationsPrefetch(), '_path__path_objects')

        def _cable_to_peers(self, count):
            """Cable the first endpoints to peers on an unnamed device, and return the peers by endpoint."""
            if self.peer_termination_type is None:
                raise NotImplementedError(_("Test case must set peer_termination_type"))
            # Unnamed, so the device display of each peer reads its device type and manufacturer
            peer_device = create_test_device(None, site=Site.objects.first())
            peers = {}
            for index, obj in enumerate(self.model.objects.order_by('pk')[:count]):
                peers[obj] = self.peer_termination_type.objects.create(device=peer_device, name=f'Peer {index}')
                Cable(a_terminations=[obj], b_terminations=[peers[obj]]).save()
            return peers

        def _create_field_prefetch_scopes(self):
            """Return filters for one and for two endpoints cabled to peers."""
            pks = [obj.pk for obj in self._cable_to_peers(2)]
            return [f'id={pks[0]}', f'id={pks[0]}&id={pks[1]}']

        def test_list_objects_connected_endpoints_query_count(self):
            """
            Listing path endpoints loads their connected endpoints, and the endpoints' devices and cables, with the
            same number of queries however many endpoints are listed.
            """
            self.add_permissions(f'dcim.view_{self.model._meta.model_name}')
            peers = self._cable_to_peers(3)

            def check_results(objs, results):
                endpoints = {
                    result['id']: [endpoint['name'] for endpoint in result['connected_endpoints']]
                    for result in results
                }
                self.assertEqual(endpoints, {obj.pk: [peers[obj].name] for obj in objs})

            assert_list_query_count_is_constant(
                self,
                self._get_list_url(),
                lambda objs: {'id': [obj.pk for obj in objs], 'fields': 'id,connected_endpoints'},
                list(peers),
                check_results,
            )

        def test_list_objects_connected_endpoints_reachable_query_count(self):
            """
            Listing path endpoints with their reachability alone loads their cable paths, and none of the paths'
            objects.
            """
            self.add_permissions(f'dcim.view_{self.model._meta.model_name}')
            pks = [obj.pk for obj in self._cable_to_peers(3)]

            def get(fields):
                with CaptureQueriesContext(connection) as queries:
                    response = self.client.get(self._get_list_url(), {'id': pks, 'fields': fields}, **self.header)
                self.assertHttpStatus(response, status.HTTP_200_OK)
                # Token authentication refreshes last_used once a minute
                count = sum('"users_token"' not in query['sql'] for query in queries.captured_queries)
                return response.data['results'], count

            # Warm per-process caches (e.g. ContentType)
            get('id,connected_endpoints_reachable')
            results, reachable_count = get('id,connected_endpoints_reachable')
            _, id_count = get('id')
            self.assertEqual([result['connected_endpoints_reachable'] for result in results], [True, True, True])
            # One query for the cable paths
            self.assertEqual(reachable_count, id_count + 1)


class RegionTestCase(APIViewTestCases.APIViewTestCase):
    model = Region
    brief_fields = ['_depth', 'description', 'display', 'id', 'name', 'site_count', 'slug', 'url']
    create_data = [
        {
            'name': 'Region 4',
            'slug': 'region-4',
            'comments': 'this is region 4, not region 5',
        },
        {
            'name': 'Region 5',
            'slug': 'region-5',
        },
        {
            'name': 'Region 6',
            'slug': 'region-6',
        },
    ]
    bulk_update_data = {
        'description': 'New description',
        'comments': 'New comments',
    }
    bulk_update_invalid_data = {
        'owner': 99999,
    }

    @classmethod
    def setUpTestData(cls):

        Region.objects.create(name='Region 1', slug='region-1')
        Region.objects.create(name='Region 2', slug='region-2', comments='what in the world is happening?')
        Region.objects.create(name='Region 3', slug='region-3')


class SiteGroupTestCase(APIViewTestCases.APIViewTestCase):
    model = SiteGroup
    brief_fields = ['_depth', 'description', 'display', 'id', 'name', 'site_count', 'slug', 'url']
    create_data = [
        {
            'name': 'Site Group 4',
            'slug': 'site-group-4',
            'comments': '',
        },
        {
            'name': 'Site Group 5',
            'slug': 'site-group-5',
            'comments': 'not actually empty',
        },
        {
            'name': 'Site Group 6',
            'slug': 'site-group-6',
            'comments': 'Do I really exist?',
        },
    ]
    bulk_update_data = {
        'description': 'New description',
        'comments': 'I do exist!',
    }
    bulk_update_invalid_data = {
        'owner': 99999,
    }

    @classmethod
    def setUpTestData(cls):

        SiteGroup.objects.create(name='Site Group 1', slug='site-group-1')
        SiteGroup.objects.create(name='Site Group 2', slug='site-group-2', comments='')
        SiteGroup.objects.create(name='Site Group 3', slug='site-group-3', comments='Hi!')


class SiteTestCase(APIViewTestCases.APIViewTestCase):
    model = Site
    brief_fields = ['description', 'display', 'id', 'name', 'slug', 'url']
    bulk_update_data = {
        'status': 'planned',
    }
    bulk_update_invalid_data = {
        'status': 'not-a-valid-status',
    }
    graphql_filter_tests = (
        GraphQLFilterTest(
            name='tenant__name__exact',
            filters='tenant: {name: {exact: "Tenant 1"}}',
            expected=lambda qs: qs.filter(tenant__name='Tenant 1'),
            permissions=('tenancy.view_tenant',),
        ),
    )

    def assert_nested_locations_active(self, data):
        site_data = data.get('site') or {}
        location_names = sorted(location['name'] for location in site_data.get('locations', []))
        self.assertEqual(location_names, ['Site1 Active A', 'Site1 Active B'])

    @classmethod
    def setUpTestData(cls):

        regions = (
            Region.objects.create(name='Region 1', slug='region-1'),
            Region.objects.create(name='Region 2', slug='region-2'),
        )

        groups = (
            SiteGroup.objects.create(name='Site Group 1', slug='site-group-1'),
            SiteGroup.objects.create(name='Site Group 2', slug='site-group-2'),
        )

        tenant = Tenant.objects.create(name='Tenant 1', slug='tenant-1')

        # Site 1's tenant activates the dynamic tenant prefetch (+1 in api_list_objects baseline).
        sites = (
            Site(region=regions[0], group=groups[0], tenant=tenant, name='Site 1', slug='site-1'),
            Site(region=regions[0], group=groups[0], name='Site 2', slug='site-2'),
            Site(region=regions[0], group=groups[0], name='Site 3', slug='site-3'),
        )
        Site.objects.bulk_create(sites)

        nested_site = Site.objects.get(slug='site-1')
        cls.nested_site_pk = nested_site.pk
        Location.objects.create(
            site=nested_site, name='Site1 Active A', slug='site1-active-a',
            status=LocationStatusChoices.STATUS_ACTIVE,
        )
        Location.objects.create(
            site=nested_site, name='Site1 Active B', slug='site1-active-b',
            status=LocationStatusChoices.STATUS_ACTIVE,
        )
        Location.objects.create(
            site=nested_site, name='Site1 Planned', slug='site1-planned',
            status=LocationStatusChoices.STATUS_PLANNED,
        )

        rir = RIR.objects.create(name='RFC 6996', is_private=True)

        asns = [
            ASN(asn=65000 + i, rir=rir) for i in range(8)
        ]
        ASN.objects.bulk_create(asns)

        cls.create_data = [
            {
                'name': 'Site 4',
                'slug': 'site-4',
                'region': regions[1].pk,
                'group': groups[1].pk,
                'status': SiteStatusChoices.STATUS_ACTIVE,
                'asns': [asns[0].pk, asns[1].pk],
                'tenant': tenant.pk,
            },
            {
                'name': 'Site 5',
                'slug': 'site-5',
                'region': regions[1].pk,
                'group': groups[1].pk,
                'status': SiteStatusChoices.STATUS_ACTIVE,
                'asns': [asns[2].pk, asns[3].pk],
            },
            {
                'name': 'Site 6',
                'slug': 'site-6',
                'region': regions[1].pk,
                'group': groups[1].pk,
                'status': SiteStatusChoices.STATUS_ACTIVE,
                'asns': [asns[4].pk, asns[5].pk],
            },
        ]

        cls.graphql_query_tests = (
            GraphQLQueryTest(
                name='nested_locations_by_status',
                query=(
                    '{ site(id: ' + str(cls.nested_site_pk) + ') { '
                    'locations(filters: {status: {exact: STATUS_ACTIVE}}) { name } '
                    '} }'
                ),
                assert_result=cls.assert_nested_locations_active,
                permissions=('dcim.view_location',),
            ),
        )

    def test_add_tags(self):
        """
        Add tags to an existing object via the add_tags field.
        """
        site = Site.objects.first()
        tags = Tag.objects.bulk_create((
            Tag(name='Alpha', slug='alpha'),
            Tag(name='Bravo', slug='bravo'),
            Tag(name='Charlie', slug='charlie'),
        ))
        site.tags.set([tags[0], tags[1]])

        # Grant change permission
        obj_perm = ObjectPermission(name='Test permission', actions=['change'])
        obj_perm.save()
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(self.model))
        self.add_permissions('extras.view_tag')

        url = self._get_detail_url(site)
        data = {
            'add_tags': [{'name': 'Charlie'}],
        }
        response = self.client.patch(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)

        # Verify all three tags are now assigned
        tag_names = sorted(site.tags.values_list('name', flat=True))
        self.assertEqual(tag_names, ['Alpha', 'Bravo', 'Charlie'])

        # Verify add_tags and remove_tags are not in the response
        self.assertNotIn('add_tags', response.data)
        self.assertNotIn('remove_tags', response.data)
        self.assertIn('tags', response.data)

    def test_web_mercator_coordinates(self):
        """
        Web Mercator coordinates are calculated from the GPS coordinates and cannot be written.
        """
        obj_perm = ObjectPermission(name='Test permission', actions=['change'])
        obj_perm.save()
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(self.model))

        site = Site.objects.first()
        data = {
            'latitude': 40.7128,
            'longitude': -74.006,
            'mercator_x': 1,
            'mercator_y': 1,
        }
        response = self.client.patch(self._get_detail_url(site), data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(response.data['mercator_x'], -8238310.24)
        self.assertEqual(response.data['mercator_y'], 4970071.58)

    def test_asns_rendered_on_request(self):
        """
        A site's ASNs are rendered only when requested.
        """
        self.add_permissions('dcim.view_site')
        site = Site.objects.first()
        asns = ASN.objects.order_by('asn')[:2]
        site.asns.set(asns)
        url = self._get_detail_url(site)

        response = self.client.get(url, **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertNotIn('asns', response.data)

        for params in ('include=asns', 'fields=id,asns'):
            response = self.client.get(f'{url}?{params}', **self.header)
            self.assertHttpStatus(response, status.HTTP_200_OK)
            self.assertEqual([asn['asn'] for asn in response.data['asns']], [asn.asn for asn in asns], params)

    def test_write_asns(self):
        """
        A site's ASNs can be written without being requested in the response.
        """
        self.add_permissions('dcim.change_site')
        site = Site.objects.first()
        asns = ASN.objects.order_by('asn')[:3]
        url = self._get_detail_url(site)

        response = self.client.patch(url, {'asns': [asns[0].pk, asns[1].pk]}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertNotIn('asns', response.data)
        self.assertEqual(set(site.asns.all()), {asns[0], asns[1]})

        response = self.client.patch(f'{url}?include=asns', {'asns': [asns[2].pk]}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual([asn['id'] for asn in response.data['asns']], [asns[2].pk])
        self.assertEqual(list(site.asns.all()), [asns[2]])

    def test_remove_tags(self):
        """
        Remove tags from an existing object via the remove_tags field.
        """
        site = Site.objects.first()
        tags = Tag.objects.bulk_create((
            Tag(name='Alpha', slug='alpha'),
            Tag(name='Bravo', slug='bravo'),
            Tag(name='Charlie', slug='charlie'),
        ))
        site.tags.set(tags)

        # Grant change permission
        obj_perm = ObjectPermission(name='Test permission', actions=['change'])
        obj_perm.save()
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(self.model))
        self.add_permissions('extras.view_tag')

        url = self._get_detail_url(site)
        data = {
            'remove_tags': [{'name': 'Charlie'}],
        }
        response = self.client.patch(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)

        # Verify only Alpha and Bravo remain
        tag_names = sorted(site.tags.values_list('name', flat=True))
        self.assertEqual(tag_names, ['Alpha', 'Bravo'])

    def test_remove_tags_not_assigned(self):
        """
        Removing a tag that is not assigned should not raise an error.
        """
        site = Site.objects.first()
        tags = Tag.objects.bulk_create((
            Tag(name='Alpha', slug='alpha'),
            Tag(name='Bravo', slug='bravo'),
            Tag(name='Charlie', slug='charlie'),
        ))
        site.tags.set([tags[0], tags[1]])

        # Grant change permission
        obj_perm = ObjectPermission(name='Test permission', actions=['change'])
        obj_perm.save()
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(self.model))
        self.add_permissions('extras.view_tag')

        url = self._get_detail_url(site)
        data = {
            'remove_tags': [{'name': 'Charlie'}],
        }
        response = self.client.patch(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)

        # Tags should be unchanged
        tag_names = sorted(site.tags.values_list('name', flat=True))
        self.assertEqual(tag_names, ['Alpha', 'Bravo'])

    def test_add_and_remove_tags(self):
        """
        Add and remove tags in the same request.
        """
        site = Site.objects.first()
        tags = Tag.objects.bulk_create((
            Tag(name='Alpha', slug='alpha'),
            Tag(name='Bravo', slug='bravo'),
            Tag(name='Charlie', slug='charlie'),
        ))
        site.tags.set([tags[0], tags[1]])

        # Grant change permission
        obj_perm = ObjectPermission(name='Test permission', actions=['change'])
        obj_perm.save()
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(self.model))
        self.add_permissions('extras.view_tag')

        url = self._get_detail_url(site)
        data = {
            'add_tags': [{'name': 'Charlie'}],
            'remove_tags': [{'name': 'Alpha'}],
        }
        response = self.client.patch(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)

        # Verify Bravo and Charlie remain
        tag_names = sorted(site.tags.values_list('name', flat=True))
        self.assertEqual(tag_names, ['Bravo', 'Charlie'])

    def test_tags_with_add_tags_error(self):
        """
        Specifying tags together with add_tags or remove_tags should raise a validation error.
        """
        site = Site.objects.first()
        Tag.objects.bulk_create((
            Tag(name='Alpha', slug='alpha'),
            Tag(name='Bravo', slug='bravo'),
        ))

        # Grant change permission
        obj_perm = ObjectPermission(name='Test permission', actions=['change'])
        obj_perm.save()
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(self.model))

        url = self._get_detail_url(site)
        data = {
            'tags': [{'name': 'Alpha'}],
            'add_tags': [{'name': 'Bravo'}],
        }
        response = self.client.patch(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)

    def test_create_with_add_tags(self):
        """
        Create a new object using add_tags.
        """
        Tag.objects.bulk_create((
            Tag(name='Alpha', slug='alpha'),
            Tag(name='Bravo', slug='bravo'),
        ))

        obj_perm = ObjectPermission(name='Test permission', actions=['add'])
        obj_perm.save()
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(self.model))
        self.add_permissions('extras.view_tag')

        data = {
            'name': 'Site 10',
            'slug': 'site-10',
            'add_tags': [{'name': 'Alpha'}, {'name': 'Bravo'}],
        }
        response = self.client.post(self._get_list_url(), data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_201_CREATED)

        site = Site.objects.get(pk=response.data['id'])
        tag_names = sorted(site.tags.values_list('name', flat=True))
        self.assertEqual(tag_names, ['Alpha', 'Bravo'])

    def test_create_with_remove_tags_error(self):
        """
        Using remove_tags when creating a new object should raise a validation error.
        """
        Tag.objects.bulk_create((
            Tag(name='Alpha', slug='alpha'),
        ))

        obj_perm = ObjectPermission(name='Test permission', actions=['add'])
        obj_perm.save()
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(self.model))
        self.add_permissions('extras.view_tag')

        data = {
            'name': 'Site 10',
            'slug': 'site-10',
            'remove_tags': [{'name': 'Alpha'}],
        }
        response = self.client.post(self._get_list_url(), data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)

    def test_add_and_remove_same_tag_error(self):
        """
        Including the same tag in both add_tags and remove_tags should raise a validation error.
        """
        site = Site.objects.first()
        Tag.objects.bulk_create((
            Tag(name='Alpha', slug='alpha'),
            Tag(name='Bravo', slug='bravo'),
        ))

        obj_perm = ObjectPermission(name='Test permission', actions=['change'])
        obj_perm.save()
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(self.model))
        self.add_permissions('extras.view_tag')

        url = self._get_detail_url(site)
        data = {
            'add_tags': [{'name': 'Alpha'}, {'name': 'Bravo'}],
            'remove_tags': [{'name': 'Alpha'}],
        }
        response = self.client.patch(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)

    def test_bulk_update_objects_non_list_body(self):
        """
        PATCH a list endpoint with a body which is not a list. The response should identify the
        problem with the request as a whole, as there are no entries to report against.
        """
        obj_perm = ObjectPermission(name='Test permission', actions=['change'])
        obj_perm.save()
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(self.model))

        site = Site.objects.get(slug='site-1')
        response = self.client.patch(
            self._get_list_url(), {'id': site.pk, 'description': 'x'}, format='json', **self.header
        )

        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertIn('detail', response.data)
        self.assertNotIn('errors', response.data)

        site.refresh_from_db()
        self.assertEqual(site.description, '')

        # A non-list body is described by its type, so that the client can see what was sent
        self.assertEqual(response.data['detail'], 'Expected a list of objects, but got dict.')

        # A multipart body reaches the bulk action as a QueryDict, which must be reported as the
        # dict the client submitted rather than by that internal class name
        response = self.client.patch(
            self._get_list_url(), {'id': site.pk, 'description': 'x'}, format='multipart', **self.header
        )

        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data['detail'], 'Expected a list of objects, but got dict.')

        site.refresh_from_db()
        self.assertEqual(site.description, '')

    def test_bulk_write_objects_empty_body(self):
        """
        Address a list endpoint with no body at all. An absent body reaches the bulk actions as an
        empty dict, so it must not be reported as having "got dict" -- there is no object to describe.
        """
        obj_perm = ObjectPermission(name='Test permission', actions=['change', 'delete'])
        obj_perm.save()
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(self.model))

        initial_count = Site.objects.count()

        for method in ('patch', 'put', 'delete'):
            with self.subTest(method=method):
                response = getattr(self.client, method)(self._get_list_url(), **self.header)

                self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
                self.assertEqual(
                    response.data['detail'], 'Expected a list of objects, but no data was submitted.'
                )
                self.assertNotIn('errors', response.data)

        # An explicitly submitted empty object is indistinguishable, and reads the same way
        response = self.client.patch(self._get_list_url(), {}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.data['detail'], 'Expected a list of objects, but no data was submitted.'
        )

        self.assertEqual(Site.objects.count(), initial_count, 'No objects should have been deleted')

    def test_bulk_update_objects_non_numeric_id(self):
        """
        PATCH a set of objects where one entry carries a non-numeric ID. The failure must be
        correlated by position, in the same structured form as every other bulk error.
        """
        obj_perm = ObjectPermission(name='Test permission', actions=['change'])
        obj_perm.save()
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(self.model))

        site = Site.objects.get(slug='site-1')
        data = [{'id': site.pk, 'description': 'x'}, {'id': 'not-a-number', 'description': 'y'}]
        response = self.client.patch(self._get_list_url(), data, format='json', **self.header)

        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(len(response.data['errors']), 1)
        self.assertEqual(response.data['errors'][0]['index'], 1)
        self.assertIn('id', response.data['errors'][0]['errors'])

        # The valid entry must not have been applied
        site.refresh_from_db()
        self.assertEqual(site.description, '')

    def test_bulk_write_objects_null_entry(self):
        """
        Address a list endpoint with a list containing a null entry. A null fails before any field
        is considered, so its error arrives as a bare list of messages; it must still be reported
        as a mapping keyed by field name, as the schema declares.
        """
        obj_perm = ObjectPermission(name='Test permission', actions=['change', 'delete'])
        obj_perm.save()
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(self.model))

        site = Site.objects.get(slug='site-1')
        initial_count = Site.objects.count()

        for method in ('patch', 'put', 'delete'):
            with self.subTest(method=method):
                data = [{'id': site.pk, 'description': 'x'}, None]
                response = getattr(self.client, method)(
                    self._get_list_url(), data, format='json', **self.header
                )

                self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
                self.assertEqual(len(response.data['errors']), 1)
                self.assertEqual(response.data['errors'][0]['index'], 1)

                # Reported under the key which every other non-field error uses
                entry_errors = response.data['errors'][0]['errors']
                self.assertIsInstance(entry_errors, dict)
                self.assertIn('__all__', entry_errors)

        # The valid entry must not have been applied
        site.refresh_from_db()
        self.assertEqual(site.description, '')
        self.assertEqual(Site.objects.count(), initial_count, 'No objects should have been deleted')

    def test_bulk_update_objects_duplicate_id_invalid_entry(self):
        """
        PATCH a set of objects in which one object is named twice, once with invalid data and once
        with valid data. The invalid entry must not be discarded in favor of the valid one.
        """
        obj_perm = ObjectPermission(name='Test permission', actions=['change'])
        obj_perm.save()
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(self.model))

        site = Site.objects.get(slug='site-1')
        data = [
            {'id': site.pk, 'name': ''},  # Invalid: name is required
            {'id': site.pk, 'name': 'Renamed Site'},
        ]
        response = self.client.patch(self._get_list_url(), data, format='json', **self.header)

        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertEqual([e['id'] for e in response.data['errors']], [site.pk])

        # The valid entry must not have been applied
        site.refresh_from_db()
        self.assertEqual(site.name, 'Site 1')

    def test_bulk_delete_objects_duplicate_id_changelog_message(self):
        """
        DELETE a set of objects in which one object is named twice with differing changelog
        messages. The request must be rejected rather than recording only one of the messages.
        """
        obj_perm = ObjectPermission(name='Test permission', actions=['delete'])
        obj_perm.save()
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(self.model))

        site = Site.objects.get(slug='site-1')
        data = [
            {'id': site.pk, 'changelog_message': 'First message'},
            {'id': site.pk, 'changelog_message': 'Second message'},
        ]
        response = self.client.delete(self._get_list_url(), data, format='json', **self.header)

        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertEqual([e['id'] for e in response.data['errors']], [site.pk])
        self.assertTrue(Site.objects.filter(pk=site.pk).exists())

    def test_bulk_create_objects_conflicting(self):
        """
        POST a set of objects in which two conflict with one another. Objects are created one at a
        time, so the second must fail validation against the first rather than passing validation
        and then raising an IntegrityError on save.
        """
        obj_perm = ObjectPermission(name='Test permission', actions=['add'])
        obj_perm.save()
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(self.model))

        initial_count = self._get_queryset().count()
        data = [
            {'name': 'Site 10', 'slug': 'site-10'},
            {'name': 'Site 11', 'slug': 'site-11'},
            {'name': 'Site 10', 'slug': 'site-10'},  # Duplicates the first item
        ]
        response = self.client.post(self._get_list_url(), data, format='json', **self.header)

        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(self._get_queryset().count(), initial_count)

        # Only the third item failed; the first two were provisionally created and rolled back
        self.assertEqual(len(response.data['errors']), 1)
        self.assertEqual(response.data['errors'][0]['index'], 2)
        self.assertIn('slug', response.data['errors'][0]['errors'])

    def test_bulk_delete_objects_protected(self):
        """
        DELETE a set of objects where one has a protected FK dependency. Verify the structured
        per-object error response and that no objects are deleted (atomic rollback).
        """
        obj_perm = ObjectPermission(name='Test permission', actions=['delete'])
        obj_perm.save()
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(self.model))

        # Site 1 has no dependent Device; Site 2 gets one (Device FK is on_delete=PROTECT)
        site1 = Site.objects.get(slug='site-1')
        site2 = Site.objects.get(slug='site-2')
        create_test_device('Protected Device', site=site2)

        data = [{'id': site1.pk}, {'id': site2.pk}]
        response = self.client.delete(self._get_list_url(), data, format='json', **self.header)

        self.assertHttpStatus(response, status.HTTP_409_CONFLICT)
        self.assertIn('detail', response.data)
        self.assertIn('errors', response.data)
        self.assertEqual(len(response.data['errors']), 1)

        # Site 2 (has Device) should be the only entry, since Site 1 succeeded
        self.assertEqual(response.data['errors'][0]['id'], site2.pk)
        self.assertIn('errors', response.data['errors'][0])

        # Verify that no sites were actually deleted (transaction rolled back)
        self.assertTrue(Site.objects.filter(pk=site1.pk).exists(), 'Site 1 should not have been deleted')
        self.assertTrue(Site.objects.filter(pk=site2.pk).exists(), 'Site 2 should not have been deleted')

    def test_bulk_update_objects_unpermitted(self):
        """
        PATCH a set of objects where the requesting user's object-level permissions exclude one of
        them. The excluded object must be reported rather than silently omitted from the response.
        """
        site1 = Site.objects.get(slug='site-1')
        site2 = Site.objects.get(slug='site-2')

        obj_perm = ObjectPermission(name='Test permission', actions=['change'], constraints={'slug': 'site-1'})
        obj_perm.save()
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(self.model))

        data = [
            {'id': site1.pk, 'description': 'Permitted'},
            {'id': site2.pk, 'description': 'Not permitted'},
        ]
        response = self.client.patch(self._get_list_url(), data, format='json', **self.header)

        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertIn('detail', response.data)
        self.assertEqual(len(response.data['errors']), 1)
        self.assertEqual(response.data['errors'][0]['id'], site2.pk)

        # Neither site may have been updated, including the one the user is permitted to change
        site1.refresh_from_db()
        site2.refresh_from_db()
        self.assertEqual(site1.description, '', 'Site 1 should not have been updated')
        self.assertEqual(site2.description, '', 'Site 2 should not have been updated')

    def test_bulk_delete_objects_unpermitted(self):
        """
        DELETE a set of objects where the requesting user's object-level permissions exclude one of
        them. The excluded object must be reported rather than the request reporting success.
        """
        site1 = Site.objects.get(slug='site-1')
        site2 = Site.objects.get(slug='site-2')

        obj_perm = ObjectPermission(name='Test permission', actions=['delete'], constraints={'slug': 'site-1'})
        obj_perm.save()
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(self.model))

        data = [{'id': site1.pk}, {'id': site2.pk}]
        response = self.client.delete(self._get_list_url(), data, format='json', **self.header)

        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertIn('detail', response.data)
        self.assertEqual(len(response.data['errors']), 1)
        self.assertEqual(response.data['errors'][0]['id'], site2.pk)

        # Neither site may have been deleted, including the one the user is permitted to delete
        self.assertTrue(Site.objects.filter(pk=site1.pk).exists(), 'Site 1 should not have been deleted')
        self.assertTrue(Site.objects.filter(pk=site2.pk).exists(), 'Site 2 should not have been deleted')

    def test_bulk_update_objects_abort_request(self):
        """
        PATCH a set of objects where a signal receiver raises AbortRequest for more than one of
        them. Each failure must be correlated to its own object (proving the batch continues past
        the first abort) and no object may be modified.
        """
        # This tag may only be assigned to Regions, so assigning it to a Site raises AbortRequest
        # from extras.signals.validate_assigned_tags.
        restricted_tag = Tag.objects.create(name='Regions Only', slug='regions-only')
        restricted_tag.object_types.set([ObjectType.objects.get_for_model(Region)])

        site1 = Site.objects.get(slug='site-1')
        site2 = Site.objects.get(slug='site-2')

        obj_perm = ObjectPermission(name='Test permission', actions=['change'])
        obj_perm.save()
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(self.model))
        self.add_permissions('extras.view_tag')

        data = [
            {'id': site1.pk, 'tags': [{'name': 'Regions Only'}]},
            {'id': site2.pk, 'tags': [{'name': 'Regions Only'}]},
        ]
        response = self.client.patch(self._get_list_url(), data, format='json', **self.header)

        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertIn('detail', response.data)
        self.assertEqual([e['id'] for e in response.data['errors']], [site1.pk, site2.pk])
        for error in response.data['errors']:
            # Reported as a non-field error, in the same list-of-messages form as field errors
            self.assertIsInstance(error['errors']['__all__'], list)

        # Neither site may have been tagged (whole batch rolled back)
        self.assertFalse(site1.tags.exists(), 'Site 1 should not have been tagged')
        self.assertFalse(site2.tags.exists(), 'Site 2 should not have been tagged')

    def test_bulk_delete_objects_abort_request(self):
        """
        DELETE a set of objects where a protection rule blocks more than one of them. Each failure
        must be correlated to its own object and no object may be deleted. A protection rule is a
        rejection of the request rather than a conflict with the state of the database, so this
        reports 400 -- as the single-object endpoint does for the same rule.
        """
        site1 = Site.objects.get(slug='site-1')
        site2 = Site.objects.get(slug='site-2')

        obj_perm = ObjectPermission(name='Test permission', actions=['delete'])
        obj_perm.save()
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(self.model))

        # Neither site has a description, so the rule blocks both deletions via AbortRequest raised
        # from core.signals.handle_deleted_object.
        protection_rules = {'dcim.site': [{'description': {'required': True}}]}
        data = [{'id': site1.pk}, {'id': site2.pk}]
        with override_settings(PROTECTION_RULES=protection_rules):
            response = self.client.delete(self._get_list_url(), data, format='json', **self.header)

        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertIn('detail', response.data)
        self.assertEqual([e['id'] for e in response.data['errors']], [site1.pk, site2.pk])
        for error in response.data['errors']:
            self.assertIsInstance(error['errors']['__all__'], list)

        # Neither site may have been deleted
        self.assertTrue(Site.objects.filter(pk=site1.pk).exists(), 'Site 1 should not have been deleted')
        self.assertTrue(Site.objects.filter(pk=site2.pk).exists(), 'Site 2 should not have been deleted')

    def test_bulk_update_objects_permission_constraint(self):
        """
        PATCH a set of objects where the update would move one of them outside the requesting user's
        object-level permissions. The offending object must be named, rather than the whole batch
        failing with an opaque 403, and nothing may be modified.
        """
        site1 = Site.objects.get(slug='site-1')
        site2 = Site.objects.get(slug='site-2')
        Site.objects.filter(pk__in=(site1.pk, site2.pk)).update(status=SiteStatusChoices.STATUS_ACTIVE)

        # Only active sites may be changed, so setting Site 2's status to "planned" saves the object
        # and then fails _validate_objects(), which perform_update() reports as PermissionDenied.
        obj_perm = ObjectPermission(
            name='Test permission',
            actions=['change'],
            constraints={'status': SiteStatusChoices.STATUS_ACTIVE},
        )
        obj_perm.save()
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(self.model))

        data = [
            {'id': site1.pk, 'description': 'Permitted'},
            {'id': site2.pk, 'status': SiteStatusChoices.STATUS_PLANNED},
        ]
        with disable_warnings('django.request'):
            response = self.client.patch(self._get_list_url(), data, format='json', **self.header)

        # Still a 403, as the single-object endpoint returns, but now correlated
        self.assertHttpStatus(response, status.HTTP_403_FORBIDDEN)
        self.assertIn('detail', response.data)
        self.assertEqual([e['id'] for e in response.data['errors']], [site2.pk])
        self.assertIsInstance(response.data['errors'][0]['errors']['__all__'], list)

        # Neither site may have been modified, including the permitted one
        site1.refresh_from_db()
        site2.refresh_from_db()
        self.assertEqual(site1.description, '', 'Site 1 should not have been updated')
        self.assertEqual(site2.status, SiteStatusChoices.STATUS_ACTIVE, 'Site 2 should not have been updated')

    def test_bulk_update_objects_permission_constraint_and_validation_error(self):
        """
        PATCH a set of objects where one entry is invalid and another is refused by object-level
        permissions. Both must be reported, and the authorization failure must determine the status
        code: it is the failure which would remain were the invalid entry corrected.
        """
        site1 = Site.objects.get(slug='site-1')
        site2 = Site.objects.get(slug='site-2')
        Site.objects.filter(pk__in=(site1.pk, site2.pk)).update(status=SiteStatusChoices.STATUS_ACTIVE)

        obj_perm = ObjectPermission(
            name='Test permission',
            actions=['change'],
            constraints={'status': SiteStatusChoices.STATUS_ACTIVE},
        )
        obj_perm.save()
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(self.model))

        data = [
            {'id': site1.pk, 'status': 'not-a-valid-status'},  # Fails validation (400)
            {'id': site2.pk, 'status': SiteStatusChoices.STATUS_PLANNED},  # Not permitted (403)
        ]
        with disable_warnings('django.request'):
            response = self.client.patch(self._get_list_url(), data, format='json', **self.header)

        self.assertHttpStatus(response, status.HTTP_403_FORBIDDEN)
        self.assertEqual([e['id'] for e in response.data['errors']], [site1.pk, site2.pk])

        site1.refresh_from_db()
        site2.refresh_from_db()
        self.assertEqual(site1.status, SiteStatusChoices.STATUS_ACTIVE)
        self.assertEqual(site2.status, SiteStatusChoices.STATUS_ACTIVE)

    def test_bulk_create_objects_permission_constraint(self):
        """
        POST a set of objects where one falls outside the requesting user's object-level permissions.
        The offending object must be correlated by its position, and nothing may be created.
        """
        obj_perm = ObjectPermission(
            name='Test permission',
            actions=['add'],
            constraints={'status': SiteStatusChoices.STATUS_ACTIVE},
        )
        obj_perm.save()
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(self.model))

        initial_count = self._get_queryset().count()
        data = [
            {'name': 'Site 20', 'slug': 'site-20', 'status': SiteStatusChoices.STATUS_ACTIVE},
            {'name': 'Site 21', 'slug': 'site-21', 'status': SiteStatusChoices.STATUS_PLANNED},
        ]
        with disable_warnings('django.request'):
            response = self.client.post(self._get_list_url(), data, format='json', **self.header)

        self.assertHttpStatus(response, status.HTTP_403_FORBIDDEN)
        self.assertEqual([e['index'] for e in response.data['errors']], [1])
        self.assertIsInstance(response.data['errors'][0]['errors']['__all__'], list)

        self.assertEqual(
            self._get_queryset().count(), initial_count,
            'No objects should be created when any sibling is not permitted',
        )

    def test_bulk_delete_objects_conflict_and_abort_request(self):
        """
        DELETE a set of objects where one is blocked by a dependent object and another by a
        protection rule. Both failures must be reported, and the dependency conflict must determine
        the status code: it is the failure which would remain were the request itself corrected.
        """
        site1 = Site.objects.get(slug='site-1')
        site2 = Site.objects.get(slug='site-2')

        obj_perm = ObjectPermission(name='Test permission', actions=['delete'])
        obj_perm.save()
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(self.model))

        # Site 1 is blocked by a dependent Device (ProtectedError); Site 2 is blocked by the
        # protection rule below, as it has no description (AbortRequest). Site 1 is given a
        # description so that only one of the two failure modes applies to it.
        create_test_device('Protected Device', site=site1)
        site1.description = 'Has a description'
        site1.save()

        protection_rules = {'dcim.site': [{'description': {'required': True}}]}
        data = [{'id': site1.pk}, {'id': site2.pk}]
        with override_settings(PROTECTION_RULES=protection_rules):
            response = self.client.delete(self._get_list_url(), data, format='json', **self.header)

        self.assertHttpStatus(response, status.HTTP_409_CONFLICT)
        self.assertEqual([e['id'] for e in response.data['errors']], [site1.pk, site2.pk])
        for error in response.data['errors']:
            self.assertIsInstance(error['errors']['__all__'], list)

        # Neither site may have been deleted
        self.assertTrue(Site.objects.filter(pk=site1.pk).exists(), 'Site 1 should not have been deleted')
        self.assertTrue(Site.objects.filter(pk=site2.pk).exists(), 'Site 2 should not have been deleted')


class LocationTestCase(APIViewTestCases.APIViewTestCase):
    model = Location
    brief_fields = ['_depth', 'description', 'display', 'id', 'name', 'rack_count', 'slug', 'url']
    bulk_update_data = {
        'description': 'New description',
    }
    bulk_update_invalid_data = {
        'status': 'not-a-valid-status',
    }
    user_permissions = ('dcim.view_site',)
    graphql_filter_tests = (
        GraphQLFilterTest(
            name='status__in_list',
            filters='status: {in_list: [STATUS_PLANNED, STATUS_STAGING]}',
            expected=lambda qs: qs.filter(status__in=[
                LocationStatusChoices.STATUS_PLANNED,
                LocationStatusChoices.STATUS_STAGING,
            ]),
        ),
    )

    @classmethod
    def setUpTestData(cls):

        sites = (
            Site(name='Site 1', slug='site-1'),
            Site(name='Site 2', slug='site-2'),
        )
        Site.objects.bulk_create(sites)

        parent_locations = (
            Location.objects.create(
                site=sites[0],
                name='Parent Location 1',
                slug='parent-location-1',
                status=LocationStatusChoices.STATUS_ACTIVE,
                comments='First!'
            ),
            Location.objects.create(
                site=sites[1],
                name='Parent Location 2',
                slug='parent-location-2',
                status=LocationStatusChoices.STATUS_ACTIVE,
                comments='Second!'
            ),
        )

        Location.objects.create(
            site=sites[0],
            name='Location 1',
            slug='location-1',
            parent=parent_locations[0],
            status=LocationStatusChoices.STATUS_ACTIVE,
            comments='Third!'
        )
        Location.objects.create(
            site=sites[0],
            name='Location 2',
            slug='location-2',
            parent=parent_locations[0],
            status=LocationStatusChoices.STATUS_ACTIVE,
        )
        Location.objects.create(
            site=sites[0],
            name='Location 3',
            slug='location-3',
            parent=parent_locations[0],
            status=LocationStatusChoices.STATUS_ACTIVE,
        )
        Location.objects.create(
            site=sites[0],
            name='GraphQL Planned Location',
            slug='graphql-planned-location',
            parent=parent_locations[0],
            status=LocationStatusChoices.STATUS_PLANNED,
        )
        Location.objects.create(
            site=sites[0],
            name='GraphQL Staging Location',
            slug='graphql-staging-location',
            parent=parent_locations[0],
            status=LocationStatusChoices.STATUS_STAGING,
        )

        cls.create_data = [
            {
                'name': 'Test Location 4',
                'slug': 'test-location-4',
                'site': sites[1].pk,
                'parent': parent_locations[1].pk,
                'status': LocationStatusChoices.STATUS_PLANNED,
                'comments': '',
            },
            {
                'name': 'Test Location 5',
                'slug': 'test-location-5',
                'site': sites[1].pk,
                'parent': parent_locations[1].pk,
                'status': LocationStatusChoices.STATUS_PLANNED,
                'comments': 'Somebody should check on this location',
            },
            {
                'name': 'Test Location 6',
                'slug': 'test-location-6',
                'site': sites[1].pk,
                # Omit parent to test uniqueness constraint
                'status': LocationStatusChoices.STATUS_PLANNED,
            },
        ]


class RackGroupTestCase(APIViewTestCases.APIViewTestCase):
    model = RackGroup
    brief_fields = ['description', 'display', 'id', 'name', 'rack_count', 'slug', 'url']
    create_data = [
        {
            'name': 'Rack Group 4',
            'slug': 'rack-group-4',
        },
        {
            'name': 'Rack Group 5',
            'slug': 'rack-group-5',
        },
        {
            'name': 'Rack Group 6',
            'slug': 'rack-group-6',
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

        rack_groups = (
            RackGroup(name='Rack Group 1', slug='rack-group-1'),
            RackGroup(name='Rack Group 2', slug='rack-group-2'),
            RackGroup(name='Rack Group 3', slug='rack-group-3'),
        )
        RackGroup.objects.bulk_create(rack_groups)


class RackRoleTestCase(APIViewTestCases.APIViewTestCase):
    model = RackRole
    brief_fields = ['description', 'display', 'id', 'name', 'rack_count', 'slug', 'url']
    create_data = [
        {
            'name': 'Rack Role 4',
            'slug': 'rack-role-4',
            'color': 'ffff00',
        },
        {
            'name': 'Rack Role 5',
            'slug': 'rack-role-5',
            'color': 'ffff00',
        },
        {
            'name': 'Rack Role 6',
            'slug': 'rack-role-6',
            'color': 'ffff00',
        },
    ]
    bulk_update_data = {
        'description': 'New description',
    }
    bulk_update_invalid_data = {
        'color': 'not-a-color',
    }

    @classmethod
    def setUpTestData(cls):

        rack_roles = (
            RackRole(name='Rack Role 1', slug='rack-role-1', color='ff0000'),
            RackRole(name='Rack Role 2', slug='rack-role-2', color='00ff00'),
            RackRole(name='Rack Role 3', slug='rack-role-3', color='0000ff'),
        )
        RackRole.objects.bulk_create(rack_roles)


class RackTypeTestCase(APIViewTestCases.APIViewTestCase):
    model = RackType
    brief_fields = ['description', 'display', 'id', 'manufacturer', 'model', 'rack_count', 'slug', 'url']
    bulk_update_data = {
        'description': 'new description',
        'cooling_capability': RackCoolingCapabilityChoices.CAPABILITY_HYBRID,
        'cooling_capacity': 50,
    }
    bulk_update_invalid_data = {
        'form_factor': 'not-a-valid-form-factor',
    }
    user_permissions = ('dcim.view_manufacturer',)

    @classmethod
    def setUpTestData(cls):
        manufacturers = (
            Manufacturer(name='Manufacturer 1', slug='manufacturer-1'),
            Manufacturer(name='Manufacturer 2', slug='manufacturer-2'),
        )
        Manufacturer.objects.bulk_create(manufacturers)

        rack_types = (
            RackType(
                manufacturer=manufacturers[0],
                model='Rack Type 1',
                slug='rack-type-1',
                form_factor=RackFormFactorChoices.TYPE_CABINET,
            ),
            RackType(
                manufacturer=manufacturers[0],
                model='Rack Type 2',
                slug='rack-type-2',
                form_factor=RackFormFactorChoices.TYPE_CABINET,
            ),
            RackType(
                manufacturer=manufacturers[0],
                model='Rack Type 3',
                slug='rack-type-3',
                form_factor=RackFormFactorChoices.TYPE_CABINET,
            ),
        )
        RackType.objects.bulk_create(rack_types)

        cls.create_data = [
            {
                'manufacturer': manufacturers[1].pk,
                'model': 'Rack Type 4',
                'slug': 'rack-type-4',
                'form_factor': RackFormFactorChoices.TYPE_CABINET,
                'cooling_capability': RackCoolingCapabilityChoices.CAPABILITY_LIQUID_ONLY,
                'cooling_capacity': 80,
            },
            {
                'manufacturer': manufacturers[1].pk,
                'model': 'Rack Type 5',
                'slug': 'rack-type-5',
                'form_factor': RackFormFactorChoices.TYPE_CABINET,
                'cooling_capability': RackCoolingCapabilityChoices.CAPABILITY_HYBRID,
            },
            {
                'manufacturer': manufacturers[1].pk,
                'model': 'Rack Type 6',
                'slug': 'rack-type-6',
                'form_factor': RackFormFactorChoices.TYPE_CABINET,
            },
        ]

    def test_form_factor_required(self):
        """
        form_factor must be reported as required by OPTIONS, and a POST omitting it
        must be rejected with a normal "required" validation error rather than a
        model-level "cannot be blank" error.
        """
        self.add_permissions('dcim.add_racktype')

        response = self.client.options(self._get_list_url(), **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertTrue(response.data['actions']['POST']['form_factor']['required'])

        manufacturer = Manufacturer.objects.first()
        data = {
            'manufacturer': manufacturer.pk,
            'model': 'Rack Type Missing Form Factor',
            'slug': 'rack-type-missing-form-factor',
        }
        response = self.client.post(self._get_list_url(), data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data['form_factor'][0].code, 'required')


class RackTestCase(APIViewTestCases.APIViewTestCase):
    model = Rack
    brief_fields = ['description', 'device_count', 'display', 'id', 'name', 'url']
    bulk_update_data = {
        'status': 'planned',
    }
    bulk_update_invalid_data = {
        'status': 'not-a-valid-status',
    }
    user_permissions = ('dcim.view_site', )

    @classmethod
    def setUpTestData(cls):

        sites = (
            Site(name='Site 1', slug='site-1'),
            Site(name='Site 2', slug='site-2'),
        )
        Site.objects.bulk_create(sites)

        locations = (
            Location.objects.create(site=sites[0], name='Location 1', slug='location-1'),
            Location.objects.create(site=sites[1], name='Location 2', slug='location-2'),
        )

        rack_groups = (
            RackGroup(name='Rack Group 1', slug='rack-group-1'),
            RackGroup(name='Rack Group 2', slug='rack-group-2'),
        )
        RackGroup.objects.bulk_create(rack_groups)

        rack_roles = (
            RackRole(name='Rack Role 1', slug='rack-role-1', color='ff0000'),
            RackRole(name='Rack Role 2', slug='rack-role-2', color='00ff00'),
        )
        RackRole.objects.bulk_create(rack_roles)

        racks = (
            Rack(site=sites[0], location=locations[0], group=rack_groups[0], role=rack_roles[0], name='Rack 1'),
            Rack(site=sites[0], location=locations[0], group=rack_groups[0], role=rack_roles[0], name='Rack 2'),
            Rack(site=sites[0], location=locations[0], group=rack_groups[0], role=rack_roles[0], name='Rack 3'),
        )
        Rack.objects.bulk_create(racks)

        cls.create_data = [
            {
                'name': 'Test Rack 4',
                'site': sites[1].pk,
                'location': locations[1].pk,
                'group': rack_groups[1].pk,
                'role': rack_roles[1].pk,
            },
            {
                'name': 'Test Rack 5',
                'site': sites[1].pk,
                'location': locations[1].pk,
                'group': rack_groups[1].pk,
                'role': rack_roles[1].pk,
            },
            {
                'name': 'Test Rack 6',
                'site': sites[1].pk,
                'location': locations[1].pk,
                'group': rack_groups[1].pk,
                'role': rack_roles[1].pk,
            },
        ]

    def test_ordering_by_count_without_field(self):
        """Ordering by a count left out of the response still sorts by it."""
        self.add_permissions('dcim.view_rack')
        rack = Rack.objects.get(name='Rack 3')
        create_test_device('Device 1', site=rack.site, rack=rack)
        response = self.client.get(
            f'{self._get_list_url()}?ordering=-device_count,name&fields=id,name', **self.header
        )
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual([row['name'] for row in response.data['results']], ['Rack 3', 'Rack 1', 'Rack 2'])
        self.assertNotIn('device_count', response.data['results'][0])

    def test_get_rack_elevation(self):
        """
        GET a single rack elevation.
        """
        rack = Rack.objects.first()
        self.add_permissions('dcim.view_rack')
        url = reverse('dcim-api:rack-elevation', kwargs={'pk': rack.pk})

        # Retrieve all units
        response = self.client.get(url, **self.header)
        self.assertEqual(response.data['count'], 84)

        # Search for specific units
        response = self.client.get(f'{url}?q=3', **self.header)
        self.assertEqual(response.data['count'], 26)
        response = self.client.get(f'{url}?q=U3', **self.header)
        self.assertEqual(response.data['count'], 22)
        response = self.client.get(f'{url}?q=U10', **self.header)
        self.assertEqual(response.data['count'], 2)

    def test_get_rack_elevation_description_is_occupying_device_name(self):
        """
        Verify occupied rack units include the occupying device in their description.
        """
        rack = Rack.objects.first()
        self.add_permissions('dcim.view_rack', 'dcim.view_device')
        url = reverse('dcim-api:rack-elevation', kwargs={'pk': rack.pk})

        device = create_test_device(
            name='Device A',
            site=rack.site,
            rack=rack,
            position=40,
            face=DeviceFaceChoices.FACE_FRONT,
        )

        # Retrieve all units
        response = self.client.get(url, **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)

        occupied_unit = next(unit for unit in response.data['results'] if unit['name'] == 'U40')
        self.assertEqual(occupied_unit['device']['id'], device.pk)
        self.assertEqual(occupied_unit['description'], f'{device}')

        unoccupied_unit = next(unit for unit in response.data['results'] if unit['name'] == 'U39')
        self.assertEqual(unoccupied_unit['device'], None)
        self.assertEqual(unoccupied_unit['description'], None)

    def test_get_rack_elevation_svg(self):
        """
        GET a single rack elevation in SVG format.
        """
        rack = Rack.objects.first()
        self.add_permissions('dcim.view_rack')
        url = '{}?render=svg'.format(reverse('dcim-api:rack-elevation', kwargs={'pk': rack.pk}))

        response = self.client.get(url, **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(response.get('Content-Type'), 'image/svg+xml')

    def test_get_rack_elevation_svg_highlight(self):
        """
        Highlighting devices in an SVG rack elevation supports only exact matches on permitted fields.
        """
        rack = Rack.objects.first()
        tenant = Tenant.objects.create(name='Tenant 1', slug='tenant-1', description='SECRET')
        device1 = create_test_device('Device 1', site=rack.site, rack=rack, position=1, face='front', tenant=tenant)
        create_test_device('Device 2', site=rack.site, rack=rack, position=10, face='front')
        self.add_permissions('dcim.view_rack', 'dcim.view_device')
        url = reverse('dcim-api:rack-elevation', kwargs={'pk': rack.pk})

        def is_highlighted(*params):
            query = '&'.join(f'highlight={p}' for p in params)
            response = self.client.get(f'{url}?render=svg&{query}', **self.header)
            self.assertHttpStatus(response, status.HTTP_200_OK)
            return 'slot shaded' in response.content.decode()

        # Supported attributes
        self.assertTrue(is_highlighted(f'id:{device1.pk}'))
        self.assertTrue(is_highlighted('name:Device 1'))
        self.assertFalse(is_highlighted('name:Nonexistent'))

        # Related fields and lookup expressions must be ignored
        self.assertFalse(is_highlighted('tenant__description__startswith:S'))
        self.assertFalse(is_highlighted('tenant__description:SECRET'))
        self.assertFalse(is_highlighted('name__startswith:Device 1'))
        self.assertFalse(is_highlighted(f'tenant_id:{tenant.pk}'))

        # Malformed and invalid values must be ignored
        self.assertFalse(is_highlighted('id'))
        self.assertFalse(is_highlighted('id:foo'))
        self.assertFalse(is_highlighted('name:%00'))
        self.assertTrue(is_highlighted('id:foo', 'name:Device 1'))
        self.assertTrue(is_highlighted('name:%00', 'name:Device 1'))


class RackReservationTestCase(APIViewTestCases.APIViewTestCase):
    model = RackReservation
    brief_fields = ['description', 'display', 'id', 'status', 'units', 'url', 'user']
    bulk_update_data = {
        'description': 'New description',
    }
    bulk_update_invalid_data = {
        'status': 'not-a-valid-status',
    }
    user_permissions = ('dcim.view_rack', 'users.view_user')

    @classmethod
    def setUpTestData(cls):
        user = User.objects.create(username='user1', is_active=True)
        site = Site.objects.create(name='Test Site 1', slug='test-site-1')

        racks = (
            Rack(site=site, name='Rack 1'),
            Rack(site=site, name='Rack 2'),
        )
        Rack.objects.bulk_create(racks)

        rack_reservations = (
            RackReservation(
                rack=racks[0],
                units=[1, 2, 3],
                user=user,
                description='Reservation #1',
            ),
            RackReservation(
                rack=racks[0],
                units=[4, 5, 6],
                user=user,
                description='Reservation #2'
            ),
            RackReservation(
                rack=racks[0],
                units=[7, 8, 9],
                user=user,
                description='Reservation #3',
            ),
        )
        RackReservation.objects.bulk_create(rack_reservations)

        cls.create_data = [
            {
                'rack': racks[1].pk,
                'units': [10, 11, 12],
                'status': RackReservationStatusChoices.STATUS_ACTIVE,
                'user': user.pk,
                'description': 'Reservation #4',
            },
            {
                'rack': racks[1].pk,
                'units': [13, 14, 15],
                'status': RackReservationStatusChoices.STATUS_PENDING,
                'user': user.pk,
                'description': 'Reservation #5',
            },
            {
                'rack': racks[1].pk,
                'units': [16, 17, 18],
                'status': RackReservationStatusChoices.STATUS_STALE,
                'user': user.pk,
                'description': 'Reservation #6',
            },
        ]

    def test_unit_count(self):
        """unit_count should reflect the number of units in the reservation."""
        url = reverse('dcim-api:rackreservation-list')
        self.add_permissions('dcim.view_rackreservation')
        response = self.client.get(url, **self.header)
        self.assertHttpStatus(response, 200)
        for result in response.data['results']:
            self.assertEqual(result['unit_count'], len(result['units']))


class ManufacturerTestCase(APIViewTestCases.APIViewTestCase):
    model = Manufacturer
    brief_fields = ['description', 'display', 'id', 'name', 'slug', 'url']
    create_data = [
        {
            'name': 'Manufacturer 4',
            'slug': 'manufacturer-4',
        },
        {
            'name': 'Manufacturer 5',
            'slug': 'manufacturer-5',
        },
        {
            'name': 'Manufacturer 6',
            'slug': 'manufacturer-6',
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

        manufacturers = (
            Manufacturer(name='Manufacturer 1', slug='manufacturer-1'),
            Manufacturer(name='Manufacturer 2', slug='manufacturer-2'),
            Manufacturer(name='Manufacturer 3', slug='manufacturer-3'),
        )
        Manufacturer.objects.bulk_create(manufacturers)


class DeviceTypeTestCase(APIViewTestCases.APIViewTestCase):
    model = DeviceType
    brief_fields = ['description', 'device_count', 'display', 'id', 'manufacturer', 'model', 'slug', 'url']
    bulk_update_data = {
        'part_number': 'ABC123',
        'end_of_life': '2030-01-01',
    }
    bulk_update_invalid_data = {
        'airflow': 'not-a-valid-airflow',
    }
    user_permissions = ('dcim.view_manufacturer', )
    graphql_filter_tests = (
        GraphQLFilterTest(
            name='front_image__exact',
            filters='front_image: {exact: "devicetype-images/device-type-2-front.png"}',
            expected=lambda qs: qs.filter(model='Device Type 2'),
        ),
        GraphQLFilterTest(
            name='front_image__exact_empty',
            filters='front_image: {exact: ""}',
            expected=lambda qs: qs.filter(model__in=['Device Type 1', 'Device Type 3']),
        ),
        GraphQLFilterTest(
            name='front_image__contains',
            filters='front_image: {contains: "front.png"}',
            expected=lambda qs: qs.filter(model='Device Type 2'),
        ),
        GraphQLFilterTest(
            name='rear_image__exact',
            filters='rear_image: {exact: "devicetype-images/device-type-3-rear.png"}',
            expected=lambda qs: qs.filter(model='Device Type 3'),
        ),
        GraphQLFilterTest(
            name='rear_image__exact_empty',
            filters='rear_image: {exact: ""}',
            expected=lambda qs: qs.filter(model__in=['Device Type 1', 'Device Type 2']),
        ),
    )

    @classmethod
    def setUpTestData(cls):

        manufacturers = (
            Manufacturer(name='Manufacturer 1', slug='manufacturer-1'),
            Manufacturer(name='Manufacturer 2', slug='manufacturer-2'),
        )
        Manufacturer.objects.bulk_create(manufacturers)

        device_types = (
            DeviceType(manufacturer=manufacturers[0], model='Device Type 1', slug='device-type-1'),
            DeviceType(
                manufacturer=manufacturers[0],
                model='Device Type 2',
                slug='device-type-2',
                front_image='devicetype-images/device-type-2-front.png',
            ),
            DeviceType(
                manufacturer=manufacturers[0],
                model='Device Type 3',
                slug='device-type-3',
                rear_image='devicetype-images/device-type-3-rear.png',
            ),
        )
        DeviceType.objects.bulk_create(device_types)

        cls.create_data = [
            {
                'manufacturer': manufacturers[1].pk,
                'model': 'Device Type 4',
                'slug': 'device-type-4',
                'u_height': 0,
            },
            {
                'manufacturer': manufacturers[1].pk,
                'model': 'Device Type 5',
                'slug': 'device-type-5',
                'u_height': 0.5,
                'end_of_life': '2035-06-30',
            },
            {
                'manufacturer': manufacturers[1].pk,
                'model': 'Device Type 6',
                'slug': 'device-type-6',
                'u_height': 1,
            },
        ]

    def test_create_object_with_images(self):
        """
        Create a DeviceType with front/rear images via a multipart request.
        """
        self.add_permissions('dcim.add_devicetype')
        # A nested field is read from "<field>.id" in a multipart request
        data = {
            'manufacturer.id': Manufacturer.objects.first().pk,
            'model': 'Device Type 7',
            'slug': 'device-type-7',
            'front_image': create_test_image('front.png'),
            'rear_image': create_test_image('rear.png'),
        }

        with tempfile.TemporaryDirectory() as media_root, override_settings(MEDIA_ROOT=media_root):
            response = self.client.post(self._get_list_url(), data, format='multipart', **self.header)
            self.assertHttpStatus(response, status.HTTP_201_CREATED)
            device_type = DeviceType.objects.get(pk=response.data['id'])
            self.assertTrue(os.path.exists(device_type.front_image.path))
            self.assertTrue(os.path.exists(device_type.rear_image.path))

    def test_update_object_image(self):
        """
        Replace a DeviceType's front image via a multipart request, which should delete the original file.
        """
        self.add_permissions('dcim.change_devicetype')

        with tempfile.TemporaryDirectory() as media_root, override_settings(MEDIA_ROOT=media_root):
            device_type = DeviceType.objects.first()
            device_type.front_image = create_test_image('front.png')
            device_type.rear_image = create_test_image('rear.png')
            device_type.save()
            front_image_path = device_type.front_image.path
            rear_image_path = device_type.rear_image.path

            data = {
                'front_image': create_test_image('front2.png'),
            }
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.patch(
                    self._get_detail_url(device_type), data, format='multipart', **self.header
                )
            self.assertHttpStatus(response, status.HTTP_200_OK)
            device_type.refresh_from_db()
            self.assertFalse(os.path.exists(front_image_path))
            self.assertTrue(os.path.exists(device_type.front_image.path))
            self.assertNotEqual(device_type.front_image.path, front_image_path)
            self.assertTrue(os.path.exists(rear_image_path))


class ModuleTypeTestCase(APIViewTestCases.APIViewTestCase):
    model = ModuleType
    brief_fields = ['description', 'display', 'id', 'manufacturer', 'model', 'module_count', 'profile', 'url']
    bulk_update_data = {
        'part_number': 'ABC123',
        'end_of_life': '2030-01-01',
    }
    bulk_update_invalid_data = {
        'airflow': 'not-a-valid-airflow',
    }
    user_permissions = ('dcim.view_manufacturer', )
    graphql_filter_tests = (
        GraphQLFilterTest(
            name='front_image__exact',
            filters='front_image: {exact: "moduletype-images/front2.png"}',
            expected=lambda qs: qs.filter(model='Module Type 2'),
        ),
        GraphQLFilterTest(
            name='rear_image__exact',
            filters='rear_image: {exact: "moduletype-images/rear3.png"}',
            expected=lambda qs: qs.filter(model='Module Type 3'),
        ),
        GraphQLFilterTest(
            name='front_image__exact_empty',
            filters='front_image: {exact: ""}',
            expected=lambda qs: qs.filter(model__in=['Module Type 1', 'Module Type 3']),
        ),
    )

    @classmethod
    def setUpTestData(cls):

        manufacturers = (
            Manufacturer(name='Manufacturer 1', slug='manufacturer-1'),
            Manufacturer(name='Manufacturer 2', slug='manufacturer-2'),
        )
        Manufacturer.objects.bulk_create(manufacturers)

        module_types = (
            ModuleType(manufacturer=manufacturers[0], model='Module Type 1'),
            ModuleType(
                manufacturer=manufacturers[0],
                model='Module Type 2',
                front_image='moduletype-images/front2.png',
            ),
            ModuleType(
                manufacturer=manufacturers[0],
                model='Module Type 3',
                rear_image='moduletype-images/rear3.png',
            ),
        )
        ModuleType.objects.bulk_create(module_types)

        module_bay_types = (
            ModuleBayType(manufacturer=manufacturers[0], name='Module Bay Type 1', slug='module-bay-type-1'),
            ModuleBayType(manufacturer=manufacturers[0], name='Module Bay Type 2', slug='module-bay-type-2'),
        )
        ModuleBayType.objects.bulk_create(module_bay_types)
        for module_type in module_types:
            module_type.module_bay_types.set(module_bay_types)

        cls.create_data = [
            {
                'manufacturer': manufacturers[1].pk,
                'model': 'Module Type 4',
                'module_bay_types': [module_bay_types[0].pk, module_bay_types[1].pk],
            },
            {
                'manufacturer': manufacturers[1].pk,
                'model': 'Module Type 5',
                'end_of_life': '2035-06-30',
                'module_bay_types': [module_bay_types[0].pk],
            },
            {
                'manufacturer': manufacturers[1].pk,
                'model': 'Module Type 6',
            },
        ]

    def test_create_object_with_images(self):
        """
        Create a ModuleType with front/rear images via a multipart request.
        """
        self.add_permissions('dcim.add_moduletype')
        # A nested field is read from "<field>.id" in a multipart request
        data = {
            'manufacturer.id': Manufacturer.objects.first().pk,
            'model': 'Module Type 7',
            'front_image': create_test_image('front.png'),
            'rear_image': create_test_image('rear.png'),
        }

        with tempfile.TemporaryDirectory() as media_root, override_settings(MEDIA_ROOT=media_root):
            response = self.client.post(self._get_list_url(), data, format='multipart', **self.header)
            self.assertHttpStatus(response, status.HTTP_201_CREATED)
            module_type = ModuleType.objects.get(pk=response.data['id'])
            for image in (module_type.front_image, module_type.rear_image):
                self.assertTrue(os.path.exists(image.path))
                self.assertTrue(image.name.startswith('moduletype-images/'))

    def test_update_object_image(self):
        """
        Replace a ModuleType's front image via a multipart request, which should delete the original file.
        """
        self.add_permissions('dcim.change_moduletype')

        with tempfile.TemporaryDirectory() as media_root, override_settings(MEDIA_ROOT=media_root):
            module_type = ModuleType.objects.first()
            module_type.front_image = create_test_image('front.png')
            module_type.rear_image = create_test_image('rear.png')
            module_type.save()
            front_image_path = module_type.front_image.path
            rear_image_path = module_type.rear_image.path

            data = {
                'front_image': create_test_image('front2.png'),
            }
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.patch(
                    self._get_detail_url(module_type), data, format='multipart', **self.header
                )
            self.assertHttpStatus(response, status.HTTP_200_OK)
            module_type.refresh_from_db()
            self.assertFalse(os.path.exists(front_image_path))
            self.assertTrue(os.path.exists(module_type.front_image.path))
            self.assertNotEqual(module_type.front_image.path, front_image_path)
            self.assertTrue(os.path.exists(rear_image_path))

    def test_clear_object_image(self):
        """
        Clear a ModuleType's rear image via a JSON request, which should delete its file.
        """
        self.add_permissions('dcim.change_moduletype')

        with tempfile.TemporaryDirectory() as media_root, override_settings(MEDIA_ROOT=media_root):
            module_type = ModuleType.objects.first()
            module_type.front_image = create_test_image('front.png')
            module_type.rear_image = create_test_image('rear.png')
            module_type.save()
            front_image_path = module_type.front_image.path
            rear_image_path = module_type.rear_image.path

            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.patch(
                    self._get_detail_url(module_type), {'rear_image': None}, format='json', **self.header
                )
            self.assertHttpStatus(response, status.HTTP_200_OK)
            self.assertIsNone(response.data['rear_image'])
            module_type.refresh_from_db()
            self.assertFalse(module_type.rear_image)
            self.assertFalse(os.path.exists(rear_image_path))
            self.assertTrue(os.path.exists(front_image_path))


class ModuleTypeProfileTestCase(APIViewTestCases.APIViewTestCase):
    model = ModuleTypeProfile
    brief_fields = ['description', 'display', 'id', 'name', 'url']
    SCHEMAS = [
        {
            "properties": {
                "foo": {
                    "type": "string"
                }
            }
        },
        {
            "properties": {
                "foo": {
                    "type": "integer"
                }
            }
        },
        {
            "properties": {
                "foo": {
                    "type": "boolean"
                }
            }
        },
    ]
    create_data = [
        {
            'name': 'Module Type Profile 4',
            'schema': SCHEMAS[0],
        },
        {
            'name': 'Module Type Profile 5',
            'schema': SCHEMAS[1],
        },
        {
            'name': 'Module Type Profile 6',
            'schema': SCHEMAS[2],
        },
    ]
    bulk_update_data = {
        'description': 'New description',
        'comments': 'New comments',
    }
    bulk_update_invalid_data = {
        'owner': 99999,
    }

    @classmethod
    def setUpTestData(cls):
        module_type_profiles = (
            ModuleTypeProfile(
                name='Module Type Profile 1',
                schema=cls.SCHEMAS[0]
            ),
            ModuleTypeProfile(
                name='Module Type Profile 2',
                schema=cls.SCHEMAS[1]
            ),
            ModuleTypeProfile(
                name='Module Type Profile 3',
                schema=cls.SCHEMAS[2]
            ),
        )
        ModuleTypeProfile.objects.bulk_create(module_type_profiles)


class ModuleBayTypeTestCase(APIViewTestCases.APIViewTestCase):
    model = ModuleBayType
    brief_fields = ['color', 'description', 'display', 'id', 'manufacturer', 'name', 'slug', 'url']
    bulk_update_data = {
        'description': 'New description',
    }
    bulk_update_invalid_data = {
        'color': 'not-a-color',
    }

    @classmethod
    def setUpTestData(cls):
        manufacturers = (
            Manufacturer(name='Manufacturer 1', slug='manufacturer-1'),
            Manufacturer(name='Manufacturer 2', slug='manufacturer-2'),
        )
        Manufacturer.objects.bulk_create(manufacturers)

        module_bay_types = (
            ModuleBayType(manufacturer=manufacturers[0], name='Module Bay Type 1', slug='module-bay-type-1'),
            ModuleBayType(manufacturer=manufacturers[0], name='Module Bay Type 2', slug='module-bay-type-2'),
            ModuleBayType(manufacturer=manufacturers[0], name='Module Bay Type 3', slug='module-bay-type-3'),
        )
        ModuleBayType.objects.bulk_create(module_bay_types)

        cls.create_data = [
            {
                'manufacturer': manufacturers[1].pk,
                'name': 'Module Bay Type 4',
                'slug': 'module-bay-type-4',
            },
            {
                'manufacturer': manufacturers[1].pk,
                'name': 'Module Bay Type 5',
                'slug': 'module-bay-type-5',
            },
            {
                'manufacturer': manufacturers[1].pk,
                'name': 'Module Bay Type 6',
                'slug': 'module-bay-type-6',
            },
        ]


class ConsolePortTemplateTestCase(APIViewTestCases.APIViewTestCase):
    model = ConsolePortTemplate
    brief_fields = ['description', 'display', 'id', 'name', 'url']
    bulk_update_data = {
        'description': 'New description',
    }
    bulk_update_invalid_data = {
        'type': 'not-a-valid-type',
    }

    @classmethod
    def setUpTestData(cls):
        manufacturer = Manufacturer.objects.create(name='Test Manufacturer 1', slug='test-manufacturer-1')
        devicetype = DeviceType.objects.create(
            manufacturer=manufacturer, model='Device Type 1', slug='device-type-1'
        )
        moduletype = ModuleType.objects.create(
            manufacturer=manufacturer, model='Module Type 1'
        )

        console_port_templates = (
            ConsolePortTemplate(device_type=devicetype, name='Console Port Template 1'),
            ConsolePortTemplate(device_type=devicetype, name='Console Port Template 2'),
            ConsolePortTemplate(device_type=devicetype, name='Console Port Template 3'),
        )
        ConsolePortTemplate.objects.bulk_create(console_port_templates)

        cls.create_data = [
            {
                'device_type': devicetype.pk,
                'name': 'Console Port Template 4',
            },
            {
                'device_type': devicetype.pk,
                'name': 'Console Port Template 5',
            },
            {
                'module_type': moduletype.pk,
                'name': 'Console Port Template 6',
            },
            {
                'module_type': moduletype.pk,
                'name': 'Console Port Template 7',
            },
        ]


class ConsoleServerPortTemplateTestCase(APIViewTestCases.APIViewTestCase):
    model = ConsoleServerPortTemplate
    brief_fields = ['description', 'display', 'id', 'name', 'url']
    bulk_update_data = {
        'description': 'New description',
    }
    bulk_update_invalid_data = {
        'type': 'not-a-valid-type',
    }

    @classmethod
    def setUpTestData(cls):
        manufacturer = Manufacturer.objects.create(name='Test Manufacturer 1', slug='test-manufacturer-1')
        devicetype = DeviceType.objects.create(
            manufacturer=manufacturer, model='Device Type 1', slug='device-type-1'
        )
        moduletype = ModuleType.objects.create(
            manufacturer=manufacturer, model='Module Type 1'
        )

        console_server_port_templates = (
            ConsoleServerPortTemplate(device_type=devicetype, name='Console Server Port Template 1'),
            ConsoleServerPortTemplate(device_type=devicetype, name='Console Server Port Template 2'),
            ConsoleServerPortTemplate(device_type=devicetype, name='Console Server Port Template 3'),
        )
        ConsoleServerPortTemplate.objects.bulk_create(console_server_port_templates)

        cls.create_data = [
            {
                'device_type': devicetype.pk,
                'name': 'Console Server Port Template 4',
            },
            {
                'device_type': devicetype.pk,
                'name': 'Console Server Port Template 5',
            },
            {
                'module_type': moduletype.pk,
                'name': 'Console Server Port Template 6',
            },
            {
                'module_type': moduletype.pk,
                'name': 'Console Server Port Template 7',
            },
        ]


class PowerPortTemplateTestCase(APIViewTestCases.APIViewTestCase):
    model = PowerPortTemplate
    brief_fields = ['description', 'display', 'id', 'name', 'url']
    bulk_update_data = {
        'description': 'New description',
    }
    bulk_update_invalid_data = {
        'type': 'not-a-valid-type',
    }

    @classmethod
    def setUpTestData(cls):
        manufacturer = Manufacturer.objects.create(name='Test Manufacturer 1', slug='test-manufacturer-1')
        devicetype = DeviceType.objects.create(
            manufacturer=manufacturer, model='Device Type 1', slug='device-type-1'
        )
        moduletype = ModuleType.objects.create(
            manufacturer=manufacturer, model='Module Type 1'
        )

        power_port_templates = (
            PowerPortTemplate(device_type=devicetype, name='Power Port Template 1'),
            PowerPortTemplate(device_type=devicetype, name='Power Port Template 2'),
            PowerPortTemplate(device_type=devicetype, name='Power Port Template 3'),
        )
        PowerPortTemplate.objects.bulk_create(power_port_templates)

        cls.create_data = [
            {
                'device_type': devicetype.pk,
                'name': 'Power Port Template 4',
            },
            {
                'device_type': devicetype.pk,
                'name': 'Power Port Template 5',
            },
            {
                'module_type': moduletype.pk,
                'name': 'Power Port Template 6',
            },
            {
                'module_type': moduletype.pk,
                'name': 'Power Port Template 7',
            },
        ]


class PowerOutletTemplateTestCase(APIViewTestCases.APIViewTestCase):
    model = PowerOutletTemplate
    brief_fields = ['description', 'display', 'id', 'name', 'url']
    bulk_update_data = {
        'description': 'New description',
    }
    bulk_update_invalid_data = {
        'type': 'not-a-valid-type',
    }
    user_permissions = ('dcim.view_devicetype', )

    @classmethod
    def setUpTestData(cls):
        manufacturer = Manufacturer.objects.create(name='Test Manufacturer 1', slug='test-manufacturer-1')
        devicetype = DeviceType.objects.create(
            manufacturer=manufacturer, model='Device Type 1', slug='device-type-1'
        )
        moduletype = ModuleType.objects.create(
            manufacturer=manufacturer, model='Module Type 1'
        )

        power_port_templates = (
            PowerPortTemplate(device_type=devicetype, name='Power Port Template 1'),
            PowerPortTemplate(device_type=devicetype, name='Power Port Template 2'),
        )
        PowerPortTemplate.objects.bulk_create(power_port_templates)

        power_outlet_templates = (
            PowerOutletTemplate(device_type=devicetype, name='Power Outlet Template 1'),
            PowerOutletTemplate(device_type=devicetype, name='Power Outlet Template 2'),
            PowerOutletTemplate(device_type=devicetype, name='Power Outlet Template 3'),
        )
        PowerOutletTemplate.objects.bulk_create(power_outlet_templates)

        cls.create_data = [
            {
                'device_type': devicetype.pk,
                'name': 'Power Outlet Template 4',
                'power_port': power_port_templates[0].pk,
            },
            {
                'device_type': devicetype.pk,
                'name': 'Power Outlet Template 5',
                'power_port': power_port_templates[1].pk,
            },
            {
                'device_type': devicetype.pk,
                'name': 'Power Outlet Template 6',
                'power_port': None,
            },
            {
                'module_type': moduletype.pk,
                'name': 'Power Outlet Template 7',
            },
            {
                'module_type': moduletype.pk,
                'name': 'Power Outlet Template 8',
            },
        ]


class InterfaceTemplateTestCase(APIViewTestCases.APIViewTestCase):
    model = InterfaceTemplate
    brief_fields = ['description', 'display', 'id', 'name', 'url']
    bulk_update_data = {
        'description': 'New description',
    }
    bulk_update_invalid_data = {
        'poe_mode': 'not-a-valid-poe-mode',
    }

    @classmethod
    def setUpTestData(cls):
        manufacturer = Manufacturer.objects.create(name='Test Manufacturer 1', slug='test-manufacturer-1')
        devicetype = DeviceType.objects.create(
            manufacturer=manufacturer, model='Device Type 1', slug='device-type-1'
        )
        moduletype = ModuleType.objects.create(
            manufacturer=manufacturer, model='Module Type 1'
        )

        interface_templates = (
            InterfaceTemplate(device_type=devicetype, name='Interface Template 1', type='1000base-t'),
            InterfaceTemplate(device_type=devicetype, name='Interface Template 2', type='1000base-t'),
            # Interface Template 3 is channelized, so that channel subinterface templates may be bound to it
            InterfaceTemplate(device_type=devicetype, name='Interface Template 3', type='1000base-t', channels=4),
        )
        InterfaceTemplate.objects.bulk_create(interface_templates)
        channelized_parent = interface_templates[2]

        cls.create_data = [
            {
                'device_type': devicetype.pk,
                'name': 'Interface Template 4',
                'type': '1000base-t',
            },
            {
                'device_type': devicetype.pk,
                'name': 'Interface Template 5',
                'type': '1000base-t',
            },
            {
                'module_type': moduletype.pk,
                'name': 'Interface Template 6',
                'type': '1000base-t',
            },
            {
                'module_type': moduletype.pk,
                'name': 'Interface Template 7',
                'type': '1000base-t',
            },
            {
                # A channelized parent template
                'device_type': devicetype.pk,
                'name': 'Interface Template 8',
                'type': InterfaceTypeChoices.TYPE_40GE_QSFP_PLUS,
                'channels': 4,
            },
            {
                # A channel subinterface template bound to a channelized parent
                'device_type': devicetype.pk,
                'name': 'Interface Template 9',
                'type': InterfaceTypeChoices.TYPE_CHANNEL,
                'parent': channelized_parent.pk,
                'channel_id': 1,
            },
        ]


class FrontPortTemplateTestCase(APIViewTestCases.APIViewTestCase):
    model = FrontPortTemplate
    brief_fields = ['description', 'display', 'id', 'name', 'url']
    bulk_update_data = {
        'description': 'New description',
    }
    bulk_update_invalid_data = {
        'color': 'not-a-color',
    }
    user_permissions = ('dcim.view_rearporttemplate', )

    @classmethod
    def setUpTestData(cls):
        manufacturer = Manufacturer.objects.create(name='Test Manufacturer 1', slug='test-manufacturer-1')
        devicetype = DeviceType.objects.create(
            manufacturer=manufacturer, model='Device Type 1', slug='device-type-1'
        )
        moduletype = ModuleType.objects.create(
            manufacturer=manufacturer, model='Module Type 1'
        )

        rear_port_templates = (
            RearPortTemplate(device_type=devicetype, name='Rear Port Template 1', type=PortTypeChoices.TYPE_8P8C),
            RearPortTemplate(device_type=devicetype, name='Rear Port Template 2', type=PortTypeChoices.TYPE_8P8C),
            RearPortTemplate(device_type=devicetype, name='Rear Port Template 3', type=PortTypeChoices.TYPE_8P8C),
            RearPortTemplate(device_type=devicetype, name='Rear Port Template 4', type=PortTypeChoices.TYPE_8P8C),
            RearPortTemplate(device_type=devicetype, name='Rear Port Template 5', type=PortTypeChoices.TYPE_8P8C),
            RearPortTemplate(device_type=devicetype, name='Rear Port Template 6', type=PortTypeChoices.TYPE_8P8C),
        )
        RearPortTemplate.objects.bulk_create(rear_port_templates)
        front_port_templates = (
            FrontPortTemplate(device_type=devicetype, name='Front Port Template 1', type=PortTypeChoices.TYPE_8P8C),
            FrontPortTemplate(device_type=devicetype, name='Front Port Template 2', type=PortTypeChoices.TYPE_8P8C),
            FrontPortTemplate(module_type=moduletype, name='Front Port Template 3', type=PortTypeChoices.TYPE_8P8C),
        )
        FrontPortTemplate.objects.bulk_create(front_port_templates)
        PortTemplateMapping.objects.bulk_create([
            PortTemplateMapping(
                device_type=devicetype,
                front_port=front_port_templates[0],
                rear_port=rear_port_templates[0],
            ),
            PortTemplateMapping(
                device_type=devicetype,
                front_port=front_port_templates[1],
                rear_port=rear_port_templates[1],
            ),
            PortTemplateMapping(
                module_type=moduletype,
                front_port=front_port_templates[2],
                rear_port=rear_port_templates[2],
            ),
        ])

        cls.create_data = [
            {
                'device_type': devicetype.pk,
                'name': 'Front Port Template 3',
                'type': PortTypeChoices.TYPE_8P8C,
                'rear_ports': [
                    {
                        'position': 1,
                        'rear_port': rear_port_templates[3].pk,
                        'rear_port_position': 1,
                    },
                ],
            },
            {
                'device_type': devicetype.pk,
                'name': 'Front Port Template 4',
                'type': PortTypeChoices.TYPE_8P8C,
                'rear_ports': [
                    {
                        'position': 1,
                        'rear_port': rear_port_templates[4].pk,
                        'rear_port_position': 1,
                    },
                ],
            },
            {
                'module_type': moduletype.pk,
                'name': 'Front Port Template 7',
                'type': PortTypeChoices.TYPE_8P8C,
                'rear_ports': [
                    {
                        'position': 1,
                        'rear_port': rear_port_templates[5].pk,
                        'rear_port_position': 1,
                    },
                ],
            },
        ]

        cls.update_data = {
            'type': PortTypeChoices.TYPE_LC,
            'rear_ports': [
                {
                    'position': 1,
                    'rear_port': rear_port_templates[3].pk,
                    'rear_port_position': 1,
                },
            ],
        }

    def test_update_object(self):
        super().test_update_object()

        # Check that the port mapping was updated after modifying the front port template
        front_port_template = FrontPortTemplate.objects.get(name='Front Port Template 1')
        rear_port_template = RearPortTemplate.objects.get(name='Rear Port Template 4')
        self.assertTrue(
            PortTemplateMapping.objects.filter(
                front_port=front_port_template,
                front_port_position=1,
                rear_port=rear_port_template,
                rear_port_position=1,
            ).exists()
        )


class RearPortTemplateTestCase(APIViewTestCases.APIViewTestCase):
    model = RearPortTemplate
    brief_fields = ['description', 'display', 'id', 'name', 'url']
    bulk_update_data = {
        'description': 'New description',
    }
    bulk_update_invalid_data = {
        'color': 'not-a-color',
    }

    @classmethod
    def setUpTestData(cls):
        manufacturer = Manufacturer.objects.create(name='Test Manufacturer 1', slug='test-manufacturer-1')
        devicetype = DeviceType.objects.create(
            manufacturer=manufacturer, model='Device Type 1', slug='device-type-1'
        )
        moduletype = ModuleType.objects.create(
            manufacturer=manufacturer, model='Module Type 1'
        )

        front_port_templates = (
            FrontPortTemplate(device_type=devicetype, name='Front Port Template 1', type=PortTypeChoices.TYPE_8P8C),
            FrontPortTemplate(device_type=devicetype, name='Front Port Template 2', type=PortTypeChoices.TYPE_8P8C),
            FrontPortTemplate(module_type=moduletype, name='Front Port Template 3', type=PortTypeChoices.TYPE_8P8C),
            FrontPortTemplate(module_type=moduletype, name='Front Port Template 4', type=PortTypeChoices.TYPE_8P8C),
            FrontPortTemplate(module_type=moduletype, name='Front Port Template 5', type=PortTypeChoices.TYPE_8P8C),
            FrontPortTemplate(module_type=moduletype, name='Front Port Template 6', type=PortTypeChoices.TYPE_8P8C),
        )
        FrontPortTemplate.objects.bulk_create(front_port_templates)
        rear_port_templates = (
            RearPortTemplate(device_type=devicetype, name='Rear Port Template 1', type=PortTypeChoices.TYPE_8P8C),
            RearPortTemplate(device_type=devicetype, name='Rear Port Template 2', type=PortTypeChoices.TYPE_8P8C),
            RearPortTemplate(device_type=devicetype, name='Rear Port Template 3', type=PortTypeChoices.TYPE_8P8C),
        )
        RearPortTemplate.objects.bulk_create(rear_port_templates)
        PortTemplateMapping.objects.bulk_create([
            PortTemplateMapping(
                device_type=devicetype,
                front_port=front_port_templates[0],
                rear_port=rear_port_templates[0],
            ),
            PortTemplateMapping(
                device_type=devicetype,
                front_port=front_port_templates[1],
                rear_port=rear_port_templates[1],
            ),
            PortTemplateMapping(
                module_type=moduletype,
                front_port=front_port_templates[2],
                rear_port=rear_port_templates[2],
            ),
        ])

        cls.create_data = [
            {
                'device_type': devicetype.pk,
                'name': 'Rear Port Template 4',
                'type': PortTypeChoices.TYPE_8P8C,
                'front_ports': [
                    {
                        'position': 1,
                        'front_port': front_port_templates[3].pk,
                        'front_port_position': 1,
                    },
                ],
            },
            {
                'device_type': devicetype.pk,
                'name': 'Rear Port Template 5',
                'type': PortTypeChoices.TYPE_8P8C,
                'front_ports': [
                    {
                        'position': 1,
                        'front_port': front_port_templates[4].pk,
                        'front_port_position': 1,
                    },
                ],
            },
            {
                'module_type': moduletype.pk,
                'name': 'Rear Port Template 6',
                'type': PortTypeChoices.TYPE_8P8C,
                'front_ports': [
                    {
                        'position': 1,
                        'front_port': front_port_templates[5].pk,
                        'front_port_position': 1,
                    },
                ],
            },
        ]

        cls.update_data = {
            'type': PortTypeChoices.TYPE_LC,
            'front_ports': [
                {
                    'position': 1,
                    'front_port': front_port_templates[3].pk,
                    'front_port_position': 1,
                },
            ],
        }

    def test_update_object(self):
        super().test_update_object()

        # Check that the port mapping was updated after modifying the rear port template
        front_port_template = FrontPortTemplate.objects.get(name='Front Port Template 4')
        rear_port_template = RearPortTemplate.objects.get(name='Rear Port Template 1')
        self.assertTrue(
            PortTemplateMapping.objects.filter(
                front_port=front_port_template,
                front_port_position=1,
                rear_port=rear_port_template,
                rear_port_position=1,
            ).exists()
        )


class ModuleBayTemplateTestCase(APIViewTestCases.APIViewTestCase):
    model = ModuleBayTemplate
    brief_fields = ['description', 'display', 'enabled', 'id', 'name', 'url']
    bulk_update_data = {
        'description': 'New description',
    }
    bulk_update_invalid_data = {
        'device_type': 99999,
    }
    user_permissions = ('dcim.view_devicetype', )

    @classmethod
    def setUpTestData(cls):
        manufacturer = Manufacturer.objects.create(name='Test Manufacturer 1', slug='test-manufacturer-1')
        devicetype = DeviceType.objects.create(
            manufacturer=manufacturer,
            model='Device Type 1',
            slug='device-type-1',
            subdevice_role=SubdeviceRoleChoices.ROLE_PARENT
        )

        module_bay_templates = (
            ModuleBayTemplate(device_type=devicetype, name='Module Bay Template 1', enabled=True),
            ModuleBayTemplate(device_type=devicetype, name='Module Bay Template 2', enabled=False),
            ModuleBayTemplate(device_type=devicetype, name='Module Bay Template 3', enabled=True),
        )
        ModuleBayTemplate.objects.bulk_create(module_bay_templates)

        module_bay_types = (
            ModuleBayType(manufacturer=manufacturer, name='Module Bay Type 1', slug='module-bay-type-1'),
            ModuleBayType(manufacturer=manufacturer, name='Module Bay Type 2', slug='module-bay-type-2'),
        )
        ModuleBayType.objects.bulk_create(module_bay_types)
        for module_bay_template in module_bay_templates:
            module_bay_template.module_bay_types.set(module_bay_types)

        cls.create_data = [
            {
                'device_type': devicetype.pk,
                'name': 'Module Bay Template 4',
                'enabled': False,
                'module_bay_types': [module_bay_types[0].pk, module_bay_types[1].pk],
            },
            {
                'device_type': devicetype.pk,
                'name': 'Module Bay Template 5',
                'module_bay_types': [module_bay_types[0].pk],
            },
            {
                'device_type': devicetype.pk,
                'name': 'Module Bay Template 6',
            },
        ]


class DeviceBayTemplateTestCase(APIViewTestCases.APIViewTestCase):
    model = DeviceBayTemplate
    brief_fields = ['description', 'display', 'enabled', 'id', 'name', 'url']
    bulk_update_data = {
        'description': 'New description',
    }
    bulk_update_invalid_data = {
        'device_type': 99999,
    }
    user_permissions = ('dcim.view_devicetype', )

    @classmethod
    def setUpTestData(cls):
        manufacturer = Manufacturer.objects.create(name='Test Manufacturer 1', slug='test-manufacturer-1')
        devicetype = DeviceType.objects.create(
            manufacturer=manufacturer,
            model='Device Type 1',
            slug='device-type-1',
            subdevice_role=SubdeviceRoleChoices.ROLE_PARENT
        )

        device_bay_templates = (
            DeviceBayTemplate(device_type=devicetype, name='Device Bay Template 1', enabled=True),
            DeviceBayTemplate(device_type=devicetype, name='Device Bay Template 2', enabled=False),
            DeviceBayTemplate(device_type=devicetype, name='Device Bay Template 3', enabled=True),
        )
        DeviceBayTemplate.objects.bulk_create(device_bay_templates)

        cls.create_data = [
            {
                'device_type': devicetype.pk,
                'name': 'Device Bay Template 4',
                'enabled': False,
            },
            {
                'device_type': devicetype.pk,
                'name': 'Device Bay Template 5',
            },
            {
                'device_type': devicetype.pk,
                'name': 'Device Bay Template 6',
            },
        ]


class InventoryItemTemplateTestCase(APIViewTestCases.APIViewTestCase):
    model = InventoryItemTemplate
    brief_fields = ['_depth', 'description', 'display', 'id', 'name', 'url']
    bulk_update_data = {
        'description': 'New description',
    }
    bulk_update_invalid_data = {
        'role': 99999,
    }
    user_permissions = ('dcim.view_devicetype', 'dcim.view_manufacturer',)

    @classmethod
    def setUpTestData(cls):
        manufacturer = Manufacturer.objects.create(name='Test Manufacturer 1', slug='test-manufacturer-1')
        devicetype = DeviceType.objects.create(
            manufacturer=manufacturer,
            model='Device Type 1',
            slug='device-type-1'
        )
        role = InventoryItemRole.objects.create(name='Inventory Item Role 1', slug='inventory-item-role-1')

        inventory_item_templates = (
            InventoryItemTemplate(
                device_type=devicetype, name='Inventory Item Template 1', manufacturer=manufacturer, role=role
            ),
            InventoryItemTemplate(
                device_type=devicetype, name='Inventory Item Template 2', manufacturer=manufacturer, role=role
            ),
            InventoryItemTemplate(
                device_type=devicetype, name='Inventory Item Template 3', manufacturer=manufacturer, role=role
            ),
            InventoryItemTemplate(
                device_type=devicetype, name='Inventory Item Template 4', manufacturer=manufacturer, role=role
            ),
        )
        for item in inventory_item_templates:
            item.save()

        cls.create_data = [
            {
                'device_type': devicetype.pk,
                'name': 'Inventory Item Template 5',
                'manufacturer': manufacturer.pk,
                'role': role.pk,
                'parent': inventory_item_templates[3].pk,
            },
            {
                'device_type': devicetype.pk,
                'name': 'Inventory Item Template 6',
                'manufacturer': manufacturer.pk,
                'role': role.pk,
                'parent': inventory_item_templates[3].pk,
            },
            {
                'device_type': devicetype.pk,
                'name': 'Inventory Item Template 7',
                'manufacturer': manufacturer.pk,
                'role': role.pk,
                'parent': inventory_item_templates[3].pk,
            },
        ]

        other_device_type = DeviceType.objects.create(
            manufacturer=manufacturer,
            model='Device Type 2',
            slug='device-type-2'
        )
        cls.foreign_interface = InterfaceTemplate.objects.create(
            device_type=other_device_type, name='eth0', type=InterfaceTypeChoices.TYPE_1GE_FIXED
        )
        cls.foreign_parent = InventoryItemTemplate.objects.create(
            device_type=other_device_type, name='Chassis', manufacturer=manufacturer, role=role
        )

    @tag('regression')  # Ref: #23748
    def test_create_rejects_foreign_component(self):
        """A component template on another device type returns HTTP 400 and creates nothing."""
        self.add_permissions('dcim.add_inventoryitemtemplate', 'dcim.view_interfacetemplate')
        template_count = InventoryItemTemplate.objects.count()
        data = {
            'device_type': DeviceType.objects.get(slug='device-type-1').pk,
            'name': 'Optic',
            'component_type': 'dcim.interfacetemplate',
            'component_id': self.foreign_interface.pk,
        }

        response = self.client.post(self._get_list_url(), data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertIn('__all__', response.data)
        self.assertEqual(InventoryItemTemplate.objects.count(), template_count)

    @tag('regression')  # Ref: #23748
    def test_update_rejects_foreign_component(self):
        """A component template on another device type returns HTTP 400 and leaves the template unchanged."""
        self.add_permissions('dcim.change_inventoryitemtemplate', 'dcim.view_interfacetemplate')
        template = InventoryItemTemplate.objects.first()
        data = {
            'component_type': 'dcim.interfacetemplate',
            'component_id': self.foreign_interface.pk,
        }

        response = self.client.patch(self._get_detail_url(template), data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertIn('__all__', response.data)
        template.refresh_from_db()
        self.assertIsNone(template.component_type_id)
        self.assertIsNone(template.component_id)

    @tag('regression')  # Ref: #24022
    def test_graphql_template_without_manufacturer(self):
        """A template with no manufacturer returns a null manufacturer instead of failing the query."""
        self.add_permissions('dcim.view_inventoryitemtemplate')
        template = InventoryItemTemplate.objects.get(name='Inventory Item Template 1')
        template.manufacturer = None
        template.save()
        query = '{ inventory_item_template_list { name manufacturer { name } } }'

        response = self.client.post(reverse('graphql'), data={'query': query}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = response.json()
        self.assertNotIn('errors', data)
        manufacturers = {row['name']: row['manufacturer'] for row in data['data']['inventory_item_template_list']}
        self.assertIsNone(manufacturers['Inventory Item Template 1'])
        self.assertEqual(manufacturers['Inventory Item Template 2'], {'name': 'Test Manufacturer 1'})

    @tag('regression')  # Ref: #23896
    def test_create_rejects_foreign_parent(self):
        """A parent template on another device type returns HTTP 400 and creates nothing."""
        self.add_permissions('dcim.add_inventoryitemtemplate')
        template_count = InventoryItemTemplate.objects.count()
        data = {
            'device_type': DeviceType.objects.get(slug='device-type-1').pk,
            'name': 'Optic',
            'parent': self.foreign_parent.pk,
        }

        response = self.client.post(self._get_list_url(), data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertIn('parent', response.data)
        self.assertEqual(InventoryItemTemplate.objects.count(), template_count)

    @tag('regression')  # Ref: #23896
    def test_update_rejects_foreign_parent(self):
        """A parent template on another device type returns HTTP 400 and leaves the template unchanged."""
        self.add_permissions('dcim.change_inventoryitemtemplate')
        template = InventoryItemTemplate.objects.get(name='Inventory Item Template 1')
        data = {'parent': self.foreign_parent.pk}

        response = self.client.patch(self._get_detail_url(template), data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertIn('parent', response.data)
        template.refresh_from_db()
        self.assertIsNone(template.parent_id)


class DeviceRoleTestCase(APIViewTestCases.APIViewTestCase):
    model = DeviceRole
    brief_fields = [
        '_depth', 'description', 'device_count', 'display', 'id', 'name', 'slug', 'url', 'virtualmachine_count'
    ]
    create_data = [
        {
            'name': 'Device Role 4',
            'slug': 'device-role-4',
            'color': 'ffff00',
        },
        {
            'name': 'Device Role 5',
            'slug': 'device-role-5',
            'color': 'ffff00',
        },
        {
            'name': 'Device Role 6',
            'slug': 'device-role-6',
            'color': 'ffff00',
        },
    ]
    bulk_update_data = {
        'description': 'New description',
    }
    bulk_update_invalid_data = {
        'color': 'not-a-color',
    }

    @classmethod
    def setUpTestData(cls):

        DeviceRole.objects.create(name='Device Role 1', slug='device-role-1', color='ff0000')
        DeviceRole.objects.create(name='Device Role 2', slug='device-role-2', color='00ff00')
        DeviceRole.objects.create(name='Device Role 3', slug='device-role-3', color='0000ff')


class PlatformTestCase(APIViewTestCases.APIViewTestCase):
    model = Platform
    brief_fields = [
        '_depth', 'description', 'device_count', 'display', 'id', 'name', 'slug', 'url', 'virtualmachine_count',
    ]
    create_data = [
        {
            'name': 'Platform 4',
            'slug': 'platform-4',
        },
        {
            'name': 'Platform 5',
            'slug': 'platform-5',
        },
        {
            'name': 'Platform 6',
            'slug': 'platform-6',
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

        platforms = (
            Platform(name='Platform 1', slug='platform-1'),
            Platform(name='Platform 2', slug='platform-2'),
            Platform(name='Platform 3', slug='platform-3'),
        )
        for platform in platforms:
            platform.save()


class DeviceTestCase(Mixins.FieldPrefetchMixin, APIViewTestCases.APIViewTestCase):
    model = Device
    viewset = DeviceViewSet
    field_prefetch_cases = (
        'omit=parent_device', 'fields=id,parent_device&omit=parent_device', 'brief=1&omit=display',
        'brief=1&fields=id,config_context',
    )
    eager_prefetches = (
        'device_type__manufacturer',
        'virtual_chassis',
        Prefetch(
            'parent_bay__device',
            queryset=Device.objects.select_related('device_type__manufacturer', 'virtual_chassis'),
        ),
    )
    brief_fields = ['description', 'display', 'id', 'name', 'url']
    bulk_update_data = {
        'status': 'failed',
    }
    bulk_update_invalid_data = {
        'status': 'not-a-valid-status',
    }
    user_permissions = (
        'dcim.view_site', 'dcim.view_rack', 'dcim.view_location', 'dcim.view_devicerole', 'dcim.view_devicetype',
    )

    @classmethod
    def setUpTestData(cls):

        sites = (
            Site(name='Site 1', slug='site-1'),
            Site(name='Site 2', slug='site-2'),
        )
        Site.objects.bulk_create(sites)

        racks = (
            Rack(name='Rack 1', site=sites[0]),
            Rack(name='Rack 2', site=sites[1]),
        )
        Rack.objects.bulk_create(racks)

        manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1')

        device_types = (
            DeviceType(manufacturer=manufacturer, model='Device Type 1', slug='device-type-1'),
            DeviceType(manufacturer=manufacturer, model='Device Type 2', slug='device-type-2', u_height=2),
        )
        DeviceType.objects.bulk_create(device_types)

        roles = (
            DeviceRole(name='Device Role 1', slug='device-role-1', color='ff0000'),
            DeviceRole(name='Device Role 2', slug='device-role-2', color='00ff00'),
        )
        for role in roles:
            role.save()

        cluster_type = ClusterType.objects.create(name='Cluster Type 1', slug='cluster-type-1')

        clusters = (
            Cluster(name='Cluster 1', type=cluster_type),
            Cluster(name='Cluster 2', type=cluster_type),
        )
        Cluster.objects.bulk_create(clusters)

        devices = (
            Device(
                device_type=device_types[0],
                role=roles[0],
                name='Device 1',
                site=sites[0],
                rack=racks[0],
                cluster=clusters[0],
                local_context_data={'A': 1}
            ),
            Device(
                device_type=device_types[0],
                role=roles[0],
                name='Device 2',
                site=sites[0],
                rack=racks[0],
                cluster=clusters[0],
                local_context_data={'B': 2}
            ),
            Device(
                device_type=device_types[0],
                role=roles[0],
                name='Device 3',
                site=sites[0],
                rack=racks[0],
                cluster=clusters[0],
                local_context_data={'C': 3}
            ),
        )
        Device.objects.bulk_create(devices)

        cls.create_data = [
            {
                'device_type': device_types[1].pk,
                'role': roles[1].pk,
                'name': 'Test Device 4',
                'site': sites[1].pk,
                'rack': racks[1].pk,
                'cluster': clusters[1].pk,
            },
            {
                'device_type': device_types[1].pk,
                'role': roles[1].pk,
                'name': 'Test Device 5',
                'site': sites[1].pk,
                'rack': racks[1].pk,
                'cluster': clusters[1].pk,
            },
            {
                'device_type': device_types[1].pk,
                'role': roles[1].pk,
                'name': 'Test Device 6',
                'site': sites[1].pk,
                'rack': racks[1].pk,
                'cluster': clusters[1].pk,
            },
        ]

    def _create_field_prefetch_scopes(self):
        """Return filters for one and for two sites of parent, installed child and unnamed devices."""
        device = Device.objects.get(name='Device 1')
        parent_type = DeviceType.objects.create(
            manufacturer=device.device_type.manufacturer, model='Unit Parent Type', slug='unit-parent-type',
            subdevice_role=SubdeviceRoleChoices.ROLE_PARENT,
        )
        child_type = DeviceType.objects.create(
            manufacturer=device.device_type.manufacturer, model='Unit Child Type', slug='unit-child-type',
            subdevice_role=SubdeviceRoleChoices.ROLE_CHILD, u_height=0,
        )
        filters = []
        for i in range(2):
            site = Site.objects.create(name=f'Unit Site {i}', slug=f'unit-site-{i}')
            # The second parent is unnamed, so its display reads the device type and manufacturer
            parent = Device.objects.create(
                device_type=parent_type, role=device.role, site=site, name=f'Parent {i}' if i == 0 else None
            )
            child = Device.objects.create(device_type=child_type, role=device.role, site=site, name=f'Child {i}')
            DeviceBay.objects.create(device=parent, name='Bay 1', installed_device=child)
            # Unnamed, so its display reads the device type and manufacturer
            create_test_device(None, site=site)
            filters.append(f'site_id={site.pk}')
        return [filters[0], '&'.join(filters)]

    def _assert_parent_device_query_count(self, create_parent):
        """
        Assert that listing installed child devices loads their parents with the same number of queries however
        many children are listed, each installed in a parent created by `create_parent(index, site, device_type)`.
        """
        self.add_permissions('dcim.view_device')
        site = Site.objects.create(name='Parent Site', slug='parent-site')
        device = Device.objects.get(name='Device 1')
        parent_type = DeviceType.objects.create(
            manufacturer=device.device_type.manufacturer, model='Query Parent Type', slug='query-parent-type',
            subdevice_role=SubdeviceRoleChoices.ROLE_PARENT,
        )
        child_type = DeviceType.objects.create(
            manufacturer=device.device_type.manufacturer, model='Query Child Type', slug='query-child-type',
            subdevice_role=SubdeviceRoleChoices.ROLE_CHILD, u_height=0,
        )
        children, expected = [], {}
        for i in range(3):
            parent = create_parent(i, site, parent_type)
            child = Device.objects.create(device_type=child_type, role=device.role, site=site, name=f'Query Child {i}')
            DeviceBay.objects.create(device=parent, name='Bay 1', installed_device=child)
            children.append(child)
            expected[child.pk] = {'id': parent.pk, 'display': str(parent)}

        def check_results(objs, results):
            parents = {
                result['id']: {'id': result['parent_device']['id'], 'display': result['parent_device']['display']}
                for result in results
            }
            self.assertEqual(parents, {obj.pk: expected[obj.pk] for obj in objs})

        assert_list_query_count_is_constant(
            self,
            self._get_list_url(),
            lambda objs: {'id': [obj.pk for obj in objs], 'fields': 'id,parent_device'},
            children,
            check_results,
        )

    def test_list_objects_parent_device_query_count_named(self):
        """
        Listing children of named parents runs the same number of queries however many children are listed.
        """
        role = DeviceRole.objects.first()

        def create_parent(index, site, device_type):
            return Device.objects.create(
                device_type=device_type, role=role, site=site, name=f'Query Parent {index}'
            )

        self._assert_parent_device_query_count(create_parent)

    def test_list_objects_parent_device_query_count_unnamed(self):
        """
        Listing children of unnamed parents, displayed by their device type and manufacturer, runs the same number of
        queries however many children are listed.
        """
        role = DeviceRole.objects.first()

        def create_parent(index, site, device_type):
            return Device.objects.create(device_type=device_type, role=role, site=site, name=None)

        self._assert_parent_device_query_count(create_parent)

    def test_list_objects_parent_device_query_count_unnamed_virtual_chassis(self):
        """
        Listing children of unnamed parents in a virtual chassis, displayed by their virtual chassis and position,
        runs the same number of queries however many children are listed.
        """
        role = DeviceRole.objects.first()

        def create_parent(index, site, device_type):
            virtual_chassis = VirtualChassis.objects.create(name=f'Query Chassis {index}')
            return Device.objects.create(
                device_type=device_type, role=role, site=site, name=None,
                virtual_chassis=virtual_chassis, vc_position=1,
            )

        self._assert_parent_device_query_count(create_parent)

    def test_config_context_read_without_copy(self):
        """
        REST and GraphQL read cached config context without copying it.
        """
        self.add_permissions('dcim.view_device')
        Device.objects.filter(name='Device 1').update(_config_context_data={'A': 'cached'})
        Device.objects.filter(name='Device 2').update(_config_context_data={})
        # Device 3 has no cache and renders its local context data
        expected = {'Device 1': {'A': 'cached'}, 'Device 2': {}, 'Device 3': {'C': 3}}
        query = '{ device_list { name config_context } }'

        with patch('extras.models.configs.copy', wraps=copy) as copy_module:
            rest = self.client.get(self._get_list_url(), **self.header)
            graphql = self.client.post(reverse('graphql'), data={'query': query}, format='json', **self.header)
        copy_module.deepcopy.assert_not_called()

        self.assertHttpStatus(rest, status.HTTP_200_OK)
        self.assertEqual({row['name']: row['config_context'] for row in rest.data['results']}, expected)
        self.assertHttpStatus(graphql, status.HTTP_200_OK)
        data = graphql.json()
        self.assertNotIn('errors', data)
        self.assertEqual({row['name']: row['config_context'] for row in data['data']['device_list']}, expected)

    @tag('regression')  # Issue #23448
    def test_config_context_graphql_selection(self):
        """
        GraphQL annotates config context for devices with no cache however config_context is selected, including
        through fragments and nested relations, without a query per device.
        """
        self.add_permissions('dcim.view_device', 'dcim.view_interface')
        ConfigContext.objects.create(name='Config Context 1', weight=100, data={'foo': 123})
        for device in Device.objects.all():
            Interface.objects.create(device=device, name='eth0', type=InterfaceTypeChoices.TYPE_1GE_FIXED)
        Device.objects.update(_config_context_data=None)
        expected = {device.name: device.render_config_context() for device in Device.objects.all()}

        fragment = 'fragment F on DeviceType { name config_context }'
        queries = {
            'field': '{ device_list { name config_context } }',
            'inline fragment': '{ device_list { ... on DeviceType { name config_context } } }',
            'named fragment': f'{fragment} query {{ device_list {{ ...F }} }}',
            'nested field': '{ interface_list { device { name config_context } } }',
            'nested inline fragment': '{ interface_list { device { ... on DeviceType { name config_context } } } }',
            'nested named fragment': f'{fragment} query {{ interface_list {{ device {{ ...F }} }} }}',
        }
        for shape, query in queries.items():
            with self.subTest(shape=shape):
                with CaptureQueriesContext(connection) as captured:
                    response = self.client.post(
                        reverse('graphql'), data={'query': query}, format='json', **self.header
                    )
                self.assertHttpStatus(response, status.HTTP_200_OK)
                data = response.json()
                self.assertNotIn('errors', data)
                if shape.startswith('nested'):
                    rows = [row['device'] for row in data['data']['interface_list']]
                else:
                    rows = data['data']['device_list']
                self.assertEqual({row['name']: row['config_context'] for row in rows}, expected)
                # Rendered by the annotation in a single query, not one fallback query per device
                sql = [captured_query['sql'] for captured_query in captured.captured_queries]
                self.assertEqual(len([s for s in sql if '"extras_configcontext"' in s]), 1)

        # Not annotated when config_context is not selected
        with CaptureQueriesContext(connection) as captured:
            response = self.client.post(
                reverse('graphql'), data={'query': '{ device_list { name } }'}, format='json', **self.header
            )
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertNotIn('errors', response.json())
        for captured_query in captured.captured_queries:
            self.assertNotIn('"config_context_data"', captured_query['sql'])

    def test_config_context_included_by_default_in_list_view(self):
        """
        Check that config context data is included by default in the devices list.
        """
        self.add_permissions('dcim.view_device')
        url = reverse('dcim-api:device-list') + '?slug=device-with-context-data'
        response = self.client.get(url, **self.header)

        self.assertEqual(response.data['results'][0].get('config_context', {}).get('A'), 1)

    def test_config_context_not_loaded_when_omitted(self):
        """
        List and detail responses which omit config_context neither annotate it nor load the cached context.
        """
        self.add_permissions('dcim.view_device')
        device = Device.objects.get(name='Device 1')
        cases = (
            (self._get_list_url(), {'fields': 'id,name'}),
            (self._get_list_url(), {'omit': 'config_context'}),
            (self._get_list_url(), {'brief': 1}),
            (self._get_detail_url(device), {'fields': 'id,name'}),
        )
        for url, params in cases:
            with self.subTest(url=url, params=params):
                with CaptureQueriesContext(connection) as queries:
                    response = self.client.get(url, params, **self.header)
                self.assertHttpStatus(response, status.HTTP_200_OK)
                sql = '\n'.join(query['sql'] for query in queries.captured_queries)
                self.assertNotIn('"config_context_data"', sql)
                self.assertNotIn('"dcim_device"."_config_context_data"', sql)

    def test_config_context_loaded_when_requested(self):
        """
        Responses which include config_context read warm devices from the cache and cold devices from the
        annotation, without a query per device.
        """
        self.add_permissions('dcim.view_device')
        ConfigContext.objects.create(name='Config Context 1', weight=100, data={'foo': 123})
        Device.objects.filter(name='Device 1').update(_config_context_data={'foo': 'cached'})
        # fields takes precedence over omit, and both over brief
        for params in (
            {},
            {'fields': 'name,config_context'},
            {'fields': 'name,config_context', 'omit': 'config_context'},
            {'brief': 1, 'fields': 'name,config_context'},
            {'brief': 1, 'omit': 'comments'},
        ):
            with self.subTest(params=params):
                with CaptureQueriesContext(connection) as queries:
                    response = self.client.get(self._get_list_url(), params, **self.header)
                self.assertHttpStatus(response, status.HTTP_200_OK)
                contexts = {row['name']: row['config_context'] for row in response.data['results']}
                self.assertEqual(contexts, {
                    'Device 1': {'foo': 'cached'},
                    'Device 2': {'foo': 123, 'B': 2},
                    'Device 3': {'foo': 123, 'C': 3},
                })
                statements = [
                    query['sql'] for query in queries.captured_queries if '"extras_configcontext"' in query['sql']
                ]
                self.assertEqual(len(statements), 1)
                self.assertTrue(statements[0].startswith('SELECT "dcim_device"'))
                refreshes = [
                    query['sql'] for query in queries.captured_queries
                    if query['sql'].startswith('SELECT "dcim_device"."id", "dcim_device"."_config_context_data" FROM')
                ]
                self.assertEqual(refreshes, [])

    def test_export_template_loads_config_context(self):
        """
        An API export renders model instances, so it loads config context even when the request omits the field.
        """
        self.add_permissions('dcim.view_device', 'extras.view_exporttemplate')
        ConfigContext.objects.create(name='Config Context 1', weight=100, data={'foo': 123})
        Device.objects.filter(name='Device 1').update(_config_context_data={'foo': 'cached'})
        export_template = ExportTemplate.objects.create(
            name='Config Contexts',
            template_code=(
                '{% for device in queryset %}{{ device.name }}={{ device.get_config_context().foo }},{% endfor %}'
            ),
        )
        export_template.object_types.set([ObjectType.objects.get_for_model(Device)])

        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(
                self._get_list_url(), {'export': export_template.name, 'omit': 'config_context'}, **self.header
            )
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(response.content.decode(), 'Device 1=cached,Device 2=123,Device 3=123,')
        statements = [
            query['sql'] for query in queries.captured_queries if '"extras_configcontext"' in query['sql']
        ]
        self.assertEqual(len(statements), 1)
        self.assertTrue(statements[0].startswith('SELECT "dcim_device"'))
        refreshes = [
            query['sql'] for query in queries.captured_queries
            if query['sql'].startswith('SELECT "dcim_device"."id", "dcim_device"."_config_context_data" FROM')
        ]
        self.assertEqual(refreshes, [])

    def test_bulk_update_keeps_config_context_cache_loaded(self):
        """
        A bulk update which omits config_context loads the cache with the devices, not with a query per device.
        """
        self.add_permissions('dcim.change_device')
        data = [{'id': device.pk, 'description': 'New description'} for device in Device.objects.all()]

        with CaptureQueriesContext(connection) as queries:
            response = self.client.patch(
                f'{self._get_list_url()}?omit=config_context', data, format='json', **self.header
            )
        self.assertHttpStatus(response, status.HTTP_200_OK)
        # The change log snapshot and full_clean() would fetch a deferred cache once per device
        refreshes = [
            query['sql'] for query in queries.captured_queries
            if query['sql'].startswith('SELECT "dcim_device"."id", "dcim_device"."_config_context_data" FROM')
        ]
        self.assertEqual(refreshes, [])

    def test_unique_name_per_site_constraint(self):
        """
        Check that creating a device with a duplicate name within a site fails.
        """
        device = Device.objects.first()
        data = {
            'device_type': device.device_type.pk,
            'role': device.role.pk,
            'site': device.site.pk,
            'name': device.name,
        }

        self.add_permissions('dcim.add_device')
        url = reverse('dcim-api:device-list')
        response = self.client.post(url, data, format='json', **self.header)

        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)

    def test_rack_fit(self):
        """
        Check that creating multiple devices with overlapping position fails.
        """
        device = Device.objects.first()
        device_type = DeviceType.objects.all()[1]
        data = [
            {
                'device_type': device_type.pk,
                'role': device.role.pk,
                'site': device.site.pk,
                'name': 'Test Device 7',
                'rack': device.rack.pk,
                'face': 'front',
                'position': 1
            },
            {
                'device_type': device_type.pk,
                'role': device.role.pk,
                'site': device.site.pk,
                'name': 'Test Device 8',
                'rack': device.rack.pk,
                'face': 'front',
                'position': 2
            }
        ]

        self.add_permissions('dcim.add_device')
        url = reverse('dcim-api:device-list')
        response = self.client.post(url, data, format='json', **self.header)

        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)

    def test_web_mercator_coordinates(self):
        """
        Web Mercator coordinates are calculated from the GPS coordinates and cannot be written.
        """
        self.add_permissions('dcim.change_device')
        device = Device.objects.first()
        data = {
            'latitude': 40.7128,
            'longitude': -74.006,
            'mercator_x': 1,
            'mercator_y': 1,
        }
        response = self.client.patch(self._get_detail_url(device), data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(response.data['mercator_x'], -8238310.24)
        self.assertEqual(response.data['mercator_y'], 4970071.58)

    def test_create_device_replicates_components(self):
        """
        Creating a device without specifying replicate_components should instantiate its device type's components.
        """
        self.add_permissions('dcim.add_device')
        device_type = DeviceType.objects.get(slug='device-type-1')
        InterfaceTemplate.objects.create(device_type=device_type, name='eth0', type='1000base-t')
        data = {
            'device_type': device_type.pk,
            'role': DeviceRole.objects.first().pk,
            'site': Site.objects.first().pk,
            'name': 'Replication Test Device',
        }

        response = self.client.post(self._get_list_url(), data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_201_CREATED)
        self.assertNotIn('replicate_components', response.data)
        device = Device.objects.get(pk=response.data['id'])
        self.assertTrue(device.interfaces.filter(name='eth0').exists())

    def test_create_device_without_replicating_components(self):
        """
        Creating a device with replicate_components=False should skip instantiation of its device type's components.
        """
        self.add_permissions('dcim.add_device', 'extras.view_tag')
        device_type = DeviceType.objects.get(slug='device-type-1')
        InterfaceTemplate.objects.create(device_type=device_type, name='eth0', type='1000base-t')
        tag = Tag.objects.create(name='Tag 1', slug='tag-1')
        data = [
            {
                'device_type': device_type.pk,
                'role': DeviceRole.objects.first().pk,
                'site': Site.objects.first().pk,
                'name': f'No Replication Test Device {i}',
                'tags': [{'name': tag.name}],
                'replicate_components': False,
            }
            for i in range(1, 3)
        ]

        response = self.client.post(self._get_list_url(), data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_201_CREATED)
        for device in Device.objects.filter(pk__in=[d['id'] for d in response.data]):
            self.assertFalse(device.interfaces.exists())
            self.assertEqual(list(device.tags.all()), [tag])

    def test_list_objects_reuse_parent_device_serializers(self):
        """Installed child devices share one nested parent serializer pair per request."""
        self.add_permissions('dcim.view_device')
        device = Device.objects.get(name='Device 1')
        manufacturer = device.device_type.manufacturer
        parent_type = DeviceType.objects.create(
            manufacturer=manufacturer, model='Parent Type', slug='parent-type',
            subdevice_role=SubdeviceRoleChoices.ROLE_PARENT,
        )
        child_type = DeviceType.objects.create(
            manufacturer=manufacturer, model='Child Type', slug='child-type',
            subdevice_role=SubdeviceRoleChoices.ROLE_CHILD, u_height=0,
        )
        parent = Device.objects.create(device_type=parent_type, role=device.role, site=device.site, name='Parent')
        children = []
        for i in (1, 2):
            child = Device.objects.create(
                device_type=child_type, role=device.role, site=device.site, name=f'Child {i}'
            )
            DeviceBay.objects.create(device=parent, name=f'Bay {i}', installed_device=child)
            children.append(child.pk)
        url = reverse('dcim-api:device-list')

        def get(ids, host):
            with (
                patch.object(
                    NestedDeviceSerializer, '__init__', autospec=True, side_effect=NestedDeviceSerializer.__init__
                ) as device_init,
                patch.object(
                    NestedDeviceBaySerializer, '__init__', autospec=True, side_effect=NestedDeviceBaySerializer.__init__
                ) as bay_init,
            ):
                response = self.client.get(
                    url, {'id': ids, 'fields': 'name,parent_device'}, HTTP_HOST=host, **self.header
                )
            self.assertHttpStatus(response, status.HTTP_200_OK)
            constructions = (device_init.call_count, bay_init.call_count)
            return constructions, {row['name']: row['parent_device'] for row in response.data['results']}

        one, _ = get(children[:1], 'a.example.com')
        three, parents = get([*children, device.pk], 'b.example.com')
        self.assertEqual(one, three)
        self.assertIsNone(parents['Device 1'])
        for i in (1, 2):
            self.assertEqual(parents[f'Child {i}']['id'], parent.pk)
            self.assertEqual(parents[f'Child {i}']['device_bay']['name'], f'Bay {i}')
            self.assertTrue(parents[f'Child {i}']['url'].startswith('http://b.example.com/'))

    def test_render_config(self):
        configtemplate = ConfigTemplate.objects.create(
            name='Config Template 1',
            template_code='Config for device {{ device.name }}'
        )

        device = Device.objects.first()
        device.config_template = configtemplate
        device.save()

        self.add_permissions('dcim.render_config_device', 'dcim.view_device')
        url = reverse('dcim-api:device-render-config', kwargs={'pk': device.pk})
        response = self.client.post(url, {}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(response.data['content'], f'Config for device {device.name}')

    @override_settings(TEMPLATE_RENDERING={'config_templates': 'restricted'})
    def test_render_config_restricted(self):
        configtemplate = ConfigTemplate.objects.create(
            name='Config Template 1',
            template_code='{{ device.name }} {{ device.site.slug }} {{ extra }}'
        )
        device = Device.objects.first()
        device.config_template = configtemplate
        device.save()

        self.add_permissions('dcim.render_config_device', 'dcim.view_device', 'dcim.view_site')
        url = reverse('dcim-api:device-render-config', kwargs={'pk': device.pk})
        response = self.client.post(url, {'extra': 'abc'}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(response.data['content'], f'{device.name} {device.site.slug} abc')

        # The template sees only the objects the user is permitted to view
        self.assertTrue(Manufacturer.objects.exists())
        configtemplate.template_code = '{{ query("dcim.device").count() }} {{ query("dcim.manufacturer").count() }}'
        configtemplate.save()
        response = self.client.post(url, {}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(response.data['content'], f'{Device.objects.count()} 0')

    def test_render_config_matches_model(self):
        """
        The rendered config returned by the REST API matches the output of Device.render_config().
        """
        device = Device.objects.first()
        device.config_template = ConfigTemplate.objects.create(
            name='Config Template 1',
            template_code='hostname {{ device.name }}\nntp server {{ ntp_server }}\nsyslog {{ syslog_server }}\n'
        )
        device.local_context_data = {'ntp_server': '192.0.2.1'}
        device.save()

        self.add_permissions('dcim.render_config_device', 'dcim.view_device')
        url = reverse('dcim-api:device-render-config', kwargs={'pk': device.pk})
        data = {'syslog_server': '192.0.2.2', 'device': 'spoofed'}
        response = self.client.post(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(
            response.data['content'],
            f'hostname {device.name}\nntp server 192.0.2.1\nsyslog 192.0.2.2'
        )
        self.assertEqual(
            response.data['content'],
            Device.objects.get(pk=device.pk).render_config(extra_context=data)
        )

    def test_render_config_leaves_config_context_cache_unchanged(self):
        """
        A config template which mutates nested context data leaves the cached config context unchanged.
        """
        configtemplate = ConfigTemplate.objects.create(
            name='Config Template 1',
            template_code="{{ servers.append('192.0.2.2') or '' }}{{ servers|join(',') }}"
        )
        device = Device.objects.first()
        device.config_template = configtemplate
        device.save()
        Device.objects.filter(pk=device.pk).update(_config_context_data={'servers': ['192.0.2.1']})

        self.add_permissions('dcim.render_config_device', 'dcim.view_device')
        url = reverse('dcim-api:device-render-config', kwargs={'pk': device.pk})
        with patch.object(
            Device, 'get_config_context', autospec=True, side_effect=Device.get_config_context
        ) as get_config_context:
            response = self.client.post(url, {}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(response.data['content'], '192.0.2.1,192.0.2.2')
        # A leak would only show on the view's in-memory instance
        instance = get_config_context.call_args.args[0]
        self.assertEqual(instance._config_context_data, {'servers': ['192.0.2.1']})

    def test_render_config_without_permission(self):
        configtemplate = ConfigTemplate.objects.create(
            name='Config Template 1',
            template_code='Config for device {{ device.name }}'
        )

        device = Device.objects.first()
        device.config_template = configtemplate
        device.save()

        # No permissions added - user has no render_config permission
        url = reverse('dcim-api:device-render-config', kwargs={'pk': device.pk})
        response = self.client.post(url, {}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_404_NOT_FOUND)

    def test_render_config_token_write_enabled(self):
        configtemplate = ConfigTemplate.objects.create(
            name='Config Template 1',
            template_code='Config for device {{ device.name }}'
        )

        device = Device.objects.first()
        device.config_template = configtemplate
        device.save()

        self.add_permissions('dcim.render_config_device', 'dcim.view_device')
        url = reverse('dcim-api:device-render-config', kwargs={'pk': device.pk})

        # Request without token auth should fail with PermissionDenied
        response = self.client.post(url, {}, format='json')
        self.assertHttpStatus(response, status.HTTP_403_FORBIDDEN)

        # Create token with write_enabled=False
        token = Token.objects.create(version=2, user=self.user, write_enabled=False)
        token_header = f'Bearer {TOKEN_PREFIX}{token.key}.{token.token}'

        # Request with write-disabled token should fail
        response = self.client.post(url, {}, format='json', HTTP_AUTHORIZATION=token_header)
        self.assertHttpStatus(response, status.HTTP_403_FORBIDDEN)

        # Enable write and retry
        token.write_enabled = True
        token.save()
        response = self.client.post(url, {}, format='json', HTTP_AUTHORIZATION=token_header)
        self.assertHttpStatus(response, status.HTTP_200_OK)

    def test_list_object_includes_nat_inside_on_primary_ip(self):
        device = create_test_device('natted-device')
        interface = Interface.objects.create(device=device, name='eth0', type='other')

        real_ip, nat_ip = create_test_nat_ip_pair(
            real_address='10.0.0.10/32',
            nat_address='198.51.100.10/32',
            inside_interface=interface,
        )

        device.primary_ip4 = nat_ip
        device.save()

        self.add_permissions('dcim.view_device', 'ipam.view_ipaddress')
        response = self.client.get(f'{self._get_list_url()}?id={device.pk}', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)

        result = response.data['results'][0]
        for field in ('primary_ip', 'primary_ip4'):
            self.assertEqual(result[field]['address'], str(nat_ip.address))
            self.assertEqual(result[field]['nat_inside']['address'], str(real_ip.address))
            self.assertEqual(result[field]['nat_outside'], [])

    def test_get_object_includes_nat_outside_on_primary_ip(self):
        device = create_test_device('real-ip-device')
        interface = Interface.objects.create(device=device, name='eth0', type='other')

        real_ip, nat_ip = create_test_nat_ip_pair(
            real_address='10.0.0.11/32',
            nat_address='198.51.100.11/32',
            inside_interface=interface,
        )

        device.primary_ip4 = real_ip
        device.save()

        self.add_permissions('dcim.view_device', 'ipam.view_ipaddress')
        response = self.client.get(
            self._get_detail_url(device),
            **self.header,
        )
        self.assertHttpStatus(response, status.HTTP_200_OK)

        for field in ('primary_ip', 'primary_ip4'):
            self.assertEqual(response.data[field]['address'], str(real_ip.address))
            self.assertIsNone(response.data[field]['nat_inside'])
            self.assertCountEqual(
                [ip['address'] for ip in response.data[field]['nat_outside']],
                [str(nat_ip.address)],
            )

    def test_get_object_includes_nat_on_oob_ip(self):
        device = create_test_device('oob-nat-device')
        interface = Interface.objects.create(device=device, name='oob0', type='other')

        real_ip, nat_ip = create_test_nat_ip_pair(
            real_address='10.0.0.12/32',
            nat_address='198.51.100.12/32',
            inside_interface=interface,
        )

        device.oob_ip = nat_ip
        device.save()

        self.add_permissions('dcim.view_device', 'ipam.view_ipaddress')
        response = self.client.get(
            self._get_detail_url(device),
            **self.header,
        )
        self.assertHttpStatus(response, status.HTTP_200_OK)

        self.assertEqual(response.data['oob_ip']['address'], str(nat_ip.address))
        self.assertEqual(response.data['oob_ip']['nat_inside']['address'], str(real_ip.address))
        self.assertEqual(response.data['oob_ip']['nat_outside'], [])

    def test_get_object_includes_dns_name_on_primary_ip(self):
        device = create_test_device('dns-device')
        interfaces = (
            Interface.objects.create(device=device, name='eth0', type='other'),
            Interface.objects.create(device=device, name='eth1', type='other'),
        )

        ip4 = IPAddress(address='192.0.2.10/32', dns_name='device4.example.com')
        ip4.assigned_object = interfaces[0]
        ip4.save()
        ip6 = IPAddress(address='2001:db8::10/128', dns_name='device6.example.com')
        ip6.assigned_object = interfaces[1]
        ip6.save()

        device.primary_ip4 = ip4
        device.primary_ip6 = ip6
        device.save()

        self.add_permissions('dcim.view_device', 'ipam.view_ipaddress')
        response = self.client.get(
            f'{self._get_detail_url(device)}?exclude=config_context',
            **self.header,
        )
        self.assertHttpStatus(response, status.HTTP_200_OK)

        self.assertEqual(response.data['primary_ip4']['dns_name'], 'device4.example.com')
        self.assertEqual(response.data['primary_ip6']['dns_name'], 'device6.example.com')
        self.assertIn(
            response.data['primary_ip']['dns_name'],
            ('device4.example.com', 'device6.example.com'),
        )

    def test_get_object_includes_dns_name_on_oob_ip(self):
        device = create_test_device('dns-oob-device')
        interface = Interface.objects.create(device=device, name='oob0', type='other')

        ip = IPAddress(address='192.0.2.20/32', dns_name='oob.example.com')
        ip.assigned_object = interface
        ip.save()

        device.oob_ip = ip
        device.save()

        self.add_permissions('dcim.view_device', 'ipam.view_ipaddress')
        response = self.client.get(
            f'{self._get_detail_url(device)}?exclude=config_context',
            **self.header,
        )
        self.assertHttpStatus(response, status.HTTP_200_OK)

        self.assertEqual(response.data['oob_ip']['dns_name'], 'oob.example.com')

    @tag('regression')  # Issue #23274
    def test_create_rejects_ips_of_other_devices(self):
        """Creating a device with a primary or OOB IP on another device's interface returns HTTP 400."""
        device = create_test_device('ip-owner-device')
        interface = Interface.objects.create(device=device, name='eth0', type='other')
        ip4 = IPAddress.objects.create(address='192.0.2.1/24', assigned_object=interface)
        ip6 = IPAddress.objects.create(address='2001:db8::1/64', assigned_object=interface)

        self.add_permissions('dcim.add_device')
        for field, ip in (('primary_ip4', ip4), ('primary_ip6', ip6), ('oob_ip', ip4)):
            with self.subTest(field=field):
                data = {
                    'device_type': device.device_type.pk,
                    'role': device.role.pk,
                    'site': device.site.pk,
                    'name': f'new-device-{field}',
                    field: ip.pk,
                }
                response = self.client.post(self._get_list_url(), data, format='json', **self.header)
                self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
                self.assertIn(field, response.data)

    def test_render_config_with_config_template_id(self):
        default_template = ConfigTemplate.objects.create(
            name='Default Template',
            template_code='Default config for {{ device.name }}'
        )
        override_template = ConfigTemplate.objects.create(
            name='Override Template',
            template_code='Override config for {{ device.name }}'
        )

        device = Device.objects.first()
        device.config_template = default_template
        device.save()

        self.add_permissions('dcim.render_config_device', 'dcim.view_device', 'extras.view_configtemplate')
        url = reverse('dcim-api:device-render-config', kwargs={'pk': device.pk})

        # Render with override template
        response = self.client.post(url, {'config_template_id': override_template.pk}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(response.data['content'], f'Override config for {device.name}')

        # Render with nonexistent config_template_id
        response = self.client.post(url, {'config_template_id': 999999}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)

        # Render with non-integer config_template_id
        response = self.client.post(url, {'config_template_id': 'abc'}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)

        # Without view_configtemplate permission, override template should not be accessible
        self.remove_permissions('extras.view_configtemplate')
        response = self.client.post(url, {'config_template_id': override_template.pk}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)

    def test_bulk_create_objects_validation_error(self):
        """
        POST a set of Device objects where the first passes and the second fails validation. The
        response should report only the failed object, and no objects should be created despite
        the first item passing (atomic rollback).
        """
        obj_perm = ObjectPermission(name='Test permission', actions=['add'])
        obj_perm.save()
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(self.model))

        initial_count = self._get_queryset().count()
        # First item is valid; second is empty (missing required fields) and will fail
        response = self.client.post(
            self._get_list_url(),
            [self.create_data[0], {}],
            format='json',
            **self.header,
        )

        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            self._get_queryset().count(), initial_count,
            'No objects should be created when any sibling fails validation',
        )
        self.assertIn('detail', response.data)
        self.assertIn('errors', response.data)
        self.assertEqual(len(response.data['errors']), 1)
        # Second item failed validation — first item succeeded so it's omitted
        self.assertEqual(response.data['errors'][0]['index'], 1)
        self.assertIn('errors', response.data['errors'][0])

    def test_bulk_create_objects_abort_request(self):
        """
        POST a set of Device objects where a signal receiver raises AbortRequest for more than one
        of them. Each failure must be correlated to its position in the request (proving the batch
        continues past the first abort) and no object may be created.
        """
        # This tag may only be assigned to Regions, so assigning it to a Device raises AbortRequest
        # from extras.signals.validate_assigned_tags.
        restricted_tag = Tag.objects.create(name='Regions Only', slug='regions-only')
        restricted_tag.object_types.set([ObjectType.objects.get_for_model(Region)])

        obj_perm = ObjectPermission(name='Test permission', actions=['add'])
        obj_perm.save()
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(self.model))
        self.add_permissions('extras.view_tag')

        initial_count = self._get_queryset().count()
        data = [
            {**self.create_data[0], 'tags': [{'name': 'Regions Only'}]},
            {**self.create_data[1], 'tags': [{'name': 'Regions Only'}]},
        ]
        response = self.client.post(self._get_list_url(), data, format='json', **self.header)

        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertIn('detail', response.data)
        self.assertEqual([e['index'] for e in response.data['errors']], [0, 1])
        for error in response.data['errors']:
            self.assertIsInstance(error['errors']['__all__'], list)

        self.assertEqual(
            self._get_queryset().count(), initial_count,
            'No objects should be created when any sibling is aborted',
        )

    def test_field_prefetches_follow_requested_fields(self):
        """List and detail responses carry the declared prefetches of exactly the fields they include."""
        self.add_permissions('dcim.view_device')
        manufacturer = list(DeviceViewSet.field_prefetches[('display', 'config_context')])
        virtual_chassis = list(DeviceViewSet.field_prefetches[('display',)])
        parent = list(DeviceViewSet.field_prefetches[('parent_device',)])
        # fields takes precedence over omit, and both over brief
        cases = {
            '': manufacturer + virtual_chassis + parent,
            'brief=1': manufacturer + virtual_chassis,
            'fields=id,name': [],
            'fields=id,display': manufacturer + virtual_chassis,
            'fields=id,config_context': manufacturer,
            'fields=id,parent_device': parent,
            'omit=parent_device': manufacturer + virtual_chassis,
            'fields=id,parent_device&omit=parent_device': parent,
            'brief=1&omit=display': manufacturer + parent,
            'brief=1&fields=id': [],
        }
        for url in (self._get_list_url(), self._get_detail_url(Device.objects.get(name='Device 1'))):
            for params, expected in cases.items():
                with self.subTest(url=url, params=params):
                    with self.capture_querysets(DeviceViewSet) as querysets:
                        response = self.client.get(f'{url}?{params}', **self.header)
                    self.assertHttpStatus(response, status.HTTP_200_OK)
                    self.assert_lookups(querysets, expected)
        self.assertEqual(DeviceViewSet.queryset._prefetch_related_lookups, ())


class ModuleTestCase(APIViewTestCases.APIViewTestCase):
    model = Module
    brief_fields = ['description', 'device', 'display', 'id', 'module_bay', 'module_type', 'url']
    bulk_update_data = {
        'serial': '1234ABCD',
    }
    bulk_update_invalid_data = {
        'status': 'not-a-valid-status',
    }
    user_permissions = (
        'dcim.view_modulebay', 'dcim.view_moduletype', 'dcim.view_moduletypeprofile', 'dcim.view_device'
    )

    @classmethod
    def setUpTestData(cls):
        manufacturer = Manufacturer.objects.create(name='Generic', slug='generic')
        profiles = (
            ModuleTypeProfile(name='Test CPU'),
            ModuleTypeProfile(name='Test Hard disk'),
        )
        ModuleTypeProfile.objects.bulk_create(profiles)
        device = create_test_device('Test Device 1')

        module_types = (
            ModuleType(manufacturer=manufacturer, model='Module Type 1', profile=profiles[0]),
            ModuleType(manufacturer=manufacturer, model='Module Type 2', profile=profiles[1]),
            ModuleType(manufacturer=manufacturer, model='Module Type 3'),
        )
        ModuleType.objects.bulk_create(module_types)

        module_bays = (
            ModuleBay(device=device, name='Module Bay 1'),
            ModuleBay(device=device, name='Module Bay 2'),
            ModuleBay(device=device, name='Module Bay 3'),
            ModuleBay(device=device, name='Module Bay 4'),
            ModuleBay(device=device, name='Module Bay 5'),
            ModuleBay(device=device, name='Module Bay 6'),
        )
        for module_bay in module_bays:
            module_bay.save()

        modules = (
            Module(device=device, module_bay=module_bays[0], module_type=module_types[0]),
            Module(device=device, module_bay=module_bays[1], module_type=module_types[1]),
            Module(device=device, module_bay=module_bays[2], module_type=module_types[2]),
        )
        Module.objects.bulk_create(modules)

        cls.create_data = [
            {
                'device': device.pk,
                'module_bay': module_bays[3].pk,
                'module_type': module_types[0].pk,
                'status': ModuleStatusChoices.STATUS_ACTIVE,
                'serial': 'ABC123',
                'asset_tag': 'Foo1',
            },
            {
                'device': device.pk,
                'module_bay': module_bays[4].pk,
                'module_type': module_types[1].pk,
                'status': ModuleStatusChoices.STATUS_ACTIVE,
                'serial': 'DEF456',
                'asset_tag': 'Foo2',
            },
            {
                'device': device.pk,
                'module_bay': module_bays[5].pk,
                'module_type': module_types[2].pk,
                'status': ModuleStatusChoices.STATUS_ACTIVE,
                'serial': 'GHI789',
                'asset_tag': 'Foo3',
            },
        ]

        cls.update_data = {
            'device': device.pk,
            'module_bay': module_bays[3].pk,
            'module_type': module_types[0].pk,
            'status': 'active',
            'serial': 'ABC123',
        }

    def test_is_bay_compatible_flag(self):
        """
        is_bay_compatible should be True when no bay types are set, and False when the
        bay's types and the module type's types are both set but share no common members.
        """
        self.add_permissions('dcim.view_module')
        manufacturer = Manufacturer.objects.get(name='Generic')
        device = create_test_device('Compat Test Device')

        bay_type_a = ModuleBayType.objects.create(manufacturer=manufacturer, name='Bay Type A', slug='bay-type-a')
        bay_type_b = ModuleBayType.objects.create(manufacturer=manufacturer, name='Bay Type B', slug='bay-type-b')

        module_type = ModuleType.objects.create(manufacturer=manufacturer, model='Compat Module Type')
        module_type.module_bay_types.set([bay_type_a])

        compatible_bay = ModuleBay.objects.create(device=device, name='Compatible Bay')
        compatible_bay.module_bay_types.set([bay_type_a])

        incompatible_bay = ModuleBay.objects.create(device=device, name='Incompatible Bay')
        incompatible_bay.module_bay_types.set([bay_type_b])

        unconstrained_bay = ModuleBay.objects.create(device=device, name='Unconstrained Bay')

        compatible_module = Module.objects.create(
            device=device, module_bay=compatible_bay, module_type=module_type
        )
        incompatible_module = Module.objects.create(
            device=device, module_bay=incompatible_bay, module_type=module_type
        )
        unconstrained_module = Module.objects.create(
            device=device, module_bay=unconstrained_bay, module_type=module_type
        )

        url = reverse('dcim-api:module-detail', kwargs={'pk': compatible_module.pk})
        response = self.client.get(url, **self.header)
        self.assertHttpStatus(response, 200)
        self.assertTrue(response.data['is_bay_compatible'])

        url = reverse('dcim-api:module-detail', kwargs={'pk': incompatible_module.pk})
        response = self.client.get(url, **self.header)
        self.assertHttpStatus(response, 200)
        self.assertFalse(response.data['is_bay_compatible'])

        url = reverse('dcim-api:module-detail', kwargs={'pk': unconstrained_module.pk})
        response = self.client.get(url, **self.header)
        self.assertHttpStatus(response, 200)
        self.assertTrue(response.data['is_bay_compatible'])

    def test_replicate_components(self):
        """
        Installing a module with replicate_components=True (the default) should create
        components from the module type's templates on the parent device.
        """
        self.add_permissions('dcim.add_module')
        manufacturer = Manufacturer.objects.get(name='Generic')
        device = create_test_device('Device for Replication Test')
        module_type = ModuleType.objects.create(manufacturer=manufacturer, model='Replication Test Module Type')
        InterfaceTemplate.objects.create(module_type=module_type, name='eth0', type='1000base-t')
        module_bay = ModuleBay.objects.create(device=device, name='Replication Bay')

        url = reverse('dcim-api:module-list')
        data = {
            'device': device.pk,
            'module_bay': module_bay.pk,
            'module_type': module_type.pk,
            'replicate_components': True,
        }
        response = self.client.post(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_201_CREATED)
        self.assertTrue(device.interfaces.filter(name='eth0').exists())

    def test_no_replicate_components(self):
        """
        Installing a module with replicate_components=False should NOT create components
        from the module type's templates.
        """
        self.add_permissions('dcim.add_module')
        manufacturer = Manufacturer.objects.get(name='Generic')
        device = create_test_device('Device for No Replication Test')
        module_type = ModuleType.objects.create(manufacturer=manufacturer, model='No Replication Test Module Type')
        InterfaceTemplate.objects.create(module_type=module_type, name='eth0', type='1000base-t')
        module_bay = ModuleBay.objects.create(device=device, name='No Replication Bay')

        url = reverse('dcim-api:module-list')
        data = {
            'device': device.pk,
            'module_bay': module_bay.pk,
            'module_type': module_type.pk,
            'replicate_components': False,
        }
        response = self.client.post(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_201_CREATED)
        self.assertFalse(device.interfaces.filter(name='eth0').exists())

    def test_adopt_components(self):
        """
        Installing a module with adopt_components=True should assign existing unattached
        device components to the new module.
        """
        self.add_permissions('dcim.add_module')
        manufacturer = Manufacturer.objects.get(name='Generic')
        device = create_test_device('Device for Adopt Test')
        module_type = ModuleType.objects.create(manufacturer=manufacturer, model='Adopt Test Module Type')
        InterfaceTemplate.objects.create(module_type=module_type, name='eth0', type='1000base-t')
        module_bay = ModuleBay.objects.create(device=device, name='Adopt Bay')
        existing_iface = Interface.objects.create(device=device, name='eth0', type='1000base-t')

        url = reverse('dcim-api:module-list')
        data = {
            'device': device.pk,
            'module_bay': module_bay.pk,
            'module_type': module_type.pk,
            'adopt_components': True,
            'replicate_components': False,
        }
        response = self.client.post(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_201_CREATED)
        existing_iface.refresh_from_db()
        self.assertIsNotNone(existing_iface.module)

    def test_adopt_components_changelog(self):
        """
        Adopted components should be change-logged with prechange data and have last_updated bumped.
        """
        self.add_permissions('dcim.add_module')
        manufacturer = Manufacturer.objects.get(name='Generic')
        device = create_test_device('Device for Adopt Changelog Test')
        module_type = ModuleType.objects.create(manufacturer=manufacturer, model='Adopt Changelog Module Type')
        InterfaceTemplate.objects.create(module_type=module_type, name='eth0', type='1000base-t')
        ModuleBayTemplate.objects.create(module_type=module_type, name='Sub Bay')
        module_bay = ModuleBay.objects.create(device=device, name='Adopt Changelog Bay')
        # Adopted bays are also re-parented under the module's bay
        expected_diffs = [
            (Interface.objects.create(device=device, name='eth0', type='1000base-t'), {'module': None}),
            (ModuleBay.objects.create(device=device, name='Sub Bay'), {'module': None, 'parent': None}),
        ]
        original_last_updated = {component.pk: component.last_updated for component, _ in expected_diffs}

        url = reverse('dcim-api:module-list')
        data = {
            'device': device.pk,
            'module_bay': module_bay.pk,
            'module_type': module_type.pk,
            'adopt_components': True,
            'replicate_components': False,
        }
        response = self.client.post(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_201_CREATED)
        module_pk = response.data['id']

        for component, expected_pre in expected_diffs:
            component.refresh_from_db()
            self.assertEqual(component.module_id, module_pk)
            self.assertGreater(component.last_updated, original_last_updated[component.pk])
            objectchange = ObjectChange.objects.get(
                changed_object_type=ObjectType.objects.get_for_model(component),
                changed_object_id=component.pk,
                action=ObjectChangeActionChoices.ACTION_UPDATE,
            )
            self.assertIsNotNone(objectchange.prechange_data)
            self.assertIsNone(objectchange.prechange_data['module'])
            self.assertEqual(objectchange.postchange_data['module'], module_pk)
            self.assertEqual(objectchange.diff()['pre'], expected_pre)
            # Trigger-maintained ltree columns must reflect the post-adoption location
            if isinstance(component, ModuleBay):
                self.assertEqual(objectchange.postchange_data['path'], str(component.path))
                self.assertEqual(objectchange.postchange_data['sort_path'], component.sort_path)

    def test_install_module_interface_parent_bridge_changelog(self):
        """
        Interface parent/bridge assignments made during module installation must record prechange data.
        """
        self.add_permissions('dcim.add_module')
        manufacturer = Manufacturer.objects.get(name='Generic')
        device = create_test_device('Device for Interface Parent Changelog Test')
        module_type = ModuleType.objects.create(manufacturer=manufacturer, model='Parent Changelog Module Type')
        eth0 = InterfaceTemplate.objects.create(module_type=module_type, name='eth0', type='1000base-t')
        InterfaceTemplate.objects.create(module_type=module_type, name='eth0.100', type='virtual', parent=eth0)
        InterfaceTemplate.objects.create(module_type=module_type, name='br0', type='bridge')
        InterfaceTemplate.objects.create(
            module_type=module_type, name='eth1', type='1000base-t', bridge=InterfaceTemplate.objects.get(name='br0')
        )
        module_bay = ModuleBay.objects.create(device=device, name='Parent Changelog Bay')

        url = reverse('dcim-api:module-list')
        data = {
            'device': device.pk,
            'module_bay': module_bay.pk,
            'module_type': module_type.pk,
        }
        response = self.client.post(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_201_CREATED)

        for name, field in (('eth0.100', 'parent'), ('eth1', 'bridge')):
            interface = Interface.objects.get(device=device, name=name)
            objectchange = ObjectChange.objects.get(
                changed_object_type=ObjectType.objects.get_for_model(Interface),
                changed_object_id=interface.pk,
                action=ObjectChangeActionChoices.ACTION_UPDATE,
            )
            self.assertIsNotNone(objectchange.prechange_data)
            self.assertIsNone(objectchange.prechange_data[field])
            self.assertEqual(objectchange.postchange_data[field], getattr(interface, f'{field}_id'))

    def test_replicate_components_conflict(self):
        """
        Installing a module with replicate_components=True when a component with the same name
        already exists should return a validation error.
        """
        self.add_permissions('dcim.add_module')
        manufacturer = Manufacturer.objects.get(name='Generic')
        device = create_test_device('Device for Conflict Test')
        module_type = ModuleType.objects.create(manufacturer=manufacturer, model='Conflict Test Module Type')
        InterfaceTemplate.objects.create(module_type=module_type, name='eth0', type='1000base-t')
        module_bay = ModuleBay.objects.create(device=device, name='Conflict Bay')
        Interface.objects.create(device=device, name='eth0', type='1000base-t')

        url = reverse('dcim-api:module-list')
        data = {
            'device': device.pk,
            'module_bay': module_bay.pk,
            'module_type': module_type.pk,
            'replicate_components': True,
        }
        response = self.client.post(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)

    def test_adopt_components_already_owned(self):
        """
        Installing a module with adopt_components=True when an existing component already
        belongs to another module should return a validation error.
        """
        self.add_permissions('dcim.add_module')
        manufacturer = Manufacturer.objects.get(name='Generic')
        device = create_test_device('Device for Adopt Owned Test')
        owner_module_type = ModuleType.objects.create(manufacturer=manufacturer, model='Owner Module Type')
        module_type = ModuleType.objects.create(manufacturer=manufacturer, model='Adopt Owned Test Module Type')
        InterfaceTemplate.objects.create(module_type=module_type, name='eth0', type='1000base-t')
        owner_bay = ModuleBay.objects.create(device=device, name='Owner Bay')
        target_bay = ModuleBay.objects.create(device=device, name='Adopt Owned Bay')

        # Install a module that owns the interface
        owner_module = Module.objects.create(device=device, module_bay=owner_bay, module_type=owner_module_type)
        Interface.objects.create(device=device, name='eth0', type='1000base-t', module=owner_module)

        url = reverse('dcim-api:module-list')
        data = {
            'device': device.pk,
            'module_bay': target_bay.pk,
            'module_type': module_type.pk,
            'adopt_components': True,
        }
        response = self.client.post(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)

    def test_patch_ignores_replicate_and_adopt(self):
        """
        PATCH requests that include replicate_components or adopt_components should not
        trigger component replication or adoption (these fields are create-only).
        """
        self.add_permissions('dcim.change_module')
        manufacturer = Manufacturer.objects.get(name='Generic')
        device = create_test_device('Device for PATCH Test')
        module_type = ModuleType.objects.create(manufacturer=manufacturer, model='PATCH Test Module Type')
        InterfaceTemplate.objects.create(module_type=module_type, name='eth0', type='1000base-t')
        module_bay = ModuleBay.objects.create(device=device, name='PATCH Bay')
        # Create the module without replication so we can verify PATCH doesn't trigger it
        module = Module(device=device, module_bay=module_bay, module_type=module_type)
        module._disable_replication = True
        module.save()

        url = reverse('dcim-api:module-detail', kwargs={'pk': module.pk})
        data = {
            'replicate_components': True,
            'adopt_components': True,
            'serial': 'PATCHED',
        }
        response = self.client.patch(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(response.data['serial'], 'PATCHED')
        # No interfaces should have been created by the PATCH
        self.assertFalse(device.interfaces.exists())

    def test_adopt_and_replicate_components(self):
        """
        Installing a module with both adopt_components=True and replicate_components=True
        should adopt existing unowned components and create new components for templates
        that have no matching existing component.
        """
        self.add_permissions('dcim.add_module')
        manufacturer = Manufacturer.objects.get(name='Generic')
        device = create_test_device('Device for Adopt+Replicate Test')
        module_type = ModuleType.objects.create(manufacturer=manufacturer, model='Adopt+Replicate Test Module Type')
        InterfaceTemplate.objects.create(module_type=module_type, name='eth0', type='1000base-t')
        InterfaceTemplate.objects.create(module_type=module_type, name='eth1', type='1000base-t')
        module_bay = ModuleBay.objects.create(device=device, name='Adopt+Replicate Bay')
        # eth0 already exists (unowned); eth1 does not
        existing_iface = Interface.objects.create(device=device, name='eth0', type='1000base-t')

        url = reverse('dcim-api:module-list')
        data = {
            'device': device.pk,
            'module_bay': module_bay.pk,
            'module_type': module_type.pk,
            'adopt_components': True,
            'replicate_components': True,
        }
        response = self.client.post(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_201_CREATED)
        # eth0 should have been adopted (now owned by the new module)
        existing_iface.refresh_from_db()
        self.assertIsNotNone(existing_iface.module)
        # eth1 should have been created
        self.assertTrue(device.interfaces.filter(name='eth1').exists())

    @tag('regression')  # Issue #23478
    def test_module_token_no_position(self):
        """
        Installing a module whose type has a template with a MODULE_TOKEN placeholder into a
        module bay with no position defined should return a validation error.
        """
        self.add_permissions('dcim.add_module')
        manufacturer = Manufacturer.objects.get(name='Generic')
        device = create_test_device('Device for Token No-Position Test')
        url = reverse('dcim-api:module-list')
        # One placeholder in each field that installation resolves, each on its own module type
        templates = (
            (InterfaceTemplate, {'name': f'{MODULE_TOKEN}-eth0', 'type': '1000base-t'}),
            (InterfaceTemplate, {'name': 'eth0', 'label': f'Port {MODULE_TOKEN}', 'type': '1000base-t'}),
            (ModuleBayTemplate, {'name': f'Bay {MODULE_TOKEN}'}),
            (ModuleBayTemplate, {'name': 'Bay', 'label': f'Bay {MODULE_TOKEN}'}),
            (ModuleBayTemplate, {'name': 'Bay', 'position': MODULE_TOKEN}),
        )
        for i, (template_model, attrs) in enumerate(templates, start=1):
            with self.subTest(template=template_model.__name__, attrs=attrs):
                module_type = ModuleType.objects.create(
                    manufacturer=manufacturer, model=f'Token No-Position Module Type {i}'
                )
                template_model.objects.create(module_type=module_type, **attrs)
                module_bay = ModuleBay.objects.create(device=device, name=f'No-Position Bay {i}')

                data = {
                    'device': device.pk,
                    'module_bay': module_bay.pk,
                    'module_type': module_type.pk,
                }
                response = self.client.post(url, data, format='json', **self.header)
                self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
                self.assertIn('no position defined', str(response.data.get('__all__')))
                self.assertFalse(Module.objects.filter(module_bay=module_bay).exists())

    @tag('regression')  # Issue #23478
    def test_module_token_depth_mismatch(self):
        """
        Installing a module whose template has more MODULE_TOKEN placeholders in a field than the
        depth of the module bay tree should return a validation error.
        """
        self.add_permissions('dcim.add_module')
        manufacturer = Manufacturer.objects.get(name='Generic')
        device = create_test_device('Device for Token Depth Mismatch Test')
        url = reverse('dcim-api:module-list')
        # Two placeholders in each field that installation resolves, while every bay is one level deep
        tokens = f'{MODULE_TOKEN}/{MODULE_TOKEN}'
        templates = (
            (InterfaceTemplate, {'name': f'{MODULE_TOKEN}-{MODULE_TOKEN}-eth0', 'type': '1000base-t'}),
            (InterfaceTemplate, {'name': 'eth0', 'label': tokens, 'type': '1000base-t'}),
            (ModuleBayTemplate, {'name': tokens}),
            (ModuleBayTemplate, {'name': 'Bay', 'label': tokens}),
            (ModuleBayTemplate, {'name': 'Bay', 'position': tokens}),
        )
        for i, (template_model, attrs) in enumerate(templates, start=1):
            with self.subTest(template=template_model.__name__, attrs=attrs):
                module_type = ModuleType.objects.create(
                    manufacturer=manufacturer, model=f'Token Depth Mismatch Module Type {i}'
                )
                template_model.objects.create(module_type=module_type, **attrs)
                module_bay = ModuleBay.objects.create(device=device, name=f'Depth 1 Bay {i}', position='1')

                data = {
                    'device': device.pk,
                    'module_bay': module_bay.pk,
                    'module_type': module_type.pk,
                }
                response = self.client.post(url, data, format='json', **self.header)
                self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
                # Rejected by validation, not by the AbortRequest that component creation would raise
                self.assertIn('2 placeholders given', str(response.data.get('__all__')))
                self.assertFalse(Module.objects.filter(module_bay=module_bay).exists())

    @tag('regression')  # Issue #23478
    def test_module_token_empty_ancestor_position(self):
        """One placeholder per level needs every bay position, a single placeholder only the immediate one."""
        self.add_permissions('dcim.add_module')
        manufacturer = Manufacturer.objects.get(name='Generic')
        device = create_test_device('Device for Token Ancestor Test')
        parent_type = ModuleType.objects.create(manufacturer=manufacturer, model='Token Ancestor Parent Type')
        parent_bay = ModuleBay.objects.create(device=device, name='Parent Bay')
        parent_module = Module.objects.create(device=device, module_bay=parent_bay, module_type=parent_type)
        child_bay = ModuleBay.objects.create(device=device, module=parent_module, name='Child Bay', position='2')
        url = reverse('dcim-api:module-list')

        level_type = ModuleType.objects.create(manufacturer=manufacturer, model='Token Ancestor Level Type')
        InterfaceTemplate.objects.create(
            module_type=level_type, name='eth0', label=f'{MODULE_TOKEN}/{MODULE_TOKEN}', type='1000base-t'
        )
        data = {
            'device': device.pk,
            'module_bay': child_bay.pk,
            'module_type': level_type.pk,
        }
        response = self.client.post(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertIn('no position defined', str(response.data.get('__all__')))

        leaf_type = ModuleType.objects.create(manufacturer=manufacturer, model='Token Ancestor Leaf Type')
        InterfaceTemplate.objects.create(
            module_type=leaf_type, name='eth0', label=f'Port {MODULE_TOKEN}', type='1000base-t'
        )
        data['module_type'] = leaf_type.pk
        response = self.client.post(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_201_CREATED)
        module = Module.objects.get(pk=response.data['id'])
        self.assertEqual(module.interfaces.get().label, 'Port 2')

    def test_module_token_resolves_in_label_and_module_bay(self):
        """Placeholders in a label and in each module bay template field resolve against a nested bay."""
        self.add_permissions('dcim.add_module')
        manufacturer = Manufacturer.objects.get(name='Generic')
        device = create_test_device('Device for Token Resolution Test')
        parent_type = ModuleType.objects.create(manufacturer=manufacturer, model='Token Resolution Parent Type')
        parent_bay = ModuleBay.objects.create(device=device, name='Parent Bay', position='1')
        parent_module = Module.objects.create(device=device, module_bay=parent_bay, module_type=parent_type)
        child_bay = ModuleBay.objects.create(device=device, module=parent_module, name='Child Bay', position='2')
        module_type = ModuleType.objects.create(manufacturer=manufacturer, model='Token Resolution Module Type')
        InterfaceTemplate.objects.create(
            module_type=module_type, name='eth0', label=f'Port {MODULE_TOKEN}/{MODULE_TOKEN}', type='1000base-t'
        )
        ModuleBayTemplate.objects.create(
            module_type=module_type,
            name=f'SFP {MODULE_TOKEN}',
            label=f'{MODULE_TOKEN}/{MODULE_TOKEN}',
            position=f'{MODULE_TOKEN}/1',
        )

        url = reverse('dcim-api:module-list')
        data = {
            'device': device.pk,
            'module_bay': child_bay.pk,
            'module_type': module_type.pk,
        }
        response = self.client.post(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_201_CREATED)
        module = Module.objects.get(pk=response.data['id'])
        self.assertEqual(module.interfaces.get().label, 'Port 1/2')
        module_bay = module.modulebays.get()
        self.assertEqual((module_bay.name, module_bay.label, module_bay.position), ('SFP 2', '1/2', '2/1'))

    def test_module_bay_template_names_repeat_across_modules(self):
        """Child module bays from one template may share a name across modules on a device."""
        self.add_permissions('dcim.add_module')
        manufacturer = Manufacturer.objects.get(name='Generic')
        device = create_test_device('Device for Repeated Child Bay Test')
        module_type = ModuleType.objects.create(manufacturer=manufacturer, model='Repeated Child Bay Module Type')
        ModuleBayTemplate.objects.create(module_type=module_type, name='SFP 1')

        url = reverse('dcim-api:module-list')
        for name in ('Repeated Bay 1', 'Repeated Bay 2'):
            module_bay = ModuleBay.objects.create(device=device, name=name)
            data = {
                'device': device.pk,
                'module_bay': module_bay.pk,
                'module_type': module_type.pk,
            }
            response = self.client.post(url, data, format='json', **self.header)
            self.assertHttpStatus(response, status.HTTP_201_CREATED)
        self.assertEqual(device.modulebays.filter(name='SFP 1').count(), 2)

    def test_list_objects_by_profile_id(self):
        profiles = ModuleTypeProfile.objects.filter(name__startswith='Test').order_by('name')
        self.add_permissions('dcim.view_module')
        response = self.client.get(self._get_list_url(), {'profile_id': [profiles[0].pk]}, **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(len(response.data['results']), 1)

        response = self.client.get(self._get_list_url(), {'profile_id': [profiles[1].pk]}, **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(len(response.data['results']), 1)

        response = self.client.get(
            self._get_list_url(),
            {'profile_id': [settings.FILTERS_NULL_CHOICE_VALUE]},
            **self.header,
        )
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(len(response.data['results']), 1)

    def test_list_objects_by_profile(self):
        profiles = ModuleTypeProfile.objects.filter(name__startswith='Test').order_by('name')
        self.add_permissions('dcim.view_module')
        response = self.client.get(self._get_list_url(), {'profile': [profiles[0].name]}, **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(len(response.data['results']), 1)

        response = self.client.get(self._get_list_url(), {'profile': [profiles[1].name]}, **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(len(response.data['results']), 1)

    def test_patch_module_bay_derives_device(self):
        self.add_permissions('dcim.change_module')
        module = Module.objects.order_by('pk').first()
        device_b = create_test_device('Module Move Device B')
        bay_b = ModuleBay.objects.create(device=device_b, name='Module Move Bay B1')

        url = reverse('dcim-api:module-detail', kwargs={'pk': module.pk})
        response = self.client.patch(url, {'module_bay': bay_b.pk}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        module.refresh_from_db()
        self.assertEqual(module.device, device_b)
        self.assertEqual(module.module_bay, bay_b)

    def test_patch_device_and_module_bay_mismatch_fails(self):
        self.add_permissions('dcim.change_module')
        module = Module.objects.order_by('pk').first()
        device_b = create_test_device('Module Move Device B')
        same_device_bay = ModuleBay.objects.create(device=module.device, name='Module Move Bay A9')

        url = reverse('dcim-api:module-detail', kwargs={'pk': module.pk})
        response = self.client.patch(
            url, {'device': device_b.pk, 'module_bay': same_device_bay.pk}, format='json', **self.header
        )
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)

    def test_patch_module_type_with_move_fails(self):
        self.add_permissions('dcim.change_module')
        module = Module.objects.order_by('pk').first()
        empty_bay = ModuleBay.objects.filter(
            device=module.device, installed_module__isnull=True
        ).first()
        other_type = ModuleType.objects.exclude(pk=module.module_type_id).first()

        url = reverse('dcim-api:module-detail', kwargs={'pk': module.pk})
        response = self.client.patch(
            url, {'module_bay': empty_bay.pk, 'module_type': other_type.pk}, format='json', **self.header
        )
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertIn('module_type', response.data)

    def test_patch_occupied_bay_fails(self):
        self.add_permissions('dcim.change_module')
        module_1, module_2 = Module.objects.order_by('pk')[:2]

        url = reverse('dcim-api:module-detail', kwargs={'pk': module_1.pk})
        response = self.client.patch(
            url, {'module_bay': module_2.module_bay_id}, format='json', **self.header
        )
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertIn('module_bay', response.data)

    def test_patch_cross_device_move_blocked_by_ip_address(self):
        self.add_permissions('dcim.change_module')
        module = Module.objects.order_by('pk').first()
        interface = Interface.objects.create(
            device=module.device, module=module, name='Move Test Interface 1',
            type=InterfaceTypeChoices.TYPE_1GE_FIXED,
        )
        IPAddress.objects.create(address='192.0.2.10/32', assigned_object=interface)
        device_b = create_test_device('Module Move Device B')
        bay_b = ModuleBay.objects.create(device=device_b, name='Module Move Bay B1')

        url = reverse('dcim-api:module-detail', kwargs={'pk': module.pk})
        response = self.client.patch(url, {'module_bay': bay_b.pk}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)

    def test_create_with_conflicting_cooling_component_fails(self):
        """
        A cooling component name collision must be reported as a validation error rather
        than raising an IntegrityError from the replication insert. See netbox#15289.
        """
        self.add_permissions('dcim.add_module')
        device = create_test_device('Cooling Conflict Device')
        module_bay = ModuleBay.objects.create(device=device, name='Cooling Conflict Bay')
        module_type = ModuleType.objects.create(
            manufacturer=Manufacturer.objects.first(), model='Cooled API Type'
        )
        CoolingIntakeTemplate.objects.create(module_type=module_type, name='Intake 1')
        CoolingIntake.objects.create(device=device, name='Intake 1')

        response = self.client.post(reverse('dcim-api:module-list'), {
            'device': device.pk,
            'module_bay': module_bay.pk,
            'module_type': module_type.pk,
            'status': 'active',
        }, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertIn('Intake 1', str(response.data))

    def test_patch_cross_device_move_blocked_by_split_cooling_relation(self):
        self.add_permissions('dcim.change_module')
        module = Module.objects.order_by('pk').first()
        intake = CoolingIntake.objects.create(
            device=module.device, module=module, name='Move Test Intake 1'
        )
        CoolingOutflow.objects.create(
            device=module.device, name='Move Test Chassis Outflow', cooling_intake=intake
        )
        device_b = create_test_device('Module Move Device B')
        bay_b = ModuleBay.objects.create(device=device_b, name='Module Move Bay B1')

        url = reverse('dcim-api:module-detail', kwargs={'pk': module.pk})
        response = self.client.patch(url, {'module_bay': bay_b.pk}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)


class ConsolePortTestCase(
    Mixins.ComponentTraceMixin,
    Mixins.LinkPeersMixin,
    Mixins.ConnectedEndpointsMixin,
    APIViewTestCases.APIViewTestCase,
):
    model = ConsolePort
    viewset = ConsolePortViewSet
    brief_fields = ['_occupied', 'cable', 'description', 'device', 'display', 'id', 'name', 'url']
    bulk_update_data = {
        'description': 'New description',
    }
    bulk_update_invalid_data = {
        'type': 'not-a-valid-type',
    }
    peer_termination_type = ConsoleServerPort
    user_permissions = ('dcim.view_device', )

    @classmethod
    def setUpTestData(cls):
        manufacturer = Manufacturer.objects.create(name='Test Manufacturer 1', slug='test-manufacturer-1')
        devicetype = DeviceType.objects.create(manufacturer=manufacturer, model='Device Type 1', slug='device-type-1')
        site = Site.objects.create(name='Site 1', slug='site-1')
        role = DeviceRole.objects.create(name='Test Device Role 1', slug='test-device-role-1', color='ff0000')
        device = Device.objects.create(device_type=devicetype, role=role, name='Device 1', site=site)

        console_ports = (
            ConsolePort(device=device, name='Console Port 1'),
            ConsolePort(device=device, name='Console Port 2'),
            ConsolePort(device=device, name='Console Port 3'),
        )
        ConsolePort.objects.bulk_create(console_ports)

        cls.create_data = [
            {
                'device': device.pk,
                'name': 'Console Port 4',
                'speed': 9600,
            },
            {
                'device': device.pk,
                'name': 'Console Port 5',
                'speed': 115200,
            },
            {
                'device': device.pk,
                'name': 'Console Port 6',
                'speed': None,
            },
        ]

    def _create_field_prefetch_scopes(self):
        """Return filters for one and for two devices whose console ports carry every declared prefetch relation."""
        filters = []
        for i in range(2):
            device = create_test_device(f'Unit Device {i}')
            peer = create_test_device(f'Unit Peer {i}')
            panel = create_test_device(f'Unit Panel {i}')
            # a: direct, b: through a patch panel, c: ends at the panel, d: none
            ports = {name: ConsolePort.objects.create(device=device, name=name) for name in 'abcd'}
            peers = {name: ConsoleServerPort.objects.create(device=peer, name=name) for name in 'ab'}
            front_ports, rear_ports = {}, {}
            for name in 'bc':
                front_ports[name] = FrontPort.objects.create(device=panel, name=name, type=PortTypeChoices.TYPE_8P8C)
                rear_ports[name] = RearPort.objects.create(device=panel, name=name, type=PortTypeChoices.TYPE_8P8C)
                PortMapping.objects.create(device=panel, front_port=front_ports[name], rear_port=rear_ports[name])
            for a_termination, b_termination in (
                (ports['a'], peers['a']),
                (ports['b'], front_ports['b']),
                (rear_ports['b'], peers['b']),
                (ports['c'], front_ports['c']),
            ):
                Cable(a_terminations=[a_termination], b_terminations=[b_termination]).save()
            filters.append(f'device_id={device.pk}')
        return [filters[0], '&'.join(filters)]


class ConsoleServerPortTestCase(
    Mixins.ComponentTraceMixin,
    Mixins.LinkPeersMixin,
    Mixins.ConnectedEndpointsMixin,
    APIViewTestCases.APIViewTestCase,
):
    model = ConsoleServerPort
    viewset = ConsoleServerPortViewSet
    brief_fields = ['_occupied', 'cable', 'description', 'device', 'display', 'id', 'name', 'url']
    bulk_update_data = {
        'description': 'New description',
    }
    bulk_update_invalid_data = {
        'type': 'not-a-valid-type',
    }
    peer_termination_type = ConsolePort
    user_permissions = ('dcim.view_device', )

    @classmethod
    def setUpTestData(cls):
        manufacturer = Manufacturer.objects.create(name='Test Manufacturer 1', slug='test-manufacturer-1')
        devicetype = DeviceType.objects.create(manufacturer=manufacturer, model='Device Type 1', slug='device-type-1')
        site = Site.objects.create(name='Site 1', slug='site-1')
        role = DeviceRole.objects.create(name='Test Device Role 1', slug='test-device-role-1', color='ff0000')
        device = Device.objects.create(device_type=devicetype, role=role, name='Device 1', site=site)

        console_server_ports = (
            ConsoleServerPort(device=device, name='Console Server Port 1'),
            ConsoleServerPort(device=device, name='Console Server Port 2'),
            ConsoleServerPort(device=device, name='Console Server Port 3'),
        )
        ConsoleServerPort.objects.bulk_create(console_server_ports)

        cls.create_data = [
            {
                'device': device.pk,
                'name': 'Console Server Port 4',
                'speed': 9600,
            },
            {
                'device': device.pk,
                'name': 'Console Server Port 5',
                'speed': 115200,
            },
            {
                'device': device.pk,
                'name': 'Console Server Port 6',
                'speed': None,
            },
        ]


class PowerPortTestCase(
    Mixins.ComponentTraceMixin,
    Mixins.LinkPeersMixin,
    Mixins.ConnectedEndpointsMixin,
    APIViewTestCases.APIViewTestCase,
):
    model = PowerPort
    viewset = PowerPortViewSet
    brief_fields = ['_occupied', 'cable', 'description', 'device', 'display', 'id', 'name', 'url']
    bulk_update_data = {
        'description': 'New description',
    }
    bulk_update_invalid_data = {
        'type': 'not-a-valid-type',
    }
    peer_termination_type = PowerOutlet
    user_permissions = ('dcim.view_device', )

    @classmethod
    def setUpTestData(cls):
        manufacturer = Manufacturer.objects.create(name='Test Manufacturer 1', slug='test-manufacturer-1')
        devicetype = DeviceType.objects.create(manufacturer=manufacturer, model='Device Type 1', slug='device-type-1')
        site = Site.objects.create(name='Site 1', slug='site-1')
        role = DeviceRole.objects.create(name='Test Device Role 1', slug='test-device-role-1', color='ff0000')
        device = Device.objects.create(device_type=devicetype, role=role, name='Device 1', site=site)

        power_ports = (
            PowerPort(device=device, name='Power Port 1'),
            PowerPort(device=device, name='Power Port 2'),
            PowerPort(device=device, name='Power Port 3'),
        )
        PowerPort.objects.bulk_create(power_ports)

        cls.create_data = [
            {
                'device': device.pk,
                'name': 'Power Port 4',
            },
            {
                'device': device.pk,
                'name': 'Power Port 5',
            },
            {
                'device': device.pk,
                'name': 'Power Port 6',
            },
        ]


class PowerOutletTestCase(
    Mixins.ComponentTraceMixin,
    Mixins.LinkPeersMixin,
    Mixins.ConnectedEndpointsMixin,
    APIViewTestCases.APIViewTestCase,
):
    model = PowerOutlet
    viewset = PowerOutletViewSet
    brief_fields = ['_occupied', 'cable', 'description', 'device', 'display', 'id', 'name', 'url']
    bulk_update_data = {
        'description': 'New description',
    }
    bulk_update_invalid_data = {
        'status': 'not-a-valid-status',
    }
    peer_termination_type = PowerPort
    user_permissions = ('dcim.view_device', )

    @classmethod
    def setUpTestData(cls):
        manufacturer = Manufacturer.objects.create(name='Test Manufacturer 1', slug='test-manufacturer-1')
        devicetype = DeviceType.objects.create(manufacturer=manufacturer, model='Device Type 1', slug='device-type-1')
        site = Site.objects.create(name='Site 1', slug='site-1')
        role = DeviceRole.objects.create(name='Test Device Role 1', slug='test-device-role-1', color='ff0000')
        device = Device.objects.create(device_type=devicetype, role=role, name='Device 1', site=site)

        power_ports = (
            PowerPort(device=device, name='Power Port 1'),
            PowerPort(device=device, name='Power Port 2'),
        )
        PowerPort.objects.bulk_create(power_ports)

        power_outlets = (
            PowerOutlet(device=device, name='Power Outlet 1'),
            PowerOutlet(device=device, name='Power Outlet 2'),
            PowerOutlet(device=device, name='Power Outlet 3'),
        )
        PowerOutlet.objects.bulk_create(power_outlets)

        cls.create_data = [
            {
                'device': device.pk,
                'name': 'Power Outlet 4',
                'power_port': power_ports[0].pk,
            },
            {
                'device': device.pk,
                'name': 'Power Outlet 5',
                'power_port': power_ports[1].pk,
            },
            {
                'device': device.pk,
                'name': 'Power Outlet 6',
                'power_port': None,
            },
        ]


class InterfaceTestCase(Mixins.FieldPrefetchMixin, Mixins.ComponentTraceMixin, APIViewTestCases.APIViewTestCase):
    model = Interface
    viewset = InterfaceViewSet
    field_prefetch_cases = (
        'fields=id,name,device', 'omit=link_peers,link_peers_type', 'fields=id,link_peers&omit=link_peers',
        'brief=1&omit=l2vpn_termination',
    )
    eager_prefetches = (
        GenericPrefetch('cable__terminations__termination', [Interface.objects.select_related('device', 'cable')]),
        GenericPrefetch('_path__path_objects', [Interface.objects.select_related('device', 'cable')]),
        'virtual_circuit_termination',
        'l2vpn_terminations',
    )
    brief_fields = ['_occupied', 'cable', 'description', 'device', 'display', 'id', 'name', 'url']
    bulk_update_data = {
        'description': 'New description',
    }
    bulk_update_invalid_data = {
        'poe_mode': 'not-a-valid-poe-mode',
    }
    peer_termination_type = Interface
    user_permissions = ('dcim.view_device', )

    @classmethod
    def setUpTestData(cls):
        manufacturer = Manufacturer.objects.create(name='Test Manufacturer 1', slug='test-manufacturer-1')
        devicetype = DeviceType.objects.create(manufacturer=manufacturer, model='Device Type 1', slug='device-type-1')
        site = Site.objects.create(name='Site 1', slug='site-1')
        role = DeviceRole.objects.create(name='Test Device Role 1', slug='test-device-role-1', color='ff0000')
        device = Device.objects.create(device_type=devicetype, role=role, name='Device 1', site=site)

        interfaces = (
            Interface(device=device, name='Interface 1', type='1000base-t'),
            Interface(device=device, name='Interface 2', type='1000base-t'),
            # Interface 3 is channelized, so that channel subinterfaces may be bound to it
            Interface(device=device, name='Interface 3', type='1000base-t', channels=4),
        )
        Interface.objects.bulk_create(interfaces)
        channelized_parent = interfaces[2]

        vdcs = (
            VirtualDeviceContext(name='VDC 1', identifier=1, device=device),
            VirtualDeviceContext(name='VDC 2', identifier=2, device=device)
        )
        VirtualDeviceContext.objects.bulk_create(vdcs)
        for interface in interfaces:
            interface.vdcs.set(vdcs)

        vlans = (
            VLAN(name='VLAN 1', vid=1),
            VLAN(name='VLAN 2', vid=2),
            VLAN(name='VLAN 3', vid=3),
            VLAN(name='SVLAN 1', vid=1001, qinq_role=VLANQinQRoleChoices.ROLE_SERVICE),
        )
        VLAN.objects.bulk_create(vlans)

        wireless_lans = (
            WirelessLAN(ssid='WLAN1'),
            WirelessLAN(ssid='WLAN2'),
        )
        WirelessLAN.objects.bulk_create(wireless_lans)

        vrfs = (
            VRF(name='VRF 1'),
            VRF(name='VRF 2'),
            VRF(name='VRF 3'),
        )
        VRF.objects.bulk_create(vrfs)

        cls.create_data = [
            {
                'device': device.pk,
                'name': 'Interface 4',
                'type': 'other',
                'mode': InterfaceModeChoices.MODE_TAGGED,
                'speed': 16_000_000_000,
                'duplex': 'full',
                'vrf': vrfs[0].pk,
                'poe_mode': InterfacePoEModeChoices.MODE_PD,
                'poe_type': InterfacePoETypeChoices.TYPE_1_8023AF,
                'tagged_vlans': [vlans[0].pk, vlans[1].pk],
                'untagged_vlan': vlans[2].pk,
            },
            {
                'device': device.pk,
                'name': 'Interface 5',
                'type': '1000base-t',
                'mode': InterfaceModeChoices.MODE_TAGGED,
                'bridge': interfaces[0].pk,
                'speed': 100000,
                'duplex': 'half',
                'vrf': vrfs[1].pk,
                'tagged_vlans': [vlans[0].pk, vlans[1].pk],
                'untagged_vlan': vlans[2].pk,
            },
            {
                'device': device.pk,
                'vdcs': [vdcs[0].pk],
                'name': 'Interface 6',
                'type': 'virtual',
                'mode': InterfaceModeChoices.MODE_TAGGED,
                'parent': interfaces[1].pk,
                'vrf': vrfs[2].pk,
                'tagged_vlans': [vlans[0].pk, vlans[1].pk],
                'untagged_vlan': vlans[2].pk,
            },
            {
                'device': device.pk,
                'vdcs': [vdcs[1].pk],
                'name': 'Interface 7',
                'type': InterfaceTypeChoices.TYPE_80211A,
                'mode': InterfaceModeChoices.MODE_Q_IN_Q,
                'tx_power': 10,
                'wireless_lans': [wireless_lans[0].pk, wireless_lans[1].pk],
                'rf_channel': WirelessChannelChoices.CHANNEL_5G_32,
                'qinq_svlan': vlans[3].pk,
            },
            {
                'device': device.pk,
                'vdcs': [vdcs[1].pk],
                'name': 'Interface 8',
                'type': InterfaceTypeChoices.TYPE_80211A,
                'mode': InterfaceModeChoices.MODE_Q_IN_Q,
                'tx_power': 10,
                'wireless_lans': [wireless_lans[0].pk, wireless_lans[1].pk],
                'rf_channel': "",
                'qinq_svlan': vlans[3].pk,
            },
            {
                # A channelized parent interface
                'device': device.pk,
                'name': 'Interface 9',
                'type': InterfaceTypeChoices.TYPE_40GE_QSFP_PLUS,
                'channels': 4,
            },
            {
                # A channel subinterface bound to a channelized parent
                'device': device.pk,
                'name': 'Interface 10',
                'type': InterfaceTypeChoices.TYPE_CHANNEL,
                'parent': channelized_parent.pk,
                'channel_id': 1,
            },
            {
                'device': device.pk,
                'name': 'Interface 11',
                'type': InterfaceTypeChoices.TYPE_LAG,
                'lag_mode': InterfaceLAGModeChoices.MODE_LACP,
                'lag_hash_policy': InterfaceLAGHashPolicyChoices.POLICY_LAYER3_4,
            },
        ]

    def _perform_interface_test_with_invalid_data(self, mode: str = None, invalid_data: dict = {}):
        device = Device.objects.first()
        data = {
            'device': device.pk,
            'name': 'Interface 1',
            'type': InterfaceTypeChoices.TYPE_1GE_FIXED,
        }
        data.update({'mode': mode})
        data.update(invalid_data)

        response = self.client.post(self._get_list_url(), data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        content = json.loads(response.content)
        for key in invalid_data.keys():
            self.assertIn(key, content)
        self.assertIsNone(content.get('data'))

    def _create_field_prefetch_scopes(self):
        """Return filters for one and for two devices whose interfaces carry every declared prefetch relation."""
        provider = Provider.objects.create(name='Provider 1', slug='provider-1')
        provider_network = ProviderNetwork.objects.create(provider=provider, name='Provider Network 1')
        circuit_type = VirtualCircuitType.objects.create(name='Virtual Circuit Type 1', slug='virtual-circuit-type-1')
        l2vpn = L2VPN.objects.create(name='L2VPN 1', slug='l2vpn-1', type=L2VPNTypeChoices.TYPE_VXLAN)
        fhrp_group = FHRPGroup.objects.create(protocol=FHRPGroupProtocolChoices.PROTOCOL_VRRP2, group_id=1)
        filters = []
        for i in range(2):
            device = create_test_device(f'Unit Device {i}')
            peer = create_test_device(f'Unit Peer {i}')
            panel = create_test_device(f'Unit Panel {i}')
            # a: cabled, b: cabled through a patch panel, c: virtual circuit, d: L2VPN, e: IPs and FHRP, f: none
            interfaces = {
                name: Interface.objects.create(device=device, name=name, type=InterfaceTypeChoices.TYPE_1GE_FIXED)
                for name in 'abdef'
            }
            interfaces['c'] = Interface.objects.create(device=device, name='c', type=InterfaceTypeChoices.TYPE_VIRTUAL)
            peers = {
                name: Interface.objects.create(device=peer, name=name, type=InterfaceTypeChoices.TYPE_1GE_FIXED)
                for name in 'ab'
            }
            peers['c'] = Interface.objects.create(device=peer, name='c', type=InterfaceTypeChoices.TYPE_VIRTUAL)
            front_port = FrontPort.objects.create(device=panel, name='b', type=PortTypeChoices.TYPE_8P8C)
            rear_port = RearPort.objects.create(device=panel, name='b', type=PortTypeChoices.TYPE_8P8C)
            PortMapping.objects.create(device=panel, front_port=front_port, rear_port=rear_port)
            for a_termination, b_termination in (
                (interfaces['a'], peers['a']),
                (interfaces['b'], front_port),
                (rear_port, peers['b']),
            ):
                Cable(a_terminations=[a_termination], b_terminations=[b_termination]).save()
            virtual_circuit = VirtualCircuit.objects.create(
                provider_network=provider_network, cid=f'Virtual Circuit {i}', type=circuit_type
            )
            for termination in (interfaces['c'], peers['c']):
                VirtualCircuitTermination.objects.create(
                    virtual_circuit=virtual_circuit, role=VirtualCircuitTerminationRoleChoices.ROLE_PEER,
                    interface=termination,
                )
            L2VPNTermination.objects.create(l2vpn=l2vpn, assigned_object=interfaces['d'])
            for j in (1, 2):
                IPAddress.objects.create(address=f'192.0.2.{10 * i + j}/32', assigned_object=interfaces['e'])
            FHRPGroupAssignment.objects.create(group=fhrp_group, interface=interfaces['e'], priority=100)
            filters.append(f'device_id={device.pk}')
        return [filters[0], '&'.join(filters)]

    def test_ordering_by_count_annotation(self):
        """Ordering by a count annotation sorts the response whether or not it renders the count."""
        self.add_permissions('dcim.view_interface', 'extras.view_exporttemplate')
        interfaces = {name: Interface.objects.get(name=name) for name in ('Interface 2', 'Interface 3')}
        IPAddress.objects.bulk_create((
            IPAddress(address='192.0.2.1/24', assigned_object=interfaces['Interface 2']),
            IPAddress(address='192.0.2.2/24', assigned_object=interfaces['Interface 2']),
            IPAddress(address='192.0.2.3/24', assigned_object=interfaces['Interface 3']),
        ))
        export_template = ExportTemplate.objects.create(
            name='Interfaces', template_code='{% for interface in queryset %}{{ interface.name }},{% endfor %}'
        )
        export_template.object_types.set([ObjectType.objects.get_for_model(Interface)])
        url = f'{self._get_list_url()}?ordering=-count_ipaddresses'

        # The count's source isn't a valid ordering field
        response = self.client.get(f'{self._get_list_url()}?ordering=-_count_ipaddresses', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(
            [row['name'] for row in response.data['results']], ['Interface 1', 'Interface 2', 'Interface 3']
        )

        # Responses without the count annotate it for the ordering alone
        for params in ('', '&fields=id,name,count_ipaddresses', '&brief=1', '&fields=id,name', '&export=Interfaces'):
            with self.subTest(params=params):
                response = self.client.get(url + params, **self.header)
                self.assertHttpStatus(response, status.HTTP_200_OK)
                if 'export' in params:
                    self.assertEqual(response.content.decode(), 'Interface 2,Interface 3,Interface 1,')
                else:
                    self.assertEqual(
                        [row['name'] for row in response.data['results']],
                        ['Interface 2', 'Interface 3', 'Interface 1'],
                    )
                    self.assertEqual(
                        'count_ipaddresses' in response.data['results'][0],
                        params in ('', '&fields=id,name,count_ipaddresses'),
                    )

    def test_bulk_delete_child_interfaces(self):
        interface1 = Interface.objects.get(name='Interface 1')
        device = interface1.device
        self.add_permissions('dcim.delete_interface')

        # Create a child interface
        child = Interface.objects.create(
            device=device,
            name='Interface 1A',
            type=InterfaceTypeChoices.TYPE_VIRTUAL,
            parent=interface1
        )
        self.assertEqual(device.interfaces.count(), 4)

        # Attempt to delete only the parent interface
        url = self._get_detail_url(interface1)
        with disable_logging():
            self.client.delete(url, **self.header)
        self.assertEqual(device.interfaces.count(), 4)  # Parent was not deleted

        # Attempt to bulk delete parent & child together
        data = [
            {"id": interface1.pk},
            {"id": child.pk},
        ]
        self.client.delete(self._get_list_url(), data, format='json', **self.header)
        self.assertEqual(device.interfaces.count(), 2)  # Child & parent were both deleted

    def test_create_child_interfaces_mode_invalid_data(self):
        """
        POST data to test interface mode check and invalid tagged/untagged VLANS.
        """
        self.add_permissions('dcim.add_interface')

        vlans = VLAN.objects.all()[0:3]

        # Routed mode, untagged, tagged and qinq service vlan
        invalid_data = {
            'untagged_vlan': vlans[0].pk,
            'tagged_vlans': [vlans[1].pk, vlans[2].pk],
            'qinq_svlan': vlans[2].pk
        }
        self._perform_interface_test_with_invalid_data(None, invalid_data)

        # Routed mode, untagged and tagged vlan
        invalid_data = {
            'untagged_vlan': vlans[0].pk,
            'tagged_vlans': [vlans[1].pk, vlans[2].pk],
        }
        self._perform_interface_test_with_invalid_data(None, invalid_data)

        # Routed mode, untagged vlan
        invalid_data = {
            'untagged_vlan': vlans[0].pk,
        }
        self._perform_interface_test_with_invalid_data(None, invalid_data)

        invalid_data = {
            'tagged_vlans': [vlans[1].pk, vlans[2].pk],
        }
        # Routed mode, qinq service vlan
        self._perform_interface_test_with_invalid_data(None, invalid_data)
        # Access mode, tagged vlans
        self._perform_interface_test_with_invalid_data(InterfaceModeChoices.MODE_ACCESS, invalid_data)
        # All tagged mode, tagged vlans
        self._perform_interface_test_with_invalid_data(InterfaceModeChoices.MODE_TAGGED_ALL, invalid_data)

        invalid_data = {
            'qinq_svlan': vlans[0].pk,
        }
        # Routed mode, qinq service vlan
        self._perform_interface_test_with_invalid_data(None, invalid_data)
        # Access mode, qinq service vlan
        self._perform_interface_test_with_invalid_data(InterfaceModeChoices.MODE_ACCESS, invalid_data)
        # Tagged mode, qinq service vlan
        self._perform_interface_test_with_invalid_data(InterfaceModeChoices.MODE_TAGGED, invalid_data)
        # Tagged-all mode, qinq service vlan
        self._perform_interface_test_with_invalid_data(InterfaceModeChoices.MODE_TAGGED_ALL, invalid_data)

    def test_lag_attributes_on_non_lag_interface(self):
        self.add_permissions('dcim.add_interface')

        for field, value in (
            ('lag_mode', InterfaceLAGModeChoices.MODE_LACP),
            ('lag_hash_policy', InterfaceLAGHashPolicyChoices.POLICY_LAYER2),
        ):
            self._perform_interface_test_with_invalid_data(None, {field: value})

    def test_lag_hash_policy_without_hash_mode(self):
        self.add_permissions('dcim.add_interface')
        data = {
            'device': Device.objects.first().pk,
            'name': 'bond0',
            'type': InterfaceTypeChoices.TYPE_LAG,
            'lag_mode': InterfaceLAGModeChoices.MODE_ACTIVE_BACKUP,
            'lag_hash_policy': InterfaceLAGHashPolicyChoices.POLICY_LAYER3_4,
        }

        response = self.client.post(self._get_list_url(), data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertIn('lag_hash_policy', response.json())

    def test_change_lag_mode_to_non_hash_mode(self):
        """Changing to a non-hashing LAG mode via the API clears the hash policy."""
        self.add_permissions('dcim.change_interface')
        lag = Interface.objects.create(
            device=Device.objects.first(),
            name='bond0',
            type=InterfaceTypeChoices.TYPE_LAG,
            lag_mode=InterfaceLAGModeChoices.MODE_LACP,
            lag_hash_policy=InterfaceLAGHashPolicyChoices.POLICY_LAYER3_4,
        )
        url = self._get_detail_url(lag)

        # A new hash policy which doesn't apply is still rejected
        data = {
            'lag_mode': InterfaceLAGModeChoices.MODE_ACTIVE_BACKUP,
            'lag_hash_policy': InterfaceLAGHashPolicyChoices.POLICY_LAYER2,
        }
        response = self.client.patch(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertIn('lag_hash_policy', response.json())

        data = {'lag_mode': InterfaceLAGModeChoices.MODE_ACTIVE_BACKUP}
        response = self.client.patch(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertIsNone(response.json()['lag_hash_policy'])
        lag.refresh_from_db()
        self.assertEqual(lag.lag_mode, InterfaceLAGModeChoices.MODE_ACTIVE_BACKUP)
        self.assertIsNone(lag.lag_hash_policy)

    def test_change_lag_to_non_lag_type(self):
        """Changing a LAG interface to another type via the API clears its LAG attributes."""
        self.add_permissions('dcim.change_interface')
        lag = Interface.objects.create(
            device=Device.objects.first(),
            name='bond0',
            type=InterfaceTypeChoices.TYPE_LAG,
            lag_mode=InterfaceLAGModeChoices.MODE_LACP,
            lag_hash_policy=InterfaceLAGHashPolicyChoices.POLICY_LAYER3_4,
        )
        data = {'type': InterfaceTypeChoices.TYPE_VIRTUAL}
        response = self.client.patch(self._get_detail_url(lag), data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        lag.refresh_from_db()
        self.assertIsNone(lag.lag_mode)
        self.assertIsNone(lag.lag_hash_policy)

    def test_graphql_filter_lag_attributes(self):
        self.add_permissions('dcim.view_interface')
        lag = Interface.objects.create(
            device=Device.objects.get(name='Device 1'),
            name='LAG 1',
            type=InterfaceTypeChoices.TYPE_LAG,
            lag_mode=InterfaceLAGModeChoices.MODE_LACP,
            lag_hash_policy=InterfaceLAGHashPolicyChoices.POLICY_LAYER3_4,
        )

        for filters in ('lag_mode: {exact: MODE_LACP}', 'lag_hash_policy: {exact: POLICY_LAYER3_4}'):
            with self.subTest(filters=filters):
                query = f'{{ interface_list(filters: {{ {filters} }}) {{ id }} }}'
                response = self.client.post(reverse('graphql'), data={'query': query}, format='json', **self.header)
                self.assertHttpStatus(response, status.HTTP_200_OK)
                data = response.json()
                self.assertNotIn('errors', data)
                self.assertEqual([row['id'] for row in data['data']['interface_list']], [str(lag.pk)])

    def test_list_objects_reuse_peer_serializers(self):
        """Link peers and connected endpoints share one nested serializer each per request."""
        self.add_permissions('dcim.view_interface')
        device = Device.objects.get(name='Device 1')
        peer_device = Device.objects.create(
            device_type=device.device_type, role=device.role, site=device.site, name='Peer Device'
        )
        peers = {}
        for name in ('Interface 1', 'Interface 2'):
            peer = Interface.objects.create(device=peer_device, name=f'Peer {name}', type='1000base-t')
            Cable(a_terminations=[Interface.objects.get(device=device, name=name)], b_terminations=[peer]).save()
            peers[name] = peer.pk
        url = reverse('dcim-api:interface-list')

        def get(params, host):
            with patch.object(
                InterfaceSerializer, '__init__', autospec=True, side_effect=InterfaceSerializer.__init__
            ) as init:
                response = self.client.get(url, {
                    'device_id': device.pk, 'fields': 'name,link_peers,connected_endpoints', **params,
                }, HTTP_HOST=host, **self.header)
            self.assertHttpStatus(response, status.HTTP_200_OK)
            return init.call_count, {interface['name']: interface for interface in response.data['results']}

        one, _ = get({'name': 'Interface 1'}, 'a.example.com')
        three, interfaces = get({}, 'b.example.com')
        self.assertEqual(one, three)
        for name, peer_id in peers.items():
            self.assertEqual([peer['id'] for peer in interfaces[name]['link_peers']], [peer_id])
            self.assertEqual([peer['id'] for peer in interfaces[name]['connected_endpoints']], [peer_id])
            self.assertTrue(interfaces[name]['link_peers'][0]['url'].startswith('http://b.example.com/'))
        self.assertEqual(interfaces['Interface 3']['link_peers'], [])
        self.assertIsNone(interfaces['Interface 3']['connected_endpoints'])

    def test_mac_address_create(self):
        """
        Creating an interface with mac_address creates the primary MACAddress in one request.
        """
        self.add_permissions('dcim.add_interface', 'dcim.add_macaddress')
        device = Device.objects.first()
        data = {
            'device': device.pk,
            'name': 'Interface MAC Create',
            'type': '1000base-t',
            'mac_address': 'AA:BB:CC:DD:EE:FF',
        }
        response = self.client.post(self._get_list_url(), data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_201_CREATED)
        iface = Interface.objects.get(pk=response.data['id'])
        self.assertIsNotNone(iface.primary_mac_address)
        self.assertEqual(str(iface.primary_mac_address.mac_address).upper(), 'AA:BB:CC:DD:EE:FF')
        self.assertEqual(iface.primary_mac_address.assigned_object, iface)

    def test_mac_address_update(self):
        """
        Patching mac_address creates/updates the primary MACAddress in one request.
        """
        self.add_permissions('dcim.change_interface', 'dcim.add_macaddress', 'dcim.change_macaddress')
        iface = Interface.objects.first()
        url = self._get_detail_url(iface)

        # Set a new primary MAC via mac_address shortcut
        response = self.client.patch(url, {'mac_address': '11:22:33:44:55:66'}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        iface.refresh_from_db()
        self.assertIsNotNone(iface.primary_mac_address)
        self.assertEqual(str(iface.primary_mac_address.mac_address).upper(), '11:22:33:44:55:66')

        # Update the MAC to a new value
        response = self.client.patch(url, {'mac_address': 'AA:BB:CC:DD:EE:FF'}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        iface.refresh_from_db()
        self.assertEqual(str(iface.primary_mac_address.mac_address).upper(), 'AA:BB:CC:DD:EE:FF')

        # Clear the primary MAC by sending null
        response = self.client.patch(url, {'mac_address': None}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        iface.refresh_from_db()
        self.assertIsNone(iface.primary_mac_address)

    def test_mac_address_invalid(self):
        """
        Sending an invalid MAC address string returns a 400 error.
        """
        self.add_permissions('dcim.add_interface', 'dcim.add_macaddress')
        device = Device.objects.first()
        data = {
            'device': device.pk,
            'name': 'Interface MAC Bad',
            'type': '1000base-t',
            'mac_address': 'not-a-mac',
        }
        response = self.client.post(self._get_list_url(), data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertIn('mac_address', response.data)

    def test_mac_address_find_or_create(self):
        """
        Patching mac_address with a MAC that already exists on the interface promotes it to primary
        without creating a duplicate MACAddress record.
        """
        self.add_permissions('dcim.change_interface', 'dcim.add_macaddress', 'dcim.change_macaddress')
        iface = Interface.objects.first()

        # Pre-create two MACs assigned to this interface
        mac1 = MACAddress.objects.create(mac_address='CC:DD:EE:FF:00:01', assigned_object=iface)
        mac2 = MACAddress.objects.create(mac_address='CC:DD:EE:FF:00:02', assigned_object=iface)
        iface.primary_mac_address = mac1
        iface.save()

        mac_count_before = iface.mac_addresses.count()
        url = self._get_detail_url(iface)

        # PATCH with mac2's address — should promote mac2, not create a new record
        response = self.client.patch(url, {'mac_address': 'CC:DD:EE:FF:00:02'}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)

        iface.refresh_from_db()
        self.assertEqual(iface.primary_mac_address.pk, mac2.pk)
        self.assertEqual(iface.mac_addresses.count(), mac_count_before)

    def test_channel_binding_survives_combined_mac_address_update(self):
        """
        PATCHing channel_id/parent and mac_address together must not let the mac_address shortcut's
        second instance.save() (see MACAddressShortcutMixin.update()) write the interface's
        pre-propagation, stale in-memory cable_id/_path back over the cable and path just mirrored
        from its newly assigned parent by update_channelized_cable_paths() -- and, on detach, must
        not resurrect the stale in-memory values that update() clears via a queryset .update()
        rather than a save() on this same instance.
        """
        self.add_permissions('dcim.change_interface', 'dcim.add_macaddress')
        device = Device.objects.first()
        channelized_parent = Interface.objects.get(device=device, name='Interface 3')
        far_end = Interface.objects.create(device=device, name='Far End', type='1000base-t')
        cable = Cable(
            profile=CableProfileChoices.BREAKOUT_1C4P_4C1P,
            a_terminations=[channelized_parent],
            b_terminations=[far_end],
        )
        cable.full_clean()
        cable.save()

        child = Interface.objects.get(device=device, name='Interface 1')
        url = self._get_detail_url(child)

        # Attach: bind the channel and set mac_address in the same request.
        data = {
            'parent': channelized_parent.pk,
            'channel_id': 1,
            'type': 'channel',
            'mac_address': 'AA:BB:CC:DD:EE:01',
        }
        response = self.client.patch(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)

        child.refresh_from_db()
        self.assertEqual(
            child.cable_id, cable.pk,
            "the mac_address update's second save() clobbered the cable just mirrored from the parent",
        )
        self.assertEqual(child.cable_positions, [1])
        self.assertIsNotNone(
            child._path_id, "the mac_address update's second save() clobbered the path traced on attach",
        )
        self.assertIsNotNone(child.primary_mac_address)
        self.assertEqual(str(child.primary_mac_address.mac_address).upper(), 'AA:BB:CC:DD:EE:01')

        # Detach: clear the channel binding and change mac_address again in the same request.
        data = {
            'parent': None,
            'channel_id': None,
            'type': '1000base-t',
            'mac_address': 'AA:BB:CC:DD:EE:02',
        }
        response = self.client.patch(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)

        child.refresh_from_db()
        self.assertIsNone(
            child.cable_id, "the mac_address update's second save() resurrected the cleared cable on detach",
        )
        self.assertIsNone(
            child._path_id, "the mac_address update's second save() resurrected the cleared path on detach",
        )
        self.assertEqual(str(child.primary_mac_address.mac_address).upper(), 'AA:BB:CC:DD:EE:02')

    def test_mac_address_conflicts_with_primary_mac_address(self):
        """
        Supplying both the mac_address shortcut and primary_mac_address in one request is rejected
        rather than letting one silently win.
        """
        self.add_permissions('dcim.change_interface', 'dcim.add_macaddress', 'dcim.change_macaddress')
        iface = Interface.objects.first()
        mac = MACAddress.objects.create(mac_address='DD:EE:FF:00:11:22', assigned_object=iface)
        url = self._get_detail_url(iface)

        response = self.client.patch(
            url,
            {'mac_address': 'DD:EE:FF:00:11:33', 'primary_mac_address': {'mac_address': str(mac.mac_address)}},
            format='json',
            **self.header
        )
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)

    def test_mac_address_conflicts_with_explicit_null_primary(self):
        """
        The mac_address shortcut alongside an explicit primary_mac_address=null is a conflict (set vs
        clear) and is rejected, not silently resolved in the shortcut's favor.
        """
        self.add_permissions('dcim.change_interface', 'dcim.add_macaddress')
        iface = Interface.objects.first()
        url = self._get_detail_url(iface)

        response = self.client.patch(
            url,
            {'mac_address': 'DD:EE:FF:00:11:44', 'primary_mac_address': None},
            format='json',
            **self.header
        )
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)

    def test_mac_address_agreeing_with_primary_mac_address_is_accepted(self):
        """
        A read-modify-write round-trip echoes both readable fields with matching values. When the
        shortcut and primary_mac_address designate the same MAC, the request is accepted.
        """
        self.add_permissions(
            'dcim.change_interface', 'dcim.add_macaddress', 'dcim.change_macaddress', 'dcim.view_macaddress'
        )
        iface = Interface.objects.first()
        mac = MACAddress.objects.create(mac_address='DD:EE:FF:00:11:66', assigned_object=iface)
        iface.primary_mac_address = mac
        iface.save()
        url = self._get_detail_url(iface)

        response = self.client.patch(
            url,
            {
                'mac_address': str(mac.mac_address),
                'primary_mac_address': {'mac_address': str(mac.mac_address)},
                'description': 'round-trip edit',
            },
            format='json',
            **self.header
        )
        self.assertHttpStatus(response, status.HTTP_200_OK)
        iface.refresh_from_db()
        self.assertEqual(iface.primary_mac_address_id, mac.pk)
        self.assertEqual(iface.description, 'round-trip edit')

    def test_null_mac_fields_round_trip_accepted(self):
        """
        An interface with no primary MAC round-trips both fields as null; echoing both back is accepted.
        """
        self.add_permissions('dcim.change_interface')
        iface = Interface.objects.first()
        iface.primary_mac_address = None
        iface.save()
        url = self._get_detail_url(iface)

        response = self.client.patch(
            url,
            {'mac_address': None, 'primary_mac_address': None, 'description': 'null round-trip'},
            format='json',
            **self.header
        )
        self.assertHttpStatus(response, status.HTTP_200_OK)

    def test_combined_update_changelog_does_not_reattribute_other_fields(self):
        """
        A combined PATCH of an unrelated field plus the mac_address shortcut produces two ObjectChange
        rows (the fields save, then the primary-MAC save). The MAC change's row must record the state
        after the field save as its prechange, so the unrelated field edit isn't re-reported as part of
        the MAC change.
        """
        self.add_permissions('dcim.change_interface', 'dcim.add_macaddress')
        iface = Interface.objects.first()
        iface.description = 'original'
        iface.primary_mac_address = None
        iface.save()
        url = self._get_detail_url(iface)

        response = self.client.patch(
            url,
            {'description': 'updated', 'mac_address': 'AA:BB:CC:DD:EE:10'},
            format='json',
            **self.header
        )
        self.assertHttpStatus(response, status.HTTP_200_OK)

        changes = ObjectChange.objects.filter(
            action=ObjectChangeActionChoices.ACTION_UPDATE,
            changed_object_type=ContentType.objects.get_for_model(Interface),
            changed_object_id=iface.pk,
        ).order_by('pk')
        # The MAC change is the row whose postchange records the new primary MAC.
        mac_change = changes.filter(postchange_data__primary_mac_address__isnull=False).last()
        self.assertIsNotNone(mac_change)
        # Its prechange must reflect the already-saved description, so the field edit isn't re-attributed.
        self.assertEqual(mac_change.prechange_data['description'], 'updated')

    def test_primary_mac_address_must_belong_to_interface(self):
        """
        Setting primary_mac_address (bypassing the shortcut op) to a MAC not assigned to this interface
        is rejected on update, so the primary MAC can't dangle outside the interface's own MAC set.
        """
        self.add_permissions('dcim.change_interface', 'dcim.change_macaddress')
        iface = Interface.objects.first()
        unassigned = MACAddress.objects.create(mac_address='DD:EE:FF:00:11:55')
        url = self._get_detail_url(iface)

        response = self.client.patch(
            url,
            {'primary_mac_address': {'mac_address': str(unassigned.mac_address)}},
            format='json',
            **self.header
        )
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        iface.refresh_from_db()
        self.assertIsNone(iface.primary_mac_address)

    def test_create_with_unassigned_primary_mac_address(self):
        """
        Creating an interface with a nested, as-yet-unassigned primary_mac_address is allowed: the
        clean() invariant is skipped while adding, and the post_save signal assigns the MAC to the new
        interface. This pins the create-path carve-out against a future signal regression.
        """
        self.add_permissions(
            'dcim.add_interface', 'dcim.add_macaddress', 'dcim.change_macaddress', 'dcim.view_macaddress'
        )
        device = Device.objects.first()
        unassigned = MACAddress.objects.create(mac_address='DD:EE:FF:00:11:77')

        data = {
            'device': device.pk,
            'name': 'Interface With Primary MAC',
            'type': '1000base-t',
            'primary_mac_address': {'mac_address': str(unassigned.mac_address)},
        }
        response = self.client.post(self._get_list_url(), data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_201_CREATED)

        iface = Interface.objects.get(pk=response.data['id'])
        self.assertEqual(iface.primary_mac_address_id, unassigned.pk)
        # The signal assigned the MAC to the new interface, so it isn't a dangling primary.
        unassigned.refresh_from_db()
        self.assertEqual(unassigned.assigned_object, iface)

    @override_settings(CUSTOM_VALIDATORS={'dcim.macaddress': [{'mac_address': {'regex': '^AA:'}}]})
    def test_mac_address_custom_validation_returns_400(self):
        """
        A MAC that fails a custom validator on creation returns a 400, not a 500 (the model
        ValidationError raised inside the serializer is translated to a DRF error).
        """
        self.add_permissions('dcim.add_interface', 'dcim.add_macaddress')
        device = Device.objects.first()
        data = {
            'device': device.pk,
            'name': 'Interface Custom Validation',
            'type': '1000base-t',
            'mac_address': 'BB:CC:DD:EE:FF:00',
        }
        response = self.client.post(self._get_list_url(), data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)

    def test_field_prefetches_follow_requested_fields(self):
        """List and detail responses prefetch the declarations of included fields, counts annotated instead."""
        self.add_permissions('dcim.view_interface')
        declared = InterfaceViewSet.field_prefetches
        declared_before = dict(declared)
        peers = list(declared[('link_peers', 'link_peers_type')])
        endpoints = list(declared[('connected_endpoints', 'connected_endpoints_type')])
        path = list(declared[('connected_endpoints_reachable',)])
        l2vpn = list(declared[('l2vpn_termination',)])
        counts = {'_count_ipaddresses', '_count_fhrp_groups'}
        # fields takes precedence over omit, and both over brief
        cases = {
            '': (peers + endpoints + path + l2vpn, counts),
            'brief=1': ([], set()),
            'fields=id,link_peers_type': (peers, set()),
            'fields=id,connected_endpoints_type': (endpoints, set()),
            'fields=id,connected_endpoints_reachable': (path, set()),
            'fields=id,l2vpn_termination': (l2vpn, set()),
            'fields=id,count_ipaddresses': ([], {'_count_ipaddresses'}),
            'fields=id,count_fhrp_groups': ([], {'_count_fhrp_groups'}),
            'fields=count_ipaddresses': ([], {'_count_ipaddresses'}),
            'omit=link_peers,link_peers_type': (endpoints + path + l2vpn, counts),
            'omit=count_ipaddresses': (peers + endpoints + path + l2vpn, {'_count_fhrp_groups'}),
            'fields=id,link_peers&omit=link_peers': (peers, set()),
            'brief=1&omit=l2vpn_termination': (peers + endpoints + path, counts),
            'brief=1&fields=id': ([], set()),
        }
        for url in (self._get_list_url(), self._get_detail_url(Interface.objects.get(name='Interface 1'))):
            for params, (expected, annotations) in cases.items():
                with self.subTest(url=url, params=params):
                    with self.capture_querysets(InterfaceViewSet) as querysets:
                        response = self.client.get(f'{url}?{params}', **self.header)
                    self.assertHttpStatus(response, status.HTTP_200_OK)
                    self.assert_lookups(querysets, expected)
                    for queryset in querysets:
                        self.assertEqual(set(queryset.query.annotations), annotations)
        self.assertEqual(InterfaceViewSet.queryset._prefetch_related_lookups, ())
        # Reads narrow their own field set, never the class declarations
        self.assertEqual(InterfaceViewSet.field_prefetches, declared_before)

    def test_field_prefetches_keep_class_lookups(self):
        """Lookups on the class queryset stay ahead of the declared ones, and a subclass inherits the declarations."""
        self.add_permissions('dcim.view_interface')
        url = self._get_list_url()
        peers = list(InterfaceViewSet.field_prefetches[('link_peers', 'link_peers_type')])

        queryset = InterfaceViewSet.queryset.prefetch_related('wireless_lans')
        with (
            patch.object(InterfaceViewSet, 'queryset', queryset),
            self.capture_querysets(InterfaceViewSet) as querysets,
        ):
            response = self.client.get(f'{url}?fields=id,link_peers_type', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assert_lookups(querysets, [*queryset._prefetch_related_lookups, *peers])

        # A class lookup on a counted relation stays when its count is annotated
        queryset = InterfaceViewSet.queryset.prefetch_related('ip_addresses')
        with (
            patch.object(InterfaceViewSet, 'queryset', queryset),
            self.capture_querysets(InterfaceViewSet) as querysets,
        ):
            response = self.client.get(f'{url}?fields=id,count_ipaddresses', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assert_lookups(querysets, list(queryset._prefetch_related_lookups))
        for captured in querysets:
            self.assertEqual(set(captured.query.annotations), {'_count_ipaddresses'})

        class PluginInterfaceViewSet(InterfaceViewSet):
            pass

        with self.capture_querysets(PluginInterfaceViewSet) as querysets:
            response = PluginInterfaceViewSet.as_view({'get': 'list'})(
                APIRequestFactory().get(url, {'fields': 'id,link_peers_type'}, **self.header)
            )
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assert_lookups(querysets, peers)

    def test_field_prefetches_keep_shared_declarations(self):
        """A declaration a count shares with another requested field stays when the count is annotated."""
        self.add_permissions('dcim.view_interface')
        shared = ('ip_addresses',)
        field_prefetches = {**InterfaceViewSet.field_prefetches, ('count_ipaddresses', 'description'): shared}
        with (
            patch.object(InterfaceViewSet, 'field_prefetches', field_prefetches),
            self.capture_querysets(InterfaceViewSet) as querysets,
        ):
            response = self.client.get(
                f'{self._get_list_url()}?fields=id,description,count_ipaddresses', **self.header
            )
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assert_lookups(querysets, list(shared))
        for queryset in querysets:
            self.assertEqual(set(queryset.query.annotations), {'_count_ipaddresses'})

    def test_field_prefetches_for_other_reads(self):
        """Exports and writes carry every declaration and annotate no count, the trace action its path nodes."""
        self.add_permissions('dcim.view_interface', 'dcim.change_interface', 'extras.view_exporttemplate')
        declared = [lookup for lookups in InterfaceViewSet.field_prefetches.values() for lookup in lookups]
        interface = Interface.objects.get(name='Interface 1')
        export_template = ExportTemplate.objects.create(
            name='Interfaces', template_code='{% for interface in queryset %}{{ interface.name }},{% endfor %}'
        )
        export_template.object_types.set([ObjectType.objects.get_for_model(Interface)])

        # Exports and writes load every declaration, whatever fields the response selects
        with self.capture_querysets(InterfaceViewSet) as querysets:
            for params in ('fields=id&export=Interfaces', 'export=Interfaces'):
                response = self.client.get(f'{self._get_list_url()}?{params}', **self.header)
                self.assertHttpStatus(response, status.HTTP_200_OK)
            for params in ('fields=id', 'fields=id,count_ipaddresses'):
                response = self.client.patch(
                    f'{self._get_detail_url(interface)}?{params}', {'description': 'New'}, format='json', **self.header
                )
                self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assert_lookups(querysets, declared)
        self.assertFalse([queryset.query.annotations for queryset in querysets if queryset.query.annotations])

        # The trace action loads the path nodes as the connected endpoint fields do, whatever fields are selected
        peer = Interface.objects.create(device=interface.device, name='Peer', type=InterfaceTypeChoices.TYPE_1GE_FIXED)
        Cable(a_terminations=[interface], b_terminations=[peer]).save()
        url = reverse('dcim-api:interface-trace', kwargs={'pk': interface.pk})

        def trace(params, queryset, field_prefetches):
            with (
                patch.object(InterfaceViewSet, 'queryset', queryset),
                patch.object(InterfaceViewSet, 'field_prefetches', field_prefetches),
                CaptureQueriesContext(connection) as queries,
            ):
                response = self.client.get(f'{url}?{params}', **self.header)
            self.assertHttpStatus(response, status.HTTP_200_OK)
            return response.json(), sum('"users_token"' not in entry['sql'] for entry in queries.captured_queries)

        self.client.get(url, **self.header)
        queryset = InterfaceViewSet.queryset
        expected, eager_count = trace('', queryset.prefetch_related(*self.eager_prefetches), {})
        unprefetched, unprefetched_count = trace('', queryset, {})
        self.assertEqual(unprefetched, expected)
        for params in ('', 'fields=id'):
            with self.subTest(params=params):
                data, count = trace(params, queryset, InterfaceViewSet.field_prefetches)
                self.assertEqual(data, expected)
                self.assertLessEqual(count, eager_count)
                self.assertLess(count, unprefetched_count)

    def test_count_ipaddresses_and_fhrp_groups(self):
        """Counts come from annotations of the interface's object type, never from loaded related objects."""
        self.add_permissions('dcim.view_interface')
        interface = Interface.objects.get(name='Interface 1')
        group = FHRPGroup.objects.create(
            pk=interface.pk, protocol=FHRPGroupProtocolChoices.PROTOCOL_VRRP2, group_id=1
        )
        other_group = FHRPGroup.objects.create(
            pk=interface.pk + 1, protocol=FHRPGroupProtocolChoices.PROTOCOL_VRRP2, group_id=2
        )
        vm_interface = VMInterface.objects.create(
            pk=interface.pk, virtual_machine=create_test_virtualmachine('Virtual Machine 1'), name='eth0'
        )
        IPAddress.objects.bulk_create((
            IPAddress(address='192.0.2.1/24', assigned_object=interface),
            IPAddress(address='2001:db8::1/64', assigned_object=interface),
            IPAddress(address='192.0.2.2/24', assigned_object=vm_interface),
            IPAddress(address='192.0.2.254/24', assigned_object=group),
        ))
        FHRPGroupAssignment.objects.bulk_create((
            FHRPGroupAssignment(group=group, interface=interface, priority=100),
            # Two on the VM interface, so a count of the wrong object type cannot match
            FHRPGroupAssignment(group=group, interface=vm_interface, priority=100),
            FHRPGroupAssignment(group=other_group, interface=vm_interface, priority=100),
        ))

        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(self._get_list_url(), **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        counts = {
            row['name']: (row['count_ipaddresses'], row['count_fhrp_groups']) for row in response.data['results']
        }
        self.assertEqual(counts, {'Interface 1': (2, 1), 'Interface 2': (0, 0), 'Interface 3': (0, 0)})
        # Only the interface statement reads the related tables, through its two count subqueries
        statements = [
            query['sql'] for query in queries.captured_queries
            if '"ipam_ipaddress"' in query['sql'] or '"ipam_fhrpgroupassignment"' in query['sql']
        ]
        self.assertEqual(len(statements), 1)
        self.assertTrue(statements[0].startswith('SELECT "dcim_interface"'))
        # Unannotated instances count through the relations
        self.assertEqual((interface.count_ipaddresses, interface.count_fhrp_groups), (2, 1))

    def test_count_event_payloads_use_write_prefetches(self):
        """Write and delete event payloads take both counts from the write prefetches, whatever fields are selected."""
        self.add_permissions('dcim.view_interface', 'dcim.change_interface', 'dcim.delete_interface')
        interfaces = Interface.objects.filter(name__in=('Interface 1', 'Interface 2')).order_by('name')
        interface1, interface2 = interfaces
        group = FHRPGroup.objects.create(protocol=FHRPGroupProtocolChoices.PROTOCOL_VRRP2, group_id=1)
        IPAddress.objects.bulk_create((
            IPAddress(address='192.0.2.1/24', assigned_object=interface1),
            IPAddress(address='192.0.2.2/24', assigned_object=interface1),
            IPAddress(address='192.0.2.3/24', assigned_object=interface2),
        ))
        FHRPGroupAssignment.objects.create(group=group, interface=interface1, priority=100)

        def payload_counts(events):
            return {
                event['data']['name']: (event['data']['count_ipaddresses'], event['data']['count_fhrp_groups'])
                for event in events if isinstance(event['object'], Interface)
            }

        def fallback_counts(queries):
            # The count properties' per-interface fallback
            return [
                query['sql'] for query in queries.captured_queries
                if query['sql'].startswith('SELECT COUNT(*)') and (
                    '"ipam_ipaddress"."assigned_object_id"' in query['sql']
                    or '"ipam_fhrpgroupassignment"."interface_id"' in query['sql']
                )
            ]

        writes = (
            ('single', self._get_detail_url(interface1), {'description': 'New'}, {'Interface 1': (2, 1)}),
            (
                'bulk', self._get_list_url(),
                [{'id': interface.pk, 'description': 'Bulk'} for interface in interfaces],
                {'Interface 1': (2, 1), 'Interface 2': (1, 0)},
            ),
        )
        for label, url, data, expected in writes:
            with self.subTest(write=label):
                with (
                    patch('netbox.context_managers.flush_events') as flush_events,
                    CaptureQueriesContext(connection) as queries,
                ):
                    response = self.client.patch(f'{url}?fields=id,description', data, format='json', **self.header)
                    self.assertHttpStatus(response, status.HTTP_200_OK)
                    (events,) = flush_events.call_args.args
                    # Update payloads serialize on first access
                    counts = payload_counts(events)
                self.assertEqual(counts, expected)
                self.assertEqual(fallback_counts(queries), [])

        # Delete payloads serialize before the rows go, within the request
        with (
            patch('netbox.context_managers.flush_events') as flush_events,
            CaptureQueriesContext(connection) as queries,
        ):
            response = self.client.delete(f'{self._get_detail_url(interface1)}?fields=id', **self.header)
        self.assertHttpStatus(response, status.HTTP_204_NO_CONTENT)
        (events,) = flush_events.call_args.args
        self.assertEqual(payload_counts(events), {'Interface 1': (2, 1)})
        self.assertEqual(fallback_counts(queries), [])

    def test_pagination_count_excludes_count_subqueries(self):
        """The pagination count of a DISTINCT-filtered list leaves out the count subqueries."""
        self.add_permissions('dcim.view_interface')
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(self._get_list_url(), {'name': 'Interface 1'}, **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(response.data['count'], 1)
        (count_sql,) = [
            query['sql'] for query in queries.captured_queries if query['sql'].startswith('SELECT COUNT(*)')
        ]
        # The name filter must make the list DISTINCT for this test to mean anything
        self.assertIn('DISTINCT', count_sql)
        self.assertNotIn('"ipam_ipaddress"', count_sql)
        self.assertNotIn('"ipam_fhrpgroupassignment"', count_sql)


class FrontPortTestCase(Mixins.LinkPeersMixin, APIViewTestCases.APIViewTestCase):
    model = FrontPort
    brief_fields = ['_occupied', 'cable', 'description', 'device', 'display', 'id', 'name', 'url']
    bulk_update_data = {
        'description': 'New description',
    }
    bulk_update_invalid_data = {
        'color': 'not-a-color',
    }
    peer_termination_type = Interface
    user_permissions = ('dcim.view_device', 'dcim.view_rearport')

    @classmethod
    def setUpTestData(cls):
        manufacturer = Manufacturer.objects.create(name='Test Manufacturer 1', slug='test-manufacturer-1')
        devicetype = DeviceType.objects.create(manufacturer=manufacturer, model='Device Type 1', slug='device-type-1')
        site = Site.objects.create(name='Site 1', slug='site-1')
        role = DeviceRole.objects.create(name='Test Device Role 1', slug='test-device-role-1', color='ff0000')
        device = Device.objects.create(device_type=devicetype, role=role, name='Device 1', site=site)

        rear_ports = (
            RearPort(device=device, name='Rear Port 1', type=PortTypeChoices.TYPE_8P8C),
            RearPort(device=device, name='Rear Port 2', type=PortTypeChoices.TYPE_8P8C),
            RearPort(device=device, name='Rear Port 3', type=PortTypeChoices.TYPE_8P8C),
            RearPort(device=device, name='Rear Port 4', type=PortTypeChoices.TYPE_8P8C),
            RearPort(device=device, name='Rear Port 5', type=PortTypeChoices.TYPE_8P8C),
            RearPort(device=device, name='Rear Port 6', type=PortTypeChoices.TYPE_8P8C),
        )
        RearPort.objects.bulk_create(rear_ports)
        front_ports = (
            FrontPort(device=device, name='Front Port 1', type=PortTypeChoices.TYPE_8P8C),
            FrontPort(device=device, name='Front Port 2', type=PortTypeChoices.TYPE_8P8C),
            FrontPort(device=device, name='Front Port 3', type=PortTypeChoices.TYPE_8P8C),
        )
        FrontPort.objects.bulk_create(front_ports)
        PortMapping.objects.bulk_create([
            PortMapping(device=device, front_port=front_ports[0], rear_port=rear_ports[0]),
            PortMapping(device=device, front_port=front_ports[1], rear_port=rear_ports[1]),
            PortMapping(device=device, front_port=front_ports[2], rear_port=rear_ports[2]),
        ])

        cls.create_data = [
            {
                'device': device.pk,
                'name': 'Front Port 4',
                'type': PortTypeChoices.TYPE_8P8C,
                'rear_ports': [
                    {
                        'position': 1,
                        'rear_port': rear_ports[3].pk,
                        'rear_port_position': 1,
                    },
                ],
            },
            {
                'device': device.pk,
                'name': 'Front Port 5',
                'type': PortTypeChoices.TYPE_8P8C,
                'rear_ports': [
                    {
                        'position': 1,
                        'rear_port': rear_ports[4].pk,
                        'rear_port_position': 1,
                    },
                ],
            },
            {
                'device': device.pk,
                'name': 'Front Port 6',
                'type': PortTypeChoices.TYPE_8P8C,
                'rear_ports': [
                    {
                        'position': 1,
                        'rear_port': rear_ports[5].pk,
                        'rear_port_position': 1,
                    },
                ],
            },
        ]

        cls.update_data = {
            'type': PortTypeChoices.TYPE_LC,
            'rear_ports': [
                {
                    'position': 1,
                    'rear_port': rear_ports[3].pk,
                    'rear_port_position': 1,
                },
            ],
        }

    def test_update_object(self):
        super().test_update_object()

        # Check that the port mapping was updated after modifying the front port
        front_port = FrontPort.objects.get(name='Front Port 1')
        rear_port = RearPort.objects.get(name='Rear Port 4')
        self.assertTrue(
            PortMapping.objects.filter(
                front_port=front_port,
                front_port_position=1,
                rear_port=rear_port,
                rear_port_position=1,
            ).exists()
        )

    @tag('regression')  # Issue #18991
    def test_front_port_paths(self):
        device = Device.objects.first()
        interface1 = Interface.objects.create(device=device, name='Interface 1')
        rear_port = RearPort.objects.create(device=device, name='Rear Port 10', type=PortTypeChoices.TYPE_8P8C)
        front_port = FrontPort.objects.create(device=device, name='Front Port 10', type=PortTypeChoices.TYPE_8P8C)
        PortMapping.objects.create(device=device, front_port=front_port, rear_port=rear_port)
        Cable.objects.create(a_terminations=[interface1], b_terminations=[front_port])

        self.add_permissions(f'dcim.view_{self.model._meta.model_name}')
        url = reverse(f'dcim-api:{self.model._meta.model_name}-paths', kwargs={'pk': front_port.pk})
        response = self.client.get(url, **self.header)

        self.assertHttpStatus(response, status.HTTP_200_OK)


class RearPortTestCase(Mixins.LinkPeersMixin, APIViewTestCases.APIViewTestCase):
    model = RearPort
    brief_fields = ['_occupied', 'cable', 'description', 'device', 'display', 'id', 'name', 'url']
    bulk_update_data = {
        'description': 'New description',
    }
    bulk_update_invalid_data = {
        'color': 'not-a-color',
    }
    peer_termination_type = Interface
    user_permissions = ('dcim.view_device', )

    @classmethod
    def setUpTestData(cls):
        manufacturer = Manufacturer.objects.create(name='Test Manufacturer 1', slug='test-manufacturer-1')
        devicetype = DeviceType.objects.create(manufacturer=manufacturer, model='Device Type 1', slug='device-type-1')
        site = Site.objects.create(name='Site 1', slug='site-1')
        role = DeviceRole.objects.create(name='Test Device Role 1', slug='test-device-role-1', color='ff0000')
        device = Device.objects.create(device_type=devicetype, role=role, name='Device 1', site=site)

        front_ports = (
            FrontPort(device=device, name='Front Port 1', type=PortTypeChoices.TYPE_8P8C),
            FrontPort(device=device, name='Front Port 2', type=PortTypeChoices.TYPE_8P8C),
            FrontPort(device=device, name='Front Port 3', type=PortTypeChoices.TYPE_8P8C),
            FrontPort(device=device, name='Front Port 4', type=PortTypeChoices.TYPE_8P8C),
            FrontPort(device=device, name='Front Port 5', type=PortTypeChoices.TYPE_8P8C),
            FrontPort(device=device, name='Front Port 6', type=PortTypeChoices.TYPE_8P8C),
        )
        FrontPort.objects.bulk_create(front_ports)
        rear_ports = (
            RearPort(device=device, name='Rear Port 1', type=PortTypeChoices.TYPE_8P8C),
            RearPort(device=device, name='Rear Port 2', type=PortTypeChoices.TYPE_8P8C),
            RearPort(device=device, name='Rear Port 3', type=PortTypeChoices.TYPE_8P8C),
        )
        RearPort.objects.bulk_create(rear_ports)

        cls.create_data = [
            {
                'device': device.pk,
                'name': 'Rear Port 4',
                'type': PortTypeChoices.TYPE_8P8C,
                'front_ports': [
                    {
                        'position': 1,
                        'front_port': front_ports[3].pk,
                        'front_port_position': 1,
                    },
                ],
            },
            {
                'device': device.pk,
                'name': 'Rear Port 5',
                'type': PortTypeChoices.TYPE_8P8C,
                'front_ports': [
                    {
                        'position': 1,
                        'front_port': front_ports[4].pk,
                        'front_port_position': 1,
                    },
                ],
            },
            {
                'device': device.pk,
                'name': 'Rear Port 6',
                'type': PortTypeChoices.TYPE_8P8C,
                'front_ports': [
                    {
                        'position': 1,
                        'front_port': front_ports[5].pk,
                        'front_port_position': 1,
                    },
                ],
            },
        ]

        cls.update_data = {
            'type': PortTypeChoices.TYPE_LC,
            'front_ports': [
                {
                    'position': 1,
                    'front_port': front_ports[3].pk,
                    'front_port_position': 1,
                },
            ],
        }

    def test_update_object(self):
        super().test_update_object()

        # Check that the port mapping was updated after modifying the rear port
        front_port = FrontPort.objects.get(name='Front Port 4')
        rear_port = RearPort.objects.get(name='Rear Port 1')
        self.assertTrue(
            PortMapping.objects.filter(
                front_port=front_port,
                front_port_position=1,
                rear_port=rear_port,
                rear_port_position=1,
            ).exists()
        )

    @tag('regression')  # Issue #18991
    def test_rear_port_paths(self):
        device = Device.objects.first()
        interface1 = Interface.objects.create(device=device, name='Interface 1')
        rear_port = RearPort.objects.create(
            device=device,
            name='Rear Port 10',
            type=PortTypeChoices.TYPE_8P8C,
        )
        Cable.objects.create(a_terminations=[interface1], b_terminations=[rear_port])

        self.add_permissions(f'dcim.view_{self.model._meta.model_name}')
        url = reverse(f'dcim-api:{self.model._meta.model_name}-paths', kwargs={'pk': rear_port.pk})
        response = self.client.get(url, **self.header)

        self.assertHttpStatus(response, status.HTTP_200_OK)

    def test_paths_reuse_node_serializers(self):
        """The paths through a rear port share one nested serializer per node type."""
        device = Device.objects.first()
        rear_ports = {}
        for positions in (1, 2):
            rear_port = RearPort.objects.create(
                device=device, name=f'Path Rear Port {positions}', type=PortTypeChoices.TYPE_8P8C, positions=positions
            )
            for position in range(1, positions + 1):
                front_port = FrontPort.objects.create(
                    device=device, name=f'Path Front Port {positions}-{position}', type=PortTypeChoices.TYPE_8P8C
                )
                PortMapping.objects.create(
                    device=device, front_port=front_port, rear_port=rear_port, rear_port_position=position
                )
                interface = Interface.objects.create(device=device, name=f'Path Interface {positions}-{position}')
                Cable.objects.create(a_terminations=[interface], b_terminations=[front_port])
            rear_ports[positions] = rear_port.pk
        self.add_permissions('dcim.view_rearport')

        def get(positions, host):
            url = reverse('dcim-api:rearport-paths', kwargs={'pk': rear_ports[positions]})
            with patch.object(
                InterfaceSerializer, '__init__', autospec=True, side_effect=InterfaceSerializer.__init__
            ) as init:
                response = self.client.get(url, HTTP_HOST=host, **self.header)
            self.assertHttpStatus(response, status.HTTP_200_OK)
            return init.call_count, response.data

        one, _ = get(1, 'a.example.com')
        two, paths = get(2, 'b.example.com')
        self.assertEqual(one, two)
        self.assertEqual(
            sorted(path['path'][0][0]['name'] for path in paths),
            ['Path Interface 2-1', 'Path Interface 2-2'],
        )
        for path in paths:
            self.assertEqual(path['path'][-1][0]['id'], rear_ports[2])
            self.assertTrue(path['path'][0][0]['url'].startswith('http://b.example.com/'))


class ModuleBayTestCase(APIViewTestCases.APIViewTestCase):
    model = ModuleBay
    brief_fields = ['_occupied', 'description', 'display', 'enabled', 'id', 'installed_module', 'name', 'url']
    bulk_update_data = {
        'description': 'New description',
    }
    bulk_update_invalid_data = {
        'owner': 99999,
    }
    user_permissions = ('dcim.view_device', )

    @classmethod
    def setUpTestData(cls):
        manufacturer = Manufacturer.objects.create(name='Test Manufacturer 1', slug='test-manufacturer-1')
        site = Site.objects.create(name='Site 1', slug='site-1')
        role = DeviceRole.objects.create(name='Test Device Role 1', slug='test-device-role-1', color='ff0000')

        device_type = DeviceType.objects.create(manufacturer=manufacturer, model='Device Type 1', slug='device-type-1')
        device = Device.objects.create(device_type=device_type, role=role, name='Device 1', site=site)

        module_bays = (
            ModuleBay(device=device, name='Device Bay 1', enabled=True),
            ModuleBay(device=device, name='Device Bay 2', enabled=False),
            ModuleBay(device=device, name='Device Bay 3', enabled=True),
        )
        for module_bay in module_bays:
            module_bay.save()

        module_bay_types = (
            ModuleBayType(manufacturer=manufacturer, name='Module Bay Type 1', slug='module-bay-type-1'),
            ModuleBayType(manufacturer=manufacturer, name='Module Bay Type 2', slug='module-bay-type-2'),
        )
        ModuleBayType.objects.bulk_create(module_bay_types)
        for module_bay in module_bays:
            module_bay.module_bay_types.set(module_bay_types)

        cls.create_data = [
            {
                'device': device.pk,
                'name': 'Device Bay 4',
                'enabled': False,
                'module_bay_types': [module_bay_types[0].pk, module_bay_types[1].pk],
            },
            {
                'device': device.pk,
                'name': 'Device Bay 5',
                'module_bay_types': [module_bay_types[0].pk],
            },
            {
                'device': device.pk,
                'name': 'Device Bay 6',
            },
        ]

    def test_is_module_compatible_flag(self):
        """
        is_module_compatible should be True when no bay types restrict the bay, and False
        when the bay's types and the installed module type's types share no common members.
        """
        self.add_permissions('dcim.view_modulebay', 'dcim.view_module', 'dcim.view_moduletype')
        manufacturer = Manufacturer.objects.create(
            name='Compat Manufacturer', slug='compat-manufacturer'
        )
        device = create_test_device('Compat Bay Test Device')

        bay_type_a = ModuleBayType.objects.create(
            manufacturer=manufacturer, name='Compat Bay Type A', slug='compat-bay-type-a'
        )
        bay_type_b = ModuleBayType.objects.create(
            manufacturer=manufacturer, name='Compat Bay Type B', slug='compat-bay-type-b'
        )

        module_type = ModuleType.objects.create(manufacturer=manufacturer, model='Compat MT')
        module_type.module_bay_types.set([bay_type_a])

        compatible_bay = ModuleBay.objects.create(device=device, name='Compat Bay C')
        compatible_bay.module_bay_types.set([bay_type_a])
        Module.objects.create(device=device, module_bay=compatible_bay, module_type=module_type)

        incompatible_bay = ModuleBay.objects.create(device=device, name='Compat Bay I')
        incompatible_bay.module_bay_types.set([bay_type_b])
        Module.objects.create(device=device, module_bay=incompatible_bay, module_type=module_type)

        empty_bay = ModuleBay.objects.create(device=device, name='Compat Bay E')

        url = reverse('dcim-api:modulebay-detail', kwargs={'pk': compatible_bay.pk})
        response = self.client.get(url, **self.header)
        self.assertHttpStatus(response, 200)
        self.assertTrue(response.data['is_module_compatible'])

        url = reverse('dcim-api:modulebay-detail', kwargs={'pk': incompatible_bay.pk})
        response = self.client.get(url, **self.header)
        self.assertHttpStatus(response, 200)
        self.assertFalse(response.data['is_module_compatible'])

        url = reverse('dcim-api:modulebay-detail', kwargs={'pk': empty_bay.pk})
        response = self.client.get(url, **self.header)
        self.assertHttpStatus(response, 200)
        self.assertTrue(response.data['is_module_compatible'])

    def test_module_bay_types_write(self):
        """
        module_bay_types accepts a list of primary keys, renders as nested objects, is cleared by an
        empty list, and rejects an unknown primary key without altering the existing assignment.
        """
        self.add_permissions('dcim.view_modulebay', 'dcim.change_modulebay')
        bay_type = ModuleBayType.objects.first()
        module_bay = self._get_queryset().first()
        url = self._get_detail_url(module_bay)
        self.assertEqual(module_bay.module_bay_types.count(), 2)

        # Assigning by primary key replaces the existing set rather than adding to it
        response = self.client.patch(url, {'module_bay_types': [bay_type.pk]}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertListEqual([mbt.pk for mbt in module_bay.module_bay_types.all()], [bay_type.pk])

        # The response renders nested objects, not bare primary keys
        self.assertIsInstance(response.data['module_bay_types'][0], dict)
        self.assertEqual(response.data['module_bay_types'][0]['id'], bay_type.pk)
        self.assertEqual(response.data['module_bay_types'][0]['name'], bay_type.name)

        # An unknown primary key is rejected without altering the existing assignment
        bad_pk = ModuleBayType.objects.order_by('pk').last().pk + 1
        response = self.client.patch(url, {'module_bay_types': [bad_pk]}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertIn('module_bay_types', response.data)
        self.assertListEqual([mbt.pk for mbt in module_bay.module_bay_types.all()], [bay_type.pk])

        # An empty list clears the assignment
        response = self.client.patch(url, {'module_bay_types': []}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(module_bay.module_bay_types.count(), 0)

    @tag('regression')  # Issue #23323
    def test_installed_module_is_read_only(self):
        """Creating or updating a module bay ignores installed_module."""
        module_bay = ModuleBay.objects.get(name='Device Bay 1')
        other_bay = ModuleBay.objects.get(name='Device Bay 3')
        module_type = ModuleType.objects.create(manufacturer=Manufacturer.objects.first(), model='Module Type 1')
        module = Module.objects.create(device=module_bay.device, module_bay=module_bay, module_type=module_type)
        other_module = Module.objects.create(device=other_bay.device, module_bay=other_bay, module_type=module_type)

        self.add_permissions('dcim.add_modulebay', 'dcim.change_modulebay')
        for installed_module in (None, other_module.pk, -1):
            with self.subTest(action='create', installed_module=installed_module):
                data = {
                    'device': module_bay.device.pk,
                    'name': f'Module Bay {installed_module}',
                    'installed_module': installed_module,
                }
                response = self.client.post(self._get_list_url(), data, format='json', **self.header)
                self.assertHttpStatus(response, status.HTTP_201_CREATED)
                self.assertIsNone(response.data['installed_module'])

            with self.subTest(action='update', installed_module=installed_module):
                data = {'installed_module': installed_module}
                response = self.client.patch(self._get_detail_url(module_bay), data, format='json', **self.header)
                self.assertHttpStatus(response, status.HTTP_200_OK)
                self.assertEqual(response.data['installed_module']['id'], module.pk)

        module.refresh_from_db()
        other_module.refresh_from_db()
        self.assertEqual(module.module_bay, module_bay)
        self.assertEqual(other_module.module_bay, other_bay)


class DeviceBayTestCase(APIViewTestCases.APIViewTestCase):
    model = DeviceBay
    brief_fields = ['_occupied', 'description', 'device', 'display', 'enabled', 'id', 'name', 'url']
    bulk_update_data = {
        'description': 'New description',
    }
    bulk_update_invalid_data = {
        'owner': 99999,
    }
    user_permissions = ('dcim.view_device', )

    @classmethod
    def setUpTestData(cls):
        manufacturer = Manufacturer.objects.create(name='Test Manufacturer 1', slug='test-manufacturer-1')
        site = Site.objects.create(name='Site 1', slug='site-1')
        role = DeviceRole.objects.create(name='Test Device Role 1', slug='test-device-role-1', color='ff0000')

        device_types = (
            DeviceType(
                manufacturer=manufacturer,
                model='Device Type 1',
                slug='device-type-1',
                subdevice_role=SubdeviceRoleChoices.ROLE_PARENT
            ),
            DeviceType(
                manufacturer=manufacturer,
                model='Device Type 2',
                slug='device-type-2',
                subdevice_role=SubdeviceRoleChoices.ROLE_CHILD
            ),
        )
        DeviceType.objects.bulk_create(device_types)

        devices = (
            Device(device_type=device_types[0], role=role, name='Device 1', site=site),
            Device(device_type=device_types[1], role=role, name='Device 2', site=site),
            Device(device_type=device_types[1], role=role, name='Device 3', site=site),
            Device(device_type=device_types[1], role=role, name='Device 4', site=site),
        )
        Device.objects.bulk_create(devices)

        device_bays = (
            DeviceBay(device=devices[0], name='Device Bay 1', enabled=True),
            DeviceBay(device=devices[0], name='Device Bay 2', enabled=False),
            DeviceBay(device=devices[0], name='Device Bay 3', enabled=True),
        )
        DeviceBay.objects.bulk_create(device_bays)

        cls.create_data = [
            {
                'device': devices[0].pk,
                'name': 'Device Bay 4',
                'installed_device': devices[1].pk,
            },
            {
                'device': devices[0].pk,
                'name': 'Device Bay 5',
                'installed_device': devices[2].pk,
            },
            {
                'device': devices[0].pk,
                'name': 'Device Bay 6',
                'installed_device': devices[3].pk,
            },
        ]


class InventoryItemTestCase(APIViewTestCases.APIViewTestCase):
    model = InventoryItem
    brief_fields = ['_depth', 'description', 'device', 'display', 'id', 'name', 'url']
    bulk_update_data = {
        'description': 'New description',
    }
    bulk_update_invalid_data = {
        'status': 'not-a-valid-status',
    }
    user_permissions = ('dcim.view_device', 'dcim.view_manufacturer')

    @classmethod
    def setUpTestData(cls):
        manufacturer = Manufacturer.objects.create(name='Test Manufacturer 1', slug='test-manufacturer-1')
        devicetype = DeviceType.objects.create(manufacturer=manufacturer, model='Device Type 1', slug='device-type-1')
        site = Site.objects.create(name='Site 1', slug='site-1')
        role = DeviceRole.objects.create(name='Test Device Role 1', slug='test-device-role-1', color='ff0000')
        device = Device.objects.create(device_type=devicetype, role=role, name='Device 1', site=site)

        roles = (
            InventoryItemRole(name='Inventory Item Role 1', slug='inventory-item-role-1'),
            InventoryItemRole(name='Inventory Item Role 2', slug='inventory-item-role-2'),
        )
        InventoryItemRole.objects.bulk_create(roles)

        interfaces = (
            Interface(device=device, name='Interface 1'),
            Interface(device=device, name='Interface 2'),
            Interface(device=device, name='Interface 3'),
        )
        Interface.objects.bulk_create(interfaces)

        InventoryItem.objects.create(
            device=device, name='Inventory Item 1', role=roles[0], manufacturer=manufacturer, component=interfaces[0]
        )
        InventoryItem.objects.create(
            device=device, name='Inventory Item 2', role=roles[0], manufacturer=manufacturer, component=interfaces[1]
        )
        InventoryItem.objects.create(
            device=device, name='Inventory Item 3', role=roles[0], manufacturer=manufacturer, component=interfaces[2]
        )

        cls.create_data = [
            {
                'device': device.pk,
                'name': 'Inventory Item 4',
                'role': roles[1].pk,
                'manufacturer': manufacturer.pk,
                'component_type': 'dcim.interface',
                'component_id': interfaces[0].pk,
            },
            {
                'device': device.pk,
                'name': 'Inventory Item 5',
                'role': roles[1].pk,
                'manufacturer': manufacturer.pk,
                'component_type': 'dcim.interface',
                'component_id': interfaces[1].pk,
            },
            {
                'device': device.pk,
                'name': 'Inventory Item 6',
                'role': roles[1].pk,
                'manufacturer': manufacturer.pk,
                'component_type': 'dcim.interface',
                'component_id': interfaces[2].pk,
            },
        ]

    @tag('regression')  # Ref: #24025
    def test_create_rejects_foreign_parent(self):
        """A parent item on another device returns HTTP 400 and creates nothing."""
        self.add_permissions('dcim.add_inventoryitem')
        device = Device.objects.get(name='Device 1')
        other_device = Device.objects.create(
            device_type=device.device_type, role=device.role, name='Device 2', site=device.site
        )
        foreign_parent = InventoryItem.objects.create(device=other_device, name='Chassis')
        item_count = InventoryItem.objects.count()
        data = {'device': device.pk, 'name': 'Optic', 'parent': foreign_parent.pk}

        response = self.client.post(self._get_list_url(), data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertIn('parent', response.data)
        self.assertEqual(InventoryItem.objects.count(), item_count)


class InventoryItemRoleTestCase(APIViewTestCases.APIViewTestCase):
    model = InventoryItemRole
    brief_fields = ['description', 'display', 'id', 'inventoryitem_count', 'name', 'slug', 'url']
    create_data = [
        {
            'name': 'Inventory Item Role 4',
            'slug': 'inventory-item-role-4',
            'color': 'ffff00',
        },
        {
            'name': 'Inventory Item Role 5',
            'slug': 'inventory-item-role-5',
            'color': 'ffff00',
        },
        {
            'name': 'Inventory Item Role 6',
            'slug': 'inventory-item-role-6',
            'color': 'ffff00',
        },
    ]
    bulk_update_data = {
        'description': 'New description',
    }
    bulk_update_invalid_data = {
        'color': 'not-a-color',
    }

    @classmethod
    def setUpTestData(cls):

        roles = (
            InventoryItemRole(name='Inventory Item Role 1', slug='inventory-item-role-1', color='ff0000'),
            InventoryItemRole(name='Inventory Item Role 2', slug='inventory-item-role-2', color='00ff00'),
            InventoryItemRole(name='Inventory Item Role 3', slug='inventory-item-role-3', color='0000ff'),
        )
        InventoryItemRole.objects.bulk_create(roles)


class CableBundleTestCase(APIViewTestCases.APIViewTestCase):
    model = CableBundle
    brief_fields = ['description', 'display', 'id', 'name', 'url']
    create_data = [
        {'name': 'Cable Bundle 4'},
        {'name': 'Cable Bundle 5'},
        {'name': 'Cable Bundle 6'},
    ]
    bulk_update_data = {
        'description': 'New description',
    }
    bulk_update_invalid_data = {
        'owner': 99999,
    }

    @classmethod
    def setUpTestData(cls):
        cable_bundles = (
            CableBundle(name='Cable Bundle 1'),
            CableBundle(name='Cable Bundle 2'),
            CableBundle(name='Cable Bundle 3'),
        )
        CableBundle.objects.bulk_create(cable_bundles)

    def test_cable_count(self):
        """cable_count annotation is returned correctly in the API response."""
        self.add_permissions('dcim.view_cablebundle')
        bundle = CableBundle.objects.first()

        site = Site.objects.create(name='CB Test Site', slug='cb-test-site')
        manufacturer = Manufacturer.objects.create(name='CB Manufacturer', slug='cb-manufacturer')
        device_type = DeviceType.objects.create(
            manufacturer=manufacturer, model='CB Device Type', slug='cb-device-type'
        )
        role = DeviceRole.objects.create(name='CB Role', slug='cb-role', color='ff0000')
        devices = (
            Device(device_type=device_type, role=role, name='CB Device 1', site=site),
            Device(device_type=device_type, role=role, name='CB Device 2', site=site),
        )
        Device.objects.bulk_create(devices)
        interfaces = (
            Interface(device=devices[0], name='eth0', type=InterfaceTypeChoices.TYPE_1GE_FIXED),
            Interface(device=devices[0], name='eth1', type=InterfaceTypeChoices.TYPE_1GE_FIXED),
            Interface(device=devices[1], name='eth0', type=InterfaceTypeChoices.TYPE_1GE_FIXED),
            Interface(device=devices[1], name='eth1', type=InterfaceTypeChoices.TYPE_1GE_FIXED),
        )
        Interface.objects.bulk_create(interfaces)
        for a, b in [(interfaces[0], interfaces[2]), (interfaces[1], interfaces[3])]:
            cable = Cable(a_terminations=[a], b_terminations=[b], bundle=bundle)
            cable.save()

        url = reverse('dcim-api:cablebundle-detail', kwargs={'pk': bundle.pk})
        response = self.client.get(url, **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(response.data['cable_count'], 2)


class CableTestCase(APIViewTestCases.APIViewTestCase):
    model = Cable
    brief_fields = ['description', 'display', 'id', 'label', 'url']
    bulk_update_data = {
        'length': 100,
        'length_unit': 'm',
    }
    bulk_update_invalid_data = {
        'status': 'not-a-valid-status',
    }

    # TODO: Allow updating cable terminations
    test_update_object = None

    def model_to_dict(self, *args, **kwargs):
        data = super().model_to_dict(*args, **kwargs)

        # Serialize termination objects
        if 'a_terminations' in data:
            data['a_terminations'] = GenericObjectSerializer(data['a_terminations'], many=True).data
        if 'b_terminations' in data:
            data['b_terminations'] = GenericObjectSerializer(data['b_terminations'], many=True).data

        return data

    @classmethod
    def setUpTestData(cls):
        site = Site.objects.create(name='Site 1', slug='site-1')
        manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1')
        devicetype = DeviceType.objects.create(manufacturer=manufacturer, model='Device Type 1', slug='device-type-1')
        role = DeviceRole.objects.create(name='Device Role 1', slug='device-role-1', color='ff0000')

        devices = (
            Device(device_type=devicetype, role=role, name='Device 1', site=site),
            Device(device_type=devicetype, role=role, name='Device 2', site=site),
        )
        Device.objects.bulk_create(devices)

        interfaces = []
        for device in devices:
            for i in range(0, 10):
                interfaces.append(Interface(device=device, type=InterfaceTypeChoices.TYPE_1GE_FIXED, name=f'eth{i}'))
        Interface.objects.bulk_create(interfaces)

        cables = (
            Cable(a_terminations=[interfaces[0]], b_terminations=[interfaces[10]], label='Cable 1'),
            Cable(a_terminations=[interfaces[1]], b_terminations=[interfaces[11]], label='Cable 2'),
            Cable(a_terminations=[interfaces[2]], b_terminations=[interfaces[12]], label='Cable 3'),
        )
        for cable in cables:
            cable.save()

        cls.create_data = [
            {
                'a_terminations': [{
                    'object_type': 'dcim.interface',
                    'object_id': interfaces[4].pk,
                }],
                'b_terminations': [{
                    'object_type': 'dcim.interface',
                    'object_id': interfaces[14].pk,
                }],
                'label': 'Cable 4',
                'profile': CableProfileChoices.SINGLE_1C1P,
            },
            {
                'a_terminations': [{
                    'object_type': 'dcim.interface',
                    'object_id': interfaces[5].pk,
                }],
                'b_terminations': [{
                    'object_type': 'dcim.interface',
                    'object_id': interfaces[15].pk,
                }],
                'label': 'Cable 5',
                'profile': CableProfileChoices.SINGLE_1C1P,
            },
            {
                'a_terminations': [{
                    'object_type': 'dcim.interface',
                    'object_id': interfaces[6].pk,
                }],
                'b_terminations': [{
                    'object_type': 'dcim.interface',
                    'object_id': interfaces[16].pk,
                }],
                'label': 'Cable 6',
                # No profile (legacy behavior)
            },
        ]

    def test_list_objects_terminations_query_count(self):
        """
        Listing cables loads their terminating objects, and those objects' devices and cables, with the same number
        of queries however many cables are listed.
        """
        self.add_permissions('dcim.view_cable')

        def check_results(cables, results):
            self.assertEqual(len(results), len(cables))
            for result in results:
                for termination in (*result['a_terminations'], *result['b_terminations']):
                    self.assertEqual(termination['object']['cable']['id'], result['id'])
                    self.assertIn(termination['object']['device']['name'], ('Device 1', 'Device 2'))

        assert_list_query_count_is_constant(
            self,
            self._get_list_url(),
            lambda cables: {'id': [cable.pk for cable in cables]},
            list(Cable.objects.order_by('pk')[:3]),
            check_results,
        )

    def test_terminations_prefetch_leaves_shared_queryset_unchanged(self):
        """
        CableTerminationsPrefetch, which is shared across requests, gives Django a new queryset to add routing hints
        to, and the prefetched terminations use the FETCH_PEERS fetch mode.
        """
        cable_prefetch = CableTerminationsPrefetch('terminations')
        cables = list(Cable.objects.all())
        prefetch_related_objects(cables, cable_prefetch)
        self.assertEqual(cable_prefetch.queryset._hints, {})
        self.assertIs(cables[0].terminations.all()[0]._state.fetch_mode, FETCH_PEERS)

        # The two-level lookup used by the port viewsets
        port_prefetch = CableTerminationsPrefetch()
        interfaces = list(Interface.objects.filter(cable__isnull=False))
        prefetch_related_objects(interfaces, port_prefetch)
        self.assertEqual(port_prefetch.queryset._hints, {})
        self.assertIs(interfaces[0].cable.terminations.all()[0]._state.fetch_mode, FETCH_PEERS)

    def test_repeated_put_does_not_accumulate_paths(self):
        """
        Repeating an identical PUT must leave the cable with the two paths its terminations trace.
        """
        self.add_permissions('dcim.change_cable')
        cable = Cable.objects.get(label='Cable 1')
        interface_a = Interface.objects.get(cable=cable, cable_end=CableEndChoices.SIDE_A)
        interface_b = Interface.objects.get(cable=cable, cable_end=CableEndChoices.SIDE_B)
        data = {
            'status': cable.status,
            'a_terminations': [{'object_type': 'dcim.interface', 'object_id': interface_a.pk}],
            'b_terminations': [{'object_type': 'dcim.interface', 'object_id': interface_b.pk}],
        }

        for attempt in range(3):
            with self.subTest(attempt=attempt):
                response = self.client.put(self._get_detail_url(cable), data, format='json', **self.header)

                self.assertHttpStatus(response, status.HTTP_200_OK)
                for interface in (interface_a, interface_b):
                    self.assertTrue(Interface.objects.get(pk=interface.pk)._path.is_complete)
                self.assertEqual(CablePath.objects.filter(_nodes__contains=cable).count(), 2)

    @tag('regression')  # Issue #23094
    def test_patch_clearing_an_end_keeps_the_other_end(self):
        """
        A PATCH with an empty termination list must detach that end only and keep the other end's row.
        """
        self.add_permissions('dcim.change_cable')
        for label, attr, cleared_side, kept_side in (
            ('Cable 1', 'a_terminations', CableEndChoices.SIDE_A, CableEndChoices.SIDE_B),
            ('Cable 2', 'b_terminations', CableEndChoices.SIDE_B, CableEndChoices.SIDE_A),
        ):
            with self.subTest(attr=attr):
                cable = Cable.objects.get(label=label)
                cleared = Interface.objects.get(cable=cable, cable_end=cleared_side)
                kept = Interface.objects.get(cable=cable, cable_end=kept_side)
                kept_row_pk = CableTermination.objects.get(cable=cable, cable_end=kept_side).pk

                response = self.client.patch(self._get_detail_url(cable), {attr: []}, format='json', **self.header)

                self.assertHttpStatus(response, status.HTTP_200_OK)
                self.assertEqual(
                    list(
                        CableTermination.objects.filter(cable=cable)
                        .values_list('pk', 'cable_end', 'termination_id')
                    ),
                    [(kept_row_pk, kept_side, kept.pk)]
                )
                cleared.refresh_from_db()
                self.assertIsNone(cleared.cable)
                self.assertIsNone(cleared._path_id)
                kept.refresh_from_db()
                self.assertEqual(kept.cable, cable)
                self.assertFalse(kept._path.is_complete)

    def test_update_without_terminations_preserves_them(self):
        """PATCHing a scalar field leaves both cable ends unchanged."""
        cable = Cable.objects.get(label='Cable 1')
        a_terminations, b_terminations = cable.a_terminations, cable.b_terminations

        self.add_permissions('dcim.change_cable')
        response = self.client.patch(
            self._get_detail_url(cable), {'label': 'Cable 1 renamed'}, format='json', **self.header
        )
        self.assertHttpStatus(response, status.HTTP_200_OK)

        cable = Cable.objects.get(pk=cable.pk)
        self.assertEqual(cable.a_terminations, a_terminations)
        self.assertEqual(cable.b_terminations, b_terminations)

    def test_update_terminations_adds_to_a_multi_termination_end(self):
        """PATCHing the complete termination list keeps the existing rows and adds the new termination."""
        device1, device2 = Device.objects.order_by('name')
        interfaces = [Interface.objects.get(device=device2, name=name) for name in ('eth7', 'eth8', 'eth9')]
        cable = Cable(
            a_terminations=[Interface.objects.get(device=device1, name='eth7')],
            b_terminations=interfaces[:2],
            label='Cable 7'
        )
        cable.save()
        rows = CableTermination.objects.filter(cable=cable, cable_end=CableEndChoices.SIDE_B)
        existing_rows = set(rows.values_list('pk', flat=True))

        self.add_permissions('dcim.change_cable')
        data = {
            'b_terminations': [
                {'object_type': 'dcim.interface', 'object_id': interface.pk} for interface in interfaces
            ],
        }
        response = self.client.patch(self._get_detail_url(cable), data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)

        self.assertCountEqual(Cable.objects.get(pk=cable.pk).b_terminations, interfaces)
        self.assertTrue(existing_rows.issubset(rows.values_list('pk', flat=True)))

    def test_update_terminations_replaces_a_multi_termination_end(self):
        """PATCHing a shorter termination list removes the omitted termination."""
        device1, device2 = Device.objects.order_by('name')
        interfaces = [Interface.objects.get(device=device2, name=name) for name in ('eth7', 'eth8')]
        cable = Cable(
            a_terminations=[Interface.objects.get(device=device1, name='eth7')],
            b_terminations=interfaces,
            label='Cable 7'
        )
        cable.save()

        self.add_permissions('dcim.change_cable')
        data = {
            'b_terminations': [{'object_type': 'dcim.interface', 'object_id': interfaces[0].pk}],
        }
        response = self.client.patch(self._get_detail_url(cable), data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)

        self.assertEqual(Cable.objects.get(pk=cable.pk).b_terminations, [interfaces[0]])

    def test_graphql_cable_termination_cached_filters(self):
        """
        Validate filtering cables by cached CableTermination relations via GraphQL:

          cable_list(filters: { terminations: { <relation>: {...}, DISTINCT: true } })

        Also asserts deduplication when both ends match (cable between two interfaces
        on the same device/rack/location/site).
        """
        self.add_permissions(
            'dcim.view_cable',
            'dcim.view_cabletermination',
            'dcim.view_device',
            'dcim.view_interface',
            'dcim.view_rack',
            'dcim.view_location',
            'dcim.view_site',
        )

        # Reuse existing fixtures from setUpTestData()
        devicetype = DeviceType.objects.get(slug='device-type-1')
        role = DeviceRole.objects.get(slug='device-role-1')

        # Create an isolated topology for this test
        site_a = Site.objects.create(name='GQL Site A', slug='gql-site-a')
        site_b = Site.objects.create(name='GQL Site B', slug='gql-site-b')

        location_a = Location.objects.create(
            site=site_a,
            name='GQL Location A',
            slug='gql-location-a',
            status=LocationStatusChoices.STATUS_ACTIVE,
        )
        location_b = Location.objects.create(
            site=site_b,
            name='GQL Location B',
            slug='gql-location-b',
            status=LocationStatusChoices.STATUS_ACTIVE,
        )

        rack_a = Rack.objects.create(site=site_a, location=location_a, name='GQL Rack A', u_height=42)
        rack_b = Rack.objects.create(site=site_b, location=location_b, name='GQL Rack B', u_height=42)

        device_a = Device.objects.create(
            device_type=devicetype,
            role=role,
            name='GQL Device A',
            site=site_a,
            location=location_a,
            rack=rack_a,
        )
        device_b = Device.objects.create(
            device_type=devicetype,
            role=role,
            name='GQL Device B',
            site=site_b,
            location=location_b,
            rack=rack_b,
        )

        a0 = Interface.objects.create(device=device_a, type=InterfaceTypeChoices.TYPE_1GE_FIXED, name='eth0')
        a1 = Interface.objects.create(device=device_a, type=InterfaceTypeChoices.TYPE_1GE_FIXED, name='eth1')
        a2 = Interface.objects.create(device=device_a, type=InterfaceTypeChoices.TYPE_1GE_FIXED, name='eth2')
        b0 = Interface.objects.create(device=device_b, type=InterfaceTypeChoices.TYPE_1GE_FIXED, name='eth0')

        # Both ends on Device A (duplication risk without DISTINCT)
        cable_same_device = Cable(a_terminations=[a0], b_terminations=[a1], label='GQL Cable Same Device')
        cable_same_device.save()

        # Cross to Device B
        cable_cross = Cable(a_terminations=[a2], b_terminations=[b0], label='GQL Cable Cross')
        cable_cross.save()

        expected_a = {str(cable_same_device.pk), str(cable_cross.pk)}
        expected_b = {str(cable_cross.pk)}

        url = reverse('graphql')

        test_cases = (
            # Device (ID + name)
            (f'device: {{ id: {{ exact: "{device_a.pk}" }} }}', expected_a),
            (f'device: {{ name: {{ exact: "{device_a.name}" }} }}', expected_a),
            (f'device: {{ id: {{ exact: "{device_b.pk}" }} }}', expected_b),
            (f'device: {{ name: {{ exact: "{device_b.name}" }} }}', expected_b),
            # Rack (ID + name)
            (f'rack: {{ id: {{ exact: "{rack_a.pk}" }} }}', expected_a),
            (f'rack: {{ name: {{ exact: "{rack_a.name}" }} }}', expected_a),
            (f'rack: {{ id: {{ exact: "{rack_b.pk}" }} }}', expected_b),
            (f'rack: {{ name: {{ exact: "{rack_b.name}" }} }}', expected_b),
            # Location (ID + name)
            (f'location: {{ id: {{ exact: "{location_a.pk}" }} }}', expected_a),
            (f'location: {{ name: {{ exact: "{location_a.name}" }} }}', expected_a),
            (f'location: {{ id: {{ exact: "{location_b.pk}" }} }}', expected_b),
            (f'location: {{ name: {{ exact: "{location_b.name}" }} }}', expected_b),
            # Site (ID + slug)
            (f'site: {{ id: {{ exact: "{site_a.pk}" }} }}', expected_a),
            (f'site: {{ slug: {{ exact: "{site_a.slug}" }} }}', expected_a),
            (f'site: {{ id: {{ exact: "{site_b.pk}" }} }}', expected_b),
            (f'site: {{ slug: {{ exact: "{site_b.slug}" }} }}', expected_b),
        )

        for inner_filter, expected in test_cases:
            with self.subTest(filter=inner_filter):
                query = f"""{{
                  cable_list(filters: {{ terminations: {{ {inner_filter} DISTINCT: true }} }})
                  {{ id }}
                }}"""

                response = self.client.post(url, data={'query': query}, format='json', **self.header)
                self.assertHttpStatus(response, status.HTTP_200_OK)
                data = response.json()
                self.assertNotIn('errors', data)

                rows = data['data']['cable_list']
                ids = [row['id'] for row in rows]

                # Ensure DISTINCT is actually effective (no duplicate cables when both ends match)
                self.assertEqual(len(ids), len(set(ids)), f'Duplicate cables returned for: {inner_filter}')

                self.assertSetEqual(set(ids), expected)

    def test_graphql_cable_terminations_query_count(self):
        """
        Resolving CableType.a_terminations and CableType.b_terminations must take a constant number
        of queries, regardless of how many cables (and hence terminations) are returned.

        Also exercises selecting both cable ends in a single query: each end must be prefetched
        under its own attribute, as two prefetches of the same relation cannot be merged.
        """
        self.add_permissions(
            'dcim.view_cable',
            'dcim.view_device',
            'dcim.view_devicerole',
            'dcim.view_devicetype',
            'dcim.view_interface',
            'dcim.view_platform',
        )

        # Reuse existing fixtures from setUpTestData()
        site = Site.objects.get(slug='site-1')
        devicetype = DeviceType.objects.get(slug='device-type-1')
        role = DeviceRole.objects.get(slug='device-role-1')

        # Create an isolated topology of cables between two devices
        devices = (
            Device(device_type=devicetype, role=role, name='GQL Count Device A', site=site),
            Device(device_type=devicetype, role=role, name='GQL Count Device B', site=site),
        )
        Device.objects.bulk_create(devices)

        interfaces = []
        for device in devices:
            for i in range(0, 8):
                interfaces.append(
                    Interface(device=device, type=InterfaceTypeChoices.TYPE_1GE_FIXED, name=f'gql{i}')
                )
        Interface.objects.bulk_create(interfaces)

        expected_terminations = {}
        for i in range(0, 8):
            cable = Cable(
                a_terminations=[interfaces[i]],
                b_terminations=[interfaces[i + 8]],
                label=f'GQL Count Cable {i}',
            )
            cable.save()
            expected_terminations[str(cable.pk)] = (interfaces[i].pk, interfaces[i + 8].pk)

        url = reverse('graphql')
        termination_fields = """
            ... on InterfaceType {
              id
              name
              device { id name platform { id } role { id } device_type { id } }
            }
        """

        def build_query(limit):
            return f"""{{
              cable_list(
                filters: {{ label: {{ contains: "GQL Count Cable " }} }},
                pagination: {{ limit: {limit} }}
              ) {{
                id
                a_terminations {{ {termination_fields} }}
                b_terminations {{ {termination_fields} }}
              }}
            }}"""

        # Warm per-process caches (e.g. ContentType) so they are not counted below
        self.client.post(url, data={'query': build_query(1)}, format='json', **self.header)

        query_counts = {}
        for limit in (2, 8):
            with CaptureQueriesContext(connection) as queries:
                response = self.client.post(
                    url, data={'query': build_query(limit)}, format='json', **self.header
                )
            self.assertHttpStatus(response, status.HTTP_200_OK)
            data = response.json()
            self.assertNotIn('errors', data)

            rows = data['data']['cable_list']
            self.assertEqual(len(rows), limit)

            # Both ends must resolve to the expected interfaces
            for row in rows:
                interface_a, interface_b = expected_terminations[row['id']]
                self.assertEqual([t['id'] for t in row['a_terminations']], [str(interface_a)])
                self.assertEqual([t['id'] for t in row['b_terminations']], [str(interface_b)])

            query_counts[limit] = len(queries.captured_queries)

        self.assertEqual(
            query_counts[2],
            query_counts[8],
            f"Query count scales with the number of cables returned: {query_counts}"
        )

    def test_graphql_cable_terminations_permissions(self):
        """
        Cable ends and cable terminations resolve only terminating objects the user may view, and their relations stay
        restricted for every selection, whether the query optimizer is enabled or disabled.
        """
        self.add_permissions('dcim.view_cable', 'dcim.view_cabletermination')
        obj_perm = ObjectPermission(name='Interface view', actions=['view'], constraints={'device__name': 'Device 1'})
        obj_perm.save()
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(Interface))

        query = """{
          cable_list(filters: { label: { exact: "Cable 1" } }) {
            a_terminations { ... on InterfaceType { name } }
            b_terminations { ... on InterfaceType { name } }
            terminations { termination { ... on InterfaceType { name } } }
          }
        }"""

        def assert_visible_terminations(data):
            cable = data['cable_list'][0]
            self.assertEqual(cable['a_terminations'], [{'name': 'eth0'}])
            self.assertEqual(cable['b_terminations'], [])
            self.assertCountEqual([t['termination'] for t in cable['terminations']], [{'name': 'eth0'}, None])

        response = self.client.post(reverse('graphql'), data={'query': query}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = response.json()
        self.assertNotIn('errors', data)
        assert_visible_terminations(data['data'])

        with DjangoOptimizerExtension.disabled():
            result = schema.execute_sync(query, context_value=SimpleNamespace(request=SimpleNamespace(user=self.user)))
        self.assertIsNone(result.errors)
        assert_visible_terminations(result.data)

        # The second alias asks for a relation of the same terminations that the first one did not load
        aliased_query = """{
          cable_list(filters: { label: { exact: "Cable 1" } }) {
            x: a_terminations { ... on InterfaceType { name } }
            y: a_terminations { ... on InterfaceType { device { name } } }
          }
        }"""
        message = 'Cannot return null for non-nullable field InterfaceType.device.'
        response = self.client.post(reverse('graphql'), data={'query': aliased_query}, format='json', **self.header)
        data = response.json()
        self.assertIsNone(data['data'])
        self.assertIn(message, [error['message'] for error in data['errors']])
        with DjangoOptimizerExtension.disabled():
            result = schema.execute_sync(
                aliased_query, context_value=SimpleNamespace(request=SimpleNamespace(user=self.user))
            )
        self.assertIsNone(result.data)
        self.assertIn(message, [error.message for error in result.errors])

    def test_graphql_cable_termination_models(self):
        """
        The GraphQL prefetch hint for a cable termination enumerates the terminating models
        explicitly; a model missing from that list silently falls back to an unoptimized query
        rather than raising, so guard against drift from CABLE_TERMINATION_MODELS.
        """
        self.assertSetEqual(
            {(model._meta.app_label, model._meta.model_name) for model in _CABLE_TERMINATION_MODELS},
            {(ot.app_label, ot.model) for ot in ObjectType.objects.filter(CABLE_TERMINATION_MODELS)},
        )


class CableTerminationTestCase(
    APIViewTestCases.GetObjectViewTestCase,
    APIViewTestCases.ListObjectsViewTestCase,
):
    model = CableTermination
    brief_fields = [
        'cable', 'cable_end', 'connector', 'display', 'id', 'positions', 'termination_id', 'termination_type', 'url',
    ]

    @classmethod
    def setUpTestData(cls):
        device1 = create_test_device('Device 1')
        device2 = create_test_device('Device 2')

        interfaces = []
        for device in (device1, device2):
            for i in range(0, 10):
                interfaces.append(Interface(device=device, type=InterfaceTypeChoices.TYPE_1GE_FIXED, name=f'eth{i}'))
        Interface.objects.bulk_create(interfaces)

        cables = (
            Cable(a_terminations=[interfaces[0]], b_terminations=[interfaces[10]], label='Cable 1'),
            Cable(a_terminations=[interfaces[1]], b_terminations=[interfaces[11]], label='Cable 2'),
            Cable(a_terminations=[interfaces[2]], b_terminations=[interfaces[12]], label='Cable 3'),
        )
        for cable in cables:
            cable.save()

    def test_list_objects_query_count(self):
        """
        Listing cable terminations loads their terminating objects, and those objects' devices and cables, with the
        same number of queries however many terminations are listed.
        """
        self.add_permissions('dcim.view_cabletermination')

        def check_results(cables, results):
            self.assertEqual(len(results), 2 * len(cables))
            for result in results:
                self.assertEqual(result['termination']['cable']['id'], result['cable'])
                self.assertIn(result['termination']['device']['name'], ('Device 1', 'Device 2'))

        assert_list_query_count_is_constant(
            self,
            self._get_list_url(),
            lambda cables: {'cable_id': [cable.pk for cable in cables]},
            list(Cable.objects.order_by('pk')[:3]),
            check_results,
        )


class ConnectedDeviceTestCase(APITestCase):

    @classmethod
    def setUpTestData(cls):
        site = Site.objects.create(name='Site 1', slug='site-1')
        manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1')
        devicetype = DeviceType.objects.create(manufacturer=manufacturer, model='Device Type 1', slug='device-type-1')
        role = DeviceRole.objects.create(name='Device Role 1', slug='device-role-1', color='ff0000')
        devices = (
            Device(device_type=devicetype, role=role, name='TestDevice1', site=site),
            Device(device_type=devicetype, role=role, name='TestDevice2', site=site),
        )
        Device.objects.bulk_create(devices)
        interfaces = (
            Interface(device=devices[0], name='eth0'),
            Interface(device=devices[1], name='eth0'),
            Interface(device=devices[0], name='eth1'),  # Not connected
        )
        Interface.objects.bulk_create(interfaces)

        cable = Cable(a_terminations=[interfaces[0]], b_terminations=[interfaces[1]])
        cable.save()

    def test_get_connected_device(self):
        self.add_permissions('dcim.view_device', 'dcim.view_interface')
        url = reverse('dcim-api:connected-device-list')

        url_params = '?peer_device=TestDevice1&peer_interface=eth0'
        response = self.client.get(url + url_params, **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(response.data['name'], 'TestDevice2')

        url_params = '?peer_device=TestDevice1&peer_interface=eth1'
        response = self.client.get(url + url_params, **self.header)
        self.assertHttpStatus(response, status.HTTP_404_NOT_FOUND)


class VirtualChassisTestCase(APIViewTestCases.APIViewTestCase):
    model = VirtualChassis
    brief_fields = ['description', 'display', 'id', 'master', 'member_count', 'name', 'url']

    @classmethod
    def setUpTestData(cls):
        site = Site.objects.create(name='Test Site', slug='test-site')
        manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1')
        devicetype = DeviceType.objects.create(manufacturer=manufacturer, model='Device Type', slug='device-type')
        role = DeviceRole.objects.create(name='Device Role', slug='device-role', color='ff0000')

        devices = (
            Device(name='Device 1', device_type=devicetype, role=role, site=site),
            Device(name='Device 2', device_type=devicetype, role=role, site=site),
            Device(name='Device 3', device_type=devicetype, role=role, site=site),
            Device(name='Device 4', device_type=devicetype, role=role, site=site),
            Device(name='Device 5', device_type=devicetype, role=role, site=site),
            Device(name='Device 6', device_type=devicetype, role=role, site=site),
            Device(name='Device 7', device_type=devicetype, role=role, site=site),
            Device(name='Device 8', device_type=devicetype, role=role, site=site),
            Device(name='Device 9', device_type=devicetype, role=role, site=site),
            Device(name='Device 10', device_type=devicetype, role=role, site=site),
            Device(name='Device 11', device_type=devicetype, role=role, site=site),
            Device(name='Device 12', device_type=devicetype, role=role, site=site),
        )
        Device.objects.bulk_create(devices)

        # Create 12 interfaces per device
        interfaces = []
        for i, device in enumerate(devices):
            for j in range(0, 13):
                interfaces.append(
                    # Interface name starts with parent device's position in VC; e.g. 1/1, 1/2, 1/3...
                    Interface(device=device, name=f'{i % 3 + 1}/{j}', type=InterfaceTypeChoices.TYPE_1GE_FIXED)
                )
        Interface.objects.bulk_create(interfaces)

        # Create three VirtualChassis with three members each
        virtual_chassis = (
            VirtualChassis(name='Virtual Chassis 1', master=devices[0], domain='domain-1'),
            VirtualChassis(name='Virtual Chassis 2', master=devices[3], domain='domain-2'),
            VirtualChassis(name='Virtual Chassis 3', master=devices[6], domain='domain-3'),
        )
        VirtualChassis.objects.bulk_create(virtual_chassis)
        Device.objects.filter(pk=devices[0].pk).update(virtual_chassis=virtual_chassis[0], vc_position=1)
        Device.objects.filter(pk=devices[1].pk).update(virtual_chassis=virtual_chassis[0], vc_position=2)
        Device.objects.filter(pk=devices[2].pk).update(virtual_chassis=virtual_chassis[0], vc_position=3)
        Device.objects.filter(pk=devices[3].pk).update(virtual_chassis=virtual_chassis[1], vc_position=1)
        Device.objects.filter(pk=devices[4].pk).update(virtual_chassis=virtual_chassis[1], vc_position=2)
        Device.objects.filter(pk=devices[5].pk).update(virtual_chassis=virtual_chassis[1], vc_position=3)
        Device.objects.filter(pk=devices[6].pk).update(virtual_chassis=virtual_chassis[2], vc_position=1)
        Device.objects.filter(pk=devices[7].pk).update(virtual_chassis=virtual_chassis[2], vc_position=2)
        Device.objects.filter(pk=devices[8].pk).update(virtual_chassis=virtual_chassis[2], vc_position=3)

        cls.update_data = {
            'name': 'Virtual Chassis X',
            'domain': 'domain-x',
            'master': devices[1].pk,
        }

        cls.create_data = [
            {
                'name': 'Virtual Chassis 4',
                'domain': 'domain-4',
            },
            {
                'name': 'Virtual Chassis 5',
                'domain': 'domain-5',
            },
            {
                'name': 'Virtual Chassis 6',
                'domain': 'domain-6',
            },
        ]

        cls.bulk_update_data = {
            'domain': 'newdomain',
            'master': None
        }
        cls.bulk_update_invalid_data = {
            'owner': 99999,
        }

    @tag('regression')  # Ref: #23212
    def test_remove_member_blocked_by_cross_chassis_lag(self):
        self.add_permissions('dcim.change_device')
        master = Device.objects.get(name='Device 1')
        member = Device.objects.get(name='Device 2')
        Interface.objects.filter(device=member, name='2/1').update(
            lag=Interface.objects.create(device=master, name='lag0', type=InterfaceTypeChoices.TYPE_LAG)
        )

        url = reverse('dcim-api:device-detail', kwargs={'pk': member.pk})
        data = {'virtual_chassis': None, 'vc_position': None}
        response = self.client.patch(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertIn('virtual_chassis', response.data)

        member.refresh_from_db()
        self.assertEqual(member.virtual_chassis.name, 'Virtual Chassis 1')

    @tag('regression')  # Ref: #23486
    def test_create_with_master_records_prechange_data(self):
        self.add_permissions('dcim.add_virtualchassis')
        master = Device.objects.get(name='Device 10')

        data = {'name': 'Virtual Chassis 4', 'master': master.pk}
        response = self.client.post(self._get_list_url(), data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_201_CREATED)

        master.refresh_from_db()
        self.assertEqual(master.virtual_chassis.pk, response.data['id'])
        self.assertEqual(master.vc_position, 1)

        change = ObjectChange.objects.get(
            changed_object_type=ContentType.objects.get_for_model(Device),
            changed_object_id=master.pk,
        )
        self.assertEqual(change.action, ObjectChangeActionChoices.ACTION_UPDATE)
        self.assertIsNone(change.prechange_data['virtual_chassis'])
        self.assertIsNone(change.prechange_data['vc_position'])
        self.assertEqual(change.postchange_data['virtual_chassis'], response.data['id'])
        self.assertEqual(change.postchange_data['vc_position'], 1)


class PowerPanelTestCase(APIViewTestCases.APIViewTestCase):
    model = PowerPanel
    brief_fields = ['description', 'display', 'id', 'name', 'powerfeed_count', 'url']
    user_permissions = ('dcim.view_site', )

    @classmethod
    def setUpTestData(cls):
        sites = (
            Site.objects.create(name='Site 1', slug='site-1'),
            Site.objects.create(name='Site 2', slug='site-2'),
        )

        locations = (
            Location.objects.create(name='Location 1', slug='location-1', site=sites[0]),
            Location.objects.create(name='Location 2', slug='location-2', site=sites[0]),
            Location.objects.create(name='Location 3', slug='location-3', site=sites[0]),
            Location.objects.create(name='Location 4', slug='location-3', site=sites[1]),
        )

        power_panels = (
            PowerPanel(site=sites[0], location=locations[0], name='Power Panel 1'),
            PowerPanel(site=sites[0], location=locations[1], name='Power Panel 2'),
            PowerPanel(site=sites[0], location=locations[2], name='Power Panel 3'),
        )
        PowerPanel.objects.bulk_create(power_panels)

        cls.create_data = [
            {
                'name': 'Power Panel 4',
                'site': sites[0].pk,
                'location': locations[0].pk,
            },
            {
                'name': 'Power Panel 5',
                'site': sites[0].pk,
                'location': locations[1].pk,
            },
            {
                'name': 'Power Panel 6',
                'site': sites[0].pk,
                'location': locations[2].pk,
            },
        ]

        cls.bulk_update_data = {
            'site': sites[1].pk,
            'location': locations[3].pk
        }
        cls.bulk_update_invalid_data = {
            'owner': 99999,
        }


class PowerFeedTestCase(Mixins.LinkPeersMixin, Mixins.ConnectedEndpointsMixin, APIViewTestCases.APIViewTestCase):
    model = PowerFeed
    viewset = PowerFeedViewSet
    brief_fields = ['_occupied', 'cable', 'description', 'display', 'id', 'name', 'url']
    bulk_update_data = {
        'status': 'planned',
    }
    bulk_update_invalid_data = {
        'status': 'not-a-valid-status',
    }
    peer_termination_type = PowerPort
    user_permissions = ('dcim.view_powerpanel', )

    @classmethod
    def setUpTestData(cls):
        site = Site.objects.create(name='Site 1', slug='site-1')
        location = Location.objects.create(site=site, name='Location 1', slug='location-1')
        rackrole = RackRole.objects.create(name='Rack Role 1', slug='rack-role-1', color='ff0000')

        racks = (
            Rack(site=site, location=location, role=rackrole, name='Rack 1'),
            Rack(site=site, location=location, role=rackrole, name='Rack 2'),
            Rack(site=site, location=location, role=rackrole, name='Rack 3'),
            Rack(site=site, location=location, role=rackrole, name='Rack 4'),
        )
        Rack.objects.bulk_create(racks)

        power_panels = (
            PowerPanel(site=site, location=location, name='Power Panel 1'),
            PowerPanel(site=site, location=location, name='Power Panel 2'),
        )
        PowerPanel.objects.bulk_create(power_panels)

        PRIMARY = PowerFeedTypeChoices.TYPE_PRIMARY
        REDUNDANT = PowerFeedTypeChoices.TYPE_REDUNDANT
        power_feeds = (
            PowerFeed(power_panel=power_panels[0], rack=racks[0], name='Power Feed 1A', type=PRIMARY),
            PowerFeed(power_panel=power_panels[1], rack=racks[0], name='Power Feed 1B', type=REDUNDANT),
            PowerFeed(power_panel=power_panels[0], rack=racks[1], name='Power Feed 2A', type=PRIMARY),
            PowerFeed(power_panel=power_panels[1], rack=racks[1], name='Power Feed 2B', type=REDUNDANT),
            PowerFeed(power_panel=power_panels[0], rack=racks[2], name='Power Feed 3A', type=PRIMARY),
            PowerFeed(power_panel=power_panels[1], rack=racks[2], name='Power Feed 3B', type=REDUNDANT),
        )
        PowerFeed.objects.bulk_create(power_feeds)

        cls.create_data = [
            {
                'name': 'Power Feed 4A',
                'power_panel': power_panels[0].pk,
                'rack': racks[3].pk,
                'type': PRIMARY,
            },
            {
                'name': 'Power Feed 4B',
                'power_panel': power_panels[1].pk,
                'rack': racks[3].pk,
                'type': REDUNDANT,
            },
        ]


class CoolingIntakeTemplateTestCase(APIViewTestCases.APIViewTestCase):
    model = CoolingIntakeTemplate
    brief_fields = ['description', 'display', 'id', 'name', 'url']
    bulk_update_data = {
        'description': 'New description',
    }
    bulk_update_invalid_data = {
        'type': 'not-a-valid-type',
    }

    @classmethod
    def setUpTestData(cls):
        manufacturer = Manufacturer.objects.create(name='Test Manufacturer 1', slug='test-manufacturer-1')
        devicetype = DeviceType.objects.create(
            manufacturer=manufacturer, model='Device Type 1', slug='device-type-1'
        )
        moduletype = ModuleType.objects.create(
            manufacturer=manufacturer, model='Module Type 1'
        )

        cooling_intake_templates = (
            CoolingIntakeTemplate(device_type=devicetype, name='Cooling Port Template 1'),
            CoolingIntakeTemplate(device_type=devicetype, name='Cooling Port Template 2'),
            CoolingIntakeTemplate(device_type=devicetype, name='Cooling Port Template 3'),
        )
        CoolingIntakeTemplate.objects.bulk_create(cooling_intake_templates)

        cls.create_data = [
            {
                'device_type': devicetype.pk,
                'name': 'Cooling Port Template 4',
                'type': CoolingConnectorTypeChoices.TYPE_UQD,
            },
            {
                'device_type': devicetype.pk,
                'name': 'Cooling Port Template 5',
            },
            {
                'module_type': moduletype.pk,
                'name': 'Cooling Port Template 6',
            },
            {
                'module_type': moduletype.pk,
                'name': 'Cooling Port Template 7',
            },
        ]


class CoolingOutflowTemplateTestCase(APIViewTestCases.APIViewTestCase):
    model = CoolingOutflowTemplate
    brief_fields = ['description', 'display', 'id', 'name', 'url']
    bulk_update_data = {
        'description': 'New description',
    }
    bulk_update_invalid_data = {
        'type': 'not-a-valid-type',
    }
    user_permissions = ('dcim.view_devicetype', )

    @classmethod
    def setUpTestData(cls):
        manufacturer = Manufacturer.objects.create(name='Test Manufacturer 1', slug='test-manufacturer-1')
        devicetype = DeviceType.objects.create(
            manufacturer=manufacturer, model='Device Type 1', slug='device-type-1'
        )
        moduletype = ModuleType.objects.create(
            manufacturer=manufacturer, model='Module Type 1'
        )

        cooling_intake_templates = (
            CoolingIntakeTemplate(device_type=devicetype, name='Cooling Port Template 1'),
            CoolingIntakeTemplate(device_type=devicetype, name='Cooling Port Template 2'),
        )
        CoolingIntakeTemplate.objects.bulk_create(cooling_intake_templates)

        cooling_outflow_templates = (
            CoolingOutflowTemplate(device_type=devicetype, name='Cooling Outlet Template 1'),
            CoolingOutflowTemplate(device_type=devicetype, name='Cooling Outlet Template 2'),
            CoolingOutflowTemplate(device_type=devicetype, name='Cooling Outlet Template 3'),
        )
        CoolingOutflowTemplate.objects.bulk_create(cooling_outflow_templates)

        cls.create_data = [
            {
                'device_type': devicetype.pk,
                'name': 'Cooling Outlet Template 4',
                'type': CoolingConnectorTypeChoices.TYPE_UQD,
                'cooling_intake': cooling_intake_templates[0].pk,
            },
            {
                'device_type': devicetype.pk,
                'name': 'Cooling Outlet Template 5',
                'cooling_intake': cooling_intake_templates[1].pk,
            },
            {
                'device_type': devicetype.pk,
                'name': 'Cooling Outlet Template 6',
                'cooling_intake': None,
            },
            {
                'module_type': moduletype.pk,
                'name': 'Cooling Outlet Template 7',
            },
            {
                'module_type': moduletype.pk,
                'name': 'Cooling Outlet Template 8',
            },
        ]


class CoolingIntakeTestCase(APIViewTestCases.APIViewTestCase):
    model = CoolingIntake
    brief_fields = ['description', 'device', 'display', 'id', 'name', 'url']
    bulk_update_data = {
        'description': 'New description',
    }
    bulk_update_invalid_data = {
        'type': 'not-a-valid-type',
    }
    user_permissions = ('dcim.view_device', )

    @classmethod
    def setUpTestData(cls):
        manufacturer = Manufacturer.objects.create(name='Test Manufacturer 1', slug='test-manufacturer-1')
        devicetype = DeviceType.objects.create(manufacturer=manufacturer, model='Device Type 1', slug='device-type-1')
        site = Site.objects.create(name='Site 1', slug='site-1')
        role = DeviceRole.objects.create(name='Test Device Role 1', slug='test-device-role-1', color='ff0000')
        device = Device.objects.create(device_type=devicetype, role=role, name='Device 1', site=site)

        cooling_outflow = CoolingOutflow.objects.create(device=device, name='Cooling Outlet 1')

        cooling_intakes = (
            CoolingIntake(device=device, name='Cooling Port 1'),
            CoolingIntake(device=device, name='Cooling Port 2'),
            CoolingIntake(device=device, name='Cooling Port 3'),
        )
        CoolingIntake.objects.bulk_create(cooling_intakes)

        cls.create_data = [
            {
                'device': device.pk,
                'name': 'Cooling Port 4',
                'type': CoolingConnectorTypeChoices.TYPE_UQD,
                'cooling_outflow': cooling_outflow.pk,
            },
            {
                'device': device.pk,
                'name': 'Cooling Port 5',
                'type': CoolingConnectorTypeChoices.TYPE_QDC,
            },
            {
                'device': device.pk,
                'name': 'Cooling Port 6',
            },
        ]


class CoolingOutflowTestCase(APIViewTestCases.APIViewTestCase):
    model = CoolingOutflow
    brief_fields = ['description', 'device', 'display', 'id', 'name', 'url']
    bulk_update_data = {
        'description': 'New description',
    }
    bulk_update_invalid_data = {
        'type': 'not-a-valid-type',
    }
    user_permissions = ('dcim.view_device', )

    @classmethod
    def setUpTestData(cls):
        manufacturer = Manufacturer.objects.create(name='Test Manufacturer 1', slug='test-manufacturer-1')
        devicetype = DeviceType.objects.create(manufacturer=manufacturer, model='Device Type 1', slug='device-type-1')
        site = Site.objects.create(name='Site 1', slug='site-1')
        role = DeviceRole.objects.create(name='Test Device Role 1', slug='test-device-role-1', color='ff0000')
        device = Device.objects.create(device_type=devicetype, role=role, name='Device 1', site=site)

        cooling_intakes = (
            CoolingIntake(device=device, name='Cooling Port 1'),
            CoolingIntake(device=device, name='Cooling Port 2'),
        )
        CoolingIntake.objects.bulk_create(cooling_intakes)

        cooling_outflows = (
            CoolingOutflow(device=device, name='Cooling Outlet 1'),
            CoolingOutflow(device=device, name='Cooling Outlet 2'),
            CoolingOutflow(device=device, name='Cooling Outlet 3'),
        )
        CoolingOutflow.objects.bulk_create(cooling_outflows)

        cls.create_data = [
            {
                'device': device.pk,
                'name': 'Cooling Outlet 4',
                'type': CoolingConnectorTypeChoices.TYPE_UQD,
                'cooling_intake': cooling_intakes[0].pk,
            },
            {
                'device': device.pk,
                'name': 'Cooling Outlet 5',
                'cooling_intake': cooling_intakes[1].pk,
            },
            {
                'device': device.pk,
                'name': 'Cooling Outlet 6',
                'cooling_intake': None,
            },
        ]


class CoolingSourceTestCase(APIViewTestCases.APIViewTestCase):
    model = CoolingSource
    brief_fields = ['coolingfeed_count', 'description', 'display', 'id', 'name', 'url']
    user_permissions = ('dcim.view_site', )

    @classmethod
    def setUpTestData(cls):
        sites = (
            Site.objects.create(name='Site 1', slug='site-1'),
            Site.objects.create(name='Site 2', slug='site-2'),
        )

        locations = (
            Location.objects.create(name='Location 1', slug='location-1', site=sites[0]),
            Location.objects.create(name='Location 2', slug='location-2', site=sites[0]),
            Location.objects.create(name='Location 3', slug='location-3', site=sites[0]),
            Location.objects.create(name='Location 4', slug='location-3', site=sites[1]),
        )

        cooling_sources = (
            CoolingSource(
                site=sites[0], location=locations[0], name='Cooling Source 1',
                type=CoolingSourceTypeChoices.TYPE_CHILLER
            ),
            CoolingSource(
                site=sites[0], location=locations[1], name='Cooling Source 2',
                type=CoolingSourceTypeChoices.TYPE_COOLING_TOWER
            ),
            CoolingSource(
                site=sites[0], location=locations[2], name='Cooling Source 3',
                type=CoolingSourceTypeChoices.TYPE_DRY_COOLER
            ),
        )
        CoolingSource.objects.bulk_create(cooling_sources)

        cls.create_data = [
            {
                'name': 'Cooling Source 4',
                'site': sites[0].pk,
                'location': locations[0].pk,
                'type': CoolingSourceTypeChoices.TYPE_CHILLER,
            },
            {
                'name': 'Cooling Source 5',
                'site': sites[0].pk,
                'location': locations[1].pk,
                'type': CoolingSourceTypeChoices.TYPE_CHILLER,
            },
            {
                'name': 'Cooling Source 6',
                'site': sites[0].pk,
                'location': locations[2].pk,
                'type': CoolingSourceTypeChoices.TYPE_CHILLER,
            },
        ]

        cls.bulk_update_data = {
            'site': sites[1].pk,
            'location': locations[3].pk
        }
        cls.bulk_update_invalid_data = {
            'status': 'not-a-valid-status',
        }


class CoolingFeedTestCase(APIViewTestCases.APIViewTestCase):
    model = CoolingFeed
    brief_fields = ['description', 'display', 'id', 'name', 'url']
    bulk_update_data = {
        'status': 'planned',
    }
    bulk_update_invalid_data = {
        'status': 'not-a-valid-status',
    }
    user_permissions = ('dcim.view_coolingsource', )

    @classmethod
    def setUpTestData(cls):
        site = Site.objects.create(name='Site 1', slug='site-1')
        location = Location.objects.create(site=site, name='Location 1', slug='location-1')
        rackrole = RackRole.objects.create(name='Rack Role 1', slug='rack-role-1', color='ff0000')

        racks = (
            Rack(site=site, location=location, role=rackrole, name='Rack 1'),
            Rack(site=site, location=location, role=rackrole, name='Rack 2'),
            Rack(site=site, location=location, role=rackrole, name='Rack 3'),
            Rack(site=site, location=location, role=rackrole, name='Rack 4'),
        )
        Rack.objects.bulk_create(racks)

        cooling_sources = (
            CoolingSource(
                site=site, location=location, name='Cooling Source 1', type=CoolingSourceTypeChoices.TYPE_CHILLER
            ),
            CoolingSource(
                site=site, location=location, name='Cooling Source 2', type=CoolingSourceTypeChoices.TYPE_CHILLER
            ),
        )
        CoolingSource.objects.bulk_create(cooling_sources)

        cooling_feeds = (
            CoolingFeed(cooling_source=cooling_sources[0], rack=racks[0], name='Cooling Feed 1A'),
            CoolingFeed(cooling_source=cooling_sources[1], rack=racks[0], name='Cooling Feed 1B'),
            CoolingFeed(cooling_source=cooling_sources[0], rack=racks[1], name='Cooling Feed 2A'),
            CoolingFeed(cooling_source=cooling_sources[1], rack=racks[1], name='Cooling Feed 2B'),
            CoolingFeed(cooling_source=cooling_sources[0], rack=racks[2], name='Cooling Feed 3A'),
            CoolingFeed(cooling_source=cooling_sources[1], rack=racks[2], name='Cooling Feed 3B'),
        )
        CoolingFeed.objects.bulk_create(cooling_feeds)

        cls.create_data = [
            {
                'name': 'Cooling Feed 4A',
                'cooling_source': cooling_sources[0].pk,
                'rack': racks[3].pk,
            },
            {
                'name': 'Cooling Feed 4B',
                'cooling_source': cooling_sources[1].pk,
                'rack': racks[3].pk,
            },
            {
                'name': 'Cooling Feed 4C',
                'cooling_source': cooling_sources[0].pk,
                'rack': racks[3].pk,
            },
        ]


class VirtualDeviceContextTestCase(APIViewTestCases.APIViewTestCase):
    model = VirtualDeviceContext
    brief_fields = ['description', 'device', 'display', 'id', 'identifier', 'name', 'url']
    bulk_update_data = {
        'status': 'planned',
    }
    bulk_update_invalid_data = {
        'status': 'not-a-valid-status',
    }

    @classmethod
    def setUpTestData(cls):
        site = Site.objects.create(name='Test Site', slug='test-site')
        manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1')
        devicetype = DeviceType.objects.create(manufacturer=manufacturer, model='Device Type', slug='device-type')
        role = DeviceRole.objects.create(name='Device Role', slug='device-role', color='ff0000')

        devices = (
            Device(name='Device 1', device_type=devicetype, role=role, site=site),
            Device(name='Device 2', device_type=devicetype, role=role, site=site),
            Device(name='Device 3', device_type=devicetype, role=role, site=site),
        )
        Device.objects.bulk_create(devices)

        vdcs = (
            VirtualDeviceContext(device=devices[1], name='VDC 1', identifier=1, status='active'),
            VirtualDeviceContext(device=devices[1], name='VDC 2', identifier=2, status='active'),
            VirtualDeviceContext(device=devices[2], name='VDC 1', identifier=1, status='active'),
            VirtualDeviceContext(device=devices[2], name='VDC 2', identifier=2, status='active'),
            VirtualDeviceContext(device=devices[2], name='VDC 3', identifier=3, status='active'),
            VirtualDeviceContext(device=devices[2], name='VDC 4', identifier=4, status='active'),
            VirtualDeviceContext(device=devices[2], name='VDC 5', identifier=5, status='active'),
        )
        VirtualDeviceContext.objects.bulk_create(vdcs)

        cls.create_data = [
            {
                'device': devices[0].pk,
                'status': 'active',
                'name': 'VDC 1',
                'identifier': 1,
            },
            {
                'device': devices[0].pk,
                'status': 'active',
                'name': 'VDC 2',
                'identifier': 2,
            },
            {
                'device': devices[1].pk,
                'status': 'active',
                'name': 'VDC 3',
                # Omit identifier to test uniqueness constraint
            },
        ]

    def test_get_object_includes_nat_on_primary_ip(self):
        device = create_test_device('vdc-nat-device')
        interfaces = (
            Interface.objects.create(device=device, name='eth0', type='other'),
            Interface.objects.create(device=device, name='eth1', type='other'),
        )

        real_ip4, nat_ip4 = create_test_nat_ip_pair(
            real_address='10.0.2.10/32',
            nat_address='198.51.100.30/32',
            inside_interface=interfaces[0],
        )
        real_ip6, nat_ip6 = create_test_nat_ip_pair(
            real_address='2001:db8:2::10/128',
            nat_address='2001:db8:2::20/128',
            inside_interface=interfaces[1],
        )

        vdc = VirtualDeviceContext.objects.create(
            name='VDC NAT', identifier=98, device=device, status='active'
        )
        vdc.primary_ip4 = nat_ip4
        vdc.primary_ip6 = real_ip6
        vdc.save()

        self.add_permissions('dcim.view_virtualdevicecontext', 'ipam.view_ipaddress')
        response = self.client.get(self._get_detail_url(vdc), **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)

        self.assertEqual(response.data['primary_ip4']['nat_inside']['address'], str(real_ip4.address))
        self.assertEqual(response.data['primary_ip4']['nat_outside'], [])
        self.assertIsNone(response.data['primary_ip6']['nat_inside'])
        self.assertCountEqual(
            [ip['address'] for ip in response.data['primary_ip6']['nat_outside']],
            [str(nat_ip6.address)],
        )

    def test_get_object_includes_dns_name_on_primary_ip(self):
        device = create_test_device('vdc-dns-device')
        interfaces = (
            Interface.objects.create(device=device, name='eth0', type='other'),
            Interface.objects.create(device=device, name='eth1', type='other'),
        )

        ip4 = IPAddress(address='192.0.2.30/32', dns_name='vdc4.example.com')
        ip4.assigned_object = interfaces[0]
        ip4.save()
        ip6 = IPAddress(address='2001:db8::30/128', dns_name='vdc6.example.com')
        ip6.assigned_object = interfaces[1]
        ip6.save()

        vdc = VirtualDeviceContext.objects.create(
            name='VDC DNS', identifier=99, device=device, status='active'
        )
        vdc.primary_ip4 = ip4
        vdc.primary_ip6 = ip6
        vdc.save()

        self.add_permissions('dcim.view_virtualdevicecontext', 'ipam.view_ipaddress')
        response = self.client.get(self._get_detail_url(vdc), **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)

        self.assertEqual(response.data['primary_ip4']['dns_name'], 'vdc4.example.com')
        self.assertEqual(response.data['primary_ip6']['dns_name'], 'vdc6.example.com')
        self.assertIn(
            response.data['primary_ip']['dns_name'],
            ('vdc4.example.com', 'vdc6.example.com'),
        )


class MACAddressTestCase(APIViewTestCases.APIViewTestCase):
    model = MACAddress
    brief_fields = ['description', 'display', 'id', 'mac_address', 'url']
    bulk_update_data = {
        'description': 'New description',
    }
    bulk_update_invalid_data = {
        'owner': 99999,
    }

    @classmethod
    def setUpTestData(cls):
        device = create_test_device(name='Device 1')
        interfaces = (
            Interface(device=device, name='Interface 1', type='1000base-t'),
            Interface(device=device, name='Interface 2', type='1000base-t'),
            Interface(device=device, name='Interface 3', type='1000base-t'),
            Interface(device=device, name='Interface 4', type='1000base-t'),
            Interface(device=device, name='Interface 5', type='1000base-t'),
        )
        Interface.objects.bulk_create(interfaces)

        mac_addresses = (
            MACAddress(mac_address='00:00:00:00:00:01', assigned_object=interfaces[0]),
            MACAddress(mac_address='00:00:00:00:00:02', assigned_object=interfaces[1]),
            MACAddress(mac_address='00:00:00:00:00:03', assigned_object=interfaces[2]),
        )
        MACAddress.objects.bulk_create(mac_addresses)

        cls.create_data = [
            {
                'mac_address': '00:00:00:00:00:04',
                'assigned_object_type': 'dcim.interface',
                'assigned_object_id': interfaces[3].pk,
            },
            {
                'mac_address': '00:00:00:00:00:05',
                'assigned_object_type': 'dcim.interface',
                'assigned_object_id': interfaces[4].pk,
            },
            {
                'mac_address': '00:00:00:00:00:06',
            },
        ]

    def test_is_primary_field(self):
        """
        The read-only is_primary field should reflect whether the MAC address is the primary on its interface.
        """
        self.add_permissions('dcim.view_macaddress')

        primary_mac = MACAddress.objects.get(mac_address='00:00:00:00:00:01')
        non_primary_mac = MACAddress.objects.get(mac_address='00:00:00:00:00:02')

        # Designate one MAC address as the primary on its interface
        interface = primary_mac.assigned_object
        interface.primary_mac_address = primary_mac
        interface.save()

        url = reverse('dcim-api:macaddress-detail', kwargs={'pk': primary_mac.pk})
        response = self.client.get(url, **self.header)
        self.assertTrue(response.data['is_primary'])

        url = reverse('dcim-api:macaddress-detail', kwargs={'pk': non_primary_mac.pk})
        response = self.client.get(url, **self.header)
        self.assertFalse(response.data['is_primary'])


class MACBlockTestCase(APIViewTestCases.APIViewTestCase):
    model = MACBlock
    graphql_base_name = 'mac_block'
    brief_fields = ['description', 'display', 'id', 'name', 'prefix', 'prefix_length', 'url']
    bulk_update_data = {
        'description': 'New description',
    }
    bulk_update_invalid_data = {
        'prefix_length': 99,
    }

    @classmethod
    def setUpTestData(cls):
        MACBlock.objects.create(prefix='BC:24:11:00:00:00', prefix_length=24, name='Block 1')
        MACBlock.objects.create(prefix='BC:24:12:00:00:00', prefix_length=24, name='Block 2')
        MACBlock.objects.create(prefix='BC:24:13:00:00:00', prefix_length=24, name='Block 3')

        cls.create_data = [
            {
                'prefix': 'BC:24:14:00:00:00',
                'prefix_length': 24,
                'name': 'Block 4',
            },
            {
                'prefix': 'BC:24:14:50:00:00',
                'prefix_length': 28,
                'enforce_unique': True,
            },
            {
                'prefix': 'BC:24:15:00:00:00',
            },
        ]

    def test_read_only_fields(self):
        self.add_permissions('dcim.view_macblock')
        mac_block = MACBlock.objects.create(prefix='BC:24:16:00:00:00', prefix_length=46)
        MACAddress.objects.bulk_create((
            MACAddress(mac_address='BC:24:16:00:00:01'),
            MACAddress(mac_address='BC:24:16:00:00:01'),
            MACAddress(mac_address='BC:24:16:00:00:02'),
        ))
        response = self.client.get(self._get_detail_url(mac_block), **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(response.data['last_address'], 'BC:24:16:00:00:03')
        self.assertEqual(response.data['size'], 4)
        self.assertEqual(response.data['mac_address_count'], 2)
        self.assertEqual(response.data['utilization'], 50)

    def test_create_normalizes_prefix(self):
        self.add_permissions('dcim.add_macblock')
        data = {'prefix': 'BC:24:16:AA:BB:CC', 'prefix_length': 24}
        response = self.client.post(self._get_list_url(), data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_201_CREATED)
        self.assertEqual(response.data['prefix'], 'BC:24:16:00:00:00')

        # A block whose host bits differ from an existing block is a duplicate
        data = {'prefix': 'BC:24:11:AA:BB:CC', 'prefix_length': 24}
        response = self.client.post(self._get_list_url(), data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)

    def test_list_available_mac_addresses(self):
        mac_block = MACBlock.objects.create(prefix='BC:24:16:00:00:00', prefix_length=45)
        MACAddress.objects.create(mac_address='BC:24:16:00:00:01')
        url = reverse('dcim-api:macblock-available-mac-addresses', kwargs={'pk': mac_block.pk})
        self.add_permissions('dcim.view_macblock', 'dcim.view_macaddress')

        response = self.client.get(url, **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(
            [mac['mac_address'] for mac in response.data],
            ['BC:24:16:00:00:00', 'BC:24:16:00:00:02', 'BC:24:16:00:00:03', 'BC:24:16:00:00:04',
             'BC:24:16:00:00:05', 'BC:24:16:00:00:06', 'BC:24:16:00:00:07']
        )

        # The number of results is limited
        response = self.client.get(url, {'limit': 2}, **self.header)
        self.assertEqual(len(response.data), 2)

        # An invalid limit falls back to the default
        response = self.client.get(url, {'limit': -1}, **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 7)

        # A large block returns a single page of results
        mac_block = MACBlock.objects.get(name='Block 1')
        url = reverse('dcim-api:macblock-available-mac-addresses', kwargs={'pk': mac_block.pk})
        response = self.client.get(url, **self.header)
        self.assertEqual(len(response.data), get_config().PAGINATE_COUNT)

    def test_create_single_available_mac_address(self):
        mac_block = MACBlock.objects.create(prefix='BC:24:16:00:00:00', prefix_length=47)
        url = reverse('dcim-api:macblock-available-mac-addresses', kwargs={'pk': mac_block.pk})
        self.add_permissions('dcim.view_macblock', 'dcim.add_macaddress')

        # Create both available MAC addresses with individual requests
        for i in range(2):
            data = {'description': f'MAC address {i}'}
            response = self.client.post(url, data, format='json', **self.header)
            self.assertHttpStatus(response, status.HTTP_201_CREATED)
            self.assertEqual(response.data['mac_address'], f'BC:24:16:00:00:0{i}')
            self.assertEqual(response.data['description'], data['description'])

        # Try to create one more MAC address
        response = self.client.post(url, {}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_409_CONFLICT)
        self.assertIn('detail', response.data)

    def test_create_multiple_available_mac_addresses(self):
        mac_block = MACBlock.objects.create(prefix='BC:24:16:00:00:00', prefix_length=46)
        url = reverse('dcim-api:macblock-available-mac-addresses', kwargs={'pk': mac_block.pk})
        self.add_permissions('dcim.view_macblock', 'dcim.add_macaddress')

        # Try to create five MAC addresses (only four are available)
        data = [{'description': f'MAC address {i}'} for i in range(5)]
        response = self.client.post(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_409_CONFLICT)

        # Create all four available MAC addresses in a single request
        response = self.client.post(url, data[:4], format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_201_CREATED)
        self.assertEqual(
            [mac['mac_address'] for mac in response.data],
            ['BC:24:16:00:00:00', 'BC:24:16:00:00:01', 'BC:24:16:00:00:02', 'BC:24:16:00:00:03']
        )
