import csv
import datetime
import json
import tempfile
from decimal import Decimal
from io import StringIO
from unittest.mock import patch
from urllib.parse import quote, urlencode
from zoneinfo import ZoneInfo

import yaml
from django.contrib.contenttypes.models import ContentType
from django.contrib.messages import WARNING, get_messages
from django.db import connection
from django.http import QueryDict, StreamingHttpResponse
from django.templatetags.static import static
from django.test import override_settings, tag
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils.html import escape
from netaddr import EUI

from core.choices import ObjectChangeActionChoices
from core.models import ObjectChange, ObjectType
from dcim.choices import *
from dcim.constants import *
from dcim.models import *
from dcim.utils import create_cablepaths
from extras.models import ConfigContext, ConfigTemplate
from ipam.models import ASN, RIR, VLAN, VRF, IPAddress, VLANGroup
from netbox.choices import (
    CSVDelimiterChoices,
    DiameterUnitChoices,
    FlowRateUnitChoices,
    ImportFormatChoices,
    WeightUnitChoices,
)
from netbox.exporters import get_exporter
from tenancy.models import Tenant
from users.models import ObjectPermission, Owner, User
from utilities.exceptions import PermissionsViolation
from utilities.testing import (
    TestCase,
    ViewTestCases,
    create_tags,
    create_test_device,
    create_test_image,
    post_data,
)
from wireless.models import WirelessLAN


class RegionTestCase(ViewTestCases.OrganizationalObjectViewTestCase):
    model = Region

    @classmethod
    def setUpTestData(cls):

        # Create three Regions
        regions = (
            Region(name='Region 1', slug='region-1', comments=''),
            Region(
                name='Region 2', slug='region-2', comments="It's going to take a lot to drag me away from you"
            ),
            Region(name='Region 3', slug='region-3'),
        )
        for region in regions:
            region.save()

        tags = create_tags('Alpha', 'Bravo', 'Charlie')

        cls.form_data = {
            'name': 'Region X',
            'slug': 'region-x',
            'parent': regions[2].pk,
            'description': 'A new region',
            'tags': [t.pk for t in tags],
            'comments': 'This comment is really exciting!',
        }

        cls.csv_data = (
            "name,slug,description,comments",
            "Region 4,region-4,Fourth region,",
            "Region 5,region-5,Fifth region,hi guys",
            "Region 6,region-6,Sixth region,bye guys",
        )

        cls.csv_update_data = (
            "id,name,description",
            f"{regions[0].pk},Region 7,Fourth region7",
            f"{regions[1].pk},Region 8,Fifth region8",
            f"{regions[2].pk},Region 0,Sixth region9",
        )

        cls.bulk_edit_data = {
            'description': 'New description',
            'comments': 'This comment is super exciting!!!',
        }


class SiteGroupTestCase(ViewTestCases.OrganizationalObjectViewTestCase):
    model = SiteGroup

    @classmethod
    def setUpTestData(cls):

        # Create three SiteGroups
        sitegroups = (
            SiteGroup(name='Site Group 1', slug='site-group-1', comments='Still here'),
            SiteGroup(name='Site Group 2', slug='site-group-2'),
            SiteGroup(name='Site Group 3', slug='site-group-3'),
        )
        for sitegroup in sitegroups:
            sitegroup.save()

        tags = create_tags('Alpha', 'Bravo', 'Charlie')

        cls.form_data = {
            'name': 'Site Group X',
            'slug': 'site-group-x',
            'parent': sitegroups[2].pk,
            'description': 'A new site group',
            'tags': [t.pk for t in tags],
            'comments': 'still here',
        }

        cls.csv_data = (
            "name,slug,description,comments",
            "Site Group 4,site-group-4,Fourth site group,",
            "Site Group 5,site-group-5,Fifth site group,still hear",
            "Site Group 6,site-group-6,Sixth site group,"
        )

        cls.csv_update_data = (
            "id,name,description,comments",
            f"{sitegroups[0].pk},Site Group 7,Fourth site group7,",
            f"{sitegroups[1].pk},Site Group 8,Fifth site group8,when will it end",
            f"{sitegroups[2].pk},Site Group 0,Sixth site group9,",
        )

        cls.bulk_edit_data = {
            'description': 'New description',
            'comments': 'the end',
        }


class SiteTestCase(ViewTestCases.PrimaryObjectViewTestCase):
    model = Site

    @classmethod
    def setUpTestData(cls):

        regions = (
            Region(name='Region 1', slug='region-1'),
            Region(name='Region 2', slug='region-2'),
        )
        for region in regions:
            region.save()

        groups = (
            SiteGroup(name='Site Group 1', slug='site-group-1'),
            SiteGroup(name='Site Group 2', slug='site-group-2'),
        )
        for group in groups:
            group.save()

        rir = RIR.objects.create(name='RFC 6996', is_private=True)

        asns = [
            ASN(asn=65000 + i, rir=rir) for i in range(8)
        ]
        ASN.objects.bulk_create(asns)

        sites = Site.objects.bulk_create([
            Site(name='Site 1', slug='site-1', region=regions[0], group=groups[1]),
            Site(name='Site 2', slug='site-2', region=regions[0], group=groups[1]),
            Site(name='Site 3', slug='site-3', region=regions[0], group=groups[1]),
        ])
        sites[0].asns.set([asns[0], asns[1]])
        sites[1].asns.set([asns[2], asns[3]])
        sites[2].asns.set([asns[4], asns[5]])

        tags = create_tags('Alpha', 'Bravo', 'Charlie')

        cls.form_data = {
            'name': 'Site X',
            'slug': 'site-x',
            'status': SiteStatusChoices.STATUS_PLANNED,
            'region': regions[1].pk,
            'group': groups[1].pk,
            'tenant': None,
            'facility': 'Facility X',
            'asns': [asns[6].pk, asns[7].pk],
            'time_zone': ZoneInfo('UTC'),
            'description': 'Site description',
            'physical_address': '742 Evergreen Terrace, Springfield, USA',
            'shipping_address': '742 Evergreen Terrace, Springfield, USA',
            'latitude': Decimal('35.780000'),
            'longitude': Decimal('-78.642000'),
            'comments': 'Test site',
            'tags': [t.pk for t in tags],
        }

        cls.csv_data = (
            "name,slug,status",
            "Site 4,site-4,planned",
            "Site 5,site-5,active",
            "Site 6,site-6,staging",
        )

        cls.csv_update_data = (
            "id,name,status",
            f"{sites[0].pk},Site 7,staging",
            f"{sites[1].pk},Site 8,planned",
            f"{sites[2].pk},Site 9,active",
        )

        cls.bulk_edit_data = {
            'status': SiteStatusChoices.STATUS_PLANNED,
            'region': regions[1].pk,
            'group': groups[1].pk,
            'tenant': None,
            'time_zone': ZoneInfo('US/Eastern'),
            'description': 'New description',
        }

    def test_get_object_with_only_site_view_permission_hides_unauthorized_embedded_panels(self):
        site = self._get_queryset().first()

        obj_perm = ObjectPermission(
            name='Test permission',
            actions=['view'],
        )
        obj_perm.save()
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(self.model))

        response = self.client.get(site.get_absolute_url())
        self.assertHttpStatus(response, 200)

        for panel, url in (
            ('locations', reverse('dcim:location_list')),
            ('devices', reverse('dcim:device_list')),
            ('image attachments', reverse('extras:imageattachment_list')),
        ):
            with self.subTest(panel=panel):
                self.assertNotContains(response, url)

    def test_get_object_address_copy_buttons(self):
        """The physical and shipping addresses each render a copy-to-clipboard button."""
        self.add_permissions('dcim.view_site')
        site = self._get_queryset().first()
        site.physical_address = '742 Evergreen Terrace\nSpringfield, USA'
        site.shipping_address = '1 Loading Dock Way\nSpringfield, USA'
        site.save()

        response = self.client.get(site.get_absolute_url())
        self.assertHttpStatus(response, 200)
        self.assertContains(response, 'data-clipboard-text="742 Evergreen Terrace\nSpringfield, USA"')
        self.assertContains(response, 'data-clipboard-text="1 Loading Dock Way\nSpringfield, USA"')

    def test_get_object_vlan_row_covers_group_scopes(self):
        """The VLANs row counts direct, site-scoped and site-group-scoped VLANs and links to the filter."""
        self.add_permissions('dcim.view_site', 'ipam.view_vlan')
        site = Site.objects.get(slug='site-1')

        direct_vlan = VLAN.objects.create(vid=100, name='Direct', site=site)
        site_scoped_group = VLANGroup.objects.create(name='Site scope', slug='site-scope', scope=site)
        site_vlan = VLAN.objects.create(vid=200, name='Site scoped', group=site_scoped_group)
        group_scoped_group = VLANGroup.objects.create(
            name='Site group scope', slug='site-group-scope', scope=site.group
        )
        group_vlan = VLAN.objects.create(vid=300, name='Site group scoped', group=group_scoped_group)
        VLAN.objects.create(vid=400, name='Unrelated')

        response = self.client.get(site.get_absolute_url())
        self.assertHttpStatus(response, 200)

        rows = [row for row in response.context['related_models'] if row.queryset.model is VLAN]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].filter_param, 'related_to_site')
        self.assertEqual(set(rows[0].queryset), {direct_vlan, site_vlan, group_vlan})

        list_url = f"{reverse('ipam:vlan_list')}?related_to_site={site.pk}"
        self.assertContains(response, list_url)

        list_response = self.client.get(list_url)
        self.assertHttpStatus(list_response, 200)
        self.assertEqual(
            {vlan.pk for vlan in list_response.context['table'].data},
            {direct_vlan.pk, site_vlan.pk, group_vlan.pk}
        )

    def test_get_object_vlan_row_without_direct_site_assignment(self):
        """The VLANs row appears when a site's only VLANs arrive through a group scope."""
        self.add_permissions('dcim.view_site', 'ipam.view_vlan')
        site = Site.objects.get(slug='site-3')

        group = VLANGroup.objects.create(name='Site 3 scope', slug='site-3-scope', scope=site)
        vlan = VLAN.objects.create(vid=500, name='Group only', group=group)

        response = self.client.get(site.get_absolute_url())
        self.assertHttpStatus(response, 200)

        rows = [row for row in response.context['related_models'] if row.queryset.model is VLAN]
        self.assertEqual(len(rows), 1)
        self.assertEqual(list(rows[0].queryset), [vlan])

    def test_get_object_vlan_row_respects_constrained_permissions(self):
        """A VLAN constraint narrows both the related objects count and the linked list."""
        self.add_permissions('dcim.view_site')
        site = Site.objects.get(slug='site-1')
        tenant = Tenant.objects.create(name='Visible', slug='visible')

        group = VLANGroup.objects.create(name='Site scope', slug='site-scope', scope=site)
        visible_vlan = VLAN.objects.create(vid=200, name='Visible', group=group, tenant=tenant)
        VLAN.objects.create(vid=201, name='Hidden', group=group)

        obj_perm = ObjectPermission(
            name='Visible VLANs',
            actions=['view'],
            constraints={'tenant__slug': 'visible'}
        )
        obj_perm.save()
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(VLAN))

        response = self.client.get(site.get_absolute_url())
        self.assertHttpStatus(response, 200)

        rows = [row for row in response.context['related_models'] if row.queryset.model is VLAN]
        self.assertEqual(len(rows), 1)
        self.assertEqual(list(rows[0].queryset), [visible_vlan])

        list_url = f"{reverse('ipam:vlan_list')}?related_to_site={site.pk}"
        list_response = self.client.get(list_url)
        self.assertHttpStatus(list_response, 200)
        self.assertEqual([vlan.pk for vlan in list_response.context['table'].data], [visible_vlan.pk])


class LocationTestCase(ViewTestCases.OrganizationalObjectViewTestCase):
    model = Location

    @classmethod
    def setUpTestData(cls):

        site = Site.objects.create(name='Site 1', slug='site-1')
        tenant = Tenant.objects.create(name='Tenant 1', slug='tenant-1')

        locations = (
            Location(
                name='Location 1',
                slug='location-1',
                site=site,
                status=LocationStatusChoices.STATUS_ACTIVE,
                tenant=tenant,
                comments='',
            ),
            Location(
                name='Location 2',
                slug='location-2',
                site=site,
                status=LocationStatusChoices.STATUS_ACTIVE,
                tenant=tenant,
                comments='First comment!',
            ),
            Location(
                name='Location 3',
                slug='location-3',
                site=site,
                status=LocationStatusChoices.STATUS_ACTIVE,
                tenant=tenant,
                comments='_This_ is a **bold comment**',
            ),
        )
        for location in locations:
            location.save()

        tags = create_tags('Alpha', 'Bravo', 'Charlie')

        cls.form_data = {
            'name': 'Location X',
            'slug': 'location-x',
            'site': site.pk,
            'status': LocationStatusChoices.STATUS_PLANNED,
            'facility': 'Facility X',
            'tenant': tenant.pk,
            'description': 'A new location',
            'tags': [t.pk for t in tags],
            'comments': 'This comment is really boring',
        }

        cls.csv_data = (
            "site,tenant,name,slug,status,description,comments",
            "Site 1,Tenant 1,Location 4,location-4,planned,Fourth location,",
            "Site 1,Tenant 1,Location 5,location-5,planned,Fifth location,",
            "Site 1,Tenant 1,Location 6,location-6,planned,Sixth location,hi!",
        )

        cls.csv_update_data = (
            "id,name,description,comments",
            f"{locations[0].pk},Location 7,Fourth location7,Useful comment",
            f"{locations[1].pk},Location 8,Fifth location8,unuseful comment",
            f"{locations[2].pk},Location 0,Sixth location9,",
        )

        cls.bulk_edit_data = {
            'description': 'New description',
            'comments': 'This comment is also really boring',
        }


class RackGroupTestCase(ViewTestCases.OrganizationalObjectViewTestCase):
    model = RackGroup

    @classmethod
    def setUpTestData(cls):

        rack_groups = (
            RackGroup(name='Rack Group 1', slug='rack-group-1'),
            RackGroup(name='Rack Group 2', slug='rack-group-2'),
            RackGroup(name='Rack Group 3', slug='rack-group-3'),
        )
        RackGroup.objects.bulk_create(rack_groups)

        tags = create_tags('Alpha', 'Bravo', 'Charlie')

        cls.form_data = {
            'name': 'Rack Group X',
            'slug': 'rack-group-x',
            'description': 'New group',
            'tags': [t.pk for t in tags],
        }

        cls.csv_data = (
            "name,slug,description",
            "Rack Group 4,rack-group-4,Fourth group",
            "Rack Group 5,rack-group-5,Fifth group",
            "Rack Group 6,rack-group-6,",
        )

        cls.csv_update_data = (
            "id,name,description",
            f"{rack_groups[0].pk},Rack Group 7,New description7",
            f"{rack_groups[1].pk},Rack Group 8,New description8",
            f"{rack_groups[2].pk},Rack Group 9,New description9",
        )

        cls.bulk_edit_data = {
            'description': 'New description',
        }


class RackRoleTestCase(ViewTestCases.OrganizationalObjectViewTestCase):
    model = RackRole

    @classmethod
    def setUpTestData(cls):

        rack_roles = (
            RackRole(name='Rack Role 1', slug='rack-role-1'),
            RackRole(name='Rack Role 2', slug='rack-role-2'),
            RackRole(name='Rack Role 3', slug='rack-role-3'),
        )
        RackRole.objects.bulk_create(rack_roles)

        tags = create_tags('Alpha', 'Bravo', 'Charlie')

        cls.form_data = {
            'name': 'Rack Role X',
            'slug': 'rack-role-x',
            'color': 'c0c0c0',
            'description': 'New role',
            'tags': [t.pk for t in tags],
        }

        cls.csv_data = (
            "name,slug,color",
            "Rack Role 4,rack-role-4,ff0000",
            "Rack Role 5,rack-role-5,00ff00",
            "Rack Role 6,rack-role-6,0000ff",
        )

        cls.csv_update_data = (
            "id,name,description",
            f"{rack_roles[0].pk},Rack Role 7,New description7",
            f"{rack_roles[1].pk},Rack Role 8,New description8",
            f"{rack_roles[2].pk},Rack Role 9,New description9",
        )

        cls.bulk_edit_data = {
            'color': '00ff00',
            'description': 'New description',
        }


class RackReservationTestCase(ViewTestCases.PrimaryObjectViewTestCase):
    model = RackReservation

    @classmethod
    def setUpTestData(cls):

        user2 = User.objects.create_user(username='testuser2')
        user3 = User.objects.create_user(username='testuser3')

        site = Site.objects.create(name='Site 1', slug='site-1')

        location = Location(name='Location 1', slug='location-1', site=site)
        location.save()

        rack = Rack(name='Rack 1', site=site, location=location)
        rack.save()

        rack_reservations = (
            RackReservation(rack=rack, user=user2, units=[1, 2, 3], description='Reservation 1'),
            RackReservation(rack=rack, user=user2, units=[4, 5, 6], description='Reservation 2'),
            RackReservation(rack=rack, user=user2, units=[7, 8, 9], description='Reservation 3'),
        )
        RackReservation.objects.bulk_create(rack_reservations)

        tags = create_tags('Alpha', 'Bravo', 'Charlie')

        cls.form_data = {
            'rack': rack.pk,
            'units': "10,11,12",
            'status': RackReservationStatusChoices.STATUS_PENDING,
            'user': user3.pk,
            'tenant': None,
            'description': 'Rack reservation',
            'tags': [t.pk for t in tags],
        }

        cls.csv_data = (
            'site,location,rack,units,status,description',
            'Site 1,Location 1,Rack 1,"10,11,12",active,Reservation 1',
            'Site 1,Location 1,Rack 1,"13,14,15",pending,Reservation 2',
            'Site 1,Location 1,Rack 1,"16,17,18",stale,Reservation 3',
        )

        cls.csv_update_data = (
            'id,description',
            f'{rack_reservations[0].pk},New description1',
            f'{rack_reservations[1].pk},New description2',
            f'{rack_reservations[2].pk},New description3',
        )

        cls.bulk_edit_data = {
            'status': RackReservationStatusChoices.STATUS_STALE,
            'user': user3.pk,
            'tenant': None,
            'description': 'New description',
        }


class RackTypeTestCase(ViewTestCases.PrimaryObjectViewTestCase):
    model = RackType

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
                model='RackType 1',
                slug='rack-type-1',
                form_factor=RackFormFactorChoices.TYPE_CABINET,
            ),
            RackType(
                manufacturer=manufacturers[0],
                model='RackType 2',
                slug='rack-type-2',
                form_factor=RackFormFactorChoices.TYPE_CABINET,
            ),
            RackType(
                manufacturer=manufacturers[0],
                model='RackType 3',
                slug='rack-type-3',
                form_factor=RackFormFactorChoices.TYPE_CABINET,
            ),
        )
        RackType.objects.bulk_create(rack_types)

        tags = create_tags('Alpha', 'Bravo', 'Charlie')

        cls.form_data = {
            'manufacturer': manufacturers[1].pk,
            'model': 'RackType X',
            'slug': 'rack-type-x',
            'type': RackFormFactorChoices.TYPE_CABINET,
            'width': RackWidthChoices.WIDTH_19IN,
            'u_height': 48,
            'desc_units': False,
            'outer_width': 500,
            'outer_depth': 500,
            'outer_unit': RackDimensionUnitChoices.UNIT_MILLIMETER,
            'starting_unit': 1,
            'weight': 100,
            'max_weight': 2000,
            'weight_unit': WeightUnitChoices.UNIT_POUND,
            'form_factor': RackFormFactorChoices.TYPE_CABINET,
            'comments': 'Some comments',
            'tags': [t.pk for t in tags],
        }

        cls.csv_data = (
            "manufacturer,model,slug,form_factor,width,u_height,weight,max_weight,weight_unit",
            f"Manufacturer 1,RackType 4,rack-type-4,{RackFormFactorChoices.TYPE_CABINET},19,42,100,2000,kg",
            f"Manufacturer 1,RackType 5,rack-type-5,{RackFormFactorChoices.TYPE_CABINET},19,42,100,2000,kg",
            f"Manufacturer 1,RackType 6,rack-type-6,{RackFormFactorChoices.TYPE_CABINET},19,42,100,2000,kg",
        )

        cls.csv_update_data = (
            "id,model",
            f"{rack_types[0].pk},RackType 7",
            f"{rack_types[1].pk},RackType 8",
            f"{rack_types[2].pk},RackType 9",
        )

        cls.bulk_edit_data = {
            'manufacturer': manufacturers[1].pk,
            'type': RackFormFactorChoices.TYPE_4POST,
            'width': RackWidthChoices.WIDTH_23IN,
            'u_height': 49,
            'desc_units': True,
            'outer_width': 30,
            'outer_depth': 30,
            'outer_unit': RackDimensionUnitChoices.UNIT_INCH,
            'weight': 200,
            'max_weight': 4000,
            'weight_unit': WeightUnitChoices.UNIT_POUND,
            'comments': 'New comments',
        }

    def test_bulk_import_objects_without_form_factor(self):
        """
        A CSV import row omitting form_factor must be rejected, not silently saved
        with form_factor=''.
        """
        obj_perm = ObjectPermission(name='Test permission', actions=['add'])
        obj_perm.save()
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(self.model))

        initial_count = self._get_queryset().count()
        csv_data = (
            "manufacturer,model,slug,width,u_height,weight,max_weight,weight_unit",
            "Manufacturer 1,RackType Missing Form Factor,rack-type-missing-form-factor,19,42,100,2000,kg",
        )
        data = {
            'data': '\n'.join(csv_data),
            'format': ImportFormatChoices.CSV,
            'csv_delimiter': CSVDelimiterChoices.AUTO,
        }
        response = self.client.post(self._get_url('bulk_import'), data)
        self.assertHttpStatus(response, 200)
        self.assertEqual(self._get_queryset().count(), initial_count)


class RackTestCase(ViewTestCases.PrimaryObjectViewTestCase):
    model = Rack

    @classmethod
    def setUpTestData(cls):

        sites = (
            Site(name='Site 1', slug='site-1'),
            Site(name='Site 2', slug='site-2'),
        )
        Site.objects.bulk_create(sites)

        locations = (
            Location(name='Location 1', slug='location-1', site=sites[0]),
            Location(name='Location 2', slug='location-2', site=sites[1])
        )
        for location in locations:
            location.save()

        rack_groups = (
            RackGroup(name='Rack Group 1', slug='rack-group-1'),
            RackGroup(name='Rack Group 2', slug='rack-group-2'),
        )
        RackGroup.objects.bulk_create(rack_groups)

        rackroles = (
            RackRole(name='Rack Role 1', slug='rack-role-1'),
            RackRole(name='Rack Role 2', slug='rack-role-2'),
        )
        RackRole.objects.bulk_create(rackroles)

        racks = (
            Rack(name='Rack 1', site=sites[0], group=rack_groups[0], role=rackroles[0]),
            Rack(name='Rack 2', site=sites[0], group=rack_groups[1]),
            Rack(name='Rack 3', site=sites[0]),
        )
        Rack.objects.bulk_create(racks)

        tags = create_tags('Alpha', 'Bravo', 'Charlie')

        cls.form_data = {
            'name': 'Rack X',
            'facility_id': 'Facility X',
            'site': sites[1].pk,
            'location': locations[1].pk,
            'group': rack_groups[1].pk,
            'tenant': None,
            'status': RackStatusChoices.STATUS_PLANNED,
            'role': rackroles[1].pk,
            'serial': '123456',
            'asset_tag': 'ABCDEF',
            'form_factor': RackFormFactorChoices.TYPE_CABINET,
            'width': RackWidthChoices.WIDTH_19IN,
            'u_height': 48,
            'desc_units': False,
            'outer_width': 500,
            'outer_depth': 500,
            'outer_unit': RackDimensionUnitChoices.UNIT_MILLIMETER,
            'starting_unit': 1,
            'weight': 100,
            'max_weight': 2000,
            'weight_unit': WeightUnitChoices.UNIT_POUND,
            'comments': 'Some comments',
            'tags': [t.pk for t in tags],
        }

        cls.csv_data = (
            "site,location,group,name,status,width,u_height,weight,max_weight,weight_unit",
            "Site 1,,,Rack 4,active,19,42,100,2000,kg",
            "Site 1,Location 1,Rack Group 1,Rack 5,active,19,42,100,2000,kg",
            "Site 2,Location 2,Rack Group 2,Rack 6,active,19,42,100,2000,kg",
        )

        cls.csv_update_data = (
            "id,name,status",
            f"{racks[0].pk},Rack 7,{RackStatusChoices.STATUS_DEPRECATED}",
            f"{racks[1].pk},Rack 8,{RackStatusChoices.STATUS_DEPRECATED}",
            f"{racks[2].pk},Rack 9,{RackStatusChoices.STATUS_DEPRECATED}",
        )

        cls.bulk_edit_data = {
            'site': sites[1].pk,
            'location': locations[1].pk,
            'group': rack_groups[1].pk,
            'tenant': None,
            'status': RackStatusChoices.STATUS_DEPRECATED,
            'role': rackroles[1].pk,
            'serial': '654321',
            'form_factor': RackFormFactorChoices.TYPE_4POST,
            'width': RackWidthChoices.WIDTH_23IN,
            'u_height': 49,
            'desc_units': True,
            'outer_width': 30,
            'outer_depth': 30,
            'outer_unit': RackDimensionUnitChoices.UNIT_INCH,
            'weight': 200,
            'max_weight': 4000,
            'weight_unit': WeightUnitChoices.UNIT_POUND,
            'comments': 'New comments',
        }

    def test_list_rack_elevations(self):
        """
        Test viewing the list of rack elevations.
        """
        self.add_permissions('dcim.view_rack')
        response = self.client.get(reverse('dcim:rack_elevation_list'))
        self.assertHttpStatus(response, 200)


class ManufacturerTestCase(ViewTestCases.OrganizationalObjectViewTestCase):
    model = Manufacturer

    @classmethod
    def setUpTestData(cls):

        manufacturers = (
            Manufacturer(name='Manufacturer 1', slug='manufacturer-1'),
            Manufacturer(name='Manufacturer 2', slug='manufacturer-2'),
            Manufacturer(name='Manufacturer 3', slug='manufacturer-3'),
        )
        Manufacturer.objects.bulk_create(manufacturers)

        tags = create_tags('Alpha', 'Bravo', 'Charlie')

        cls.form_data = {
            'name': 'Manufacturer X',
            'slug': 'manufacturer-x',
            'description': 'A new manufacturer',
            'tags': [t.pk for t in tags],
        }

        cls.csv_data = (
            "name,slug,description",
            "Manufacturer 4,manufacturer-4,Fourth manufacturer",
            "Manufacturer 5,manufacturer-5,Fifth manufacturer",
            "Manufacturer 6,manufacturer-6,Sixth manufacturer",
        )

        cls.csv_update_data = (
            "id,name,description",
            f"{manufacturers[0].pk},Manufacturer 7,Fourth manufacturer7",
            f"{manufacturers[1].pk},Manufacturer 8,Fifth manufacturer8",
            f"{manufacturers[2].pk},Manufacturer 9,Sixth manufacturer9",
        )

        cls.bulk_edit_data = {
            'description': 'New description',
        }


def create_yaml_export_templates(**parent):
    """
    Create one of each component template exported by to_yaml(), with its related templates, on a device or module type.
    """
    ConsolePortTemplate.objects.create(name='Console Port', **parent)
    ConsoleServerPortTemplate.objects.create(name='Console Server Port', **parent)
    power_port = PowerPortTemplate.objects.create(name='Power Port', **parent)
    PowerOutletTemplate.objects.create(name='Power Outlet', power_port=power_port, **parent)
    cooling_intake = CoolingIntakeTemplate.objects.create(name='Cooling Intake', **parent)
    CoolingOutflowTemplate.objects.create(name='Cooling Outflow', cooling_intake=cooling_intake, **parent)
    lag = InterfaceTemplate.objects.create(name='LAG', type=InterfaceTypeChoices.TYPE_LAG, **parent)
    InterfaceTemplate.objects.create(
        name='Interface', type=InterfaceTypeChoices.TYPE_1GE_FIXED, parent=lag, bridge=lag, **parent
    )
    front_port = FrontPortTemplate.objects.create(name='Front Port', type=PortTypeChoices.TYPE_8P8C, **parent)
    rear_port = RearPortTemplate.objects.create(name='Rear Port', type=PortTypeChoices.TYPE_8P8C, **parent)
    PortTemplateMapping.objects.create(front_port=front_port, rear_port=rear_port)


# TODO: Change base class to PrimaryObjectViewTestCase
# Blocked by absence of bulk import view for DeviceTypes
class DeviceTypeTestCase(
    ViewTestCases.GetObjectViewTestCase,
    ViewTestCases.GetObjectChangelogViewTestCase,
    ViewTestCases.CreateObjectViewTestCase,
    ViewTestCases.EditObjectViewTestCase,
    ViewTestCases.DeleteObjectViewTestCase,
    ViewTestCases.ListObjectsViewTestCase,
    ViewTestCases.BulkEditObjectsViewTestCase,
    ViewTestCases.BulkDeleteObjectsViewTestCase
):
    model = DeviceType

    @classmethod
    def setUpTestData(cls):

        manufacturers = (
            Manufacturer(name='Manufacturer 1', slug='manufacturer-1'),
            Manufacturer(name='Manufacturer 2', slug='manufacturer-2')
        )
        Manufacturer.objects.bulk_create(manufacturers)

        platforms = (
            Platform(name='Platform 1', slug='platform-1', manufacturer=manufacturers[0]),
            Platform(name='Platform 2', slug='platform-3', manufacturer=manufacturers[1]),
        )
        for platform in platforms:
            platform.save()

        DeviceType.objects.bulk_create([
            DeviceType(model='Device Type 1', slug='device-type-1', manufacturer=manufacturers[0]),
            DeviceType(model='Device Type 2', slug='device-type-2', manufacturer=manufacturers[0]),
            DeviceType(model='Device Type 3', slug='device-type-3', manufacturer=manufacturers[0]),
        ])

        tags = create_tags('Alpha', 'Bravo', 'Charlie')

        cls.form_data = {
            'manufacturer': manufacturers[1].pk,
            'default_platform': platforms[0].pk,
            'model': 'Device Type X',
            'slug': 'device-type-x',
            'part_number': '123ABC',
            'u_height': 2,
            'is_full_depth': True,
            'subdevice_role': None,
            'end_of_life': datetime.date(2035, 6, 30),
            'comments': 'Some comments',
            'tags': [t.pk for t in tags],
        }

        cls.bulk_edit_data = {
            'manufacturer': manufacturers[1].pk,
            'default_platform': platforms[1].pk,
            'u_height': 3,
            'is_full_depth': False,
            'end_of_life': datetime.date(2030, 1, 1),
        }

    def test_devicetype_consoleports(self):
        self.add_permissions('dcim.view_devicetype', 'dcim.view_consoleporttemplate')
        devicetype = DeviceType.objects.first()
        console_ports = (
            ConsolePortTemplate(device_type=devicetype, name='Console Port 1'),
            ConsolePortTemplate(device_type=devicetype, name='Console Port 2'),
            ConsolePortTemplate(device_type=devicetype, name='Console Port 3'),
        )
        ConsolePortTemplate.objects.bulk_create(console_ports)

        url = reverse('dcim:devicetype_consoleports', kwargs={'pk': devicetype.pk})
        self.assertHttpStatus(self.client.get(url), 200)

    def test_devicetype_consoleserverports(self):
        self.add_permissions('dcim.view_devicetype', 'dcim.view_consoleserverporttemplate')
        devicetype = DeviceType.objects.first()
        console_server_ports = (
            ConsoleServerPortTemplate(device_type=devicetype, name='Console Server Port 1'),
            ConsoleServerPortTemplate(device_type=devicetype, name='Console Server Port 2'),
            ConsoleServerPortTemplate(device_type=devicetype, name='Console Server Port 3'),
        )
        ConsoleServerPortTemplate.objects.bulk_create(console_server_ports)

        url = reverse('dcim:devicetype_consoleserverports', kwargs={'pk': devicetype.pk})
        self.assertHttpStatus(self.client.get(url), 200)

    def test_devicetype_powerports(self):
        self.add_permissions('dcim.view_devicetype', 'dcim.view_powerporttemplate')
        devicetype = DeviceType.objects.first()
        power_ports = (
            PowerPortTemplate(device_type=devicetype, name='Power Port 1'),
            PowerPortTemplate(device_type=devicetype, name='Power Port 2'),
            PowerPortTemplate(device_type=devicetype, name='Power Port 3'),
        )
        PowerPortTemplate.objects.bulk_create(power_ports)

        url = reverse('dcim:devicetype_powerports', kwargs={'pk': devicetype.pk})
        self.assertHttpStatus(self.client.get(url), 200)

    def test_devicetype_poweroutlets(self):
        self.add_permissions('dcim.view_devicetype', 'dcim.view_poweroutlettemplate')
        devicetype = DeviceType.objects.first()
        power_outlets = (
            PowerOutletTemplate(device_type=devicetype, name='Power Outlet 1'),
            PowerOutletTemplate(device_type=devicetype, name='Power Outlet 2'),
            PowerOutletTemplate(device_type=devicetype, name='Power Outlet 3'),
        )
        PowerOutletTemplate.objects.bulk_create(power_outlets)

        url = reverse('dcim:devicetype_poweroutlets', kwargs={'pk': devicetype.pk})
        self.assertHttpStatus(self.client.get(url), 200)

    def test_devicetype_interfaces(self):
        self.add_permissions('dcim.view_devicetype', 'dcim.view_interfacetemplate')
        devicetype = DeviceType.objects.first()
        interfaces = (
            InterfaceTemplate(device_type=devicetype, name='Interface 1'),
            InterfaceTemplate(device_type=devicetype, name='Interface 2'),
            InterfaceTemplate(device_type=devicetype, name='Interface 3'),
        )
        InterfaceTemplate.objects.bulk_create(interfaces)

        url = reverse('dcim:devicetype_interfaces', kwargs={'pk': devicetype.pk})
        self.assertHttpStatus(self.client.get(url), 200)

    def test_devicetype_rearports(self):
        self.add_permissions('dcim.view_devicetype', 'dcim.view_rearporttemplate')
        devicetype = DeviceType.objects.first()
        rear_ports = (
            RearPortTemplate(device_type=devicetype, name='Rear Port 1'),
            RearPortTemplate(device_type=devicetype, name='Rear Port 2'),
            RearPortTemplate(device_type=devicetype, name='Rear Port 3'),
        )
        RearPortTemplate.objects.bulk_create(rear_ports)

        url = reverse('dcim:devicetype_rearports', kwargs={'pk': devicetype.pk})
        self.assertHttpStatus(self.client.get(url), 200)

    def test_devicetype_frontports(self):
        self.add_permissions(
            'dcim.view_devicetype',
            'dcim.view_frontporttemplate',
            'dcim.view_rearporttemplate',
        )
        devicetype = DeviceType.objects.first()
        rear_ports = (
            RearPortTemplate(device_type=devicetype, name='Rear Port 1'),
            RearPortTemplate(device_type=devicetype, name='Rear Port 2'),
            RearPortTemplate(device_type=devicetype, name='Rear Port 3'),
        )
        RearPortTemplate.objects.bulk_create(rear_ports)
        front_ports = (
            FrontPortTemplate(device_type=devicetype, name='Front Port 1'),
            FrontPortTemplate(device_type=devicetype, name='Front Port 2'),
            FrontPortTemplate(device_type=devicetype, name='Front Port 3'),
        )
        FrontPortTemplate.objects.bulk_create(front_ports)
        PortTemplateMapping.objects.bulk_create([
            PortTemplateMapping(device_type=devicetype, front_port=front_ports[0], rear_port=rear_ports[0]),
            PortTemplateMapping(device_type=devicetype, front_port=front_ports[1], rear_port=rear_ports[1]),
            PortTemplateMapping(device_type=devicetype, front_port=front_ports[2], rear_port=rear_ports[2]),
        ])

        url = reverse('dcim:devicetype_frontports', kwargs={'pk': devicetype.pk})
        self.assertHttpStatus(self.client.get(url), 200)

    def test_devicetype_modulebays(self):
        self.add_permissions('dcim.view_devicetype', 'dcim.view_modulebaytemplate')
        devicetype = DeviceType.objects.first()
        module_bays = (
            ModuleBayTemplate(device_type=devicetype, name='Module Bay 1'),
            ModuleBayTemplate(device_type=devicetype, name='Module Bay 2'),
            ModuleBayTemplate(device_type=devicetype, name='Module Bay 3'),
        )
        ModuleBayTemplate.objects.bulk_create(module_bays)

        url = reverse('dcim:devicetype_modulebays', kwargs={'pk': devicetype.pk})
        self.assertHttpStatus(self.client.get(url), 200)

    def test_devicetype_devicebays(self):
        self.add_permissions('dcim.view_devicetype', 'dcim.view_devicebaytemplate')
        devicetype = DeviceType.objects.first()
        device_bays = (
            DeviceBayTemplate(device_type=devicetype, name='Device Bay 1'),
            DeviceBayTemplate(device_type=devicetype, name='Device Bay 2'),
            DeviceBayTemplate(device_type=devicetype, name='Device Bay 3'),
        )
        DeviceBayTemplate.objects.bulk_create(device_bays)

        url = reverse('dcim:devicetype_devicebays', kwargs={'pk': devicetype.pk})
        self.assertHttpStatus(self.client.get(url), 200)

    def test_devicetype_inventoryitems(self):
        self.add_permissions('dcim.view_devicetype', 'dcim.view_inventoryitemtemplate')
        devicetype = DeviceType.objects.first()
        inventory_items = (
            DeviceBayTemplate(device_type=devicetype, name='Device Bay 1'),
            DeviceBayTemplate(device_type=devicetype, name='Device Bay 2'),
            DeviceBayTemplate(device_type=devicetype, name='Device Bay 3'),
        )
        for inventory_item in inventory_items:
            inventory_item.save()

        url = reverse('dcim:devicetype_inventoryitems', kwargs={'pk': devicetype.pk})
        self.assertHttpStatus(self.client.get(url), 200)

    def test_import_objects(self):
        """
        Custom import test for YAML-based imports (versus CSV)
        """
        self.add_permissions('dcim.view_manufacturer', 'dcim.view_platform')
        IMPORT_DATA = """
manufacturer: Generic
model: TEST-1000
slug: test-1000
default_platform: Platform
u_height: 2
is_full_depth: false
airflow: front-to-rear
subdevice_role: parent
weight: 10
weight_unit: kg
comments: Test comment
console-ports:
  - name: Console Port 1
    type: de-9
  - name: Console Port 2
    type: de-9
  - name: Console Port 3
    type: de-9
console-server-ports:
  - name: Console Server Port 1
    type: rj-45
  - name: Console Server Port 2
    type: rj-45
  - name: Console Server Port 3
    type: rj-45
power-ports:
  - name: Power Port 1
    type: iec-60320-c14
  - name: Power Port 2
    type: iec-60320-c14
  - name: Power Port 3
    type: iec-60320-c14
power-outlets:
  - name: Power Outlet 1
    type: iec-60320-c13
    power_port: Power Port 1
    feed_leg: A
  - name: Power Outlet 2
    type: iec-60320-c13
    power_port: Power Port 1
    feed_leg: A
  - name: Power Outlet 3
    type: iec-60320-c13
    power_port: Power Port 1
    feed_leg: A
cooling-intakes:
  - name: Cooling Intake 1
    type: uqd
    diameter: 1
    diameter_unit: in
    max_flow: 100
    max_flow_unit: lpm
  - name: Cooling Intake 2
    type: uqd
    diameter: 1
    diameter_unit: in
  - name: Cooling Intake 3
    type: uqd
    diameter: 1
    diameter_unit: in
cooling-outflows:
  - name: Cooling Outflow 1
    type: uqdb
    diameter: 25
    diameter_unit: mm
    cooling_intake: Cooling Intake 1
  - name: Cooling Outflow 2
    type: uqdb
    diameter: 25
    diameter_unit: mm
    cooling_intake: Cooling Intake 1
  - name: Cooling Outflow 3
    type: uqdb
    diameter: 25
    diameter_unit: mm
interfaces:
  - name: Interface 1
    type: 1000base-t
    mgmt_only: true
  - name: Interface 2
    type: 1000base-t
    enabled: false
  - name: Interface 3
    type: 1000base-t
rear-ports:
  - name: Rear Port 1
    type: 8p8c
  - name: Rear Port 2
    type: 8p8c
  - name: Rear Port 3
    type: 8p8c
front-ports:
  - name: Front Port 1
    type: 8p8c
  - name: Front Port 2
    type: 8p8c
  - name: Front Port 3
    type: 8p8c
port-mappings:
  - front_port: Front Port 1
    rear_port: Rear Port 1
  - front_port: Front Port 2
    rear_port: Rear Port 2
  - front_port: Front Port 3
    rear_port: Rear Port 3
module-bays:
  - name: Module Bay 1
    module_bay_types:
      - SFP28
  - name: Module Bay 2
    enabled: false
  - name: Module Bay 3
device-bays:
  - name: Device Bay 1
  - name: Device Bay 2
    enabled: false
  - name: Device Bay 3
inventory-items:
  - name: Inventory Item 1
    manufacturer: Generic
  - name: Inventory Item 2
    manufacturer: Generic
  - name: Inventory Item 3
    manufacturer: Generic
"""

        # Create the manufacturer and platform
        manufacturer = Manufacturer(name='Generic', slug='generic')
        manufacturer.save()
        platform = Platform(name='Platform', slug='test-platform', manufacturer=manufacturer)
        platform.save()
        ModuleBayType.objects.create(name='SFP28', slug='sfp28')

        # Add all required permissions to the test user
        self.add_permissions(
            'dcim.view_devicetype',
            'dcim.add_devicetype',
            'dcim.add_consoleporttemplate',
            'dcim.add_consoleserverporttemplate',
            'dcim.add_powerporttemplate',
            'dcim.add_poweroutlettemplate',
            'dcim.add_coolingintaketemplate',
            'dcim.add_coolingoutflowtemplate',
            'dcim.add_interfacetemplate',
            'dcim.add_frontporttemplate',
            'dcim.add_rearporttemplate',
            'dcim.add_modulebaytemplate',
            'dcim.add_devicebaytemplate',
            'dcim.add_inventoryitemtemplate',
        )

        form_data = {
            'data': IMPORT_DATA,
            'format': 'yaml'
        }
        response = self.client.post(reverse('dcim:devicetype_bulk_import'), data=form_data, follow=True)
        self.assertHttpStatus(response, 200)

        device_type = DeviceType.objects.get(model='TEST-1000')
        self.assertEqual(device_type.manufacturer.pk, manufacturer.pk)
        self.assertEqual(device_type.default_platform.pk, platform.pk)
        self.assertEqual(device_type.slug, 'test-1000')
        self.assertEqual(device_type.u_height, 2)
        self.assertFalse(device_type.is_full_depth)
        self.assertEqual(device_type.airflow, DeviceAirflowChoices.AIRFLOW_FRONT_TO_REAR)
        self.assertEqual(device_type.subdevice_role, SubdeviceRoleChoices.ROLE_PARENT)
        self.assertEqual(device_type.weight, 10)
        self.assertEqual(device_type.weight_unit, WeightUnitChoices.UNIT_KILOGRAM)
        self.assertEqual(device_type.comments, 'Test comment')

        # Verify all of the components were created
        self.assertEqual(device_type.consoleporttemplates.count(), 3)
        cp1 = ConsolePortTemplate.objects.first()
        self.assertEqual(cp1.name, 'Console Port 1')
        self.assertEqual(cp1.type, ConsolePortTypeChoices.TYPE_DE9)

        self.assertEqual(device_type.consoleserverporttemplates.count(), 3)
        csp1 = ConsoleServerPortTemplate.objects.first()
        self.assertEqual(csp1.name, 'Console Server Port 1')
        self.assertEqual(csp1.type, ConsolePortTypeChoices.TYPE_RJ45)

        self.assertEqual(device_type.powerporttemplates.count(), 3)
        pp1 = PowerPortTemplate.objects.first()
        self.assertEqual(pp1.name, 'Power Port 1')
        self.assertEqual(pp1.type, PowerPortTypeChoices.TYPE_IEC_C14)

        self.assertEqual(device_type.poweroutlettemplates.count(), 3)
        po1 = PowerOutletTemplate.objects.first()
        self.assertEqual(po1.name, 'Power Outlet 1')
        self.assertEqual(po1.type, PowerOutletTypeChoices.TYPE_IEC_C13)
        self.assertEqual(po1.power_port, pp1)
        self.assertEqual(po1.feed_leg, PowerOutletFeedLegChoices.FEED_LEG_A)

        self.assertEqual(device_type.coolingintaketemplates.count(), 3)
        ci1 = CoolingIntakeTemplate.objects.first()
        self.assertEqual(ci1.name, 'Cooling Intake 1')
        self.assertEqual(ci1.type, CoolingConnectorTypeChoices.TYPE_UQD)
        self.assertEqual(ci1.diameter, 1)
        self.assertEqual(ci1.diameter_unit, DiameterUnitChoices.UNIT_INCH)
        self.assertEqual(ci1.max_flow, 100)
        self.assertEqual(ci1.max_flow_unit, FlowRateUnitChoices.UNIT_LITERS_PER_MINUTE)
        # The normalized columns are populated on import
        self.assertEqual(ci1._abs_diameter, Decimal('25.4'))
        self.assertEqual(ci1._abs_max_flow, Decimal('100'))

        self.assertEqual(device_type.coolingoutflowtemplates.count(), 3)
        co1 = CoolingOutflowTemplate.objects.first()
        self.assertEqual(co1.name, 'Cooling Outflow 1')
        self.assertEqual(co1.type, CoolingConnectorTypeChoices.TYPE_UQDB)
        self.assertEqual(co1.diameter, 25)
        self.assertEqual(co1.diameter_unit, DiameterUnitChoices.UNIT_MILLIMETER)
        self.assertEqual(co1.cooling_intake, ci1)

        self.assertEqual(device_type.interfacetemplates.count(), 3)
        iface1 = InterfaceTemplate.objects.first()
        self.assertEqual(iface1.name, 'Interface 1')
        self.assertEqual(iface1.type, InterfaceTypeChoices.TYPE_1GE_FIXED)
        self.assertTrue(iface1.mgmt_only)
        self.assertTrue(iface1.enabled)

        iface2 = InterfaceTemplate.objects.filter(name="Interface 2").first()
        self.assertFalse(iface2.enabled)

        self.assertEqual(device_type.rearporttemplates.count(), 3)
        rp1 = RearPortTemplate.objects.first()
        self.assertEqual(rp1.name, 'Rear Port 1')

        self.assertEqual(device_type.frontporttemplates.count(), 3)
        fp1 = FrontPortTemplate.objects.first()
        self.assertEqual(fp1.name, 'Front Port 1')

        self.assertEqual(device_type.port_mappings.count(), 3)
        mapping1 = PortTemplateMapping.objects.first()
        self.assertEqual(mapping1.device_type, device_type)
        self.assertEqual(mapping1.front_port, fp1)
        self.assertEqual(mapping1.rear_port, rp1)

        self.assertEqual(device_type.modulebaytemplates.count(), 3)
        mb1 = ModuleBayTemplate.objects.first()
        self.assertEqual(mb1.name, 'Module Bay 1')
        self.assertEqual(list(mb1.module_bay_types.values_list('name', flat=True)), ['SFP28'])
        self.assertTrue(mb1.enabled)

        mb2 = ModuleBayTemplate.objects.filter(name='Module Bay 2').first()
        self.assertFalse(mb2.enabled)

        self.assertEqual(device_type.devicebaytemplates.count(), 3)
        db1 = DeviceBayTemplate.objects.first()
        self.assertEqual(db1.name, 'Device Bay 1')
        self.assertTrue(db1.enabled)

        db2 = DeviceBayTemplate.objects.filter(name='Device Bay 2').first()
        self.assertFalse(db2.enabled)

        self.assertEqual(device_type.inventoryitemtemplates.count(), 3)
        ii1 = InventoryItemTemplate.objects.first()
        self.assertEqual(ii1.name, 'Inventory Item 1')

    def test_import_objects_without_component_permissions(self):
        """
        Importing a device type requires only add_devicetype unless component templates are included.
        """
        Manufacturer.objects.create(name='Generic', slug='generic')
        self.add_permissions('dcim.view_manufacturer', 'dcim.add_devicetype')
        url = reverse('dcim:devicetype_bulk_import')

        self.assertHttpStatus(self.client.get(url), 200)

        import_data = "manufacturer: Generic\nmodel: TEST-2000\nslug: test-2000\nu_height: 1\n"
        response = self.client.post(url, data={'data': import_data, 'format': 'yaml'})
        self.assertHttpStatus(response, 302)
        self.assertTrue(DeviceType.objects.filter(model='TEST-2000').exists())

        # Including component templates requires the corresponding add permission
        import_data = (
            "manufacturer: Generic\nmodel: TEST-3000\nslug: test-3000\nu_height: 1\n"
            "console-ports:\n  - name: Console Port 1\n    type: de-9\n"
        )
        response = self.client.post(url, data={'data': import_data, 'format': 'yaml'})
        self.assertHttpStatus(response, 200)
        self.assertContains(response, 'dcim.add_consoleporttemplate')
        self.assertFalse(DeviceType.objects.filter(model='TEST-3000').exists())
        self.assertFalse(ConsolePortTemplate.objects.exists())

    def test_import_port_mappings_without_port_permissions(self):
        """
        Importing port mappings requires permission to add front and rear port templates.
        """
        device_type = DeviceType.objects.first()
        front_port = FrontPortTemplate.objects.create(device_type=device_type, name='Front Port 1', type='8p8c')
        rear_port = RearPortTemplate.objects.create(device_type=device_type, name='Rear Port 1', type='8p8c')
        self.add_permissions(
            'dcim.view_manufacturer', 'dcim.view_devicetype', 'dcim.add_devicetype', 'dcim.change_devicetype'
        )
        url = reverse('dcim:devicetype_bulk_import')
        import_data = (
            f"id: {device_type.pk}\n"
            "port-mappings:\n  - front_port: Front Port 1\n    rear_port: Rear Port 1\n"
        )

        response = self.client.post(url, data={'data': import_data, 'format': 'yaml'})
        self.assertHttpStatus(response, 200)
        self.assertContains(response, 'dcim.add_frontporttemplate')
        self.assertFalse(PortTemplateMapping.objects.exists())

        self.add_permissions('dcim.add_frontporttemplate', 'dcim.add_rearporttemplate')
        response = self.client.post(url, data={'data': import_data, 'format': 'yaml'})
        self.assertHttpStatus(response, 302)
        mapping = PortTemplateMapping.objects.get()
        self.assertEqual(mapping.front_port, front_port)
        self.assertEqual(mapping.rear_port, rear_port)

    def test_import_objects_component_object_permissions(self):
        """
        Object-level constraints on component template permissions are enforced during import.
        """
        Manufacturer.objects.create(name='Generic', slug='generic')
        self.add_permissions('dcim.view_manufacturer', 'dcim.add_devicetype')
        obj_perm = ObjectPermission(name='Test permission', actions=['add'], constraints={'name': 'Console Port 1'})
        obj_perm.save()
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(ConsolePortTemplate))
        url = reverse('dcim:devicetype_bulk_import')

        import_data = (
            "manufacturer: Generic\nmodel: TEST-2000\nslug: test-2000\nu_height: 1\n"
            "console-ports:\n  - name: Console Port 2\n    type: de-9\n"
        )
        response = self.client.post(url, data={'data': import_data, 'format': 'yaml'})
        self.assertHttpStatus(response, 200)
        self.assertContains(response, 'Record 1 console-ports: Operation failed due to object-level permissions')
        self.assertFalse(DeviceType.objects.filter(model='TEST-2000').exists())

        import_data = import_data.replace('Console Port 2', 'Console Port 1')
        response = self.client.post(url, data={'data': import_data, 'format': 'yaml'})
        self.assertHttpStatus(response, 302)
        self.assertEqual(DeviceType.objects.get(model='TEST-2000').consoleporttemplates.count(), 1)

    def test_bulk_yaml_export_query_count_is_constant(self):
        """Query count shouldn't scale with the number of device types or module bays."""
        manufacturer = Manufacturer.objects.create(name='Export Query Manufacturer', slug='export-query-mfr')
        bay_type = ModuleBayType.objects.create(name='Export Query SFP28', slug='export-query-sfp28')

        def make_device_types(count):
            pks = []
            for i in range(count):
                device_type = DeviceType.objects.create(
                    manufacturer=manufacturer,
                    model=f'Export Query DT {count}-{i}',
                    slug=f'export-query-dt-{count}-{i}',
                )
                create_yaml_export_templates(device_type=device_type)
                DeviceBayTemplate.objects.create(device_type=device_type, name='Device Bay')
                for j in range(count):
                    bay = ModuleBayTemplate.objects.create(device_type=device_type, name=f'Bay {j}')
                    bay.module_bay_types.set([bay_type])
                pks.append(device_type.pk)
            return DeviceType.objects.filter(pk__in=pks)

        one_device_type = make_device_types(1)
        five_device_types = make_device_types(5)

        exporter = get_exporter('yaml')
        with CaptureQueriesContext(connection) as one_queries:
            exporter.export(request=None, queryset=one_device_type)

        with CaptureQueriesContext(connection) as five_queries:
            exporter.export(request=None, queryset=five_device_types)

        self.assertEqual(len(one_queries), len(five_queries))

    def test_import_channelized_interfaces(self):
        """
        A channel subinterface template resolves its parent by name within the device type being imported.
        """
        IMPORT_DATA = """
manufacturer: Generic
model: TEST-5000
slug: test-5000
u_height: 1
interfaces:
  - name: et-0/0/0
    type: 40gbase-x-qsfpp
    channels: 4
  - name: et-0/0/0:1
    type: channel
    channel_id: 1
    parent: et-0/0/0
  - name: et-0/0/0:2
    type: channel
    channel_id: 2
    parent: et-0/0/0
"""
        Manufacturer.objects.create(name='Generic', slug='generic')

        # The name lookup runs through get(), so an unscoped queryset would raise MultipleObjectsReturned here
        InterfaceTemplate.objects.create(
            device_type=DeviceType.objects.get(model='Device Type 1'),
            name='et-0/0/0',
            type=InterfaceTypeChoices.TYPE_40GE_QSFP_PLUS,
            channels=4,
        )

        self.add_permissions(
            'dcim.view_manufacturer',
            'dcim.view_devicetype',
            'dcim.add_devicetype',
            'dcim.add_consoleporttemplate',
            'dcim.add_consoleserverporttemplate',
            'dcim.add_powerporttemplate',
            'dcim.add_poweroutlettemplate',
            'dcim.add_coolingintaketemplate',
            'dcim.add_coolingoutflowtemplate',
            'dcim.add_interfacetemplate',
            'dcim.add_frontporttemplate',
            'dcim.add_rearporttemplate',
            'dcim.add_modulebaytemplate',
            'dcim.add_devicebaytemplate',
            'dcim.add_inventoryitemtemplate',
        )

        form_data = {
            'data': IMPORT_DATA,
            'format': 'yaml'
        }
        response = self.client.post(reverse('dcim:devicetype_bulk_import'), data=form_data, follow=True)
        self.assertHttpStatus(response, 200)

        device_type = DeviceType.objects.get(model='TEST-5000')
        self.assertEqual(device_type.interfacetemplates.count(), 3)

        parent = device_type.interfacetemplates.get(name='et-0/0/0')
        self.assertEqual(parent.channels, 4)

        for i in range(1, 3):
            channel = device_type.interfacetemplates.get(name=f'et-0/0/0:{i}')
            self.assertEqual(channel.type, InterfaceTypeChoices.TYPE_CHANNEL)
            self.assertEqual(channel.channel_id, i)
            self.assertEqual(channel.parent, parent)

    def test_import_error_numbering(self):
        # Add all required permissions to the test user
        self.add_permissions(
            'dcim.view_devicetype',
            'dcim.add_devicetype',
            'dcim.view_manufacturer',
            'dcim.add_consoleporttemplate',
            'dcim.add_consoleserverporttemplate',
            'dcim.add_powerporttemplate',
            'dcim.add_poweroutlettemplate',
            'dcim.add_coolingintaketemplate',
            'dcim.add_coolingoutflowtemplate',
            'dcim.add_interfacetemplate',
            'dcim.add_frontporttemplate',
            'dcim.add_rearporttemplate',
            'dcim.add_modulebaytemplate',
            'dcim.add_devicebaytemplate',
            'dcim.add_inventoryitemtemplate',
        )

        import_data = '''
---
manufacturer: Manufacturer 1
model: TEST-2001
slug: test-2001
u_height: 1
module-bays:
  - name: Module Bay 1-1
  - name: Module Bay 1-2
---
- manufacturer: Manufacturer 1
  model: TEST-2002
  slug: test-2002
  u_height: 1
  module-bays:
    - name: Module Bay 2-1
    - name: Module Bay 2-2
    - not_name: Module Bay 2-3
- manufacturer: Manufacturer 1
  model: TEST-2003
  slug: test-2003
  u_height: 1
  module-bays:
    - name: Module Bay 3-1
'''
        form_data = {
            'data': import_data,
            'format': 'yaml'
        }

        response = self.client.post(reverse('dcim:devicetype_bulk_import'), data=form_data, follow=True)
        self.assertHttpStatus(response, 200)
        self.assertContains(response, "Record 2 module-bays[3].name: This field is required.")

    def test_import_nolist(self):
        # Add all required permissions to the test user
        self.add_permissions(
            'dcim.view_devicetype',
            'dcim.add_devicetype',
            'dcim.view_manufacturer',
            'dcim.add_consoleporttemplate',
            'dcim.add_consoleserverporttemplate',
            'dcim.add_powerporttemplate',
            'dcim.add_poweroutlettemplate',
            'dcim.add_coolingintaketemplate',
            'dcim.add_coolingoutflowtemplate',
            'dcim.add_interfacetemplate',
            'dcim.add_frontporttemplate',
            'dcim.add_rearporttemplate',
            'dcim.add_modulebaytemplate',
            'dcim.add_devicebaytemplate',
            'dcim.add_inventoryitemtemplate',
        )

        for value in ('', 'null', '3', '"My console port"', '{name: "My other console port"}'):
            with self.subTest(value=value):
                import_data = f'''
manufacturer: Manufacturer 1
model: TEST-3000
slug: test-3000
u_height: 1
console-ports: {value}
'''
                form_data = {
                    'data': import_data,
                    'format': 'yaml'
                }

                response = self.client.post(reverse('dcim:devicetype_bulk_import'), data=form_data, follow=True)
                self.assertHttpStatus(response, 200)
                self.assertContains(response, "Record 1 console-ports: Must be a list.")

    def test_import_nodict(self):
        # Add all required permissions to the test user
        self.add_permissions(
            'dcim.view_devicetype',
            'dcim.add_devicetype',
            'dcim.view_manufacturer',
            'dcim.add_consoleporttemplate',
            'dcim.add_consoleserverporttemplate',
            'dcim.add_powerporttemplate',
            'dcim.add_poweroutlettemplate',
            'dcim.add_coolingintaketemplate',
            'dcim.add_coolingoutflowtemplate',
            'dcim.add_interfacetemplate',
            'dcim.add_frontporttemplate',
            'dcim.add_rearporttemplate',
            'dcim.add_modulebaytemplate',
            'dcim.add_devicebaytemplate',
            'dcim.add_inventoryitemtemplate',
        )

        for value in ('', 'null', '3', '"My console port"', '["My other console port"]'):
            with self.subTest(value=value):
                import_data = f'''
manufacturer: Manufacturer 1
model: TEST-4000
slug: test-4000
u_height: 1
console-ports:
  - {value}
'''
                form_data = {
                    'data': import_data,
                    'format': 'yaml'
                }

                response = self.client.post(reverse('dcim:devicetype_bulk_import'), data=form_data, follow=True)
                self.assertHttpStatus(response, 200)
                self.assertContains(response, "Record 1 console-ports[1]: Must be a dictionary.")

    @override_settings(STREAMING_EXPORTS=True)
    def test_export_objects(self):
        url = reverse('dcim:devicetype_list')
        self.add_permissions('dcim.view_devicetype')

        # Test YAML export (the default, or requested explicitly)
        for params in ('export', 'export&export_format=yaml'):
            with self.subTest(params=params):
                response = self.client.get(f'{url}?{params}')
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.get('Content-Type'), 'text/yaml')
                data = list(yaml.load_all(response.content, Loader=yaml.SafeLoader))
                self.assertEqual(len(data), 3)
                self.assertEqual(data[0]['manufacturer'], 'Manufacturer 1')
                self.assertEqual(data[0]['model'], 'Device Type 1')

        # Test table-based export (streams row-by-row)
        response = self.client.get(f'{url}?export=table')
        self.assertHttpStatus(response, 200)
        self.assertEqual(response.get('Content-Type'), 'text/csv; charset=utf-8')
        self.assertIsInstance(response, StreamingHttpResponse)
        content = b''.join(response.streaming_content).decode('utf-8')
        rows = list(csv.reader(StringIO(content)))
        self.assertGreater(len(rows), 1)
        self.assertEqual(len(rows) - 1, DeviceType.objects.count())

        # Test CSV export of all data
        response = self.client.get(f'{url}?export&export_format=csv')
        self.assertHttpStatus(response, 200)
        self.assertEqual(response.get('Content-Type'), 'text/csv; charset=utf-8')
        content = b''.join(response.streaming_content).decode('utf-8')
        rows = list(csv.reader(StringIO(content)))
        self.assertEqual(len(rows) - 1, DeviceType.objects.count())


class ModuleTypeTestCase(ViewTestCases.PrimaryObjectViewTestCase):
    model = ModuleType

    SCHEMA = {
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
    }

    @classmethod
    def setUpTestData(cls):

        manufacturers = (
            Manufacturer(name='Manufacturer 1', slug='manufacturer-1'),
            Manufacturer(name='Manufacturer 2', slug='manufacturer-2')
        )
        Manufacturer.objects.bulk_create(manufacturers)

        cls.profile = ModuleTypeProfile.objects.create(name='Module Type Profile 1', schema=cls.SCHEMA)

        module_types = ModuleType.objects.bulk_create([
            ModuleType(
                model='Module Type 1',
                manufacturer=manufacturers[0],
                profile=cls.profile,
                attribute_data={'media': ['copper', 'qsfp28']},
            ),
            ModuleType(model='Module Type 2', manufacturer=manufacturers[0]),
            ModuleType(model='Module Type 3', manufacturer=manufacturers[0]),
        ])

        tags = create_tags('Alpha', 'Bravo', 'Charlie')

        cls.form_data = {
            'manufacturer': manufacturers[1].pk,
            'model': 'Device Type X',
            'part_number': '123ABC',
            'end_of_life': datetime.date(2035, 6, 30),
            'comments': 'Some comments',
            'tags': [t.pk for t in tags],
        }

        cls.bulk_edit_data = {
            'manufacturer': manufacturers[1].pk,
            'part_number': '456DEF',
            'end_of_life': datetime.date(2030, 1, 1),
        }

        cls.csv_data = (
            "manufacturer,model,part_number,end_of_life,comments,profile",
            f"Manufacturer 1,Module Type 4,module-type-4,2035-06-30,,{cls.profile.name}",
        )

        cls.csv_update_data = (
            "id,model",
            f"{module_types[0].id},test model",
        )

    def test_module_type_detail_includes_images(self):
        """
        The module type view should show the front and rear images.
        """
        self.add_permissions('dcim.view_moduletype')
        module_type = self._get_queryset().first()
        module_type.front_image = 'moduletype-images/front.png'
        module_type.rear_image = 'moduletype-images/rear.png'
        module_type.save()

        response = self.client.get(module_type.get_absolute_url())

        self.assertContains(response, f'src="{module_type.front_image.url}"')
        self.assertContains(response, f'src="{module_type.rear_image.url}"')

    def test_bulk_delete_rollback_keeps_images(self):
        """
        A bulk delete which fails on an in-use module type should keep the image files of the others.
        """
        self.add_permissions('dcim.delete_moduletype')
        manufacturer = Manufacturer.objects.get(slug='manufacturer-1')

        with tempfile.TemporaryDirectory() as media_root, override_settings(MEDIA_ROOT=media_root):
            module_type = ModuleType.objects.create(
                manufacturer=manufacturer,
                model='Module Type A',
                front_image=create_test_image('front.png'),
                rear_image=create_test_image('rear.png'),
            )
            in_use_type = ModuleType.objects.create(manufacturer=manufacturer, model='Module Type B')
            device = create_test_device('Device 1')
            module_bay = ModuleBay.objects.create(device=device, name='Module Bay 1')
            Module.objects.create(device=device, module_bay=module_bay, module_type=in_use_type)
            images = (module_type.front_image.name, module_type.rear_image.name)
            storage = module_type.front_image.storage

            # The view deletes in the default ordering, so the type with images goes before the in-use type
            pk_list = [module_type.pk, in_use_type.pk]
            self.assertEqual(list(ModuleType.objects.filter(pk__in=pk_list).values_list('pk', flat=True)), pk_list)
            data = {
                'pk': pk_list,
                'confirm': True,
                '_confirm': True,  # Form button
            }
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(self._get_url('bulk_delete'), data)

            self.assertHttpStatus(response, 302)
            self.assertTrue(ModuleType.objects.filter(pk=module_type.pk).exists())
            for name in images:
                self.assertTrue(storage.exists(name))

    @tag('regression')
    def test_bulk_import_objects_with_permission(self):
        def verify_module_type_profile(scenario_name):
            # TODO: remove extra regression asserts once parent test supports testing all import fields
            module_type = ModuleType.objects.get(part_number='module-type-4')
            self.assertEqual(module_type.profile_id, self.profile.pk)

        # run base test
        super().test_bulk_import_objects_with_permission(post_import_callback=verify_module_type_profile)

    @tag('regression')
    def test_get_object_renders_profile_attribute_lists(self):
        self.add_permissions(
            'dcim.view_moduletype',
            'dcim.view_moduletypeprofile',
        )
        moduletype = ModuleType.objects.first()
        response = self.client.get(moduletype.get_absolute_url())

        self.assertHttpStatus(response, 200)
        self.assertContains(response, 'Media')
        self.assertContains(response, 'copper, qsfp28')

    def test_moduletype_consoleports(self):
        self.add_permissions('dcim.view_moduletype', 'dcim.view_consoleporttemplate')
        moduletype = ModuleType.objects.first()
        console_ports = (
            ConsolePortTemplate(module_type=moduletype, name='Console Port 1'),
            ConsolePortTemplate(module_type=moduletype, name='Console Port 2'),
            ConsolePortTemplate(module_type=moduletype, name='Console Port 3'),
        )
        ConsolePortTemplate.objects.bulk_create(console_ports)

        url = reverse('dcim:moduletype_consoleports', kwargs={'pk': moduletype.pk})
        self.assertHttpStatus(self.client.get(url), 200)

    def test_moduletype_consoleserverports(self):
        self.add_permissions('dcim.view_moduletype', 'dcim.view_consoleserverporttemplate')
        moduletype = ModuleType.objects.first()
        console_server_ports = (
            ConsoleServerPortTemplate(module_type=moduletype, name='Console Server Port 1'),
            ConsoleServerPortTemplate(module_type=moduletype, name='Console Server Port 2'),
            ConsoleServerPortTemplate(module_type=moduletype, name='Console Server Port 3'),
        )
        ConsoleServerPortTemplate.objects.bulk_create(console_server_ports)

        url = reverse('dcim:moduletype_consoleserverports', kwargs={'pk': moduletype.pk})
        self.assertHttpStatus(self.client.get(url), 200)

    def test_moduletype_powerports(self):
        self.add_permissions('dcim.view_moduletype', 'dcim.view_powerporttemplate')
        moduletype = ModuleType.objects.first()
        power_ports = (
            PowerPortTemplate(module_type=moduletype, name='Power Port 1'),
            PowerPortTemplate(module_type=moduletype, name='Power Port 2'),
            PowerPortTemplate(module_type=moduletype, name='Power Port 3'),
        )
        PowerPortTemplate.objects.bulk_create(power_ports)

        url = reverse('dcim:moduletype_powerports', kwargs={'pk': moduletype.pk})
        self.assertHttpStatus(self.client.get(url), 200)

    def test_moduletype_poweroutlets(self):
        self.add_permissions('dcim.view_moduletype', 'dcim.view_poweroutlettemplate')
        moduletype = ModuleType.objects.first()
        power_outlets = (
            PowerOutletTemplate(module_type=moduletype, name='Power Outlet 1'),
            PowerOutletTemplate(module_type=moduletype, name='Power Outlet 2'),
            PowerOutletTemplate(module_type=moduletype, name='Power Outlet 3'),
        )
        PowerOutletTemplate.objects.bulk_create(power_outlets)

        url = reverse('dcim:moduletype_poweroutlets', kwargs={'pk': moduletype.pk})
        self.assertHttpStatus(self.client.get(url), 200)

    def test_moduletype_interfaces(self):
        self.add_permissions('dcim.view_moduletype', 'dcim.view_interfacetemplate')
        moduletype = ModuleType.objects.first()
        interfaces = (
            InterfaceTemplate(module_type=moduletype, name='Interface 1'),
            InterfaceTemplate(module_type=moduletype, name='Interface 2'),
            InterfaceTemplate(module_type=moduletype, name='Interface 3'),
        )
        InterfaceTemplate.objects.bulk_create(interfaces)

        url = reverse('dcim:moduletype_interfaces', kwargs={'pk': moduletype.pk})
        self.assertHttpStatus(self.client.get(url), 200)

    def test_moduletype_rearports(self):
        self.add_permissions('dcim.view_moduletype', 'dcim.view_rearporttemplate')
        moduletype = ModuleType.objects.first()
        rear_ports = (
            RearPortTemplate(module_type=moduletype, name='Rear Port 1'),
            RearPortTemplate(module_type=moduletype, name='Rear Port 2'),
            RearPortTemplate(module_type=moduletype, name='Rear Port 3'),
        )
        RearPortTemplate.objects.bulk_create(rear_ports)

        url = reverse('dcim:moduletype_rearports', kwargs={'pk': moduletype.pk})
        self.assertHttpStatus(self.client.get(url), 200)

    def test_moduletype_frontports(self):
        self.add_permissions(
            'dcim.view_moduletype',
            'dcim.view_frontporttemplate',
            'dcim.view_rearporttemplate',
        )
        moduletype = ModuleType.objects.first()
        rear_ports = (
            RearPortTemplate(module_type=moduletype, name='Rear Port 1'),
            RearPortTemplate(module_type=moduletype, name='Rear Port 2'),
            RearPortTemplate(module_type=moduletype, name='Rear Port 3'),
        )
        RearPortTemplate.objects.bulk_create(rear_ports)
        front_ports = (
            FrontPortTemplate(module_type=moduletype, name='Front Port 1'),
            FrontPortTemplate(module_type=moduletype, name='Front Port 2'),
            FrontPortTemplate(module_type=moduletype, name='Front Port 3'),
        )
        FrontPortTemplate.objects.bulk_create(front_ports)
        PortTemplateMapping.objects.bulk_create([
            PortTemplateMapping(module_type=moduletype, front_port=front_ports[0], rear_port=rear_ports[0]),
            PortTemplateMapping(module_type=moduletype, front_port=front_ports[1], rear_port=rear_ports[1]),
            PortTemplateMapping(module_type=moduletype, front_port=front_ports[2], rear_port=rear_ports[2]),
        ])

        url = reverse('dcim:moduletype_frontports', kwargs={'pk': moduletype.pk})
        self.assertHttpStatus(self.client.get(url), 200)

    def test_import_module_bay_types(self):
        """YAML and JSON imports save global bay types and prefer manufacturer-specific matches for shared names."""
        manufacturer = Manufacturer.objects.first()
        global_type = ModuleBayType.objects.create(name='global-slot', slug='global-slot')
        manufacturer_type = ModuleBayType.objects.create(
            manufacturer=manufacturer, name='manufacturer-slot', slug='manufacturer-slot',
        )
        ModuleBayType.objects.create(name='manufacturer-slot', slug='manufacturer-slot')
        self.add_permissions(
            'dcim.view_manufacturer',
            'dcim.view_modulebaytype',
            'dcim.view_moduletype',
            'dcim.add_moduletype',
            'dcim.add_consoleporttemplate',
            'dcim.add_consoleserverporttemplate',
            'dcim.add_powerporttemplate',
            'dcim.add_poweroutlettemplate',
            'dcim.add_coolingintaketemplate',
            'dcim.add_coolingoutflowtemplate',
            'dcim.add_interfacetemplate',
            'dcim.add_frontporttemplate',
            'dcim.add_rearporttemplate',
            'dcim.add_modulebaytemplate',
        )

        data = {
            'manufacturer': manufacturer.name,
            'model': 'Imported Transceiver',
            'module_bay_types': ['global-slot', 'manufacturer-slot'],
        }
        for format_, serialized in (('yaml', yaml.safe_dump(data)), ('json', json.dumps(data))):
            with self.subTest(format=format_):
                response = self.client.post(reverse('dcim:moduletype_bulk_import'), data={
                    'data': serialized,
                    'format': format_,
                })
                self.assertHttpStatus(response, 302)
                module_type = ModuleType.objects.get(model=data['model'])
                self.assertEqual(set(module_type.module_bay_types.all()), {global_type, manufacturer_type})
                module_type.delete()

    def test_import_update_warns_about_incompatible_installed_modules(self):
        """An import can restrict an existing module type and gives a warning (doesn't remove installed modules)."""
        self.add_permissions(
            'dcim.add_moduletype',
            'dcim.change_moduletype',
            'dcim.view_modulebaytype',
        )
        module_type = ModuleType.objects.get(model='Module Type 2')
        device = create_test_device('Device 1')
        allowed_type = ModuleBayType.objects.create(name='Allowed Slot', slug='allowed-slot')
        other_type = ModuleBayType.objects.create(name='Other Slot', slug='other-slot')
        compatible_bay = ModuleBay.objects.create(device=device, name='Compatible Bay')
        compatible_bay.module_bay_types.add(allowed_type)
        incompatible_bay = ModuleBay.objects.create(device=device, name='Incompatible Bay')
        incompatible_bay.module_bay_types.add(other_type)

        # Install modules with no bay type constraints in bays with differing bay type constraints.
        Module.objects.create(device=device, module_bay=compatible_bay, module_type=module_type)
        installed_module = Module.objects.create(device=device, module_bay=incompatible_bay, module_type=module_type)

        response = self.client.post(reverse('dcim:moduletype_bulk_import'), data={
            'data': yaml.safe_dump({'id': module_type.pk, 'module_bay_types': [allowed_type.name]}),
            'format': 'yaml',
        })

        self.assertHttpStatus(response, 302)
        self.assertEqual(list(module_type.module_bay_types.all()), [allowed_type])
        installed_module.refresh_from_db()
        self.assertEqual(installed_module.module_bay_id, incompatible_bay.pk)
        self.assertEqual(
            [str(message) for message in get_messages(response.wsgi_request) if message.level == WARNING],
            ['1 installed module is incompatible with its module bay due to conflicting bay type constraints.'],
        )

    def test_import_objects(self):
        """
        Custom import test for YAML-based imports (versus CSV)
        """
        self.add_permissions('dcim.view_manufacturer')
        IMPORT_DATA = """
manufacturer: Generic
model: TEST-1000
weight: 10
weight_unit: lb
comments: Test comment
console-ports:
  - name: Console Port 1
    type: de-9
  - name: Console Port 2
    type: de-9
  - name: Console Port 3
    type: de-9
console-server-ports:
  - name: Console Server Port 1
    type: rj-45
  - name: Console Server Port 2
    type: rj-45
  - name: Console Server Port 3
    type: rj-45
power-ports:
  - name: Power Port 1
    type: iec-60320-c14
  - name: Power Port 2
    type: iec-60320-c14
  - name: Power Port 3
    type: iec-60320-c14
power-outlets:
  - name: Power Outlet 1
    type: iec-60320-c13
    power_port: Power Port 1
    feed_leg: A
  - name: Power Outlet 2
    type: iec-60320-c13
    power_port: Power Port 1
    feed_leg: A
  - name: Power Outlet 3
    type: iec-60320-c13
    power_port: Power Port 1
    feed_leg: A
cooling-intakes:
  - name: Cooling Intake 1
    type: uqd
    diameter: 1
    diameter_unit: in
    max_flow: 6
    max_flow_unit: m3ph
  - name: Cooling Intake 2
    type: uqd
  - name: Cooling Intake 3
    type: uqd
cooling-outflows:
  - name: Cooling Outflow 1
    type: uqdb
    cooling_intake: Cooling Intake 1
  - name: Cooling Outflow 2
    type: uqdb
    cooling_intake: Cooling Intake 1
  - name: Cooling Outflow 3
    type: uqdb
interfaces:
  - name: Interface 1
    type: 1000base-t
    mgmt_only: true
  - name: Interface 2
    type: 1000base-t
  - name: Interface 3
    type: 1000base-t
rear-ports:
  - name: Rear Port 1
    type: 8p8c
  - name: Rear Port 2
    type: 8p8c
  - name: Rear Port 3
    type: 8p8c
front-ports:
  - name: Front Port 1
    type: 8p8c
  - name: Front Port 2
    type: 8p8c
  - name: Front Port 3
    type: 8p8c
port-mappings:
  - front_port: Front Port 1
    rear_port: Rear Port 1
  - front_port: Front Port 2
    rear_port: Rear Port 2
  - front_port: Front Port 3
    rear_port: Rear Port 3
module-bays:
  - name: Module Bay 1
    position: 1
    module_bay_types:
      - SFP28
  - name: Module Bay 2
    position: 2
  - name: Module Bay 3
    position: 3
"""

        # Create the manufacturer
        manufacturer = Manufacturer(name='Generic', slug='generic')
        manufacturer.save()
        ModuleBayType.objects.create(name='SFP28', slug='sfp28')

        # Add all required permissions to the test user
        self.add_permissions(
            'dcim.view_moduletype',
            'dcim.add_moduletype',
            'dcim.add_consoleporttemplate',
            'dcim.add_consoleserverporttemplate',
            'dcim.add_powerporttemplate',
            'dcim.add_poweroutlettemplate',
            'dcim.add_coolingintaketemplate',
            'dcim.add_coolingoutflowtemplate',
            'dcim.add_interfacetemplate',
            'dcim.add_frontporttemplate',
            'dcim.add_rearporttemplate',
            'dcim.add_modulebaytemplate',
        )

        form_data = {
            'data': IMPORT_DATA,
            'format': 'yaml'
        }
        response = self.client.post(reverse('dcim:moduletype_bulk_import'), data=form_data, follow=True)
        self.assertHttpStatus(response, 200)

        module_type = ModuleType.objects.get(model='TEST-1000')
        self.assertEqual(module_type.manufacturer.pk, manufacturer.pk)
        self.assertEqual(module_type.weight, 10)
        self.assertEqual(module_type.weight_unit, WeightUnitChoices.UNIT_POUND)
        self.assertEqual(module_type.comments, 'Test comment')

        # Verify all the components were created
        self.assertEqual(module_type.consoleporttemplates.count(), 3)
        cp1 = ConsolePortTemplate.objects.first()
        self.assertEqual(cp1.name, 'Console Port 1')
        self.assertEqual(cp1.type, ConsolePortTypeChoices.TYPE_DE9)

        self.assertEqual(module_type.consoleserverporttemplates.count(), 3)
        csp1 = ConsoleServerPortTemplate.objects.first()
        self.assertEqual(csp1.name, 'Console Server Port 1')
        self.assertEqual(csp1.type, ConsolePortTypeChoices.TYPE_RJ45)

        self.assertEqual(module_type.powerporttemplates.count(), 3)
        pp1 = PowerPortTemplate.objects.first()
        self.assertEqual(pp1.name, 'Power Port 1')
        self.assertEqual(pp1.type, PowerPortTypeChoices.TYPE_IEC_C14)

        self.assertEqual(module_type.poweroutlettemplates.count(), 3)
        po1 = PowerOutletTemplate.objects.first()
        self.assertEqual(po1.name, 'Power Outlet 1')
        self.assertEqual(po1.type, PowerOutletTypeChoices.TYPE_IEC_C13)
        self.assertEqual(po1.power_port, pp1)
        self.assertEqual(po1.feed_leg, PowerOutletFeedLegChoices.FEED_LEG_A)

        self.assertEqual(module_type.coolingintaketemplates.count(), 3)
        ci1 = CoolingIntakeTemplate.objects.first()
        self.assertEqual(ci1.name, 'Cooling Intake 1')
        self.assertEqual(ci1.type, CoolingConnectorTypeChoices.TYPE_UQD)
        self.assertEqual(ci1.diameter, 1)
        self.assertEqual(ci1.diameter_unit, DiameterUnitChoices.UNIT_INCH)
        self.assertEqual(ci1.max_flow, 6)
        self.assertEqual(ci1.max_flow_unit, FlowRateUnitChoices.UNIT_CUBIC_METERS_PER_HOUR)
        # The normalized columns are populated on import
        self.assertEqual(ci1._abs_diameter, Decimal('25.4'))
        self.assertEqual(ci1._abs_max_flow, Decimal('100'))

        self.assertEqual(module_type.coolingoutflowtemplates.count(), 3)
        co1 = CoolingOutflowTemplate.objects.first()
        self.assertEqual(co1.name, 'Cooling Outflow 1')
        self.assertEqual(co1.type, CoolingConnectorTypeChoices.TYPE_UQDB)
        self.assertEqual(co1.cooling_intake, ci1)

        self.assertEqual(module_type.interfacetemplates.count(), 3)
        iface1 = InterfaceTemplate.objects.first()
        self.assertEqual(iface1.name, 'Interface 1')
        self.assertEqual(iface1.type, InterfaceTypeChoices.TYPE_1GE_FIXED)
        self.assertTrue(iface1.mgmt_only)

        self.assertEqual(module_type.rearporttemplates.count(), 3)
        rp1 = RearPortTemplate.objects.first()
        self.assertEqual(rp1.name, 'Rear Port 1')

        self.assertEqual(module_type.frontporttemplates.count(), 3)
        fp1 = FrontPortTemplate.objects.first()
        self.assertEqual(fp1.name, 'Front Port 1')

        self.assertEqual(module_type.port_mappings.count(), 3)
        mapping1 = PortTemplateMapping.objects.first()
        self.assertEqual(mapping1.module_type, module_type)
        self.assertEqual(mapping1.front_port, fp1)
        self.assertEqual(mapping1.rear_port, rp1)

        self.assertEqual(module_type.modulebaytemplates.count(), 3)
        mb1 = ModuleBayTemplate.objects.first()
        self.assertEqual(mb1.name, 'Module Bay 1')
        self.assertEqual(mb1.position, '1')
        self.assertEqual(list(mb1.module_bay_types.values_list('name', flat=True)), ['SFP28'])

    def test_import_objects_without_component_permissions(self):
        """
        Importing a module type requires only add_moduletype unless component templates are included.
        """
        self.add_permissions('dcim.view_manufacturer', 'dcim.add_moduletype')
        url = reverse('dcim:moduletype_bulk_import')

        self.assertHttpStatus(self.client.get(url), 200)

        import_data = "manufacturer: Manufacturer 1\nmodel: TEST-2000\n"
        response = self.client.post(url, data={'data': import_data, 'format': 'yaml'})
        self.assertHttpStatus(response, 302)
        self.assertTrue(ModuleType.objects.filter(model='TEST-2000').exists())

        # Including component templates requires the corresponding add permission
        import_data = (
            "manufacturer: Manufacturer 1\nmodel: TEST-3000\n"
            "interfaces:\n  - name: Interface 1\n    type: 1000base-t\n"
        )
        response = self.client.post(url, data={'data': import_data, 'format': 'yaml'})
        self.assertHttpStatus(response, 200)
        self.assertContains(response, 'dcim.add_interfacetemplate')
        self.assertFalse(ModuleType.objects.filter(model='TEST-3000').exists())
        self.assertFalse(InterfaceTemplate.objects.exists())

    def test_import_channelized_interfaces(self):
        """
        A channel subinterface template resolves its parent by name within the module type being imported.
        """
        IMPORT_DATA = """
manufacturer: Generic
model: TEST-2000
interfaces:
  - name: xe-0/0/0
    type: 40gbase-x-qsfpp
    channels: 4
  - name: xe-0/0/0:1
    type: channel
    channel_id: 1
    parent: xe-0/0/0
  - name: xe-0/0/0:2
    type: channel
    channel_id: 2
    parent: xe-0/0/0
  - name: xe-0/0/0:3
    type: channel
    channel_id: 3
    parent: xe-0/0/0
  - name: xe-0/0/0:4
    type: channel
    channel_id: 4
    parent: xe-0/0/0
"""
        Manufacturer.objects.create(name='Generic', slug='generic')

        # The name lookup runs through get(), so an unscoped queryset would raise MultipleObjectsReturned here
        InterfaceTemplate.objects.create(
            module_type=ModuleType.objects.get(model='Module Type 1'),
            name='xe-0/0/0',
            type=InterfaceTypeChoices.TYPE_40GE_QSFP_PLUS,
            channels=4,
        )

        self.add_permissions(
            'dcim.view_manufacturer',
            'dcim.view_moduletype',
            'dcim.add_moduletype',
            'dcim.add_consoleporttemplate',
            'dcim.add_consoleserverporttemplate',
            'dcim.add_powerporttemplate',
            'dcim.add_poweroutlettemplate',
            'dcim.add_coolingintaketemplate',
            'dcim.add_coolingoutflowtemplate',
            'dcim.add_interfacetemplate',
            'dcim.add_frontporttemplate',
            'dcim.add_rearporttemplate',
            'dcim.add_modulebaytemplate',
        )

        form_data = {
            'data': IMPORT_DATA,
            'format': 'yaml'
        }
        response = self.client.post(reverse('dcim:moduletype_bulk_import'), data=form_data, follow=True)
        self.assertHttpStatus(response, 200)

        module_type = ModuleType.objects.get(model='TEST-2000')
        self.assertEqual(module_type.interfacetemplates.count(), 5)

        parent = module_type.interfacetemplates.get(name='xe-0/0/0')
        self.assertEqual(parent.type, InterfaceTypeChoices.TYPE_40GE_QSFP_PLUS)
        self.assertEqual(parent.channels, 4)
        self.assertIsNone(parent.channel_id)

        for i in range(1, 5):
            channel = module_type.interfacetemplates.get(name=f'xe-0/0/0:{i}')
            self.assertEqual(channel.type, InterfaceTypeChoices.TYPE_CHANNEL)
            self.assertEqual(channel.channel_id, i)
            self.assertIsNone(channel.channels)
            self.assertEqual(channel.parent, parent)

    def test_import_channel_before_parent(self):
        """
        A channel subinterface listed ahead of its parent reports a form error rather than a server error.
        """
        IMPORT_DATA = """
manufacturer: Generic
model: TEST-2001
interfaces:
  - name: xe-0/0/0:1
    type: channel
    channel_id: 1
    parent: xe-0/0/0
  - name: xe-0/0/0
    type: 40gbase-x-qsfpp
    channels: 4
"""
        Manufacturer.objects.create(name='Generic', slug='generic')

        self.add_permissions(
            'dcim.view_manufacturer',
            'dcim.view_moduletype',
            'dcim.add_moduletype',
            'dcim.add_consoleporttemplate',
            'dcim.add_consoleserverporttemplate',
            'dcim.add_powerporttemplate',
            'dcim.add_poweroutlettemplate',
            'dcim.add_coolingintaketemplate',
            'dcim.add_coolingoutflowtemplate',
            'dcim.add_interfacetemplate',
            'dcim.add_frontporttemplate',
            'dcim.add_rearporttemplate',
            'dcim.add_modulebaytemplate',
        )

        form_data = {
            'data': IMPORT_DATA,
            'format': 'yaml'
        }
        response = self.client.post(reverse('dcim:moduletype_bulk_import'), data=form_data, follow=True)
        self.assertHttpStatus(response, 200)
        self.assertContains(
            response,
            'Record 1 interfaces[1].parent: Select a valid choice. That choice is not one of the available choices.'
        )
        self.assertContains(
            response,
            'Record 1 interfaces[1].parent: A channel subinterface must be assigned to a parent interface.'
        )
        self.assertFalse(ModuleType.objects.filter(model='TEST-2001').exists())

    def test_import_exported_channelized_module_type(self):
        """
        YAML produced by ModuleType.to_yaml() for a channelized module type can be imported again.
        """
        manufacturer = Manufacturer.objects.create(name='Generic', slug='generic')
        module_type = ModuleType.objects.create(manufacturer=manufacturer, model='TEST-3000')
        parent = InterfaceTemplate.objects.create(
            module_type=module_type,
            name='xe-0/0/0',
            type=InterfaceTypeChoices.TYPE_40GE_QSFP_PLUS,
            channels=4,
        )
        for i in range(1, 5):
            InterfaceTemplate.objects.create(
                module_type=module_type,
                name=f'xe-0/0/0:{i}',
                type=InterfaceTypeChoices.TYPE_CHANNEL,
                parent=parent,
                channel_id=i,
            )

        # The importer saves each entry in list order, so the export must place a parent ahead of its channels
        exported = yaml.safe_load(module_type.to_yaml())
        self.assertEqual(
            [interface['name'] for interface in exported['interfaces']],
            ['xe-0/0/0', 'xe-0/0/0:1', 'xe-0/0/0:2', 'xe-0/0/0:3', 'xe-0/0/0:4'],
        )

        # Re-import under a different model so it does not collide with the source
        exported['model'] = 'TEST-3001'

        self.add_permissions(
            'dcim.view_manufacturer',
            'dcim.view_moduletype',
            'dcim.add_moduletype',
            'dcim.add_consoleporttemplate',
            'dcim.add_consoleserverporttemplate',
            'dcim.add_powerporttemplate',
            'dcim.add_poweroutlettemplate',
            'dcim.add_coolingintaketemplate',
            'dcim.add_coolingoutflowtemplate',
            'dcim.add_interfacetemplate',
            'dcim.add_frontporttemplate',
            'dcim.add_rearporttemplate',
            'dcim.add_modulebaytemplate',
        )

        form_data = {
            'data': yaml.dump(exported),
            'format': 'yaml'
        }
        response = self.client.post(reverse('dcim:moduletype_bulk_import'), data=form_data, follow=True)
        self.assertHttpStatus(response, 200)

        imported = ModuleType.objects.get(model='TEST-3001')
        self.assertEqual(imported.interfacetemplates.count(), 5)

        imported_parent = imported.interfacetemplates.get(name='xe-0/0/0')
        self.assertEqual(imported_parent.channels, 4)
        for i in range(1, 5):
            channel = imported.interfacetemplates.get(name=f'xe-0/0/0:{i}')
            self.assertEqual(channel.channel_id, i)
            self.assertEqual(channel.parent, imported_parent)

    def test_bulk_yaml_export_query_count_is_constant(self):
        """Query count shouldn't scale with the number of module types."""
        manufacturer = Manufacturer.objects.create(name='Export Query MT Manufacturer', slug='export-query-mt-mfr')
        bay_type = ModuleBayType.objects.create(name='Export Query MT SFP28', slug='export-query-mt-sfp28')

        def make_module_types(count):
            pks = []
            for i in range(count):
                module_type = ModuleType.objects.create(manufacturer=manufacturer, model=f'Export Query MT {count}-{i}')
                module_type.module_bay_types.set([bay_type])
                create_yaml_export_templates(module_type=module_type)
                pks.append(module_type.pk)
            return ModuleType.objects.filter(pk__in=pks)

        one_module_type = make_module_types(1)
        five_module_types = make_module_types(5)

        exporter = get_exporter('yaml')
        with CaptureQueriesContext(connection) as one_queries:
            exporter.export(request=None, queryset=one_module_type)

        with CaptureQueriesContext(connection) as five_queries:
            exporter.export(request=None, queryset=five_module_types)

        self.assertEqual(len(one_queries), len(five_queries))

    @override_settings(STREAMING_EXPORTS=True)
    def test_export_objects(self):
        url = reverse('dcim:moduletype_list')
        self.add_permissions('dcim.view_moduletype')

        # Test YAML export (the default, or requested explicitly)
        for params in ('export', 'export&export_format=yaml'):
            with self.subTest(params=params):
                response = self.client.get(f'{url}?{params}')
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.get('Content-Type'), 'text/yaml')
                data = list(yaml.load_all(response.content, Loader=yaml.SafeLoader))
                self.assertEqual(len(data), 3)
                self.assertEqual(data[0]['manufacturer'], 'Manufacturer 1')
                self.assertEqual(data[0]['model'], 'Module Type 1')

        # Test table-based export (streams row-by-row)
        response = self.client.get(f'{url}?export=table')
        self.assertHttpStatus(response, 200)
        self.assertEqual(response.get('Content-Type'), 'text/csv; charset=utf-8')
        self.assertIsInstance(response, StreamingHttpResponse)
        content = b''.join(response.streaming_content).decode('utf-8')
        rows = list(csv.reader(StringIO(content)))
        self.assertGreater(len(rows), 1)
        self.assertEqual(len(rows) - 1, ModuleType.objects.count())

        # Test CSV export of all data
        response = self.client.get(f'{url}?export&export_format=csv')
        self.assertHttpStatus(response, 200)
        self.assertEqual(response.get('Content-Type'), 'text/csv; charset=utf-8')
        content = b''.join(response.streaming_content).decode('utf-8')
        rows = list(csv.reader(StringIO(content)))
        self.assertEqual(len(rows) - 1, ModuleType.objects.count())

    @tag('regression')  # Issue #22961
    def test_bulk_edit_module_bay_types(self):
        """
        Bulk edit adds and removes bay types per object, leaving each object's other assignments intact.
        """
        self.add_permissions(
            'dcim.view_moduletype',
            'dcim.change_moduletype',
            'dcim.view_modulebaytype',
        )

        kept_types = (
            ModuleBayType.objects.create(name='Kept Type 1', slug='kept-type-1'),
            ModuleBayType.objects.create(name='Kept Type 2', slug='kept-type-2'),
        )
        removed_type = ModuleBayType.objects.create(name='Removed Type', slug='removed-type')
        added_type = ModuleBayType.objects.create(name='Added Type', slug='added-type')

        # Differing starting sets prove a per-object delta rather than a wholesale replacement
        module_types = list(
            ModuleType.objects.filter(model__in=('Module Type 2', 'Module Type 3')).order_by('pk')
        )
        for module_type, kept_type in zip(module_types, kept_types):
            module_type.module_bay_types.set((kept_type, removed_type))

        pk_list = [module_type.pk for module_type in module_types]

        response = self.client.post(self._get_url('bulk_edit'), post_data({
            'pk': pk_list,
            'add_module_bay_types': [added_type.pk],
            'remove_module_bay_types': [removed_type.pk],
            '_apply': True,
        }))
        self.assertHttpStatus(response, 302)

        for module_type, kept_type in zip(module_types, kept_types):
            self.assertEqual(
                set(module_type.module_bay_types.values_list('pk', flat=True)),
                {kept_type.pk, added_type.pk},
            )


class ModuleTypeProfileTestCase(ViewTestCases.OrganizationalObjectViewTestCase):
    model = ModuleTypeProfile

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

        tags = create_tags('Alpha', 'Bravo', 'Charlie')

        cls.form_data = {
            'name': 'Module Type Profile X',
            'description': 'A new profile',
            'schema': json.dumps(cls.SCHEMAS[0]),
            'tags': [t.pk for t in tags],
        }

        cls.csv_data = (
            "name,schema",
            f"Module Type Profile 4,{json.dumps(cls.SCHEMAS[0])}",
            f"Module Type Profile 5,{json.dumps(cls.SCHEMAS[1])}",
            f"Module Type Profile 6,{json.dumps(cls.SCHEMAS[2])}",
        )

        cls.csv_update_data = (
            "id,description",
            f"{module_type_profiles[0].pk},New description",
            f"{module_type_profiles[1].pk},New description",
            f"{module_type_profiles[2].pk},New description",
        )

        cls.bulk_edit_data = {
            'description': 'New description',
        }


class ModuleBayTypeTestCase(ViewTestCases.PrimaryObjectViewTestCase):
    model = ModuleBayType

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

        tags = create_tags('Alpha', 'Bravo', 'Charlie')

        cls.form_data = {
            'manufacturer': manufacturers[1].pk,
            'name': 'Module Bay Type X',
            'slug': 'module-bay-type-x',
            'color': 'aa1409',
            'tags': [t.pk for t in tags],
        }

        cls.csv_data = (
            "name,slug,manufacturer",
            "Module Bay Type 4,module-bay-type-4,Manufacturer 1",
            "Module Bay Type 5,module-bay-type-5,Manufacturer 1",
            "Module Bay Type 6,module-bay-type-6,Manufacturer 1",
        )

        cls.csv_update_data = (
            "id,description",
            f"{module_bay_types[0].pk},New description",
            f"{module_bay_types[1].pk},New description",
            f"{module_bay_types[2].pk},New description",
        )

        cls.bulk_edit_data = {
            'manufacturer': manufacturers[1].pk,
            'description': 'New description',
        }


#
# DeviceType components
#

class ConsolePortTemplateTestCase(ViewTestCases.DeviceComponentTemplateViewTestCase):
    model = ConsolePortTemplate
    bulk_create_permissions = ('dcim.view_devicetype',)
    validation_excluded_fields = ('name', 'label')

    @classmethod
    def setUpTestData(cls):
        manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1')
        devicetype = DeviceType.objects.create(manufacturer=manufacturer, model='Device Type 1', slug='device-type-1')

        ConsolePortTemplate.objects.bulk_create((
            ConsolePortTemplate(device_type=devicetype, name='Console Port Template 1'),
            ConsolePortTemplate(device_type=devicetype, name='Console Port Template 2'),
            ConsolePortTemplate(device_type=devicetype, name='Console Port Template 3'),
        ))

        cls.form_data = {
            'device_type': devicetype.pk,
            'name': 'Console Port Template X',
            'type': ConsolePortTypeChoices.TYPE_RJ45,
        }

        cls.bulk_create_data = {
            'device_type': devicetype.pk,
            'name': 'Console Port Template [4-6]',
            'type': ConsolePortTypeChoices.TYPE_RJ45,
        }

        cls.bulk_edit_data = {
            'type': ConsolePortTypeChoices.TYPE_RJ45,
            'description': 'Foo bar',
        }


class ConsoleServerPortTemplateTestCase(ViewTestCases.DeviceComponentTemplateViewTestCase):
    model = ConsoleServerPortTemplate
    bulk_create_permissions = ('dcim.view_devicetype',)
    validation_excluded_fields = ('name', 'label')

    @classmethod
    def setUpTestData(cls):
        manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1')
        devicetype = DeviceType.objects.create(manufacturer=manufacturer, model='Device Type 1', slug='device-type-1')

        ConsoleServerPortTemplate.objects.bulk_create((
            ConsoleServerPortTemplate(device_type=devicetype, name='Console Server Port Template 1'),
            ConsoleServerPortTemplate(device_type=devicetype, name='Console Server Port Template 2'),
            ConsoleServerPortTemplate(device_type=devicetype, name='Console Server Port Template 3'),
        ))

        cls.form_data = {
            'device_type': devicetype.pk,
            'name': 'Console Server Port Template X',
            'type': ConsolePortTypeChoices.TYPE_RJ45,
        }

        cls.bulk_create_data = {
            'device_type': devicetype.pk,
            'name': 'Console Server Port Template [4-6]',
            'type': ConsolePortTypeChoices.TYPE_RJ45,
        }

        cls.bulk_edit_data = {
            'type': ConsolePortTypeChoices.TYPE_RJ45,
        }


class PowerPortTemplateTestCase(ViewTestCases.DeviceComponentTemplateViewTestCase):
    model = PowerPortTemplate
    bulk_create_permissions = ('dcim.view_devicetype',)
    validation_excluded_fields = ('name', 'label')

    @classmethod
    def setUpTestData(cls):
        manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1')
        devicetype = DeviceType.objects.create(manufacturer=manufacturer, model='Device Type 1', slug='device-type-1')

        PowerPortTemplate.objects.bulk_create((
            PowerPortTemplate(device_type=devicetype, name='Power Port Template 1'),
            PowerPortTemplate(device_type=devicetype, name='Power Port Template 2'),
            PowerPortTemplate(device_type=devicetype, name='Power Port Template 3'),
        ))

        cls.form_data = {
            'device_type': devicetype.pk,
            'name': 'Power Port Template X',
            'type': PowerPortTypeChoices.TYPE_IEC_C14,
            'maximum_draw': 100,
            'allocated_draw': 50,
        }

        cls.bulk_create_data = {
            'device_type': devicetype.pk,
            'name': 'Power Port Template [4-6]',
            'type': PowerPortTypeChoices.TYPE_IEC_C14,
            'maximum_draw': 100,
            'allocated_draw': 50,
        }

        cls.bulk_edit_data = {
            'type': PowerPortTypeChoices.TYPE_IEC_C14,
            'maximum_draw': 100,
            'allocated_draw': 50,
        }


class PowerOutletTemplateTestCase(ViewTestCases.DeviceComponentTemplateViewTestCase):
    model = PowerOutletTemplate
    bulk_create_permissions = ('dcim.view_devicetype', 'dcim.view_powerporttemplate')
    validation_excluded_fields = ('name', 'label')

    @classmethod
    def setUpTestData(cls):
        manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1')
        devicetype = DeviceType.objects.create(manufacturer=manufacturer, model='Device Type 1', slug='device-type-1')

        PowerOutletTemplate.objects.bulk_create((
            PowerOutletTemplate(device_type=devicetype, name='Power Outlet Template 1'),
            PowerOutletTemplate(device_type=devicetype, name='Power Outlet Template 2'),
            PowerOutletTemplate(device_type=devicetype, name='Power Outlet Template 3'),
        ))

        powerports = (
            PowerPortTemplate(device_type=devicetype, name='Power Port Template 1'),
        )
        PowerPortTemplate.objects.bulk_create(powerports)

        cls.form_data = {
            'device_type': devicetype.pk,
            'name': 'Power Outlet Template X',
            'type': PowerOutletTypeChoices.TYPE_IEC_C13,
            'power_port': powerports[0].pk,
            'feed_leg': PowerOutletFeedLegChoices.FEED_LEG_B,
        }

        cls.bulk_create_data = {
            'device_type': devicetype.pk,
            'name': 'Power Outlet Template [4-6]',
            'type': PowerOutletTypeChoices.TYPE_IEC_C13,
            'power_port': powerports[0].pk,
            'feed_leg': PowerOutletFeedLegChoices.FEED_LEG_B,
        }

        cls.bulk_edit_data = {
            'type': PowerOutletTypeChoices.TYPE_IEC_C13,
            'feed_leg': PowerOutletFeedLegChoices.FEED_LEG_B,
        }


class InterfaceTemplateTestCase(ViewTestCases.DeviceComponentTemplateViewTestCase):
    model = InterfaceTemplate
    bulk_create_permissions = ('dcim.view_devicetype',)
    validation_excluded_fields = ('name', 'label')

    @classmethod
    def setUpTestData(cls):
        manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1')
        devicetype = DeviceType.objects.create(manufacturer=manufacturer, model='Device Type 1', slug='device-type-1')

        InterfaceTemplate.objects.bulk_create((
            InterfaceTemplate(device_type=devicetype, name='Interface Template 1'),
            InterfaceTemplate(device_type=devicetype, name='Interface Template 2'),
            InterfaceTemplate(device_type=devicetype, name='Interface Template 3'),
        ))

        cls.form_data = {
            'device_type': devicetype.pk,
            'name': 'Interface Template X',
            'type': InterfaceTypeChoices.TYPE_1GE_GBIC,
            'mgmt_only': True,
        }

        cls.bulk_create_data = {
            'device_type': devicetype.pk,
            'name': 'Interface Template [4-6]',
            # Test that a label can be applied to each generated interface templates
            'label': 'Interface Template Label [3-5]',
            'type': InterfaceTypeChoices.TYPE_1GE_GBIC,
            'mgmt_only': True,
        }

        cls.bulk_edit_data = {
            'type': InterfaceTypeChoices.TYPE_1GE_GBIC,
            'mgmt_only': True,
        }

    def test_addanother_preserves_saved_parent(self):
        """The Add Another redirect names the saved module type, not the device type the form was opened with."""
        device_type = DeviceType.objects.get(pk=self.form_data['device_type'])
        module_type = ModuleType.objects.create(manufacturer=device_type.manufacturer, model='Module Type 1')
        return_url = reverse('dcim:moduletype_interfaces', kwargs={'pk': module_type.pk})

        self.add_permissions('dcim.add_interfacetemplate', 'dcim.view_moduletype')

        response = self.client.post(
            f"{self._get_url('add')}?device_type={device_type.pk}&return_url={return_url}",
            post_data({
                'module_type': module_type.pk,
                'name': 'Interface Template [7-8]',
                'type': InterfaceTypeChoices.TYPE_1GE_GBIC,
                '_addanother': True,
            })
        )
        self.assertHttpStatus(response, 302)
        self.assertEqual(InterfaceTemplate.objects.filter(module_type=module_type).count(), 2)

        params = QueryDict(response['Location'].partition('?')[2])
        self.assertEqual(params.get('module_type'), str(module_type.pk))
        self.assertIsNone(params.get('device_type'))
        self.assertEqual(params.get('return_url'), return_url)


class FrontPortTemplateTestCase(ViewTestCases.DeviceComponentTemplateViewTestCase):
    model = FrontPortTemplate
    bulk_create_permissions = ('dcim.view_devicetype', 'dcim.view_rearporttemplate')
    validation_excluded_fields = ('name', 'label', 'rear_port')

    @classmethod
    def setUpTestData(cls):
        manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1')
        devicetype = DeviceType.objects.create(manufacturer=manufacturer, model='Device Type 1', slug='device-type-1')

        rear_ports = (
            RearPortTemplate(device_type=devicetype, name='Rear Port Template 1'),
            RearPortTemplate(device_type=devicetype, name='Rear Port Template 2'),
            RearPortTemplate(device_type=devicetype, name='Rear Port Template 3'),
            RearPortTemplate(device_type=devicetype, name='Rear Port Template 4'),
            RearPortTemplate(device_type=devicetype, name='Rear Port Template 5'),
            RearPortTemplate(device_type=devicetype, name='Rear Port Template 6'),
        )
        RearPortTemplate.objects.bulk_create(rear_ports)
        front_ports = (
            FrontPortTemplate(device_type=devicetype, name='Front Port Template 1'),
            FrontPortTemplate(device_type=devicetype, name='Front Port Template 2'),
            FrontPortTemplate(device_type=devicetype, name='Front Port Template 3'),
        )
        FrontPortTemplate.objects.bulk_create(front_ports)
        PortTemplateMapping.objects.bulk_create([
            PortTemplateMapping(device_type=devicetype, front_port=front_ports[0], rear_port=rear_ports[0]),
            PortTemplateMapping(device_type=devicetype, front_port=front_ports[1], rear_port=rear_ports[1]),
            PortTemplateMapping(device_type=devicetype, front_port=front_ports[2], rear_port=rear_ports[2]),
        ])

        cls.form_data = {
            'device_type': devicetype.pk,
            'name': 'Front Port X',
            'type': PortTypeChoices.TYPE_8P8C,
            'positions': 1,
            'rear_ports': [f'{rear_ports[3].pk}:1'],
        }

        cls.bulk_create_data = {
            'device_type': devicetype.pk,
            'name': 'Front Port [4-6]',
            'type': PortTypeChoices.TYPE_8P8C,
            'positions': 1,
            'rear_ports': [f'{rp.pk}:1' for rp in rear_ports[3:6]],
        }

        cls.bulk_edit_data = {
            'type': PortTypeChoices.TYPE_8P8C,
        }


class RearPortTemplateTestCase(ViewTestCases.DeviceComponentTemplateViewTestCase):
    model = RearPortTemplate
    bulk_create_permissions = ('dcim.view_devicetype',)
    validation_excluded_fields = ('name', 'label')

    @classmethod
    def setUpTestData(cls):
        manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1')
        devicetype = DeviceType.objects.create(manufacturer=manufacturer, model='Device Type 1', slug='device-type-1')

        RearPortTemplate.objects.bulk_create((
            RearPortTemplate(device_type=devicetype, name='Rear Port Template 1'),
            RearPortTemplate(device_type=devicetype, name='Rear Port Template 2'),
            RearPortTemplate(device_type=devicetype, name='Rear Port Template 3'),
        ))

        cls.form_data = {
            'device_type': devicetype.pk,
            'name': 'Rear Port Template X',
            'type': PortTypeChoices.TYPE_8P8C,
            'positions': 2,
        }

        cls.bulk_create_data = {
            'device_type': devicetype.pk,
            'name': 'Rear Port Template [4-6]',
            'type': PortTypeChoices.TYPE_8P8C,
            'positions': 2,
        }

        cls.bulk_edit_data = {
            'type': PortTypeChoices.TYPE_8P8C,
        }


class ModuleBayTemplateTestCase(ViewTestCases.DeviceComponentTemplateViewTestCase):
    model = ModuleBayTemplate
    bulk_create_permissions = ('dcim.view_devicetype',)
    validation_excluded_fields = ('name', 'label')

    @classmethod
    def setUpTestData(cls):
        manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1')
        devicetype = DeviceType.objects.create(manufacturer=manufacturer, model='Device Type 1', slug='device-type-1')

        ModuleBayTemplate.objects.bulk_create((
            ModuleBayTemplate(device_type=devicetype, name='Module Bay Template 1'),
            ModuleBayTemplate(device_type=devicetype, name='Module Bay Template 2'),
            ModuleBayTemplate(device_type=devicetype, name='Module Bay Template 3'),
        ))

        cls.form_data = {
            'device_type': devicetype.pk,
            'name': 'Module Bay Template X',
        }

        cls.bulk_create_data = {
            'device_type': devicetype.pk,
            'name': 'Module Bay Template [4-6]',
        }

        cls.bulk_edit_data = {
            'description': 'Foo bar',
            'position': 'A1',
        }

    @tag('regression')  # Issue #22961
    def test_bulk_edit_module_bay_types(self):
        """
        Bulk edit adds and removes bay types per object, leaving each object's other assignments intact.
        """
        self.add_permissions(
            'dcim.view_modulebaytemplate',
            'dcim.change_modulebaytemplate',
            'dcim.view_modulebaytype',
        )

        kept_types = (
            ModuleBayType.objects.create(name='Kept Type 1', slug='kept-type-1'),
            ModuleBayType.objects.create(name='Kept Type 2', slug='kept-type-2'),
        )
        removed_type = ModuleBayType.objects.create(name='Removed Type', slug='removed-type')
        added_type = ModuleBayType.objects.create(name='Added Type', slug='added-type')

        # Differing starting sets prove a per-object delta rather than a wholesale replacement
        module_bay_templates = list(ModuleBayTemplate.objects.order_by('pk')[:2])
        for module_bay_template, kept_type in zip(module_bay_templates, kept_types):
            module_bay_template.module_bay_types.set((kept_type, removed_type))

        pk_list = [module_bay_template.pk for module_bay_template in module_bay_templates]

        # The reported symptom: both controls must appear on the bulk-edit form
        response = self.client.post(self._get_url('bulk_edit'), {'pk': pk_list})
        self.assertHttpStatus(response, 200)
        self.assertContains(response, 'Add bay types')
        self.assertContains(response, 'Remove bay types')

        # Declaring fieldsets switches the template to its grouped branch, which must keep
        # annotating the nullable fields
        self.assertContains(response, 'id="nullify_id_label"')
        self.assertContains(response, 'id="nullify_id_description"')

        response = self.client.post(self._get_url('bulk_edit'), post_data({
            'pk': pk_list,
            'add_module_bay_types': [added_type.pk],
            'remove_module_bay_types': [removed_type.pk],
            '_apply': True,
        }))
        self.assertHttpStatus(response, 302)

        for module_bay_template, kept_type in zip(module_bay_templates, kept_types):
            self.assertEqual(
                set(module_bay_template.module_bay_types.values_list('pk', flat=True)),
                {kept_type.pk, added_type.pk},
            )


class DeviceBayTemplateTestCase(ViewTestCases.DeviceComponentTemplateViewTestCase):
    model = DeviceBayTemplate
    bulk_create_permissions = ('dcim.view_devicetype',)
    validation_excluded_fields = ('name', 'label')

    @classmethod
    def setUpTestData(cls):
        manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1')
        devicetype = DeviceType.objects.create(
            manufacturer=manufacturer,
            model='Device Type 1',
            slug='device-type-1',
            subdevice_role=SubdeviceRoleChoices.ROLE_PARENT
        )

        DeviceBayTemplate.objects.bulk_create((
            DeviceBayTemplate(device_type=devicetype, name='Device Bay Template 1'),
            DeviceBayTemplate(device_type=devicetype, name='Device Bay Template 2'),
            DeviceBayTemplate(device_type=devicetype, name='Device Bay Template 3'),
        ))

        cls.form_data = {
            'device_type': devicetype.pk,
            'name': 'Device Bay Template X',
        }

        cls.bulk_create_data = {
            'device_type': devicetype.pk,
            'name': 'Device Bay Template [4-6]',
        }

        cls.bulk_edit_data = {
            'description': 'Foo bar',
        }


class InventoryItemTemplateTestCase(ViewTestCases.DeviceComponentTemplateViewTestCase):
    model = InventoryItemTemplate
    bulk_create_permissions = ('dcim.view_devicetype', 'dcim.view_manufacturer')
    validation_excluded_fields = ('name', 'label')

    @classmethod
    def setUpTestData(cls):
        manufacturers = (
            Manufacturer(name='Manufacturer 1', slug='manufacturer-1'),
            Manufacturer(name='Manufacturer 2', slug='manufacturer-2'),
        )
        Manufacturer.objects.bulk_create(manufacturers)
        devicetype = DeviceType.objects.create(
            manufacturer=manufacturers[0], model='Device Type 1', slug='device-type-1'
        )

        inventory_item_templates = (
            InventoryItemTemplate(
                device_type=devicetype, name='Inventory Item Template 1', manufacturer=manufacturers[0]
            ),
            InventoryItemTemplate(
                device_type=devicetype, name='Inventory Item Template 2', manufacturer=manufacturers[0]
            ),
            InventoryItemTemplate(
                device_type=devicetype, name='Inventory Item Template 3', manufacturer=manufacturers[0]
            ),
        )
        for item in inventory_item_templates:
            item.save()

        cls.form_data = {
            'device_type': devicetype.pk,
            'name': 'Inventory Item Template X',
            'manufacturer': manufacturers[1].pk,
        }

        cls.bulk_create_data = {
            'device_type': devicetype.pk,
            'name': 'Inventory Item Template [4-6]',
            'manufacturer': manufacturers[1].pk,
        }

        cls.bulk_edit_data = {
            'description': 'Foo bar',
            'part_id': 'PN-1',
        }


class DeviceRoleTestCase(ViewTestCases.OrganizationalObjectViewTestCase):
    model = DeviceRole

    @classmethod
    def setUpTestData(cls):

        roles = [
            DeviceRole(name='Device Role 1', slug='device-role-1'),
            DeviceRole(name='Device Role 2', slug='device-role-2'),
            DeviceRole(name='Device Role 3', slug='device-role-3'),
            DeviceRole(name='Device Role 4', slug='device-role-4'),
        ]
        for role in roles:
            role.save()

        roles.append(DeviceRole.objects.create(name='Device Role 5', slug='device-role-5', parent=roles[3]))
        tags = create_tags('Alpha', 'Bravo', 'Charlie')

        cls.form_data = {
            'name': 'Device Role X',
            'slug': 'device-role-x',
            'color': 'c0c0c0',
            'vm_role': False,
            'description': 'New device role',
            'tags': [t.pk for t in tags],
        }

        cls.csv_data = (
            "name,slug,color",
            "Device Role 6,device-role-6,ff0000",
            "Device Role 7,device-role-7,00ff00",
            "Device Role 8,device-role-8,0000ff",
        )

        cls.csv_update_data = (
            "id,name,description",
            f"{roles[0].pk},Device Role 7,New description7",
            f"{roles[1].pk},Device Role 8,New description8",
            f"{roles[2].pk},Device Role 9,New description9",
            f"{roles[4].pk},Device Role 10,New description10",
        )

        cls.bulk_edit_data = {
            'color': '00ff00',
            'description': 'New description',
        }


class PlatformTestCase(ViewTestCases.OrganizationalObjectViewTestCase):
    model = Platform

    @classmethod
    def setUpTestData(cls):

        manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1')

        platforms = (
            Platform(name='Platform 1', slug='platform-1', manufacturer=manufacturer),
            Platform(name='Platform 2', slug='platform-2', manufacturer=manufacturer),
            Platform(name='Platform 3', slug='platform-3', manufacturer=manufacturer),
        )
        for platform in platforms:
            platform.save()

        tags = create_tags('Alpha', 'Bravo', 'Charlie')

        cls.form_data = {
            'name': 'Platform X',
            'slug': 'platform-x',
            'manufacturer': manufacturer.pk,
            'description': 'A new platform',
            'tags': [t.pk for t in tags],
        }

        cls.csv_data = (
            "name,slug,description",
            "Platform 4,platform-4,Fourth platform",
            "Platform 5,platform-5,Fifth platform",
            "Platform 6,platform-6,Sixth platform",
        )

        cls.csv_update_data = (
            "id,name,description",
            f"{platforms[0].pk},Foo,New description",
            f"{platforms[1].pk},Bar,New description",
            f"{platforms[2].pk},Baz,New description",
        )

        cls.bulk_edit_data = {
            'description': 'New description',
        }


class DeviceTestCase(ViewTestCases.PrimaryObjectViewTestCase):
    model = Device

    @classmethod
    def setUpTestData(cls):

        sites = (
            Site(name='Site 1', slug='site-1'),
            Site(name='Site 2', slug='site-2'),
        )
        Site.objects.bulk_create(sites)

        location = Location(site=sites[0], name='Location 1', slug='location-1')
        location.save()

        racks = (
            Rack(name='Rack 1', site=sites[0], location=location),
            Rack(name='Rack 2', site=sites[1]),
        )
        Rack.objects.bulk_create(racks)

        manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1')

        devicetypes = (
            DeviceType(model='Device Type 1', slug='device-type-1', manufacturer=manufacturer),
            DeviceType(model='Device Type 2', slug='device-type-2', manufacturer=manufacturer),
        )
        DeviceType.objects.bulk_create(devicetypes)

        roles = (
            DeviceRole(name='Device Role 1', slug='device-role-1'),
            DeviceRole(name='Device Role 2', slug='device-role-2'),
        )
        for role in roles:
            role.save()

        platforms = (
            Platform(name='Platform 1', slug='platform-1'),
            Platform(name='Platform 2', slug='platform-2'),
        )
        for platform in platforms:
            platform.save()

        devices = (
            Device(
                name='Device 1',
                site=sites[0],
                rack=racks[0],
                device_type=devicetypes[0],
                role=roles[0],
                platform=platforms[0],
            ),
            Device(
                name='Device 2',
                site=sites[0],
                rack=racks[0],
                device_type=devicetypes[0],
                role=roles[0],
                platform=platforms[0],
            ),
            Device(
                name='Device 3',
                site=sites[0],
                rack=racks[0],
                device_type=devicetypes[0],
                role=roles[0],
                platform=platforms[0],
            ),
        )
        Device.objects.bulk_create(devices)

        tags = create_tags('Alpha', 'Bravo', 'Charlie')

        VirtualChassis.objects.create(name='Virtual Chassis 1')

        cls.form_data = {
            'device_type': devicetypes[1].pk,
            'role': roles[1].pk,
            'tenant': None,
            'platform': platforms[1].pk,
            'name': 'Device X',
            'serial': '123456',
            'asset_tag': 'ABCDEF',
            'site': sites[1].pk,
            'rack': racks[1].pk,
            'position': 1,
            'face': DeviceFaceChoices.FACE_FRONT,
            'latitude': Decimal('35.780000'),
            'longitude': Decimal('-78.642000'),
            'status': DeviceStatusChoices.STATUS_PLANNED,
            'primary_ip4': None,
            'primary_ip6': None,
            'cluster': None,
            'virtual_chassis': None,
            'vc_position': None,
            'vc_priority': None,
            'comments': 'A new device',
            'tags': [t.pk for t in tags],
            'local_context_data': None,
            'replicate_components': True,
        }

        cls.csv_data = (
            (
                "role,manufacturer,device_type,status,name,site,location,rack,position,face,virtual_chassis,"
                "vc_position,vc_priority"
            ),
            (
                "Device Role 1,Manufacturer 1,Device Type 1,active,Device 4,Site 1,Location 1,Rack 1,10,front,"
                "Virtual Chassis 1,1,10"
            ),
            (
                "Device Role 1,Manufacturer 1,Device Type 1,active,Device 5,Site 1,Location 1,Rack 1,20,front,"
                "Virtual Chassis 1,2,20"
            ),
            (
                "Device Role 1,Manufacturer 1,Device Type 1,active,Device 6,Site 1,Location 1,Rack 1,30,front,"
                "Virtual Chassis 1,3,30"
            ),
        )

        cls.csv_update_data = (
            "id,status",
            f"{devices[0].pk},{DeviceStatusChoices.STATUS_DECOMMISSIONING}",
            f"{devices[1].pk},{DeviceStatusChoices.STATUS_DECOMMISSIONING}",
            f"{devices[2].pk},{DeviceStatusChoices.STATUS_DECOMMISSIONING}",
        )

        cls.bulk_edit_data = {
            'device_type': devicetypes[1].pk,
            'role': roles[1].pk,
            'tenant': None,
            'platform': platforms[1].pk,
            'serial': '123456',
            'status': DeviceStatusChoices.STATUS_DECOMMISSIONING,
        }

    def test_device_consoleports(self):
        self.add_permissions('dcim.view_device', 'dcim.view_consoleport')
        device = Device.objects.first()
        console_ports = (
            ConsolePort(device=device, name='Console Port 1'),
            ConsolePort(device=device, name='Console Port 2'),
            ConsolePort(device=device, name='Console Port 3'),
        )
        ConsolePort.objects.bulk_create(console_ports)

        url = reverse('dcim:device_consoleports', kwargs={'pk': device.pk})
        self.assertHttpStatus(self.client.get(url), 200)

    def test_device_consoleserverports(self):
        self.add_permissions('dcim.view_device', 'dcim.view_consoleserverport')
        device = Device.objects.first()
        console_server_ports = (
            ConsoleServerPort(device=device, name='Console Server Port 1'),
            ConsoleServerPort(device=device, name='Console Server Port 2'),
            ConsoleServerPort(device=device, name='Console Server Port 3'),
        )
        ConsoleServerPort.objects.bulk_create(console_server_ports)

        url = reverse('dcim:device_consoleserverports', kwargs={'pk': device.pk})
        self.assertHttpStatus(self.client.get(url), 200)

    def test_device_powerports(self):
        self.add_permissions('dcim.view_device', 'dcim.view_powerport')
        device = Device.objects.first()
        power_ports = (
            PowerPort(device=device, name='Power Port 1'),
            PowerPort(device=device, name='Power Port 2'),
            PowerPort(device=device, name='Power Port 3'),
        )
        PowerPort.objects.bulk_create(power_ports)

        url = reverse('dcim:device_powerports', kwargs={'pk': device.pk})
        self.assertHttpStatus(self.client.get(url), 200)

    def test_device_poweroutlets(self):
        self.add_permissions('dcim.view_device', 'dcim.view_poweroutlet')
        device = Device.objects.first()
        power_outlets = (
            PowerOutlet(device=device, name='Power Outlet 1'),
            PowerOutlet(device=device, name='Power Outlet 2'),
            PowerOutlet(device=device, name='Power Outlet 3'),
        )
        PowerOutlet.objects.bulk_create(power_outlets)

        url = reverse('dcim:device_poweroutlets', kwargs={'pk': device.pk})
        self.assertHttpStatus(self.client.get(url), 200)

    def test_device_interfaces(self):
        self.add_permissions('dcim.view_device', 'dcim.view_interface')
        device = Device.objects.first()
        interfaces = (
            Interface(device=device, name='Interface 1'),
            Interface(device=device, name='Interface 2'),
            Interface(device=device, name='Interface 3'),
        )
        Interface.objects.bulk_create(interfaces)

        url = reverse('dcim:device_interfaces', kwargs={'pk': device.pk})
        self.assertHttpStatus(self.client.get(url), 200)

    def test_device_rearports(self):
        self.add_permissions('dcim.view_device', 'dcim.view_rearport')
        device = Device.objects.first()
        rear_ports = (
            RearPort(device=device, name='Rear Port 1'),
            RearPort(device=device, name='Rear Port 2'),
            RearPort(device=device, name='Rear Port 3'),
        )
        RearPort.objects.bulk_create(rear_ports)

        url = reverse('dcim:device_rearports', kwargs={'pk': device.pk})
        self.assertHttpStatus(self.client.get(url), 200)

    def test_device_frontports(self):
        self.add_permissions('dcim.view_device', 'dcim.view_frontport', 'dcim.view_rearport')
        device = Device.objects.first()
        rear_ports = (
            RearPort(device=device, name='Rear Port 1'),
            RearPort(device=device, name='Rear Port 2'),
            RearPort(device=device, name='Rear Port 3'),
        )
        RearPort.objects.bulk_create(rear_ports)
        front_ports = (
            FrontPort(device=device, name='Front Port Template 1'),
            FrontPort(device=device, name='Front Port Template 2'),
            FrontPort(device=device, name='Front Port Template 3'),
        )
        FrontPort.objects.bulk_create(front_ports)
        PortMapping.objects.bulk_create([
            PortMapping(device=device, front_port=front_ports[0], rear_port=rear_ports[0]),
            PortMapping(device=device, front_port=front_ports[1], rear_port=rear_ports[1]),
            PortMapping(device=device, front_port=front_ports[2], rear_port=rear_ports[2]),
        ])

        url = reverse('dcim:device_frontports', kwargs={'pk': device.pk})
        self.assertHttpStatus(self.client.get(url), 200)

    def test_device_modulebays(self):
        self.add_permissions('dcim.view_device', 'dcim.view_modulebay')
        device = Device.objects.first()
        ModuleBay.objects.create(device=device, name='Module Bay 1')
        ModuleBay.objects.create(device=device, name='Module Bay 2')
        ModuleBay.objects.create(device=device, name='Module Bay 3')

        url = reverse('dcim:device_modulebays', kwargs={'pk': device.pk})
        self.assertHttpStatus(self.client.get(url), 200)

    def test_device_devicebays(self):
        self.add_permissions('dcim.view_device', 'dcim.view_devicebay')
        device = Device.objects.first()
        device_bays = (
            DeviceBay(device=device, name='Device Bay 1'),
            DeviceBay(device=device, name='Device Bay 2'),
            DeviceBay(device=device, name='Device Bay 3'),
        )
        DeviceBay.objects.bulk_create(device_bays)

        url = reverse('dcim:device_devicebays', kwargs={'pk': device.pk})
        self.assertHttpStatus(self.client.get(url), 200)

    def test_device_inventory(self):
        self.add_permissions('dcim.view_device', 'dcim.view_inventoryitem')
        device = Device.objects.first()
        inventory_items = (
            InventoryItem(device=device, name='Inventory Item 1'),
            InventoryItem(device=device, name='Inventory Item 2'),
            InventoryItem(device=device, name='Inventory Item 3'),
        )
        for item in inventory_items:
            item.save()

        url = reverse('dcim:device_inventory', kwargs={'pk': device.pk})
        self.assertHttpStatus(self.client.get(url), 200)

    def test_device_renderconfig(self):
        configtemplate = ConfigTemplate.objects.create(
            name='Test Config Template',
            template_code='Config for device {{ device.name }}'
        )
        device = Device.objects.first()
        device.config_template = configtemplate
        device.save()
        url = reverse('dcim:device_render-config', kwargs={'pk': device.pk})

        # User with only view permission should NOT be able to render config
        self.add_permissions('dcim.view_device')
        self.assertHttpStatus(self.client.get(url), 403)

        # With render_config permission added should be able to render config
        self.add_permissions('dcim.render_config_device')
        self.assertHttpStatus(self.client.get(url), 200)

        # With view permission removed should NOT be able to render config
        self.remove_permissions('dcim.view_device')
        self.assertHttpStatus(self.client.get(url), 403)

    @override_settings(TEMPLATE_RENDERING={'config_templates': 'restricted'})
    def test_device_renderconfig_restricted(self):
        device = Device.objects.first()
        device.config_template = ConfigTemplate.objects.create(
            name='Test Config Template',
            template_code='Config for device {{ device.name }} at {{ device.site.slug }}'
        )
        device.save()
        self.add_permissions('dcim.view_device', 'dcim.render_config_device', 'dcim.view_site')
        response = self.client.get(reverse('dcim:device_render-config', kwargs={'pk': device.pk}))
        self.assertHttpStatus(response, 200)
        self.assertIn(f'Config for device {device.name} at {device.site.slug}', response.content.decode())

    @override_settings(TEMPLATE_RENDERING={'config_templates': 'restricted'})
    def test_device_renderconfig_restricted_context_data(self):
        """
        In restricted mode, the context data panel shows the context the template receives.
        """
        device = Device.objects.first()
        device.config_template = ConfigTemplate.objects.create(
            name='Test Config Template',
            template_code='{{ device.site.time_zone }}'
        )
        device.local_context_data = {'ntp': ['192.0.2.1']}
        device.save()
        self.add_permissions('dcim.view_device', 'dcim.render_config_device', 'dcim.view_site')
        response = self.client.get(reverse('dcim:device_render-config', kwargs={'pk': device.pk}))
        self.assertHttpStatus(response, 200)

        context_data = response.context['context_data']
        self.assertEqual(context_data['ntp'], ['192.0.2.1'])
        self.assertEqual(context_data['device']['name'], device.name)
        self.assertEqual(context_data['device']['status']['value'], device.status)
        # The site is shown in its brief form, although the template fetched its full representation
        self.assertEqual(context_data['device']['site']['slug'], device.site.slug)
        self.assertNotIn('time_zone', context_data['device']['site'])
        self.assertNotIn('&lt;Device', response.content.decode())

        # If the restricted context can't be built, the panel shows none, rather than the legacy context
        with patch.object(ConfigTemplate, 'prepare_render', side_effect=ValueError('Failed')):
            response = self.client.get(reverse('dcim:device_render-config', kwargs={'pk': device.pk}))
        self.assertEqual(response.context['context_data'], {})
        self.assertNotIn('&lt;Device', response.content.decode())

        # In legacy mode, the panel shows the device instance
        with override_settings(TEMPLATE_RENDERING='legacy'):
            response = self.client.get(reverse('dcim:device_render-config', kwargs={'pk': device.pk}))
        self.assertEqual(response.context['context_data']['device'], device)

    def test_device_renderconfig_matches_model(self):
        """
        The rendered config exported from the UI matches the output of Device.render_config().
        """
        device = Device.objects.first()
        device.config_template = ConfigTemplate.objects.create(
            name='Test Config Template',
            template_code='hostname {{ device.name }}\nntp server {{ ntp_server }}\n'
        )
        device.local_context_data = {'ntp_server': '192.0.2.1'}
        device.save()

        self.add_permissions('dcim.view_device', 'dcim.render_config_device')
        url = reverse('dcim:device_render-config', kwargs={'pk': device.pk})
        response = self.client.get(url, {'export': 1})
        self.assertHttpStatus(response, 200)
        self.assertEqual(response.content.decode(), Device.objects.get(pk=device.pk).render_config())

    def test_device_renderconfig_with_config_template_id(self):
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

        self.add_permissions('dcim.view_device', 'dcim.render_config_device', 'extras.view_configtemplate')
        url = reverse('dcim:device_render-config', kwargs={'pk': device.pk})

        # Render with override config_template_id
        response = self.client.get(url, {'config_template_id': override_template.pk})
        self.assertHttpStatus(response, 200)
        self.assertIn(b'Override config for', response.content)

        # Render with nonexistent config_template_id still returns 200 with error message
        response = self.client.get(url, {'config_template_id': 999999})
        self.assertHttpStatus(response, 200)
        self.assertIn(b'Error rendering template', response.content)

        # Render with non-integer config_template_id still returns 200 with error message
        response = self.client.get(url, {'config_template_id': 'abc'})
        self.assertHttpStatus(response, 200)
        self.assertIn(b'Error rendering template', response.content)

        # Without view_configtemplate permission, override template should not be accessible
        self.remove_permissions('extras.view_configtemplate')
        response = self.client.get(url, {'config_template_id': override_template.pk})
        self.assertHttpStatus(response, 200)
        self.assertIn(b'Error rendering template', response.content)

    def test_device_renderconfig_leaves_config_context_cache_unchanged(self):
        """
        A config template which mutates nested context data leaves the cached config context unchanged.
        """
        configtemplate = ConfigTemplate.objects.create(
            name='Test Config Template',
            template_code="{{ servers.append('192.0.2.2') or '' }}{{ servers|join(',') }}"
        )
        device = Device.objects.first()
        device.config_template = configtemplate
        device.save()
        Device.objects.filter(pk=device.pk).update(_config_context_data={'servers': ['192.0.2.1']})

        self.add_permissions('dcim.view_device', 'dcim.render_config_device')
        url = reverse('dcim:device_render-config', kwargs={'pk': device.pk})
        with patch.object(
            Device, 'get_config_context', autospec=True, side_effect=Device.get_config_context
        ) as get_config_context:
            response = self.client.get(url)
        self.assertHttpStatus(response, 200)
        self.assertIn(b'192.0.2.1,192.0.2.2', response.content)
        # A leak would only show on the view's in-memory instance
        instance = get_config_context.call_args.args[0]
        self.assertEqual(instance._config_context_data, {'servers': ['192.0.2.1']})

    def test_device_configcontext_is_not_cacheable(self):
        """
        The config context tab renders the merged context data, which may contain sensitive
        values, so the response must not be cached by the browser.
        """
        ConfigContext.objects.create(name='Config Context 1', data={'password': 'super-secret-password'})
        device = Device.objects.first()

        self.add_permissions('dcim.view_device', 'extras.view_configcontext')
        url = reverse('dcim:device_configcontext', kwargs={'pk': device.pk})
        response = self.client.get(url)
        self.assertHttpStatus(response, 200)

        # Confirm the context data is in fact rendered in the response
        self.assertIn(b'super-secret-password', response.content)

        self.assertNotCacheable(response)

    def test_device_renderconfig_is_not_cacheable(self):
        """
        The render config tab renders the config template with context data substituted into it,
        which may contain sensitive values, so the response must not be cached by the browser.
        """
        configtemplate = ConfigTemplate.objects.create(
            name='Test Config Template',
            template_code='enable secret super-secret-password'
        )
        device = Device.objects.first()
        device.config_template = configtemplate
        device.save()

        self.add_permissions('dcim.view_device', 'dcim.render_config_device')
        url = reverse('dcim:device_render-config', kwargs={'pk': device.pk})

        response = self.client.get(url)
        self.assertHttpStatus(response, 200)

        # Confirm the rendered config is in fact present in the response
        self.assertIn(b'super-secret-password', response.content)

        self.assertNotCacheable(response)

        # The direct export of the rendered config must not be cached either
        response = self.client.get(url, {'export': 1})
        self.assertHttpStatus(response, 200)
        self.assertIn(b'super-secret-password', response.content)
        self.assertNotCacheable(response)

    def test_device_role_display_colored(self):
        parent_role = DeviceRole.objects.create(name='Parent Role', slug='parent-role', color='111111')
        child_role = DeviceRole.objects.create(name='Child Role', slug='child-role', parent=parent_role, color='aa00bb')

        device = Device.objects.first()
        device.role = child_role
        device.save()

        self.add_permissions('dcim.view_device')
        response = self.client.get(device.get_absolute_url())

        self.assertHttpStatus(response, 200)
        self.assertContains(response, 'Parent Role')
        self.assertContains(response, 'Child Role')
        self.assertContains(response, 'background-color: #aa00bb')
        self.assertNotContains(response, 'background-color: #111111')

    def test_bulk_import_duplicate_ids_error_message(self):
        device = Device.objects.first()
        csv_data = (
            "id,role",
            f"{device.pk},Device Role 1",
            f"{device.pk},Device Role 2",
        )

        self.add_permissions(
            'dcim.view_device',
            'dcim.add_device',
            'dcim.change_device',
            'dcim.view_devicerole',
        )
        response = self.client.post(
            self._get_url('bulk_import'),
            {
                'data': '\n'.join(csv_data),
                'format': ImportFormatChoices.CSV,
                'csv_delimiter': CSVDelimiterChoices.AUTO,
            },
            follow=True
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn(
            f'Duplicate objects found: Device with ID(s) {device.pk} appears multiple times',
            response.content.decode('utf-8')
        )

    @override_settings(EXEMPT_VIEW_PERMISSIONS=['*'], EXEMPT_EXCLUDE_MODELS=[])
    def test_create_device_retry_after_failed_replication(self):
        """
        The replicate_components field should still be rendered after component replication fails, so that
        resubmitting the form does not silently disable replication.
        """
        self.add_permissions('dcim.add_device')
        device_type = DeviceType.objects.get(pk=self.form_data['device_type'])

        # Create two interface templates whose names conflict once {vc_position} has been resolved
        InterfaceTemplate.objects.create(device_type=device_type, name='eth{vc_position}', type='1000base-t')
        conflicting_template = InterfaceTemplate.objects.create(
            device_type=device_type, name='eth0', type='1000base-t'
        )

        # Component replication raises AbortRequest, rolling back creation of the device
        response = self.client.post(self._get_url('add'), post_data(self.form_data))
        self.assertHttpStatus(response, 200)
        self.assertContains(response, 'Component name conflict')
        self.assertFalse(Device.objects.filter(name=self.form_data['name']).exists())
        self.assertInHTML(
            '<input type="checkbox" name="replicate_components" class="form-check-input" '
            'id="id_replicate_components" aria-describedby="id_replicate_components_helptext" checked>',
            response.content.decode('utf-8')
        )

        # Resolve the conflict and resubmit the form
        conflicting_template.delete()
        response = self.client.post(self._get_url('add'), post_data(self.form_data))
        self.assertHttpStatus(response, 302)
        device = Device.objects.get(name=self.form_data['name'])
        self.assertTrue(device.interfaces.filter(name='eth0').exists())


class ModuleTestCase(
    # Module does not support bulk renaming (no name field) or
    # bulk creation (need to specify module bays)
    ViewTestCases.GetObjectViewTestCase,
    ViewTestCases.GetObjectChangelogViewTestCase,
    ViewTestCases.CreateObjectViewTestCase,
    ViewTestCases.EditObjectViewTestCase,
    ViewTestCases.DeleteObjectViewTestCase,
    ViewTestCases.ListObjectsViewTestCase,
    ViewTestCases.BulkImportObjectsViewTestCase,
    ViewTestCases.BulkEditObjectsViewTestCase,
    ViewTestCases.BulkDeleteObjectsViewTestCase,
):
    model = Module

    @classmethod
    def setUpTestData(cls):
        manufacturer = Manufacturer.objects.create(name='Generic', slug='generic')
        module_type_profile = ModuleTypeProfile.objects.create(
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
        devices = (
            create_test_device('Device 1'),
            create_test_device('Device 2'),
        )

        module_types = (
            ModuleType(
                manufacturer=manufacturer,
                model='Module Type 1',
                profile=module_type_profile,
                attribute_data={'media': ['copper', 'qsfp28']},
            ),
            ModuleType(manufacturer=manufacturer, model='Module Type 2'),
            ModuleType(manufacturer=manufacturer, model='Module Type 3'),
            ModuleType(manufacturer=manufacturer, model='Module Type 4'),
        )
        ModuleType.objects.bulk_create(module_types)

        module_bays = (
            ModuleBay(device=devices[0], name='Module Bay 1'),
            ModuleBay(device=devices[0], name='Module Bay 2'),
            ModuleBay(device=devices[0], name='Module Bay 3'),
            ModuleBay(device=devices[0], name='Module Bay 4'),
            ModuleBay(device=devices[0], name='Module Bay 5'),
            ModuleBay(device=devices[1], name='Module Bay 1'),
            ModuleBay(device=devices[1], name='Module Bay 2'),
            ModuleBay(device=devices[1], name='Module Bay 3'),
            ModuleBay(device=devices[1], name='Module Bay 4'),
            ModuleBay(device=devices[1], name='Module Bay 5'),
        )
        for module_bay in module_bays:
            module_bay.save()

        modules = (
            Module(device=devices[0], module_bay=module_bays[0], module_type=module_types[0]),
            Module(device=devices[0], module_bay=module_bays[1], module_type=module_types[1]),
            Module(device=devices[0], module_bay=module_bays[2], module_type=module_types[2]),
        )
        Module.objects.bulk_create(modules)

        tags = create_tags('Alpha', 'Bravo', 'Charlie')

        cls.form_data = {
            'device': devices[0].pk,
            'module_bay': module_bays[3].pk,
            'module_type': module_types[0].pk,
            'status': ModuleStatusChoices.STATUS_ACTIVE,
            'serial': 'A',
            'tags': [t.pk for t in tags],
        }

        cls.bulk_edit_data = {
            'module_type': module_types[3].pk,
            'status': ModuleStatusChoices.STATUS_PLANNED,
        }

        cls.csv_data = (
            "device,module_bay,module_type,status,serial,asset_tag",
            "Device 2,Module Bay 1,Module Type 1,active,A,A",
            "Device 2,Module Bay 2,Module Type 2,planned,B,B",
            "Device 2,Module Bay 3,Module Type 3,failed,C,C",
        )

        cls.csv_update_data = (
            "id,status,serial",
            f"{modules[0].pk},offline,Serial 2",
            f"{modules[1].pk},offline,Serial 3",
            f"{modules[2].pk},offline,Serial 1",
        )

    def test_module_detail_includes_module_type_profile(self):
        self.add_permissions(
            'dcim.view_module',
            'dcim.view_moduletype',
            'dcim.view_moduletypeprofile',
        )
        response = self.client.get(self._get_queryset().first().get_absolute_url())

        self.assertContains(response, 'Module Type Profile 1')

    def test_module_detail_includes_module_type_images(self):
        """
        The module view should show the front and rear images of its module type.
        """
        self.add_permissions('dcim.view_module')
        module = self._get_queryset().first()
        module_type = module.module_type
        module_type.front_image = 'moduletype-images/front.png'
        module_type.rear_image = 'moduletype-images/rear.png'
        module_type.save()

        response = self.client.get(module.get_absolute_url())

        self.assertContains(response, f'src="{module_type.front_image.url}"')
        self.assertContains(response, f'src="{module_type.rear_image.url}"')

    @tag('regression')
    def test_module_detail_renders_module_type_attribute_lists(self):
        self.add_permissions(
            'dcim.view_module',
            'dcim.view_moduletype',
            'dcim.view_moduletypeprofile',
        )
        response = self.client.get(self._get_queryset().first().get_absolute_url())

        self.assertHttpStatus(response, 200)
        self.assertContains(response, 'Media')
        self.assertContains(response, 'copper, qsfp28')

    def test_module_component_replication(self):
        self.add_permissions(
            'dcim.view_module',
            'dcim.add_module',
            'dcim.view_moduletype',
            'dcim.view_device',
            'dcim.view_modulebay',
            'dcim.view_interface',
            'extras.view_tag',
        )

        # Add 5 InterfaceTemplates to a ModuleType
        module_type = ModuleType.objects.first()
        interface_templates = [
            InterfaceTemplate(module_type=module_type, name=f'Interface {i}') for i in range(1, 6)
        ]
        InterfaceTemplate.objects.bulk_create(interface_templates)

        form_data = self.form_data.copy()
        device = Device.objects.get(pk=form_data['device'])

        # Create a module *without* replicating components
        form_data['replicate_components'] = False
        request = {
            'path': self._get_url('add'),
            'data': post_data(form_data),
        }
        self.assertHttpStatus(self.client.post(**request), 302)
        self.assertEqual(Interface.objects.filter(device=device).count(), 0)

        # Create a second module (in the next bay) with replicated components
        form_data['module_bay'] += 1
        form_data['replicate_components'] = True
        request = {
            'path': self._get_url('add'),
            'data': post_data(form_data),
        }
        self.assertHttpStatus(self.client.post(**request), 302)
        self.assertEqual(Interface.objects.filter(device=device).count(), 5)

    def test_module_bulk_replication(self):
        self.add_permissions(
            'dcim.view_module',
            'dcim.add_module',
            'dcim.view_moduletype',
            'dcim.view_device',
            'dcim.view_modulebay',
            'dcim.view_interface',
        )

        # Add 5 InterfaceTemplates to a ModuleType
        module_type = ModuleType.objects.first()
        interface_templates = [
            InterfaceTemplate(module_type=module_type, name=f'Interface {i}')
            for i in range(1, 6)
        ]
        InterfaceTemplate.objects.bulk_create(interface_templates)

        # Create a module *without* replicating components
        device = Device.objects.get(name='Device 2')
        module_bay = ModuleBay.objects.get(device=device, name='Module Bay 4')
        csv_data = [
            "device,module_bay,module_type,status,replicate_components",
            f"{device.name},{module_bay.name},{module_type.model},active,false"
        ]
        request = {
            'path': self._get_url('bulk_import'),
            'data': {
                'data': '\n'.join(csv_data),
                'format': ImportFormatChoices.CSV,
                'csv_delimiter': CSVDelimiterChoices.AUTO,
            }
        }

        initial_count = Module.objects.count()
        self.assertHttpStatus(self.client.post(**request), 302)
        self.assertEqual(Module.objects.count(), initial_count + len(csv_data) - 1)
        self.assertEqual(Interface.objects.filter(device=device).count(), 0)

        # Create a second module (in the next bay) with replicated components
        module_bay = ModuleBay.objects.get(device=device, name='Module Bay 5')
        csv_data[1] = f"{device.name},{module_bay.name},{module_type.model},active,true"
        request = {
            'path': self._get_url('bulk_import'),
            'data': {
                'data': '\n'.join(csv_data),
                'format': ImportFormatChoices.CSV,
                'csv_delimiter': CSVDelimiterChoices.AUTO,
            }
        }

        initial_count = Module.objects.count()
        self.assertHttpStatus(self.client.post(**request), 302)
        self.assertEqual(Module.objects.count(), initial_count + len(csv_data) - 1)
        self.assertEqual(Interface.objects.filter(device=device).count(), 5)

    def test_module_component_adoption(self):
        self.add_permissions(
            'dcim.view_module',
            'dcim.add_module',
            'dcim.view_moduletype',
            'dcim.view_device',
            'dcim.view_modulebay',
            'dcim.view_interface',
            'dcim.change_interface',
            'extras.view_tag',
        )

        interface_name = "Interface-1"

        # Add an interface to the ModuleType
        module_type = ModuleType.objects.first()
        InterfaceTemplate(module_type=module_type, name=interface_name).save()

        form_data = self.form_data.copy()
        device = Device.objects.get(pk=form_data['device'])

        # Create an interface to be adopted
        interface = Interface(device=device, name=interface_name, type=InterfaceTypeChoices.TYPE_10GE_FIXED)
        interface.save()

        # Ensure that interface is created with no module
        self.assertIsNone(interface.module)

        # Create a module with adopted components
        form_data['module_type'] = module_type
        form_data['replicate_components'] = False
        form_data['adopt_components'] = True
        request = {
            'path': self._get_url('add'),
            'data': post_data(form_data),
        }

        self.assertHttpStatus(self.client.post(**request), 302)

        # Re-retrieve interface to get new module id
        interface.refresh_from_db()

        # Check that the Interface now has a module
        self.assertIsNotNone(interface.module)

    def test_module_bulk_adoption(self):
        self.add_permissions(
            'dcim.view_module',
            'dcim.add_module',
            'dcim.view_moduletype',
            'dcim.view_device',
            'dcim.view_modulebay',
            'dcim.view_interface',
            'dcim.change_interface',
        )

        interface_name = "Interface-1"

        # Add an interface to the ModuleType
        module_type = ModuleType.objects.first()
        InterfaceTemplate(module_type=module_type, name=interface_name).save()

        form_data = self.form_data.copy()
        device = Device.objects.get(pk=form_data['device'])

        # Create an interface to be adopted
        interface = Interface(device=device, name=interface_name, type=InterfaceTypeChoices.TYPE_10GE_FIXED)
        interface.save()

        # Ensure that interface is created with no module
        self.assertIsNone(interface.module)

        # Create a module with adopted components
        module_bay = ModuleBay.objects.get(device=device, name='Module Bay 4')
        csv_data = [
            "device,module_bay,module_type,status,replicate_components,adopt_components",
            f"{device.name},{module_bay.name},{module_type.model},active,false,true"
        ]
        request = {
            'path': self._get_url('bulk_import'),
            'data': {
                'data': '\n'.join(csv_data),
                'format': ImportFormatChoices.CSV,
                'csv_delimiter': CSVDelimiterChoices.AUTO,
            }
        }

        initial_count = self._get_queryset().count()
        self.assertHttpStatus(self.client.post(**request), 302)
        self.assertEqual(self._get_queryset().count(), initial_count + len(csv_data) - 1)

        # Re-retrieve interface to get new module id
        interface.refresh_from_db()

        # Check that the Interface now has a module
        self.assertIsNotNone(interface.module)


class ConsolePortTestCase(ViewTestCases.DeviceComponentViewTestCase):
    model = ConsolePort
    bulk_create_permissions = ('dcim.view_device', 'extras.view_tag')
    validation_excluded_fields = ('name', 'label')

    @classmethod
    def setUpTestData(cls):
        device = create_test_device('Device 1')

        console_ports = (
            ConsolePort(device=device, name='Console Port 1'),
            ConsolePort(device=device, name='Console Port 2'),
            ConsolePort(device=device, name='Console Port 3'),
        )
        ConsolePort.objects.bulk_create(console_ports)

        tags = create_tags('Alpha', 'Bravo', 'Charlie')

        cls.form_data = {
            'device': device.pk,
            'name': 'Console Port X',
            'type': ConsolePortTypeChoices.TYPE_RJ45,
            'description': 'A console port',
            'tags': sorted([t.pk for t in tags]),
        }

        cls.bulk_create_data = {
            'device': device.pk,
            'name': 'Console Port [4-6]',
            # Test that a label can be applied to each generated console ports
            'label': 'Serial[3-5]',
            'type': ConsolePortTypeChoices.TYPE_RJ45,
            'description': 'A console port',
            'tags': sorted([t.pk for t in tags]),
        }

        cls.bulk_edit_data = {
            'type': ConsolePortTypeChoices.TYPE_RJ45,
            'description': 'New description',
        }

        cls.csv_data = (
            "device,name",
            "Device 1,Console Port 4",
            "Device 1,Console Port 5",
            "Device 1,Console Port 6",
        )

        cls.csv_update_data = (
            "id,name,description",
            f"{console_ports[0].pk},Console Port 7,New description7",
            f"{console_ports[1].pk},Console Port 8,New description8",
            f"{console_ports[2].pk},Console Port 9,New description9",
        )

    def test_bulk_add_components_with_changelog_message(self):
        self.add_permissions('dcim.view_consoleport', 'dcim.view_device')
        device1 = Device.objects.get(name='Device 1')
        device2 = create_test_device('Device 2')
        changelog_message = 'Bulk-created console ports'

        obj_perm = ObjectPermission(
            name='Test permission',
            actions=['add'],
        )
        obj_perm.save()
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(self.model))

        request = {
            'path': reverse('dcim:device_bulk_add_consoleport'),
            'data': post_data({
                'pk': [device1.pk, device2.pk],
                'name': 'Console Port Bulk',
                'type': ConsolePortTypeChoices.TYPE_RJ45,
                'description': 'Bulk-created console port',
                'changelog_message': changelog_message,
                '_create': True,
            }),
        }

        initial_count = self._get_queryset().count()
        response = self.client.post(**request)
        self.assertHttpStatus(response, 302)
        self.assertEqual(initial_count + 2, self._get_queryset().count())

        created_ports = list(ConsolePort.objects.filter(name='Console Port Bulk').order_by('device_id'))
        self.assertEqual(len(created_ports), 2)
        self.assertEqual([port.device_id for port in created_ports], [device1.pk, device2.pk])

        objectchanges = ObjectChange.objects.filter(
            action=ObjectChangeActionChoices.ACTION_CREATE,
            changed_object_type=ContentType.objects.get_for_model(ConsolePort),
            changed_object_id__in=[port.pk for port in created_ports],
        )
        self.assertEqual(objectchanges.count(), 2)
        for objectchange in objectchanges:
            self.assertEqual(objectchange.message, changelog_message)

    def test_trace(self):
        self.add_permissions(
            'dcim.view_consoleport',
            'dcim.view_consoleserverport',
            'dcim.view_cable',
            'dcim.view_device',
        )
        consoleport = ConsolePort.objects.first()
        consoleserverport = ConsoleServerPort.objects.create(
            device=consoleport.device,
            name='Console Server Port 1'
        )
        Cable(a_terminations=[consoleport], b_terminations=[consoleserverport]).save()

        response = self.client.get(reverse('dcim:consoleport_trace', kwargs={'pk': consoleport.pk}))
        self.assertHttpStatus(response, 200)


class ConsoleServerPortTestCase(ViewTestCases.DeviceComponentViewTestCase):
    model = ConsoleServerPort
    bulk_create_permissions = ('dcim.view_device', 'extras.view_tag')
    validation_excluded_fields = ('name', 'label')

    @classmethod
    def setUpTestData(cls):
        device = create_test_device('Device 1')

        console_server_ports = (
            ConsoleServerPort(device=device, name='Console Server Port 1'),
            ConsoleServerPort(device=device, name='Console Server Port 2'),
            ConsoleServerPort(device=device, name='Console Server Port 3'),
        )
        ConsoleServerPort.objects.bulk_create(console_server_ports)

        tags = create_tags('Alpha', 'Bravo', 'Charlie')

        cls.form_data = {
            'device': device.pk,
            'name': 'Console Server Port X',
            'type': ConsolePortTypeChoices.TYPE_RJ45,
            'description': 'A console server port',
            'tags': [t.pk for t in tags],
        }

        cls.bulk_create_data = {
            'device': device.pk,
            'name': 'Console Server Port [4-6]',
            'type': ConsolePortTypeChoices.TYPE_RJ45,
            'description': 'A console server port',
            'tags': [t.pk for t in tags],
        }

        cls.bulk_edit_data = {
            'type': ConsolePortTypeChoices.TYPE_RJ11,
            'description': 'New description',
        }

        cls.csv_data = (
            "device,name",
            "Device 1,Console Server Port 4",
            "Device 1,Console Server Port 5",
            "Device 1,Console Server Port 6",
        )

        cls.csv_update_data = (
            "id,name,description",
            f"{console_server_ports[0].pk},Console Server Port 7,New description 7",
            f"{console_server_ports[1].pk},Console Server Port 8,New description 8",
            f"{console_server_ports[2].pk},Console Server Port 9,New description 9",
        )

    def test_trace(self):
        self.add_permissions(
            'dcim.view_consoleserverport',
            'dcim.view_consoleport',
            'dcim.view_cable',
            'dcim.view_device',
        )
        consoleserverport = ConsoleServerPort.objects.first()
        consoleport = ConsolePort.objects.create(
            device=consoleserverport.device,
            name='Console Port 1'
        )
        Cable(a_terminations=[consoleserverport], b_terminations=[consoleport]).save()

        response = self.client.get(reverse('dcim:consoleserverport_trace', kwargs={'pk': consoleserverport.pk}))
        self.assertHttpStatus(response, 200)


class PowerPortTestCase(ViewTestCases.DeviceComponentViewTestCase):
    model = PowerPort
    bulk_create_permissions = ('dcim.view_device', 'extras.view_tag')
    validation_excluded_fields = ('name', 'label')

    @classmethod
    def setUpTestData(cls):
        device = create_test_device('Device 1')

        power_ports = (
            PowerPort(device=device, name='Power Port 1'),
            PowerPort(device=device, name='Power Port 2'),
            PowerPort(device=device, name='Power Port 3'),
        )
        PowerPort.objects.bulk_create(power_ports)

        tags = create_tags('Alpha', 'Bravo', 'Charlie')

        cls.form_data = {
            'device': device.pk,
            'name': 'Power Port X',
            'type': PowerPortTypeChoices.TYPE_IEC_C14,
            'maximum_draw': 100,
            'allocated_draw': 50,
            'description': 'A power port',
            'tags': [t.pk for t in tags],
        }

        cls.bulk_create_data = {
            'device': device.pk,
            'name': 'Power Port [4-6]]',
            'type': PowerPortTypeChoices.TYPE_IEC_C14,
            'maximum_draw': 100,
            'allocated_draw': 50,
            'description': 'A power port',
            'tags': [t.pk for t in tags],
        }

        cls.bulk_edit_data = {
            'type': PowerPortTypeChoices.TYPE_IEC_C14,
            'maximum_draw': 100,
            'allocated_draw': 50,
            'description': 'New description',
        }

        cls.csv_data = (
            "device,name",
            "Device 1,Power Port 4",
            "Device 1,Power Port 5",
            "Device 1,Power Port 6",
        )

        cls.csv_update_data = (
            "id,name,description",
            f"{power_ports[0].pk},Power Port 7,New description7",
            f"{power_ports[1].pk},Power Port 8,New description8",
            f"{power_ports[2].pk},Power Port 9,New description9",
        )

    def test_trace(self):
        self.add_permissions(
            'dcim.view_powerport',
            'dcim.view_poweroutlet',
            'dcim.view_cable',
            'dcim.view_device',
        )
        powerport = PowerPort.objects.first()
        poweroutlet = PowerOutlet.objects.create(
            device=powerport.device,
            name='Power Outlet 1'
        )
        Cable(a_terminations=[powerport], b_terminations=[poweroutlet]).save()

        response = self.client.get(reverse('dcim:powerport_trace', kwargs={'pk': powerport.pk}))
        self.assertHttpStatus(response, 200)


class PowerOutletTestCase(ViewTestCases.DeviceComponentViewTestCase):
    model = PowerOutlet
    bulk_create_permissions = ('dcim.view_device', 'dcim.view_powerport', 'extras.view_tag', 'users.view_owner')
    validation_excluded_fields = ('name', 'label')

    @classmethod
    def setUpTestData(cls):
        device = create_test_device('Device 1')

        powerports = (
            PowerPort(device=device, name='Power Port 1'),
            PowerPort(device=device, name='Power Port 2'),
        )
        PowerPort.objects.bulk_create(powerports)

        power_outlets = (
            PowerOutlet(device=device, name='Power Outlet 1', power_port=powerports[0]),
            PowerOutlet(device=device, name='Power Outlet 2', power_port=powerports[0]),
            PowerOutlet(device=device, name='Power Outlet 3', power_port=powerports[0]),
        )
        PowerOutlet.objects.bulk_create(power_outlets)

        owner = Owner.objects.create(name='Owner 1')

        tags = create_tags('Alpha', 'Bravo', 'Charlie')

        cls.form_data = {
            'device': device.pk,
            'name': 'Power Outlet X',
            'type': PowerOutletTypeChoices.TYPE_IEC_C13,
            'status': PowerOutletStatusChoices.STATUS_ENABLED,
            'power_port': powerports[1].pk,
            'feed_leg': PowerOutletFeedLegChoices.FEED_LEG_B,
            'description': 'A power outlet',
            'owner': owner.pk,
            'tags': [t.pk for t in tags],
        }

        cls.bulk_create_data = {
            'device': device.pk,
            'name': 'Power Outlet [4-6]',
            'type': PowerOutletTypeChoices.TYPE_IEC_C13,
            'status': PowerOutletStatusChoices.STATUS_ENABLED,
            'power_port': powerports[1].pk,
            'feed_leg': PowerOutletFeedLegChoices.FEED_LEG_B,
            'description': 'A power outlet',
            'owner': owner.pk,
            'tags': [t.pk for t in tags],
        }

        cls.bulk_edit_data = {
            'type': PowerOutletTypeChoices.TYPE_IEC_C15,
            'status': PowerOutletStatusChoices.STATUS_ENABLED,
            'power_port': powerports[1].pk,
            'feed_leg': PowerOutletFeedLegChoices.FEED_LEG_B,
            'description': 'New description',
        }

        cls.csv_data = (
            "device,name",
            "Device 1,Power Outlet 4",
            "Device 1,Power Outlet 5",
            "Device 1,Power Outlet 6",
        )

        cls.csv_update_data = (
            "id,name,description",
            f"{power_outlets[0].pk},Power Outlet 7,New description7",
            f"{power_outlets[1].pk},Power Outlet 8,New description8",
            f"{power_outlets[2].pk},Power Outlet 9,New description9",
        )

    def test_trace(self):
        self.add_permissions(
            'dcim.view_poweroutlet',
            'dcim.view_powerport',
            'dcim.view_cable',
            'dcim.view_device',
        )
        poweroutlet = PowerOutlet.objects.first()
        powerport = PowerPort.objects.first()
        Cable(a_terminations=[poweroutlet], b_terminations=[powerport]).save()

        response = self.client.get(reverse('dcim:poweroutlet_trace', kwargs={'pk': poweroutlet.pk}))
        self.assertHttpStatus(response, 200)


class InterfaceTestCase(ViewTestCases.DeviceComponentViewTestCase):
    model = Interface
    bulk_create_permissions = (
        'dcim.view_device', 'dcim.view_interface', 'extras.view_tag', 'ipam.view_vlan', 'ipam.view_vrf',
        'wireless.view_wirelesslan',
    )
    validation_excluded_fields = ('name', 'label')

    @classmethod
    def setUpTestData(cls):
        device = create_test_device('Device 1')

        interfaces = (
            Interface(device=device, name='Interface 1'),
            Interface(device=device, name='Interface 2'),
            Interface(device=device, name='Interface 3'),
            Interface(device=device, name='LAG', type=InterfaceTypeChoices.TYPE_LAG),
            Interface(device=device, name='_BRIDGE', type=InterfaceTypeChoices.TYPE_VIRTUAL),  # Must be ordered last
        )
        Interface.objects.bulk_create(interfaces)

        vlans = (
            VLAN(vid=1, name='VLAN1', site=device.site),
            VLAN(vid=101, name='VLAN101', site=device.site),
            VLAN(vid=102, name='VLAN102', site=device.site),
            VLAN(vid=103, name='VLAN103', site=device.site),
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

        tags = create_tags('Alpha', 'Bravo', 'Charlie')

        cls.form_data = {
            'device': device.pk,
            'name': 'Interface X',
            'type': InterfaceTypeChoices.TYPE_OTHER,
            'enabled': False,
            'bridge': interfaces[4].pk,
            'lag': interfaces[3].pk,
            'wwn': EUI('01:02:03:04:05:06:07:08', version=64),
            'mtu': 65000,
            'speed': 16_000_000_000,
            'duplex': 'full',
            'mgmt_only': True,
            'description': 'A front port',
            'mode': InterfaceModeChoices.MODE_TAGGED,
            'tx_power': 10,
            'poe_mode': InterfacePoEModeChoices.MODE_PSE,
            'poe_type': InterfacePoETypeChoices.TYPE_1_8023AF,
            'untagged_vlan': vlans[0].pk,
            'tagged_vlans': [v.pk for v in vlans[1:4]],
            'wireless_lans': [wireless_lans[0].pk, wireless_lans[1].pk],
            'vrf': vrfs[0].pk,
            'tags': [t.pk for t in tags],
        }

        cls.bulk_create_data = {
            'device': device.pk,
            'name': 'Interface [4-6]',
            'type': InterfaceTypeChoices.TYPE_OTHER,
            'enabled': False,
            'bridge': interfaces[4].pk,
            'lag': interfaces[3].pk,
            'wwn': EUI('01:02:03:04:05:06:07:08', version=64),
            'mtu': 2000,
            'speed': 16_000_000_000,
            'duplex': 'half',
            'mgmt_only': True,
            'description': 'A front port',
            'poe_mode': InterfacePoEModeChoices.MODE_PSE,
            'poe_type': InterfacePoETypeChoices.TYPE_1_8023AF,
            'mode': InterfaceModeChoices.MODE_TAGGED,
            'untagged_vlan': vlans[0].pk,
            'tagged_vlans': [v.pk for v in vlans[1:4]],
            'wireless_lans': [wireless_lans[0].pk, wireless_lans[1].pk],
            'vrf': vrfs[0].pk,
            'tags': [t.pk for t in tags],
        }

        cls.bulk_edit_data = {
            'type': InterfaceTypeChoices.TYPE_1GE_FIXED,
            'enabled': True,
            'lag': interfaces[3].pk,
            'wwn': EUI('01:02:03:04:05:06:07:08', version=64),
            'mtu': 2000,
            'speed': 1000000,
            'duplex': 'full',
            'mgmt_only': True,
            'description': 'New description',
            'poe_mode': InterfacePoEModeChoices.MODE_PD,
            'poe_type': InterfacePoETypeChoices.TYPE_2_8023AT,
            'mode': InterfaceModeChoices.MODE_TAGGED,
            'tx_power': 10,
            'untagged_vlan': vlans[0].pk,
            'tagged_vlans': [v.pk for v in vlans[1:4]],
            'vrf': vrfs[1].pk,
        }

        cls.csv_data = (
            "device,name,type,vrf.pk,poe_mode,poe_type,mode,untagged_vlan,tagged_vlans",
            (
                f"Device 1,Interface 4,1000base-t,{vrfs[0].pk},pse,type1-ieee802.3af,"
                f"tagged,{vlans[0].vid},'{','.join([str(v.vid) for v in vlans[1:4]])}'"
            ),
            (
                f"Device 1,Interface 5,1000base-t,{vrfs[0].pk},pse,type1-ieee802.3af,"
                f"tagged,{vlans[0].vid},'{','.join([str(v.vid) for v in vlans[1:4]])}'"
            ),
            (
                f"Device 1,Interface 6,1000base-t,{vrfs[0].pk},pse,type1-ieee802.3af,"
                f"tagged,{vlans[0].vid},'{','.join([str(v.vid) for v in vlans[1:4]])}'"
            ),
        )

        cls.csv_update_data = (
            "id,name,description",
            f"{interfaces[0].pk},Interface 7,New description7",
            f"{interfaces[1].pk},Interface 8,New description8",
            f"{interfaces[2].pk},Interface 9,New description9",
        )

    def test_trace(self):
        self.add_permissions(
            'dcim.view_interface',
            'dcim.view_cable',
            'dcim.view_device',
        )
        interface1, interface2 = Interface.objects.all()[:2]
        Cable(a_terminations=[interface1], b_terminations=[interface2]).save()

        response = self.client.get(reverse('dcim:interface_trace', kwargs={'pk': interface1.pk}))
        self.assertHttpStatus(response, 200)

    @tag('regression')  # Issue #23711
    def test_ip_addresses_panel_add_action(self):
        """
        The interface's IP addresses panel links to add an IP address assigned to the interface.
        """
        self.add_permissions('dcim.view_interface', 'ipam.view_ipaddress', 'ipam.add_ipaddress')
        interface = Interface.objects.first()
        url_params = urlencode({
            'device': interface.device.pk,
            'interface': interface.pk,
            'return_url': interface.get_absolute_url(),
        })

        response = self.client.get(interface.get_absolute_url())
        self.assertHttpStatus(response, 200)
        self.assertContains(response, escape(f"{reverse('ipam:ipaddress_add')}?{url_params}"))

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
        self.assertEqual(device.interfaces.count(), 6)

        # Attempt to delete only the parent interface
        data = {
            'confirm': True,
        }
        self.client.post(self._get_url('delete', interface1), data)
        self.assertEqual(device.interfaces.count(), 6)  # Parent was not deleted

        # Attempt to bulk delete parent & child together
        data = {
            'pk': [interface1.pk, child.pk],
            'confirm': True,
            '_confirm': True,  # Form button
        }
        self.client.post(self._get_url('bulk_delete'), data)
        self.assertEqual(device.interfaces.count(), 4)  # Child & parent were both deleted

    @tag('regression')  # Issue #23467
    def test_bulk_add_interfaces_excludes_restricted_devices(self):
        """
        Bulk-adding interfaces ignores devices the user is not permitted to view.
        """
        visible_device = Device.objects.get(name='Device 1')
        site = Site.objects.create(name='Site 2', slug='site-2')
        hidden_device = create_test_device('Hidden Device', site=site)

        obj_perm = ObjectPermission(
            name='Test permission',
            actions=['view'],
            constraints={'site__slug': 'site-1'},
        )
        obj_perm.save()
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(Device))
        self.add_permissions('dcim.add_interface')
        url = reverse('dcim:device_bulk_add_interface')

        # The selected objects table omits the hidden device
        response = self.client.post(url, data=post_data({'pk': [visible_device.pk, hidden_device.pk]}))
        self.assertHttpStatus(response, 200)
        self.assertEqual([row.record for row in response.context['table'].rows], [visible_device])
        self.assertNotContains(response, hidden_device.name)
        self.assertNotIn(hidden_device, response.context['form'].fields['pk'].queryset)
        self.assertEqual(response.context['form']['pk'].value(), [visible_device.pk])

        # Selecting all filtered devices matches only permitted devices
        response = self.client.post(f'{url}?site_id={site.pk}', data=post_data({'_all': True}))
        self.assertHttpStatus(response, 302)
        self.assertEqual(
            [str(message) for message in get_messages(response.wsgi_request)],
            ['No devices were selected.']
        )

        # Creation skips the hidden device
        response = self.client.post(url, data=post_data({
            'pk': [visible_device.pk, hidden_device.pk],
            'name': 'Bulk Interface',
            'type': InterfaceTypeChoices.TYPE_1GE_FIXED,
            '_create': True,
        }))
        self.assertHttpStatus(response, 302)
        self.assertEqual(
            list(Interface.objects.filter(name='Bulk Interface').values_list('device', flat=True)),
            [visible_device.pk]
        )

    @tag('regression')  # Issue #23585
    def test_add_interface_excludes_restricted_devices(self):
        """
        The interface form only displays and accepts devices the user can view.
        """
        visible_device = Device.objects.get(name='Device 1')
        site = Site.objects.create(name='Site 2', slug='site-2')
        hidden_device = create_test_device('Hidden Device', site=site)

        obj_perm = ObjectPermission(
            name='Test permission',
            actions=['view'],
            constraints={'site__slug': 'site-1'},
        )
        obj_perm.save()
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(Device))
        self.add_permissions('dcim.add_interface')
        url = reverse('dcim:interface_add')
        data = {
            'device': hidden_device.pk,
            'name': 'Restricted Interface',
            'type': InterfaceTypeChoices.TYPE_1GE_FIXED,
        }

        # Creation rejects the hidden device
        response = self.client.post(url, data=post_data(data))
        self.assertHttpStatus(response, 200)
        self.assertIn('device', response.context['form'].errors)
        self.assertNotContains(response, hidden_device.name)
        self.assertFalse(Interface.objects.filter(name='Restricted Interface').exists())

        # The form does not display the hidden device
        response = self.client.get(url, {'device': hidden_device.pk})
        self.assertHttpStatus(response, 200)
        self.assertNotContains(response, hidden_device.name)

        # A visible device is accepted
        data['device'] = visible_device.pk
        response = self.client.post(url, data=post_data(data))
        self.assertHttpStatus(response, 302)
        self.assertTrue(Interface.objects.filter(device=visible_device, name='Restricted Interface').exists())

    def test_rename_select_all_spans_pages(self):
        """
        Tests the bulk rename functionality for interfaces spanning multiple pages in the UI.
        """
        device_name = 'DeviceRename'
        device = create_test_device(device_name)
        # Create > default page size (25) so selection spans multiple pages
        for i in range(37):
            Interface.objects.create(device=device, name=f'eth{i}')

        self.add_permissions('dcim.change_interface')

        # Filter to this device's interfaces to simulate a real list filter
        get_qs = {'device_id': Device.objects.get(name=device_name).pk}
        post_url = f'{self._get_url("bulk_rename")}?device_id={get_qs["device_id"]}'

        # Preview step: ensure 37 selected (not just one page)
        data = {'_preview': '1', '_all': '1', 'find': 'eth', 'replace': 'xe', 'field_names': ['name']}
        response = self.client.post(post_url, data=data)
        self.assertHttpStatus(response, 200)
        self.assertEqual(len(response.context['selected_objects']), 37)

        # Extract pk[] just like the browser would submit on Apply
        # (either from the form's initial, or from selected_objects)
        pk_list = response.context['form'].initial.get('pk')
        if not pk_list:
            pk_list = [obj.pk for obj in response.context['selected_objects']]
        pk_list = [str(pk) for pk in pk_list]

        # Apply step: include pk[] in the POST
        apply_data = {
            '_apply': '1', '_all': '1', 'find': 'eth', 'replace': 'xe', 'pk': pk_list, 'field_names': ['name'],
        }
        response = self.client.post(post_url, data=apply_data)

        # On success the view redirects back to the return URL
        self.assertHttpStatus(response, 302)
        self.assertEqual(Interface.objects.filter(device=device, name__startswith='xe').count(), 37)

    def test_mac_address_shortcut_create(self):
        """
        Submitting the Interface form with a mac_address string creates a MACAddress
        and sets it as primary in one request.
        """
        self.add_permissions(
            'dcim.add_interface', 'dcim.add_macaddress', 'dcim.view_device', 'dcim.view_interface', 'extras.view_tag',
            'ipam.view_vlan', 'ipam.view_vrf', 'wireless.view_wirelesslan',
        )

        data = {**self.form_data, 'mac_address': 'AA:BB:CC:DD:EE:FF', 'changelog_message': 'test'}
        response = self.client.post(self._get_url('add'), data=post_data(data))
        self.assertHttpStatus(response, 302)

        interface = Interface.objects.get(device=data['device'], name=data['name'])
        self.assertIsNotNone(interface.primary_mac_address)
        self.assertEqual(str(interface.primary_mac_address.mac_address), 'AA:BB:CC:DD:EE:FF')

    @override_settings(EXEMPT_VIEW_PERMISSIONS=['*'], EXEMPT_EXCLUDE_MODELS=[])
    def test_mac_address_shortcut_edit(self):
        """
        Submitting the Interface edit form with a mac_address string creates a MACAddress
        and assigns it as primary when none existed before.
        """
        self.add_permissions('dcim.change_interface', 'dcim.add_macaddress')

        instance = Interface.objects.filter(device_id=self.form_data['device']).first()
        self.assertIsNone(instance.primary_mac_address)

        data = {**self.form_data, 'mac_address': '11:22:33:44:55:66', 'changelog_message': 'test'}
        response = self.client.post(self._get_url('edit', instance), data=post_data(data))
        self.assertHttpStatus(response, 302)

        instance.refresh_from_db()
        self.assertIsNotNone(instance.primary_mac_address)
        self.assertEqual(str(instance.primary_mac_address.mac_address), '11:22:33:44:55:66')

    @override_settings(EXEMPT_VIEW_PERMISSIONS=['*'], EXEMPT_EXCLUDE_MODELS=[])
    def test_mac_address_shortcut_clear(self):
        """
        Submitting the Interface edit form with an empty mac_address clears the primary MAC.
        """
        self.add_permissions('dcim.change_interface')

        instance = Interface.objects.filter(device_id=self.form_data['device']).first()
        mac = MACAddress.objects.create(mac_address='AA:BB:CC:DD:EE:FF', assigned_object=instance)
        instance.primary_mac_address = mac
        instance.save()

        data = {**self.form_data, 'mac_address': '', 'changelog_message': 'test'}
        response = self.client.post(self._get_url('edit', instance), data=post_data(data))
        self.assertHttpStatus(response, 302)

        instance.refresh_from_db()
        self.assertIsNone(instance.primary_mac_address)

    @override_settings(EXEMPT_VIEW_PERMISSIONS=['*'])
    def test_bulk_import_omitted_field_validation_error(self):
        """Surface omitted-field validation errors during bulk updates."""
        device = Device.objects.first()
        wireless_interface = Interface.objects.create(
            device=device,
            name='Wireless-22683',
            type=InterfaceTypeChoices.TYPE_80211AC,
            rf_channel_width=Decimal('20.0'),
        )
        self.add_permissions('dcim.add_interface', 'dcim.change_interface')
        csv_data = '\n'.join([
            'id,type',
            f'{wireless_interface.pk},{InterfaceTypeChoices.TYPE_1GE_GBIC}',
        ])
        response = self.client.post(
            self._get_url('bulk_import'),
            data={
                'data': csv_data,
                'format': ImportFormatChoices.CSV,
                'csv_delimiter': CSVDelimiterChoices.AUTO,
            },
        )
        self.assertHttpStatus(response, 200)
        self.assertContains(
            response,
            'rf_channel_width: Channel width may be set only on wireless interfaces.',
        )
        wireless_interface.refresh_from_db()
        self.assertEqual(wireless_interface.type, InterfaceTypeChoices.TYPE_80211AC)
        self.assertEqual(wireless_interface.rf_channel_width, Decimal('20.0'))

    @override_settings(EXEMPT_VIEW_PERMISSIONS=['*'], EXEMPT_EXCLUDE_MODELS=[])
    def test_mac_address_unchanged_edit_without_add_permission(self):
        """
        Editing an unrelated field on an interface with a pre-populated primary MAC, as a user without
        add_macaddress, succeeds: the untouched pre-populated MAC must not require the create permission.
        """
        self.add_permissions('dcim.change_interface')

        instance = Interface.objects.filter(device_id=self.form_data['device']).first()
        mac = MACAddress.objects.create(mac_address='AA:BB:CC:DD:EE:FF', assigned_object=instance)
        instance.primary_mac_address = mac
        instance.save()

        # Re-submit the current primary MAC unchanged while editing an unrelated field.
        data = {
            **self.form_data,
            'mac_address': 'AA:BB:CC:DD:EE:FF',
            'description': 'Updated description',
            'changelog_message': 'test',
        }
        response = self.client.post(self._get_url('edit', instance), data=post_data(data))
        self.assertHttpStatus(response, 302)

        instance.refresh_from_db()
        self.assertEqual(instance.description, 'Updated description')
        self.assertEqual(instance.primary_mac_address_id, mac.pk)

    @override_settings(
        EXEMPT_VIEW_PERMISSIONS=['*'],
        EXEMPT_EXCLUDE_MODELS=[],
        CUSTOM_VALIDATORS={'dcim.macaddress': [{'mac_address': {'regex': '^AA:'}}]},
    )
    def test_mac_address_shortcut_custom_validation_error(self):
        """
        A MAC that fails a custom validator on the edit form is surfaced as a request error, not a 500.
        """
        self.add_permissions('dcim.change_interface', 'dcim.add_macaddress')

        instance = Interface.objects.filter(device_id=self.form_data['device']).first()

        data = {**self.form_data, 'mac_address': 'BB:CC:DD:EE:FF:00', 'changelog_message': 'test'}
        response = self.client.post(self._get_url('edit', instance), data=post_data(data))
        # AbortRequest re-renders the form (200) rather than 500ing; the MAC is not created.
        self.assertHttpStatus(response, 200)
        instance.refresh_from_db()
        self.assertIsNone(instance.primary_mac_address)

    @override_settings(EXEMPT_VIEW_PERMISSIONS=['*'], EXEMPT_EXCLUDE_MODELS=[])
    def test_edit_interface_with_dangling_primary_mac_does_not_500(self):
        """
        An interface with a primary MAC not assigned to it (reachable via direct ORM) must render a
        form error on edit, not a 500. The error is non-field because primary_mac_address is not an
        InterfaceForm field, so a field-keyed error would raise in the form's add_error().
        """
        self.add_permissions('dcim.change_interface')

        instance = Interface.objects.filter(device_id=self.form_data['device']).first()
        dangling = MACAddress.objects.create(mac_address='AA:BB:CC:DD:EE:AA')
        instance.primary_mac_address = dangling
        instance.save()

        data = {**self.form_data, 'description': 'edit attempt', 'changelog_message': 'test'}
        response = self.client.post(self._get_url('edit', instance), data=post_data(data))
        # The invalid form re-renders (200) rather than 500ing.
        self.assertHttpStatus(response, 200)
        self.assertContains(response, 'Only a MAC address assigned to this interface')


class ChannelizedInterfaceViewTestCase(TestCase):
    """
    Test the UI views of a cabled channelized interface, which carries no cable path of its own.
    """
    user_permissions = ('dcim.view_interface', 'dcim.view_cable', 'dcim.view_device')

    @classmethod
    def setUpTestData(cls):
        cls.device = create_test_device('Device 1')
        cls.far_device = create_test_device('Device 2')
        cls.parent, cls.channels = cls._create_channelized_interface('et0', 4)
        cls.far = cls._create_far_interfaces('xe', 4)
        Cable(
            profile=CableProfileChoices.BREAKOUT_1C4P_4C1P,
            a_terminations=[cls.parent],
            b_terminations=cls.far,
        ).save()

    @classmethod
    def _create_channelized_interface(cls, name, channels, device=None):
        """Create a channelized parent interface and its channel subinterfaces."""
        device = device or cls.device
        parent = Interface.objects.create(
            device=device, name=name, type=InterfaceTypeChoices.TYPE_40GE_QSFP_PLUS, channels=channels
        )
        children = [
            Interface.objects.create(
                device=device, name=f'{name}:{i}', type=InterfaceTypeChoices.TYPE_CHANNEL, parent=parent,
                channel_id=i
            )
            for i in range(1, channels + 1)
        ]
        return parent, children

    @classmethod
    def _create_far_interfaces(cls, prefix, count, device=None):
        return [
            Interface.objects.create(
                device=device or cls.far_device, name=f'{prefix}{i}', type=InterfaceTypeChoices.TYPE_10GE_SFP_PLUS
            )
            for i in range(count)
        ]

    def _restrict_interface_view(self, *interfaces):
        """Replace the user's unconstrained view permission for interfaces with one limited to those given."""
        self.remove_permissions('dcim.view_interface')
        obj_perm = ObjectPermission.objects.create(
            name='Visible interfaces',
            actions=['view'],
            constraints={'id__in': [interface.pk for interface in interfaces]},
        )
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ContentType.objects.get_for_model(Interface))

    def _get_channel_row(self, response, channel):
        """Return the HTML of the connection panel's table row for the given channel."""
        trace_url = reverse('dcim:interface_trace', kwargs={'pk': channel.pk})
        rows = [
            row.split('</tr>')[0] for row in response.content.decode().split('<tr>') if trace_url in row
        ]
        self.assertEqual(len(rows), 1)
        return rows[0]

    @tag('regression')  # Issue #23491
    def test_connection_panel_shows_channel_paths(self):
        response = self.client.get(self.parent.get_absolute_url())
        self.assertHttpStatus(response, 200)

        # The parent has no path of its own, so the panel reports each channel's path instead
        self.assertNotContains(response, 'Not Reachable')
        self.assertContains(response, 'Reachable', count=4)

        # Each row pairs a channel with its own endpoint (and no other)
        for channel, far in zip(self.channels, self.far):
            row = self._get_channel_row(response, channel)
            self.assertIn(f'<td>{channel.channel_id}</td>', row)
            self.assertIn(f'href="{channel.get_absolute_url()}"', row)
            self.assertIn(f'href="{self.far_device.get_absolute_url()}"', row)
            for interface in self.far:
                self.assertEqual(f'href="{interface.get_absolute_url()}"' in row, interface == far)

    def test_channel_count_does_not_affect_query_count(self):
        counts = {}
        for name, channels, profile in (
            ('et1', 2, CableProfileChoices.BREAKOUT_1C2P_2C1P),
            ('et2', 8, CableProfileChoices.BREAKOUT_1C8P_8C1P),
        ):
            # An unnamed device is labeled by its device type and manufacturer
            for named in (True, False):
                parent, _ = self._create_channelized_interface(f'{name}-{named}', channels)
                # Terminate each channel on a different device
                far_devices = [
                    Device.objects.create(
                        name=f'{name} far {i}' if named else None,
                        site=self.far_device.site,
                        device_type=self.far_device.device_type,
                        role=self.far_device.role,
                    )
                    for i in range(channels)
                ]
                far = [self._create_far_interfaces('xe', 1, device=device)[0] for device in far_devices]
                Cable(profile=profile, a_terminations=[parent], b_terminations=far).save()

                for url in (parent.get_absolute_url(), reverse('dcim:interface_trace', kwargs={'pk': parent.pk})):
                    # Warm any caches so that only the per-request queries are counted
                    self.client.get(url)
                    with CaptureQueriesContext(connection) as queries:
                        response = self.client.get(url)
                    self.assertHttpStatus(response, 200)
                    counts.setdefault((named, url.endswith('/trace/')), []).append(len(queries))

        for (named, is_trace), (few, many) in counts.items():
            with self.subTest(named=named, trace=is_trace):
                self.assertEqual(few, many)

    @tag('regression')  # Issue #23491
    def test_trace_lists_channel_paths(self):
        url = reverse('dcim:interface_trace', kwargs={'pk': self.parent.pk})
        channel_paths = [channel.path for channel in Interface.objects.filter(parent=self.parent)]
        self.assertNotIn(None, channel_paths)

        response = self.client.get(url)
        self.assertHttpStatus(response, 200)
        self.assertNotContains(response, 'No paths found')
        self.assertCountEqual(response.context['related_paths'], channel_paths)
        self.assertIn(response.context['path'], channel_paths)

        # A specific channel's path may be selected
        response = self.client.get(url, {'cablepath_id': channel_paths[2].pk})
        self.assertEqual(response.context['path'], channel_paths[2])

    def test_trace_orders_paths_by_channel(self):
        # Retrace the first channel so that its path is the most recently created
        channel = Interface.objects.get(pk=self.channels[0].pk)
        channel.path.delete()
        create_cablepaths([Interface.objects.get(pk=channel.pk)])
        channel_paths = [
            channel.path for channel in Interface.objects.filter(parent=self.parent).order_by('channel_id')
        ]
        self.assertEqual(max(path.pk for path in channel_paths), channel_paths[0].pk)

        url = reverse('dcim:interface_trace', kwargs={'pk': self.parent.pk})
        response = self.client.get(url)
        self.assertEqual(list(response.context['related_paths']), channel_paths)
        self.assertEqual(response.context['path'], channel_paths[0])

    def test_channel_paths_respect_view_permission(self):
        # Replace the unconstrained permission with one which excludes the last two channels
        hidden = self.channels[2:]
        self._restrict_interface_view(self.parent, *self.channels[:2], *self.far)

        response = self.client.get(self.parent.get_absolute_url())
        self.assertHttpStatus(response, 200)
        for channel in self.channels[:2]:
            self.assertContains(response, reverse('dcim:interface_trace', kwargs={'pk': channel.pk}))
        for channel in hidden:
            self.assertNotContains(response, reverse('dcim:interface_trace', kwargs={'pk': channel.pk}))

        response = self.client.get(reverse('dcim:interface_trace', kwargs={'pk': self.parent.pk}))
        self.assertHttpStatus(response, 200)
        visible_paths = [Interface.objects.get(pk=channel.pk).path for channel in self.channels[:2]]
        self.assertEqual(list(response.context['related_paths']), visible_paths)

        # A hidden channel's path must not be selectable
        hidden_path = Interface.objects.get(pk=hidden[0].pk).path
        response = self.client.get(
            reverse('dcim:interface_trace', kwargs={'pk': self.parent.pk}), {'cablepath_id': hidden_path.pk}
        )
        self.assertEqual(response.context['path'], visible_paths[0])

    def test_channel_endpoints_shown_without_far_end_view_permission(self):
        near, far = self._create_far_interfaces('ge', 2)
        Cable(a_terminations=[near], b_terminations=[far]).save()

        # The user may view the near-end interfaces, but none of those at the far end
        self._restrict_interface_view(self.parent, *self.channels, near)

        # A non-channelized interface lists its path endpoint regardless of the user's permission to view it
        response = self.client.get(near.get_absolute_url())
        self.assertHttpStatus(response, 200)
        self.assertContains(response, f'href="{far.get_absolute_url()}"')

        # Each channel does likewise
        response = self.client.get(self.parent.get_absolute_url())
        self.assertHttpStatus(response, 200)
        for channel, far in zip(self.channels, self.far):
            self.assertIn(f'href="{far.get_absolute_url()}"', self._get_channel_row(response, channel))

    def test_trace_ignores_invalid_cablepath_id(self):
        url = reverse('dcim:interface_trace', kwargs={'pk': self.parent.pk})
        first_path = Interface.objects.get(pk=self.channels[0].pk).path

        # A path belonging to another interface must not be selectable
        near, far = self._create_far_interfaces('ge', 2)
        Cable(a_terminations=[near], b_terminations=[far]).save()
        foreign_path = Interface.objects.get(pk=near.pk).path
        self.assertIsNotNone(foreign_path)

        for cablepath_id in (foreign_path.pk, 'invalid'):
            response = self.client.get(url, {'cablepath_id': cablepath_id})
            self.assertHttpStatus(response, 200)
            self.assertEqual(response.context['path'], first_path)

    def test_partially_cabled_far_end(self):
        parent, channels = self._create_channelized_interface('et1', 4)
        far = self._create_far_interfaces('te', 2)
        Cable(
            profile=CableProfileChoices.BREAKOUT_1C4P_4C1P,
            a_terminations=[parent],
            b_terminations=far,
        ).save()

        response = self.client.get(parent.get_absolute_url())
        self.assertHttpStatus(response, 200)
        self.assertContains(response, 'Not Reachable', count=2)
        for channel in channels:
            self.assertContains(response, reverse('dcim:interface_trace', kwargs={'pk': channel.pk}))
        for interface in far:
            self.assertContains(response, f'href="{interface.get_absolute_url()}"')

    def test_missing_channel_interfaces(self):
        parent = Interface.objects.create(
            device=self.device, name='et1', type=InterfaceTypeChoices.TYPE_40GE_QSFP_PLUS, channels=4
        )
        Cable(
            profile=CableProfileChoices.BREAKOUT_1C4P_4C1P,
            a_terminations=[parent],
            b_terminations=self._create_far_interfaces('te', 4),
        ).save()

        response = self.client.get(parent.get_absolute_url())
        self.assertHttpStatus(response, 200)
        self.assertContains(response, 'No channel interfaces found')

        response = self.client.get(reverse('dcim:interface_trace', kwargs={'pk': parent.pk}))
        self.assertHttpStatus(response, 200)
        self.assertIsNone(response.context['path'])
        self.assertContains(response, 'No paths found')

    def test_unprofiled_cable(self):
        parent, channels = self._create_channelized_interface('et1', 4)
        far = self._create_far_interfaces('te', 1)
        Cable(a_terminations=[parent], b_terminations=far).save()
        trace_url = reverse('dcim:interface_trace', kwargs={'pk': parent.pk})

        # An unprofiled cable carries no per-channel paths, so the panel explains why instead of listing channels
        response = self.client.get(parent.get_absolute_url())
        self.assertHttpStatus(response, 200)
        self.assertContains(response, 'A cable profile is required to trace individual channels.')
        self.assertNotContains(response, 'Not Reachable')
        self.assertNotContains(response, trace_url)

        response = self.client.get(trace_url)
        self.assertHttpStatus(response, 200)
        self.assertIsNone(response.context['path'])

    def test_non_channelized_interface(self):
        near, far = self._create_far_interfaces('ge', 2)
        Cable(a_terminations=[near], b_terminations=[far]).save()

        response = self.client.get(near.get_absolute_url())
        self.assertHttpStatus(response, 200)
        self.assertContains(response, reverse('dcim:interface_trace', kwargs={'pk': near.pk}))
        self.assertContains(response, 'Reachable', count=1)
        self.assertNotContains(response, 'Not Reachable')
        self.assertContains(response, f'href="{far.get_absolute_url()}"')


class FrontPortTestCase(ViewTestCases.DeviceComponentViewTestCase):
    model = FrontPort
    bulk_create_permissions = ('dcim.view_device', 'dcim.view_rearport', 'extras.view_tag')
    validation_excluded_fields = ('name', 'label', 'rear_port')

    @classmethod
    def setUpTestData(cls):
        device = create_test_device('Device 1')

        rear_ports = (
            RearPort(device=device, name='Rear Port 1'),
            RearPort(device=device, name='Rear Port 2'),
            RearPort(device=device, name='Rear Port 3'),
            RearPort(device=device, name='Rear Port 4'),
            RearPort(device=device, name='Rear Port 5'),
            RearPort(device=device, name='Rear Port 6'),
        )
        RearPort.objects.bulk_create(rear_ports)

        front_ports = (
            FrontPort(device=device, name='Front Port 1'),
            FrontPort(device=device, name='Front Port 2'),
            FrontPort(device=device, name='Front Port 3'),
        )
        FrontPort.objects.bulk_create(front_ports)
        PortMapping.objects.bulk_create([
            PortMapping(device=device, front_port=front_ports[0], rear_port=rear_ports[0]),
            PortMapping(device=device, front_port=front_ports[1], rear_port=rear_ports[1]),
            PortMapping(device=device, front_port=front_ports[2], rear_port=rear_ports[2]),
        ])

        tags = create_tags('Alpha', 'Bravo', 'Charlie')

        cls.form_data = {
            'device': device.pk,
            'name': 'Front Port X',
            'type': PortTypeChoices.TYPE_8P8C,
            'positions': 1,
            'rear_ports': [f'{rear_ports[3].pk}:1'],
            'description': 'New description',
            'tags': [t.pk for t in tags],
        }

        cls.bulk_create_data = {
            'device': device.pk,
            'name': 'Front Port [4-6]',
            'type': PortTypeChoices.TYPE_8P8C,
            'positions': 1,
            'rear_ports': [f'{rp.pk}:1' for rp in rear_ports[3:6]],
            'description': 'New description',
            'tags': [t.pk for t in tags],
        }

        cls.bulk_edit_data = {
            'type': PortTypeChoices.TYPE_8P8C,
            'description': 'New description',
        }

        cls.csv_data = (
            "device,name,type,positions,rear_port,rear_port_position",
            "Device 1,Front Port 4,8p8c,1,Rear Port 4,1",
            "Device 1,Front Port 5,8p8c,1,Rear Port 5,1",
            "Device 1,Front Port 6,8p8c,1,Rear Port 6,1",
        )

        cls.csv_update_data = (
            "id,name,description",
            f"{front_ports[0].pk},Front Port 7,New description7",
            f"{front_ports[1].pk},Front Port 8,New description8",
            f"{front_ports[2].pk},Front Port 9,New description9",
        )

    def test_bulk_import_objects_with_permission(self):
        # Importing front ports with a rear_port (and position) should create the corresponding PortMapping
        def check_port_mappings(scenario_name):
            front_port = FrontPort.objects.get(name='Front Port 4')
            mapping = PortMapping.objects.get(front_port=front_port)
            self.assertEqual(mapping.rear_port.name, 'Rear Port 4')
            self.assertEqual(mapping.front_port_position, 1)
            self.assertEqual(mapping.rear_port_position, 1)

        super().test_bulk_import_objects_with_permission(post_import_callback=check_port_mappings)

    @override_settings(EXEMPT_VIEW_PERMISSIONS=['*'], EXEMPT_EXCLUDE_MODELS=[])
    def test_bulk_import_rear_port_position_exceeds_capacity(self):
        # A rear_port_position beyond the rear port's capacity is rejected without creating the front port
        self.add_permissions('dcim.add_frontport')
        csv_data = (
            "device,name,type,positions,rear_port,rear_port_position",
            "Device 1,Front Port 10,8p8c,1,Rear Port 4,2",
        )
        response = self.client.post(self._get_url('bulk_import'), {
            'data': '\n'.join(csv_data),
            'format': ImportFormatChoices.CSV,
            'csv_delimiter': CSVDelimiterChoices.AUTO,
        })
        self.assertEqual(response.status_code, 200)
        self.assertFalse(FrontPort.objects.filter(name='Front Port 10').exists())

    @override_settings(EXEMPT_VIEW_PERMISSIONS=['*'], EXEMPT_EXCLUDE_MODELS=[])
    def test_bulk_import_rear_port_position_occupied(self):
        # An already-occupied rear port position is rejected (rather than raising an IntegrityError)
        self.add_permissions('dcim.add_frontport')
        csv_data = (
            "device,name,type,positions,rear_port,rear_port_position",
            "Device 1,Front Port 10,8p8c,1,Rear Port 1,1",
        )
        response = self.client.post(self._get_url('bulk_import'), {
            'data': '\n'.join(csv_data),
            'format': ImportFormatChoices.CSV,
            'csv_delimiter': CSVDelimiterChoices.AUTO,
        })
        self.assertEqual(response.status_code, 200)
        self.assertFalse(FrontPort.objects.filter(name='Front Port 10').exists())

    def test_create_multiple_objects_with_multiple_positions(self):
        """
        Check that bulk creation gives each generated front port its own slice of the selected mappings.
        """
        device = Device.objects.get(name='Device 1')
        rear_ports = (
            RearPort(device=device, name='Rear Port 7', positions=2),
            RearPort(device=device, name='Rear Port 8', positions=2),
        )
        RearPort.objects.bulk_create(rear_ports)
        self.add_permissions('dcim.add_frontport', 'dcim.view_device', 'dcim.view_rearport')

        response = self.client.post(self._get_url('add'), post_data({
            'device': device.pk,
            'name': 'Multi Port [1-2]',
            'type': PortTypeChoices.TYPE_8P8C,
            'positions': 2,
            'rear_ports': [
                f'{rear_ports[0].pk}:1',
                f'{rear_ports[0].pk}:2',
                f'{rear_ports[1].pk}:1',
                f'{rear_ports[1].pk}:2',
            ],
        }))

        self.assertHttpStatus(response, 302)
        for front_port_name, rear_port in (('Multi Port 1', rear_ports[0]), ('Multi Port 2', rear_ports[1])):
            front_port = FrontPort.objects.get(device=device, name=front_port_name)
            self.assertEqual(front_port.positions, 2)
            self.assertEqual(
                [
                    (m.front_port_position, m.rear_port_id, m.rear_port_position)
                    for m in front_port.mappings.order_by('front_port_position')
                ],
                [(1, rear_port.pk, 1), (2, rear_port.pk, 2)]
            )

    @tag('regression')  # Issue #23585
    def test_add_front_port_excludes_restricted_rear_ports(self):
        """
        The front port form only offers and accepts rear ports the user can view.
        """
        device = Device.objects.get(name='Device 1')
        visible_rear_port = RearPort.objects.create(device=device, name='Visible Rear Port')
        hidden_rear_port = RearPort.objects.create(device=device, name='Hidden Rear Port')

        obj_perm = ObjectPermission(
            name='Test permission',
            actions=['view'],
            constraints={'pk': visible_rear_port.pk},
        )
        obj_perm.save()
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(RearPort))
        self.add_permissions('dcim.add_frontport', 'dcim.view_device')
        url = reverse('dcim:frontport_add')
        data = {
            'device': device.pk,
            'name': 'Restricted Front Port',
            'type': PortTypeChoices.TYPE_8P8C,
            'positions': 1,
        }

        # Creation rejects the hidden rear port
        response = self.client.post(url, data=post_data({**data, 'rear_ports': [f'{hidden_rear_port.pk}:1']}))
        self.assertHttpStatus(response, 200)
        self.assertIn('rear_ports', response.context['form'].errors)
        self.assertFalse(FrontPort.objects.filter(name='Restricted Front Port').exists())

        # The form offers only the visible rear port
        response = self.client.get(url, {'device': device.pk})
        self.assertContains(response, visible_rear_port.name)
        self.assertNotContains(response, hidden_rear_port.name)

        # A visible rear port is accepted
        response = self.client.post(url, data=post_data({**data, 'rear_ports': [f'{visible_rear_port.pk}:1']}))
        self.assertHttpStatus(response, 302)
        self.assertTrue(
            PortMapping.objects.filter(front_port__name='Restricted Front Port', rear_port=visible_rear_port).exists()
        )

    def test_trace(self):
        self.add_permissions(
            'dcim.view_frontport',
            'dcim.view_rearport',
            'dcim.view_interface',
            'dcim.view_cable',
            'dcim.view_device',
        )
        frontport = FrontPort.objects.first()
        interface = Interface.objects.create(
            device=frontport.device,
            name='Interface 1'
        )
        Cable(a_terminations=[frontport], b_terminations=[interface]).save()

        response = self.client.get(reverse('dcim:frontport_trace', kwargs={'pk': frontport.pk}))
        self.assertHttpStatus(response, 200)


class RearPortTestCase(ViewTestCases.DeviceComponentViewTestCase):
    model = RearPort
    bulk_create_permissions = ('dcim.view_device', 'extras.view_tag')
    validation_excluded_fields = ('name', 'label')

    @classmethod
    def setUpTestData(cls):
        device = create_test_device('Device 1')

        rear_ports = (
            RearPort(device=device, name='Rear Port 1'),
            RearPort(device=device, name='Rear Port 2'),
            RearPort(device=device, name='Rear Port 3'),
        )
        RearPort.objects.bulk_create(rear_ports)

        tags = create_tags('Alpha', 'Bravo', 'Charlie')

        cls.form_data = {
            'device': device.pk,
            'name': 'Rear Port X',
            'type': PortTypeChoices.TYPE_8P8C,
            'positions': 3,
            'description': 'A rear port',
            'tags': [t.pk for t in tags],
        }

        cls.bulk_create_data = {
            'device': device.pk,
            'name': 'Rear Port [4-6]',
            'type': PortTypeChoices.TYPE_8P8C,
            'positions': 3,
            'description': 'A rear port',
            'tags': [t.pk for t in tags],
        }

        cls.bulk_edit_data = {
            'type': PortTypeChoices.TYPE_8P8C,
            'description': 'New description',
        }

        cls.csv_data = (
            "device,name,type,positions",
            "Device 1,Rear Port 4,8p8c,1",
            "Device 1,Rear Port 5,8p8c,1",
            "Device 1,Rear Port 6,8p8c,1",
        )

        cls.csv_update_data = (
            "id,name,description",
            f"{rear_ports[0].pk},Rear Port 7,New description7",
            f"{rear_ports[1].pk},Rear Port 8,New description8",
            f"{rear_ports[2].pk},Rear Port 9,New description9",
        )

    def test_trace(self):
        self.add_permissions(
            'dcim.view_rearport',
            'dcim.view_frontport',
            'dcim.view_interface',
            'dcim.view_cable',
            'dcim.view_device',
        )
        rearport = RearPort.objects.first()
        interface = Interface.objects.create(
            device=rearport.device,
            name='Interface 1'
        )
        Cable(a_terminations=[rearport], b_terminations=[interface]).save()

        response = self.client.get(reverse('dcim:rearport_trace', kwargs={'pk': rearport.pk}))
        self.assertHttpStatus(response, 200)


class ModuleBayTestCase(ViewTestCases.DeviceComponentViewTestCase):
    model = ModuleBay
    bulk_create_permissions = ('dcim.view_device', 'extras.view_tag')
    validation_excluded_fields = ('name', 'label')

    @classmethod
    def setUpTestData(cls):
        device = create_test_device('Device 1')

        module_bays = (
            ModuleBay(device=device, name='Module Bay 1'),
            ModuleBay(device=device, name='Module Bay 2'),
            ModuleBay(device=device, name='Module Bay 3'),
        )
        for module_bay in module_bays:
            module_bay.save()

        tags = create_tags('Alpha', 'Bravo', 'Charlie')

        cls.form_data = {
            'device': device.pk,
            'name': 'Module Bay X',
            'description': 'A device bay',
            'tags': [t.pk for t in tags],
        }

        cls.bulk_create_data = {
            'device': device.pk,
            'name': 'Module Bay [4-6]',
            'description': 'A module bay',
            'tags': [t.pk for t in tags],
        }

        cls.bulk_edit_data = {
            'description': 'New description',
        }

        cls.csv_data = (
            "device,name",
            "Device 1,Module Bay 4",
            "Device 1,Module Bay 5",
            "Device 1,Module Bay 6",
        )

        cls.csv_update_data = (
            "id,name,description",
            f"{module_bays[0].pk},Module Bay 7,New description7",
            f"{module_bays[1].pk},Module Bay 8,New description8",
            f"{module_bays[2].pk},Module Bay 9,New description9",
        )

    @tag('regression')  # Issue #22773
    def test_bulk_add_module_bays_to_devices(self):
        """
        Bulk-adding module bays expands the name pattern per device and applies enabled to every new bay.
        """
        self.add_permissions('dcim.add_modulebay', 'dcim.view_device')
        device1 = Device.objects.get(name='Device 1')
        device2 = create_test_device('Device 2')
        initial_count = self._get_queryset().count()

        # An unchecked box is not submitted by the browser at all
        request = {
            'path': reverse('dcim:device_bulk_add_modulebay'),
            'data': post_data({
                'pk': [device1.pk, device2.pk],
                'name': 'PCI-Slot[1-2]',
                '_create': True,
            }),
        }
        response = self.client.post(**request)
        self.assertHttpStatus(response, 302)
        self.assertEqual(
            list(
                ModuleBay.objects.filter(name__startswith='PCI-Slot')
                .order_by('device_id', 'name')
                .values_list('device_id', 'name', 'enabled')
            ),
            [
                (device1.pk, 'PCI-Slot1', False),
                (device1.pk, 'PCI-Slot2', False),
                (device2.pk, 'PCI-Slot1', False),
                (device2.pk, 'PCI-Slot2', False),
            ]
        )

        # A checked box applies True to every bay created
        request = {
            'path': reverse('dcim:device_bulk_add_modulebay'),
            'data': post_data({
                'pk': [device1.pk, device2.pk],
                'name': 'PSU-Slot[1-2]',
                'enabled': True,
                '_create': True,
            }),
        }
        response = self.client.post(**request)
        self.assertHttpStatus(response, 302)
        self.assertEqual(
            list(
                ModuleBay.objects.filter(name__startswith='PSU-Slot')
                .order_by('device_id', 'name')
                .values_list('device_id', 'name', 'enabled')
            ),
            [
                (device1.pk, 'PSU-Slot1', True),
                (device1.pk, 'PSU-Slot2', True),
                (device2.pk, 'PSU-Slot1', True),
                (device2.pk, 'PSU-Slot2', True),
            ]
        )

        self.assertEqual(initial_count + 8, self._get_queryset().count())

    @tag('regression')  # Issue #22961
    def test_bulk_edit_module_bay_types(self):
        """
        Bulk edit adds and removes bay types per object, leaving each object's other assignments intact.
        """
        self.add_permissions(
            'dcim.view_modulebay',
            'dcim.change_modulebay',
            'dcim.view_modulebaytype',
        )

        kept_types = (
            ModuleBayType.objects.create(name='Kept Type 1', slug='kept-type-1'),
            ModuleBayType.objects.create(name='Kept Type 2', slug='kept-type-2'),
        )
        removed_type = ModuleBayType.objects.create(name='Removed Type', slug='removed-type')
        added_type = ModuleBayType.objects.create(name='Added Type', slug='added-type')

        # Differing starting sets prove a per-object delta rather than a wholesale replacement
        module_bays = list(ModuleBay.objects.order_by('pk')[:2])
        for module_bay, kept_type in zip(module_bays, kept_types):
            module_bay.module_bay_types.set((kept_type, removed_type))

        pk_list = [module_bay.pk for module_bay in module_bays]

        response = self.client.post(self._get_url('bulk_edit'), post_data({
            'pk': pk_list,
            'add_module_bay_types': [added_type.pk],
            'remove_module_bay_types': [removed_type.pk],
            '_apply': True,
        }))
        self.assertHttpStatus(response, 302)

        for module_bay, kept_type in zip(module_bays, kept_types):
            self.assertEqual(
                set(module_bay.module_bay_types.values_list('pk', flat=True)),
                {kept_type.pk, added_type.pk},
            )


class DeviceBayTestCase(ViewTestCases.DeviceComponentViewTestCase):
    model = DeviceBay
    bulk_create_permissions = ('dcim.view_device', 'extras.view_tag')
    validation_excluded_fields = ('name', 'label')

    @classmethod
    def setUpTestData(cls):
        device = create_test_device('Device 1')

        # Update the DeviceType subdevice role to allow adding DeviceBays
        DeviceType.objects.update(subdevice_role=SubdeviceRoleChoices.ROLE_PARENT)

        device_bays = (
            DeviceBay(device=device, name='Device Bay 1'),
            DeviceBay(device=device, name='Device Bay 2'),
            DeviceBay(device=device, name='Device Bay 3'),
        )
        DeviceBay.objects.bulk_create(device_bays)

        tags = create_tags('Alpha', 'Bravo', 'Charlie')

        cls.form_data = {
            'device': device.pk,
            'name': 'Device Bay X',
            'description': 'A device bay',
            'tags': [t.pk for t in tags],
        }

        cls.bulk_create_data = {
            'device': device.pk,
            'name': 'Device Bay [4-6]',
            'description': 'A device bay',
            'tags': [t.pk for t in tags],
        }

        cls.bulk_edit_data = {
            'description': 'New description',
        }

        cls.csv_data = (
            "device,name",
            "Device 1,Device Bay 4",
            "Device 1,Device Bay 5",
            "Device 1,Device Bay 6",
        )

        cls.csv_update_data = (
            "id,name,description",
            f"{device_bays[0].pk},Device Bay 7,New description7",
            f"{device_bays[1].pk},Device Bay 8,New description8",
            f"{device_bays[2].pk},Device Bay 9,New description9",
        )


class InventoryItemTestCase(ViewTestCases.DeviceComponentViewTestCase):
    model = InventoryItem
    bulk_create_permissions = (
        'dcim.view_device', 'dcim.view_inventoryitemrole', 'dcim.view_manufacturer', 'extras.view_tag',
    )
    validation_excluded_fields = ('name', 'label')

    @classmethod
    def setUpTestData(cls):
        device = create_test_device('Device 1')
        manufacturer, _ = Manufacturer.objects.get_or_create(name='Manufacturer 1', slug='manufacturer-1')

        roles = (
            InventoryItemRole(name='Inventory Item Role 1', slug='inventory-item-role-1'),
            InventoryItemRole(name='Inventory Item Role 2', slug='inventory-item-role-2'),
        )
        InventoryItemRole.objects.bulk_create(roles)

        inventory_item1 = InventoryItem.objects.create(
            device=device, name='Inventory Item 1', role=roles[0], manufacturer=manufacturer
        )
        inventory_item2 = InventoryItem.objects.create(
            device=device, name='Inventory Item 2', role=roles[0], manufacturer=manufacturer
        )
        inventory_item3 = InventoryItem.objects.create(
            device=device, name='Inventory Item 3', role=roles[0], manufacturer=manufacturer
        )

        tags = create_tags('Alpha', 'Bravo', 'Charlie')

        cls.form_data = {
            'device': device.pk,
            'role': roles[1].pk,
            'manufacturer': manufacturer.pk,
            'name': 'Inventory Item X',
            'parent': None,
            'discovered': False,
            'part_id': '123456',
            'serial': '123ABC',
            'asset_tag': 'ABC123',
            'status': InventoryItemStatusChoices.STATUS_ACTIVE,
            'description': 'An inventory item',
            'tags': [t.pk for t in tags],
        }

        cls.bulk_create_data = {
            'device': device.pk,
            'name': 'Inventory Item [4-6]',
            'role': roles[1].pk,
            'manufacturer': manufacturer.pk,
            'parent': None,
            'discovered': False,
            'part_id': '123456',
            'serial': '123ABC',
            'status': InventoryItemStatusChoices.STATUS_ACTIVE,
            'description': 'An inventory item',
            'tags': [t.pk for t in tags],
        }

        cls.bulk_edit_data = {
            'role': roles[1].pk,
            'part_id': '123456',
            'description': 'New description',
        }

        cls.csv_data = (
            "device,name,parent,status",
            "Device 1,Inventory Item 4,Inventory Item 1,active",
            "Device 1,Inventory Item 5,Inventory Item 2,planned",
            "Device 1,Inventory Item 6,Inventory Item 3,failed",
        )

        cls.csv_update_data = (
            "id,name,description",
            f"{inventory_item1.pk},Inventory Item 7,New description7",
            f"{inventory_item2.pk},Inventory Item 8,New description8",
            f"{inventory_item3.pk},Inventory Item 9,New description9",
        )


class InventoryItemRoleTestCase(ViewTestCases.OrganizationalObjectViewTestCase):
    model = InventoryItemRole

    @classmethod
    def setUpTestData(cls):

        inventory_item_roles = (
            InventoryItemRole(name='Inventory Item Role 1', slug='inventory-item-role-1'),
            InventoryItemRole(name='Inventory Item Role 2', slug='inventory-item-role-2'),
            InventoryItemRole(name='Inventory Item Role 3', slug='inventory-item-role-3'),
        )
        InventoryItemRole.objects.bulk_create(inventory_item_roles)

        tags = create_tags('Alpha', 'Bravo', 'Charlie')

        cls.form_data = {
            'name': 'Inventory Item Role X',
            'slug': 'inventory-item-role-x',
            'color': 'c0c0c0',
            'description': 'New inventory item role',
            'tags': [t.pk for t in tags],
        }

        cls.csv_data = (
            "name,slug,color",
            "Inventory Item Role 4,inventory-item-role-4,ff0000",
            "Inventory Item Role 5,inventory-item-role-5,00ff00",
            "Inventory Item Role 6,inventory-item-role-6,0000ff",
        )

        cls.csv_update_data = (
            "id,name,description",
            f"{inventory_item_roles[0].pk},Inventory Item Role 7,New description7",
            f"{inventory_item_roles[1].pk},Inventory Item Role 8,New description8",
            f"{inventory_item_roles[2].pk},Inventory Item Role 9,New description9",
        )

        cls.bulk_edit_data = {
            'color': '00ff00',
            'description': 'New description',
        }


class CableBundleTestCase(ViewTestCases.PrimaryObjectViewTestCase):
    model = CableBundle

    @classmethod
    def setUpTestData(cls):
        cable_bundles = (
            CableBundle(name='Cable Bundle 1'),
            CableBundle(name='Cable Bundle 2'),
            CableBundle(name='Cable Bundle 3'),
        )
        CableBundle.objects.bulk_create(cable_bundles)

        tags = create_tags('Alpha', 'Bravo', 'Charlie')

        cls.form_data = {
            'name': 'Cable Bundle X',
            'description': 'A test bundle',
            'tags': [t.pk for t in tags],
        }

        cls.csv_data = (
            "name,description",
            "Cable Bundle 4,Fourth bundle",
            "Cable Bundle 5,Fifth bundle",
            "Cable Bundle 6,",
        )

        cls.csv_update_data = (
            "id,name,description",
            f"{cable_bundles[0].pk},Cable Bundle 7,New description7",
            f"{cable_bundles[1].pk},Cable Bundle 8,New description8",
            f"{cable_bundles[2].pk},Cable Bundle 9,New description9",
        )

        cls.bulk_edit_data = {
            'description': 'New description',
        }


# TODO: Change base class to PrimaryObjectViewTestCase
# Blocked by lack of common creation view for cables (termination A must be initialized)
class CableTestCase(
    ViewTestCases.GetObjectViewTestCase,
    ViewTestCases.GetObjectChangelogViewTestCase,
    ViewTestCases.EditObjectViewTestCase,
    ViewTestCases.DeleteObjectViewTestCase,
    ViewTestCases.ListObjectsViewTestCase,
    ViewTestCases.BulkImportObjectsViewTestCase,
    ViewTestCases.BulkEditObjectsViewTestCase,
    ViewTestCases.BulkDeleteObjectsViewTestCase
):
    model = Cable

    @classmethod
    def setUpTestData(cls):

        sites = (
            Site(name='Site 1', slug='site-1'),
            Site(name='Site 2', slug='site-2'),
        )
        Site.objects.bulk_create(sites)
        manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1')
        devicetype = DeviceType.objects.create(model='Device Type 1', manufacturer=manufacturer)
        role = DeviceRole.objects.create(name='Device Role 1', slug='device-role-1')
        vc = VirtualChassis.objects.create(name='Virtual Chassis')

        # NOTE: By design, NetBox now allows for the creation of devices with the same name if they belong to
        # different sites.
        # The CSV test below demonstrates that devices with identical names on different sites can be created
        # and referenced successfully.
        devices = (
            # Create 'Device 1' assigned to 'Site 1'
            Device(name='Device 1', site=sites[0], device_type=devicetype, role=role),
            Device(name='Device 2', site=sites[0], device_type=devicetype, role=role),
            Device(name='Device 3', site=sites[0], device_type=devicetype, role=role),
            Device(name='Device 4', site=sites[0], device_type=devicetype, role=role),
            # Create 'Device 1' assigned to 'Site 2' (allowed since the site is different)
            Device(name='Device 1', site=sites[1], device_type=devicetype, role=role),
            Device(name='Device 5', site=sites[1], device_type=devicetype, role=role),
        )
        Device.objects.bulk_create(devices)

        vc.members.set((devices[0], devices[1], devices[2]))
        vc.master = devices[0]
        vc.save()

        interfaces = (
            # Device 1, Site 1
            Interface(device=devices[0], name='Interface 1', type=InterfaceTypeChoices.TYPE_1GE_FIXED),
            Interface(device=devices[0], name='Interface 2', type=InterfaceTypeChoices.TYPE_1GE_FIXED),
            Interface(device=devices[0], name='Interface 3', type=InterfaceTypeChoices.TYPE_1GE_FIXED),
            # Device 2, Site 1
            Interface(device=devices[1], name='Interface 1', type=InterfaceTypeChoices.TYPE_1GE_FIXED),
            Interface(device=devices[1], name='Interface 2', type=InterfaceTypeChoices.TYPE_1GE_FIXED),
            Interface(device=devices[1], name='Interface 3', type=InterfaceTypeChoices.TYPE_1GE_FIXED),
            # Device 3, Site 1
            Interface(device=devices[2], name='Interface 1', type=InterfaceTypeChoices.TYPE_1GE_FIXED),
            Interface(device=devices[2], name='Interface 2', type=InterfaceTypeChoices.TYPE_1GE_FIXED),
            Interface(device=devices[2], name='Interface 3', type=InterfaceTypeChoices.TYPE_1GE_FIXED),
            # Device 3, Site 1
            Interface(device=devices[3], name='Interface 1', type=InterfaceTypeChoices.TYPE_1GE_FIXED),
            Interface(device=devices[3], name='Interface 2', type=InterfaceTypeChoices.TYPE_1GE_FIXED),
            Interface(device=devices[3], name='Interface 3', type=InterfaceTypeChoices.TYPE_1GE_FIXED),
            # Device 1, Site 2
            Interface(device=devices[4], name='Interface 1', type=InterfaceTypeChoices.TYPE_1GE_FIXED),
            Interface(device=devices[4], name='Interface 2', type=InterfaceTypeChoices.TYPE_1GE_FIXED),
            Interface(device=devices[4], name='Interface 3', type=InterfaceTypeChoices.TYPE_1GE_FIXED),

            # Device 1, Site 2
            Interface(device=devices[5], name='Interface 1', type=InterfaceTypeChoices.TYPE_1GE_FIXED),
            Interface(device=devices[5], name='Interface 2', type=InterfaceTypeChoices.TYPE_1GE_FIXED),
            Interface(device=devices[5], name='Interface 3', type=InterfaceTypeChoices.TYPE_1GE_FIXED),

            Interface(device=devices[1], name='Device 2 Interface', type=InterfaceTypeChoices.TYPE_1GE_FIXED),
            Interface(device=devices[2], name='Device 3 Interface', type=InterfaceTypeChoices.TYPE_1GE_FIXED),
            Interface(device=devices[4], name='Interface 4', type=InterfaceTypeChoices.TYPE_1GE_FIXED),
            Interface(device=devices[4], name='Interface 5', type=InterfaceTypeChoices.TYPE_1GE_FIXED),
        )
        Interface.objects.bulk_create(interfaces)

        cable1 = Cable(a_terminations=[interfaces[0]], b_terminations=[interfaces[3]], type=CableTypeChoices.TYPE_CAT6)
        cable1.save()
        cable2 = Cable(a_terminations=[interfaces[1]], b_terminations=[interfaces[4]], type=CableTypeChoices.TYPE_CAT6)
        cable2.save()
        cable3 = Cable(a_terminations=[interfaces[2]], b_terminations=[interfaces[5]], type=CableTypeChoices.TYPE_CAT6)
        cable3.save()

        # Power panel, power feeds, and power ports for powerfeed-to-powerport cable import tests
        power_panel = PowerPanel.objects.create(site=sites[0], name='Power Panel 1')
        power_feeds = (
            PowerFeed(name='Power Feed 1', power_panel=power_panel),
            PowerFeed(name='Power Feed 2', power_panel=power_panel),
            PowerFeed(name='Power Feed 3', power_panel=power_panel),
        )
        PowerFeed.objects.bulk_create(power_feeds)
        power_ports = (
            PowerPort(device=devices[3], name='Power Port 1'),
            PowerPort(device=devices[3], name='Power Port 2'),
            PowerPort(device=devices[3], name='Power Port 3'),
        )
        PowerPort.objects.bulk_create(power_ports)

        tags = create_tags('Alpha', 'Bravo', 'Charlie')

        cls.form_data = {
            # TODO: Revisit this limitation
            # Changing terminations not supported when editing an existing Cable
            'a_terminations': [interfaces[0].pk],
            'b_terminations': [interfaces[3].pk],
            'type': CableTypeChoices.TYPE_CAT6,
            'status': LinkStatusChoices.STATUS_PLANNED,
            'label': 'Label',
            'color': 'c0c0c0',
            'length': 100,
            'length_unit': CableLengthUnitChoices.UNIT_FOOT,
            'tags': [t.pk for t in tags],
        }

        cls.csv_data = {
            'default': (
                "side_a_device,side_a_type,side_a_name,side_b_device,side_b_type,side_b_name",
                "Device 4,dcim.interface,Interface 1,Device 5,dcim.interface,Interface 1",
                "Device 3,dcim.interface,Interface 2,Device 4,dcim.interface,Interface 2",
                "Device 3,dcim.interface,Interface 3,Device 4,dcim.interface,Interface 3",

                # The following is no longer possible in this scenario, because there are multiple
                # devices named "Device 1" across multiple sites. See the "site-filtering" scenario
                # below for how to specify a site for non-unique device names.
                # "Device 1,dcim.interface,Device 3 Interface,Device 4,dcim.interface,Interface 5",
            ),
            'site-filtering': (
                # Ensure that CSV bulk import supports assigning terminations from parent devices
                # that share the same device name, provided those devices belong to different sites.
                "side_a_site,side_a_device,side_a_type,side_a_name,side_b_site,side_b_device,side_b_type,side_b_name",
                "Site 1,Device 3,dcim.interface,Interface 1,Site 2,Device 1,dcim.interface,Interface 1",
                "Site 1,Device 3,dcim.interface,Interface 2,Site 2,Device 1,dcim.interface,Interface 2",
                "Site 1,Device 3,dcim.interface,Interface 3,Site 2,Device 1,dcim.interface,Interface 3",
                "Site 1,Device 1,dcim.interface,Device 2 Interface,Site 2,Device 1,dcim.interface,Interface 4",
                "Site 1,Device 1,dcim.interface,Device 3 Interface,Site 2,Device 1,dcim.interface,Interface 5",
            ),
            'powerfeed-to-powerport': (
                # Ensure that powerfeed-to-powerport cables can be imported via CSV using side_a_power_panel
                "side_a_power_panel,side_a_type,side_a_name,side_b_device,side_b_type,side_b_name",
                "Power Panel 1,dcim.powerfeed,Power Feed 1,Device 4,dcim.powerport,Power Port 1",
                "Power Panel 1,dcim.powerfeed,Power Feed 2,Device 4,dcim.powerport,Power Port 2",
                "Power Panel 1,dcim.powerfeed,Power Feed 3,Device 4,dcim.powerport,Power Port 3",
            ),
            'multi-termination': (
                # Ensure that a comma-separated cell imports multiple terminations per cable end,
                # both with a single broadcast parent and with one parent per termination name.
                "side_a_device,side_a_type,side_a_name,side_b_device,side_b_type,side_b_name,profile",
                'Device 3,dcim.interface,Interface 1,Device 4,dcim.interface,'
                '"Interface 1,Interface 2",breakout-1c2p-2c1p',
                'Device 3,dcim.interface,Interface 2,"Device 4,Device 5",dcim.interface,'
                '"Interface 3,Interface 1",breakout-1c2p-2c1p',
            ),
        }

        cls.csv_update_data = (
            "id,label,color",
            f"{cable1.pk},New label7,00ff00",
            f"{cable2.pk},New label8,00ff00",
            f"{cable3.pk},New label9,00ff00",
        )

        cls.bulk_edit_data = {
            'type': CableTypeChoices.TYPE_CAT5E,
            'status': LinkStatusChoices.STATUS_CONNECTED,
            'label': 'New label',
            'color': '00ff00',
            'length': 50,
            'length_unit': CableLengthUnitChoices.UNIT_METER,
        }

    def model_to_dict(self, *args, **kwargs):
        data = super().model_to_dict(*args, **kwargs)

        # Serialize termination objects
        if 'a_terminations' in data:
            data['a_terminations'] = [obj.pk for obj in data['a_terminations']]
        if 'b_terminations' in data:
            data['b_terminations'] = [obj.pk for obj in data['b_terminations']]

        return data

    def test_bulk_import_unquoted_multi_value_cell(self):
        """An unquoted multi-value cell is rejected with a column-count error."""
        self.add_permissions('dcim.add_cable')
        csv_data = (
            "side_a_device,side_a_type,side_a_name,side_b_device,side_b_type,side_b_name,profile",
            "Device 3,dcim.interface,Interface 1,Device 4,dcim.interface,Interface 1,Interface 2,breakout-1c2p-2c1p",
        )
        initial_count = self._get_queryset().count()
        data = {
            'data': '\n'.join(csv_data),
            'format': ImportFormatChoices.CSV,
            'csv_delimiter': CSVDelimiterChoices.AUTO,
        }

        response = self.client.post(self._get_url('bulk_import'), data)
        self.assertHttpStatus(response, 200)
        self.assertIn('Expected 7 columns but found 8', response.content.decode())
        self.assertEqual(self._get_queryset().count(), initial_count)

    def test_bulk_import_unquoted_multi_value_cell_shifted_columns(self):
        """An unquoted multi-value cell matching the column count is rejected by field validation."""
        self.add_permissions('dcim.add_cable')
        csv_data = (
            "side_a_device,side_a_type,side_a_name,side_b_device,side_b_type,side_b_name,profile",
            "Device 3,dcim.interface,Interface 1,Device 4,dcim.interface,Interface 1,Interface 2",
        )
        initial_count = self._get_queryset().count()
        data = {
            'data': '\n'.join(csv_data),
            'format': ImportFormatChoices.CSV,
            'csv_delimiter': CSVDelimiterChoices.AUTO,
        }

        response = self.client.post(self._get_url('bulk_import'), data)
        self.assertHttpStatus(response, 200)
        self.assertIn('not one of the available choices', response.content.decode())
        self.assertEqual(self._get_queryset().count(), initial_count)

    @override_settings(EXEMPT_VIEW_PERMISSIONS=['*'], EXEMPT_EXCLUDE_MODELS=[])
    def test_bulk_import_exceeding_profile_capacity(self):
        """A record with more terminations than its profile permits reports a validation error."""
        self.add_permissions('dcim.add_cable')
        csv_data = (
            "side_a_device,side_a_type,side_a_name,side_b_device,side_b_type,side_b_name,profile",
            'Device 3,dcim.interface,Interface 1,Device 4,dcim.interface,'
            '"Interface 1,Interface 2,Interface 3",breakout-1c2p-2c1p',
        )
        initial_count = self._get_queryset().count()
        data = {
            'data': '\n'.join(csv_data),
            'format': ImportFormatChoices.CSV,
            'csv_delimiter': CSVDelimiterChoices.AUTO,
        }

        response = self.client.post(self._get_url('bulk_import'), data)
        self.assertHttpStatus(response, 200)
        self.assertIn('only 2 are permitted', response.content.decode())
        self.assertEqual(self._get_queryset().count(), initial_count)

    def _post_cable_update(self, csv_data):
        self.add_permissions('dcim.add_cable', 'dcim.change_cable')
        return self.client.post(self._get_url('bulk_import'), {
            'data': '\n'.join(csv_data),
            'format': ImportFormatChoices.CSV,
            'csv_delimiter': CSVDelimiterChoices.AUTO,
        })

    @override_settings(EXEMPT_VIEW_PERMISSIONS=['*'], EXEMPT_EXCLUDE_MODELS=[])
    def test_bulk_update_terminations_without_parent_column(self):
        """Redefining termination names without the parent column is rejected, not silently ignored."""
        cable = self._get_queryset().first()
        original = cable.b_terminations

        response = self._post_cable_update((
            "id,side_b_type,side_b_name",
            f'{cable.pk},dcim.interface,"Interface 1,Interface 2"',
        ))
        self.assertHttpStatus(response, 200)
        self.assertIn('side_b_device column must be included', response.content.decode())
        self.assertEqual(Cable.objects.get(pk=cable.pk).b_terminations, original)

    @override_settings(EXEMPT_VIEW_PERMISSIONS=['*'], EXEMPT_EXCLUDE_MODELS=[])
    def test_bulk_update_terminations_without_type_column(self):
        """The same applies to the termination type column."""
        cable = self._get_queryset().first()
        original = cable.b_terminations

        response = self._post_cable_update((
            "id,side_b_device,side_b_name",
            f'{cable.pk},Device 4,"Interface 1,Interface 2"',
        ))
        self.assertHttpStatus(response, 200)
        self.assertIn('side_b_type column must be included', response.content.decode())
        self.assertEqual(Cable.objects.get(pk=cable.pk).b_terminations, original)

    @override_settings(EXEMPT_VIEW_PERMISSIONS=['*'], EXEMPT_EXCLUDE_MODELS=[])
    def test_bulk_update_profile_violation_without_termination_columns(self):
        """
        A profile change which conflicts with the cable's existing terminations reports a validation
        error even though the record omits the termination columns.
        """
        interfaces = Interface.objects.filter(device__name='Device 4').order_by('name')
        cable = Cable(
            a_terminations=[Interface.objects.get(device__name='Device 3', name='Interface 1')],
            b_terminations=[interfaces[0], interfaces[1]],
            profile=CableProfileChoices.BREAKOUT_1C2P_2C1P,
        )
        cable.save()

        response = self._post_cable_update((
            "id,profile",
            f'{cable.pk},{CableProfileChoices.SINGLE_1C1P}',
        ))
        self.assertHttpStatus(response, 200)
        self.assertIn('only 1 are permitted', response.content.decode())
        self.assertEqual(
            Cable.objects.get(pk=cable.pk).profile, CableProfileChoices.BREAKOUT_1C2P_2C1P
        )

    @override_settings(EXEMPT_VIEW_PERMISSIONS=['*'], EXEMPT_EXCLUDE_MODELS=[])
    def test_bulk_update_terminations_with_all_columns(self):
        """A complete set of side columns updates the terminations."""
        cable = self._get_queryset().first()

        response = self._post_cable_update((
            "id,side_b_device,side_b_type,side_b_name,profile",
            f'{cable.pk},Device 4,dcim.interface,"Interface 1,Interface 2",breakout-1c2p-2c1p',
        ))
        self.assertHttpStatus(response, 302)
        self.assertEqual(
            [str(t) for t in Cable.objects.get(pk=cable.pk).b_terminations],
            ['Interface 1', 'Interface 2']
        )

    @override_settings(EXEMPT_VIEW_PERMISSIONS=['*'], EXEMPT_EXCLUDE_MODELS=[])
    def test_bulk_update_side_columns_without_name_column(self):
        """Supporting side columns without the name column are rejected, not silently ignored."""
        cable = self._get_queryset().first()
        original = cable.b_terminations

        response = self._post_cable_update((
            "id,side_b_device,side_b_type",
            f'{cable.pk},Device 4,dcim.interface',
        ))
        self.assertHttpStatus(response, 200)
        content = response.content.decode()
        self.assertIn('side_b_name column must be included', content)
        self.assertIn('side_b_device, side_b_type', content)
        self.assertEqual(Cable.objects.get(pk=cable.pk).b_terminations, original)

    @override_settings(EXEMPT_VIEW_PERMISSIONS=['*'], EXEMPT_EXCLUDE_MODELS=[])
    def test_bulk_update_site_column_without_name_column(self):
        """The site column only scopes termination resolution, so it too requires the name column."""
        cable = self._get_queryset().first()
        original = cable.b_terminations

        response = self._post_cable_update((
            "id,side_b_site",
            f'{cable.pk},Site 1',
        ))
        self.assertHttpStatus(response, 200)
        self.assertIn('side_b_name column must be included', response.content.decode())
        self.assertEqual(Cable.objects.get(pk=cable.pk).b_terminations, original)

    @override_settings(EXEMPT_VIEW_PERMISSIONS=['*'], EXEMPT_EXCLUDE_MODELS=[])
    def test_bulk_update_without_any_side_columns(self):
        """An update touching no side columns is unaffected by the name column requirement."""
        cable = self._get_queryset().first()
        original = cable.b_terminations

        response = self._post_cable_update((
            "id,label",
            f'{cable.pk},Relabeled',
        ))
        self.assertHttpStatus(response, 302)
        cable = Cable.objects.get(pk=cable.pk)
        self.assertEqual(cable.label, 'Relabeled')
        self.assertEqual(cable.b_terminations, original)

    @override_settings(EXEMPT_VIEW_PERMISSIONS=['*'], EXEMPT_EXCLUDE_MODELS=[])
    def test_bulk_update_blank_name_column(self):
        """A blank name column alongside its supporting columns is rejected, not silently ignored."""
        cable = self._get_queryset().first()
        original = cable.b_terminations

        response = self._post_cable_update((
            "id,side_b_device,side_b_type,side_b_name",
            f'{cable.pk},Device 4,dcim.interface,',
        ))
        self.assertHttpStatus(response, 200)
        self.assertIn('side_b_name: This field is required', response.content.decode())
        self.assertEqual(Cable.objects.get(pk=cable.pk).b_terminations, original)

    @override_settings(EXEMPT_VIEW_PERMISSIONS=['*'], EXEMPT_EXCLUDE_MODELS=[])
    def test_bulk_update_reorders_terminations(self):
        """Reordering a side's terminations rewires the cable, even though its members are unchanged."""
        interfaces = Interface.objects.filter(device__name='Device 4').order_by('name')[:2]
        cable = Cable(
            a_terminations=[Interface.objects.get(device__name='Device 3', name='Interface 1')],
            b_terminations=[interfaces[0], interfaces[1]],
            profile=CableProfileChoices.BREAKOUT_1C2P_2C1P,
        )
        cable.save()

        response = self._post_cable_update((
            "id,side_b_device,side_b_type,side_b_name",
            f'{cable.pk},Device 4,dcim.interface,"{interfaces[1].name},{interfaces[0].name}"',
        ))
        self.assertHttpStatus(response, 302)
        self.assertEqual(
            [
                (ct.connector, ct.termination)
                for ct in Cable.objects.get(pk=cable.pk).terminations.filter(cable_end=CableEndChoices.SIDE_B)
            ],
            [(1, interfaces[1]), (2, interfaces[0])]
        )

    @override_settings(EXEMPT_VIEW_PERMISSIONS=['*'], EXEMPT_EXCLUDE_MODELS=[])
    def test_termination_type_images(self):
        """Each side shows its termination type, with a connector image only where one exists."""
        power_port = PowerPort.objects.create(
            device=Device.objects.get(name='Device 2'), name='Power Port 1', type=PowerPortTypeChoices.TYPE_IEC_C14
        )
        power_outlet = PowerOutlet.objects.create(
            device=Device.objects.get(name='Device 3'), name='Power Outlet 1', type=PowerOutletTypeChoices.TYPE_DC
        )
        cable = Cable(a_terminations=[power_port], b_terminations=[power_outlet])
        cable.save()

        response = self.client.get(cable.get_absolute_url())
        self.assertHttpStatus(response, 200)
        content = response.content.decode()
        self.assertIn(static(power_port.get_type_image()), content)
        self.assertIn(str(power_port.get_type_display()), content)
        self.assertIsNone(power_outlet.get_type_image())
        self.assertIn(str(power_outlet.get_type_display()), content)


#
# Connections
#

class ConnectionsListViewTestCaseMixin:
    """
    Shared behavior for the read-only connection list views.

    These views list components whose cable paths are complete, but their URL names
    do not follow the <model>_list pattern assumed by ModelViewTestCase.
    """
    url_base = None

    def _get_base_url(self):
        return self.url_base

    def _get_queryset(self):
        return self.model.objects.filter(_path__is_complete=True)


class ConsoleConnectionsListViewTestCase(
    ConnectionsListViewTestCaseMixin,
    ViewTestCases.ListObjectsViewTestCase
):
    model = ConsolePort
    url_base = 'dcim:console_connections_{}'
    query_count_model_label = 'consoleconnection'

    @classmethod
    def setUpTestData(cls):
        device = create_test_device('Device 1')
        peer_device = create_test_device('Device 2')

        console_ports = ConsolePort.objects.bulk_create((
            ConsolePort(device=device, name='Console Port 1'),
            ConsolePort(device=device, name='Console Port 2'),
            ConsolePort(device=device, name='Console Port 3'),
        ))
        console_server_ports = ConsoleServerPort.objects.bulk_create((
            ConsoleServerPort(device=peer_device, name='Console Server Port 1'),
            ConsoleServerPort(device=peer_device, name='Console Server Port 2'),
            ConsoleServerPort(device=peer_device, name='Console Server Port 3'),
        ))

        for console_port, console_server_port in zip(console_ports, console_server_ports):
            Cable(a_terminations=[console_port], b_terminations=[console_server_port]).save()


class PowerConnectionsListViewTestCase(
    ConnectionsListViewTestCaseMixin,
    ViewTestCases.ListObjectsViewTestCase
):
    model = PowerPort
    url_base = 'dcim:power_connections_{}'
    query_count_model_label = 'powerconnection'

    @classmethod
    def setUpTestData(cls):
        device = create_test_device('Device 1')
        peer_device = create_test_device('Device 2')

        power_ports = PowerPort.objects.bulk_create((
            PowerPort(device=device, name='Power Port 1'),
            PowerPort(device=device, name='Power Port 2'),
            PowerPort(device=device, name='Power Port 3'),
        ))
        power_outlets = PowerOutlet.objects.bulk_create((
            PowerOutlet(device=peer_device, name='Power Outlet 1'),
            PowerOutlet(device=peer_device, name='Power Outlet 2'),
            PowerOutlet(device=peer_device, name='Power Outlet 3'),
        ))

        for power_port, power_outlet in zip(power_ports, power_outlets):
            Cable(a_terminations=[power_port], b_terminations=[power_outlet]).save()


class InterfaceConnectionsListViewTestCase(
    ConnectionsListViewTestCaseMixin,
    ViewTestCases.ListObjectsViewTestCase
):
    model = Interface
    url_base = 'dcim:interface_connections_{}'
    query_count_model_label = 'interfaceconnection'

    @classmethod
    def setUpTestData(cls):
        device = create_test_device('Device 1')
        peer_device = create_test_device('Device 2')

        interfaces = Interface.objects.bulk_create((
            Interface(device=device, name='Interface 1', type=InterfaceTypeChoices.TYPE_1GE_FIXED),
            Interface(device=device, name='Interface 2', type=InterfaceTypeChoices.TYPE_1GE_FIXED),
            Interface(device=device, name='Interface 3', type=InterfaceTypeChoices.TYPE_1GE_FIXED),
        ))
        peer_interfaces = Interface.objects.bulk_create((
            Interface(device=peer_device, name='Interface 1', type=InterfaceTypeChoices.TYPE_1GE_FIXED),
            Interface(device=peer_device, name='Interface 2', type=InterfaceTypeChoices.TYPE_1GE_FIXED),
            Interface(device=peer_device, name='Interface 3', type=InterfaceTypeChoices.TYPE_1GE_FIXED),
        ))

        for interface, peer_interface in zip(interfaces, peer_interfaces):
            Cable(a_terminations=[interface], b_terminations=[peer_interface]).save()


class VirtualChassisTestCase(ViewTestCases.PrimaryObjectViewTestCase):
    model = VirtualChassis

    @classmethod
    def setUpTestData(cls):

        site = Site.objects.create(name='Site 1', slug='site-1')
        manufacturer = Manufacturer.objects.create(name='Manufacturer', slug='manufacturer-1')
        device_type = DeviceType.objects.create(
            manufacturer=manufacturer, model='Device Type 1', slug='device-type-1'
        )
        role = DeviceRole.objects.create(
            name='Device Role', slug='device-role-1'
        )

        devices = (
            Device(device_type=device_type, role=role, name='Device 1', site=site),
            Device(device_type=device_type, role=role, name='Device 2', site=site),
            Device(device_type=device_type, role=role, name='Device 3', site=site),
            Device(device_type=device_type, role=role, name='Device 4', site=site),
            Device(device_type=device_type, role=role, name='Device 5', site=site),
            Device(device_type=device_type, role=role, name='Device 6', site=site),
            Device(device_type=device_type, role=role, name='Device 7', site=site),
            Device(device_type=device_type, role=role, name='Device 8', site=site),
            Device(device_type=device_type, role=role, name='Device 9', site=site),
            Device(device_type=device_type, role=role, name='Device 10', site=site),
            Device(device_type=device_type, role=role, name='Device 11', site=site),
            Device(device_type=device_type, role=role, name='Device 12', site=site),
        )
        Device.objects.bulk_create(devices)

        # Create three VirtualChassis with three members each
        vc1 = VirtualChassis.objects.create(name='VC1', master=devices[0], domain='domain-1')
        Device.objects.filter(pk=devices[0].pk).update(virtual_chassis=vc1, vc_position=1)
        Device.objects.filter(pk=devices[1].pk).update(virtual_chassis=vc1, vc_position=2)
        Device.objects.filter(pk=devices[2].pk).update(virtual_chassis=vc1, vc_position=3)
        vc2 = VirtualChassis.objects.create(name='VC2', master=devices[3], domain='domain-2')
        Device.objects.filter(pk=devices[3].pk).update(virtual_chassis=vc2, vc_position=1)
        Device.objects.filter(pk=devices[4].pk).update(virtual_chassis=vc2, vc_position=2)
        Device.objects.filter(pk=devices[5].pk).update(virtual_chassis=vc2, vc_position=3)
        vc3 = VirtualChassis.objects.create(name='VC3', master=devices[6], domain='domain-3')
        Device.objects.filter(pk=devices[6].pk).update(virtual_chassis=vc3, vc_position=1)
        Device.objects.filter(pk=devices[7].pk).update(virtual_chassis=vc3, vc_position=2)
        Device.objects.filter(pk=devices[8].pk).update(virtual_chassis=vc3, vc_position=3)

        cls.form_data = {
            'name': 'VC4',
            'domain': 'domain-4',
            # Management form data for VC members
            'form-TOTAL_FORMS': 0,
            'form-INITIAL_FORMS': 3,
            'form-MIN_NUM_FORMS': 0,
            'form-MAX_NUM_FORMS': 1000,
        }

        cls.csv_data = (
            "name,domain,master",
            "VC4,Domain 4,Device 10",
            "VC5,Domain 5,Device 11",
            "VC6,Domain 6,Device 12",
        )

        cls.csv_update_data = (
            "id,name,domain",
            f"{vc1.pk},VC7,Domain 7",
            f"{vc2.pk},VC8,Domain 8",
            f"{vc3.pk},VC9,Domain 9",
        )

        cls.bulk_edit_data = {
            'domain': 'domain-x',
        }

    @tag('regression')  # Ref: #23212
    def test_remove_member_blocked_by_cross_chassis_lag(self):
        self.add_permissions('dcim.change_device', 'dcim.change_virtualchassis')
        master = Device.objects.get(name='Device 1')
        member = Device.objects.get(name='Device 2')
        lag = Interface.objects.create(device=master, name='lag0', type=InterfaceTypeChoices.TYPE_LAG)
        Interface.objects.create(device=member, name='eth0', type=InterfaceTypeChoices.TYPE_1GE_FIXED, lag=lag)

        url = reverse('dcim:virtualchassis_remove_member', kwargs={'pk': member.pk})
        response = self.client.post(url, {'confirm': True})
        self.assertEqual(response.status_code, 302)

        member.refresh_from_db()
        self.assertEqual(member.virtual_chassis.name, 'VC1')
        self.assertEqual(member.vc_position, 2)

    @tag('regression')  # Ref: #23212
    def test_add_member_blocked_by_cross_chassis_lag(self):
        self.add_permissions('dcim.change_virtualchassis', 'dcim.change_device')
        vc1_member = Device.objects.get(name='Device 1')
        device = Device.objects.get(name='Device 10')
        lag = Interface.objects.create(device=vc1_member, name='lag0', type=InterfaceTypeChoices.TYPE_LAG)
        Interface.objects.create(device=device, name='eth0', type=InterfaceTypeChoices.TYPE_1GE_FIXED, lag=lag)

        vc2 = VirtualChassis.objects.get(name='VC2')
        url = reverse('dcim:virtualchassis_add_member', kwargs={'pk': vc2.pk})
        response = self.client.post(url, {'device': device.pk, 'vc_position': 4, 'vc_priority': ''})
        self.assertHttpStatus(response, 200)
        self.assertIn('outside the virtual chassis', str(response.content))

        device.refresh_from_db()
        self.assertIsNone(device.virtual_chassis)
        self.assertIsNone(device.vc_position)

    def test_add_member(self):
        self.add_permissions('dcim.change_virtualchassis', 'dcim.change_device')
        device = Device.objects.get(name='Device 10')
        vc = VirtualChassis.objects.get(name='VC1')

        url = reverse('dcim:virtualchassis_add_member', kwargs={'pk': vc.pk})
        response = self.client.post(url, {'device': device.pk, 'vc_position': 4, 'vc_priority': ''})
        self.assertHttpStatus(response, 302)

        device.refresh_from_db()
        self.assertEqual(device.virtual_chassis, vc)
        self.assertEqual(device.vc_position, 4)

    @tag('regression')  # Ref: #23199
    def test_add_member_requires_change_device_permission(self):
        """
        The add member form only displays and accepts devices the user can change.
        """
        self.add_permissions('dcim.change_virtualchassis')
        device = Device.objects.get(name='Device 10')
        vc = VirtualChassis.objects.get(name='VC1')
        url = reverse('dcim:virtualchassis_add_member', kwargs={'pk': vc.pk})

        # Adding the device is rejected
        response = self.client.post(url, {'device': device.pk, 'vc_position': 4, 'vc_priority': ''})
        self.assertHttpStatus(response, 200)
        self.assertTrue(response.context['member_select_form'].has_error('device', code='invalid_choice'))
        self.assertNotContains(response, device.name)

        device.refresh_from_db()
        self.assertIsNone(device.virtual_chassis)
        self.assertIsNone(device.vc_position)

        # The form does not display the device
        response = self.client.get(url, {'device': device.pk})
        self.assertHttpStatus(response, 200)
        self.assertNotContains(response, device.name)

    @tag('regression')  # Ref: #23199
    def test_add_member_blocked_by_constrained_change_device_permission(self):
        """
        A device which would no longer satisfy the user's permission constraints once added is not saved.
        """
        self.add_permissions('dcim.change_virtualchassis')
        obj_perm = ObjectPermission(
            name='Test permission',
            actions=['change'],
            constraints={'virtual_chassis__isnull': True},
        )
        obj_perm.save()
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(Device))
        device = Device.objects.get(name='Device 10')
        vc = VirtualChassis.objects.get(name='VC1')

        url = reverse('dcim:virtualchassis_add_member', kwargs={'pk': vc.pk})
        response = self.client.post(url, {'device': device.pk, 'vc_position': 4, 'vc_priority': ''})
        self.assertHttpStatus(response, 200)
        self.assertIn(PermissionsViolation.message, response.context['membership_form'].non_field_errors())

        # The change is rolled back
        device.refresh_from_db()
        self.assertIsNone(device.virtual_chassis)
        self.assertIsNone(device.vc_position)
        self.assertFalse(self._get_member_changes(device).exists())

    @tag('regression')  # Ref: #23212
    def test_create_with_members_blocked_by_cross_chassis_lag(self):
        self.add_permissions('dcim.add_virtualchassis', 'dcim.view_device', 'dcim.change_device')
        vc1_member = Device.objects.get(name='Device 1')
        device = Device.objects.get(name='Device 10')
        lag = Interface.objects.create(device=vc1_member, name='lag0', type=InterfaceTypeChoices.TYPE_LAG)
        Interface.objects.create(device=device, name='eth0', type=InterfaceTypeChoices.TYPE_1GE_FIXED, lag=lag)

        data = {'name': 'VC4', 'members': [device.pk], 'initial_position': 1}
        response = self.client.post(reverse('dcim:virtualchassis_add'), data)
        self.assertHttpStatus(response, 200)
        self.assertIn('outside the virtual chassis', str(response.content))
        self.assertFalse(VirtualChassis.objects.filter(name='VC4').exists())

        device.refresh_from_db()
        self.assertIsNone(device.virtual_chassis)

    def test_create_with_members_allowed_with_lag_between_new_members(self):
        self.add_permissions('dcim.add_virtualchassis', 'dcim.view_device', 'dcim.change_device')
        device1 = Device.objects.get(name='Device 10')
        device2 = Device.objects.get(name='Device 11')
        lag = Interface.objects.create(device=device1, name='lag0', type=InterfaceTypeChoices.TYPE_LAG)
        Interface.objects.create(device=device2, name='eth0', type=InterfaceTypeChoices.TYPE_1GE_FIXED, lag=lag)

        data = {'name': 'VC4', 'members': [device1.pk, device2.pk], 'initial_position': 1}
        response = self.client.post(reverse('dcim:virtualchassis_add'), data)
        self.assertHttpStatus(response, 302)

        vc = VirtualChassis.objects.get(name='VC4')
        self.assertEqual(set(vc.members.values_list('name', flat=True)), {'Device 10', 'Device 11'})

    def test_remove_member(self):
        self.add_permissions('dcim.change_device', 'dcim.change_virtualchassis')
        master = Device.objects.get(name='Device 1')
        member = Device.objects.get(name='Device 2')

        # A primary IP on another member's interface must not block removal
        interface = Interface.objects.create(device=master, name='eth0', type=InterfaceTypeChoices.TYPE_1GE_FIXED)
        ip = IPAddress.objects.create(address='192.0.2.1/24', assigned_object=interface)
        Device.objects.filter(pk=member.pk).update(primary_ip4=ip)

        url = reverse('dcim:virtualchassis_remove_member', kwargs={'pk': member.pk})
        response = self.client.post(url, {'confirm': True})
        self.assertEqual(response.status_code, 302)

        member.refresh_from_db()
        self.assertIsNone(member.virtual_chassis)
        self.assertIsNone(member.vc_position)

    def _get_member_changes(self, device):
        return ObjectChange.objects.filter(
            changed_object_type=ContentType.objects.get_for_model(Device),
            changed_object_id=device.pk,
        ).order_by('pk')

    @tag('regression')  # Ref: #23486
    def test_edit_member_records_single_change_with_prechange_data(self):
        self.add_permissions('dcim.change_virtualchassis', 'dcim.change_device')
        vc = VirtualChassis.objects.get(name='VC1')
        member1, member2, member3 = vc.members.order_by('vc_position')

        data = {
            'name': vc.name,
            'domain': vc.domain,
            'master': vc.master.pk,
            'form-TOTAL_FORMS': 3,
            'form-INITIAL_FORMS': 3,
            'form-MIN_NUM_FORMS': 0,
            'form-MAX_NUM_FORMS': 1000,
            'form-0-id': member1.pk,
            'form-0-vc_position': 1,
            'form-0-vc_priority': 20,
            'form-1-id': member2.pk,
            'form-1-vc_position': 2,
            'form-1-vc_priority': '',
            'form-2-id': member3.pk,
            'form-2-vc_position': 3,
            'form-2-vc_priority': '',
        }
        response = self.client.post(self._get_url('edit', vc), data)
        self.assertHttpStatus(response, 302)

        member1.refresh_from_db()
        self.assertEqual(member1.vc_position, 1)
        self.assertEqual(member1.vc_priority, 20)

        # Exactly one change is recorded, spanning the member's original and final state
        changes = self._get_member_changes(member1)
        self.assertEqual(changes.count(), 1)
        change = changes.first()
        self.assertEqual(change.action, ObjectChangeActionChoices.ACTION_UPDATE)
        self.assertEqual(change.prechange_data['vc_position'], 1)
        self.assertIsNone(change.prechange_data['vc_priority'])
        self.assertEqual(change.postchange_data['vc_position'], 1)
        self.assertEqual(change.postchange_data['vc_priority'], 20)

        # Unchanged members produce no changelog entries
        self.assertFalse(self._get_member_changes(member2).exists())
        self.assertFalse(self._get_member_changes(member3).exists())

    @tag('regression')  # Ref: #23486
    def test_edit_member_swap_positions(self):
        self.add_permissions('dcim.change_virtualchassis', 'dcim.change_device')
        vc = VirtualChassis.objects.get(name='VC1')
        member1, member2, member3 = vc.members.order_by('vc_position')

        data = {
            'name': vc.name,
            'domain': vc.domain,
            'master': vc.master.pk,
            'form-TOTAL_FORMS': 3,
            'form-INITIAL_FORMS': 3,
            'form-MIN_NUM_FORMS': 0,
            'form-MAX_NUM_FORMS': 1000,
            'form-0-id': member1.pk,
            'form-0-vc_position': 2,
            'form-0-vc_priority': '',
            'form-1-id': member2.pk,
            'form-1-vc_position': 1,
            'form-1-vc_priority': '',
            'form-2-id': member3.pk,
            'form-2-vc_position': 3,
            'form-2-vc_priority': '',
        }
        response = self.client.post(self._get_url('edit', vc), data)
        self.assertHttpStatus(response, 302)

        member1.refresh_from_db()
        member2.refresh_from_db()
        self.assertEqual(member1.vc_position, 2)
        self.assertEqual(member2.vc_position, 1)

        for member, old_position, new_position in ((member1, 1, 2), (member2, 2, 1)):
            changes = self._get_member_changes(member)
            self.assertEqual(changes.count(), 1)
            change = changes.first()
            self.assertEqual(change.prechange_data['vc_position'], old_position)
            self.assertEqual(change.postchange_data['vc_position'], new_position)
            self.assertEqual(change.postchange_data['virtual_chassis'], vc.pk)

    @tag('regression')  # Ref: #23486
    def test_delete_records_valid_member_changes(self):
        self.add_permissions('dcim.delete_virtualchassis')
        vc = VirtualChassis.objects.get(name='VC1')
        members = list(vc.members.order_by('vc_position'))
        Device.objects.filter(pk=members[0].pk).update(vc_priority=10)

        response = self.client.post(self._get_url('delete', vc), {'confirm': True})
        self.assertHttpStatus(response, 302)
        self.assertFalse(VirtualChassis.objects.filter(pk=vc.pk).exists())

        for member in members:
            member.refresh_from_db()
            self.assertIsNone(member.virtual_chassis)
            self.assertIsNone(member.vc_position)
            self.assertIsNone(member.vc_priority)

            # Each member is detached and cleared in a single change which is valid on its own
            change = self._get_member_changes(member).get()
            self.assertEqual(change.action, ObjectChangeActionChoices.ACTION_UPDATE)
            self.assertEqual(change.prechange_data['virtual_chassis'], vc.pk)
            self.assertIsNotNone(change.prechange_data['vc_position'])
            self.assertIsNone(change.postchange_data['virtual_chassis'])
            self.assertIsNone(change.postchange_data['vc_position'])
            self.assertIsNone(change.postchange_data['vc_priority'])
        self.assertEqual(self._get_member_changes(members[0]).get().prechange_data['vc_priority'], 10)

        # The master is released, then the members detached, then the VC deleted, so that reversing the changes
        # restores the VC before its members rejoin it, and its master only once it is a member again
        release, deletion = ObjectChange.objects.filter(
            changed_object_type=ContentType.objects.get_for_model(VirtualChassis),
            changed_object_id=vc.pk,
        ).order_by('pk')
        self.assertEqual(release.action, ObjectChangeActionChoices.ACTION_UPDATE)
        self.assertEqual(release.prechange_data['master'], members[0].pk)
        self.assertIsNone(release.postchange_data['master'])
        self.assertEqual(deletion.action, ObjectChangeActionChoices.ACTION_DELETE)
        self.assertIsNone(deletion.prechange_data['master'])
        member_change_pks = [self._get_member_changes(member).get().pk for member in members]
        self.assertLess(release.pk, min(member_change_pks))
        self.assertGreater(deletion.pk, max(member_change_pks))

    def _add_constrained_permission(self, model, actions, constraints):
        obj_perm = ObjectPermission(name='Test permission', actions=actions, constraints=constraints)
        obj_perm.save()
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(model))

    def _get_edit_data(self, vc, **member_data):
        """
        Build VC edit POST data with optional member position and priority overrides.
        """
        data = {
            'name': vc.name,
            'domain': vc.domain,
            'master': vc.master.pk,
            'form-MIN_NUM_FORMS': 0,
            'form-MAX_NUM_FORMS': 1000,
        }
        members = vc.members.order_by('vc_position')
        for i, member in enumerate(members):
            position, priority = member_data.get(member.name, (member.vc_position, member.vc_priority))
            data[f'form-{i}-id'] = member.pk
            data[f'form-{i}-vc_position'] = position
            data[f'form-{i}-vc_priority'] = '' if priority is None else priority
        data['form-TOTAL_FORMS'] = data['form-INITIAL_FORMS'] = len(members)
        return data

    @tag('regression')  # Ref: #23669
    def test_create_with_members_requires_change_device_permission(self):
        self.add_permissions('dcim.add_virtualchassis', 'dcim.view_device')
        device = Device.objects.get(name='Device 10')

        data = {'name': 'VC4', 'members': [device.pk], 'initial_position': 1}
        response = self.client.post(reverse('dcim:virtualchassis_add'), data)
        self.assertHttpStatus(response, 200)
        self.assertTrue(response.context['form'].has_error('members', code='invalid_choice'))
        self.assertFalse(VirtualChassis.objects.filter(name='VC4').exists())

        device.refresh_from_db()
        self.assertIsNone(device.virtual_chassis)
        self.assertFalse(self._get_member_changes(device).exists())

    @tag('regression')  # Ref: #23669
    def test_create_with_members_blocked_by_constrained_change_device_permission(self):
        self.add_permissions('dcim.add_virtualchassis', 'dcim.view_device')
        self._add_constrained_permission(Device, ['change'], {'virtual_chassis__isnull': True})
        device = Device.objects.get(name='Device 10')

        data = {'name': 'VC4', 'members': [device.pk], 'initial_position': 1}
        response = self.client.post(reverse('dcim:virtualchassis_add'), data)
        self.assertHttpStatus(response, 200)
        self.assertIn(PermissionsViolation.message, response.context['form'].non_field_errors())

        # The change is rolled back
        self.assertFalse(VirtualChassis.objects.filter(name='VC4').exists())
        device.refresh_from_db()
        self.assertIsNone(device.virtual_chassis)
        self.assertIsNone(device.vc_position)
        self.assertFalse(self._get_member_changes(device).exists())

    @tag('regression')  # Ref: #23669
    def test_create_with_members_rejects_device_in_another_chassis(self):
        self.add_permissions('dcim.add_virtualchassis', 'dcim.view_device', 'dcim.change_device')
        device = Device.objects.get(name='Device 4')
        vc2 = VirtualChassis.objects.get(name='VC2')

        data = {'name': 'VC4', 'members': [device.pk], 'initial_position': 1}
        response = self.client.post(reverse('dcim:virtualchassis_add'), data)
        self.assertHttpStatus(response, 200)
        self.assertTrue(response.context['form'].has_error('members'))
        self.assertFalse(VirtualChassis.objects.filter(name='VC4').exists())

        device.refresh_from_db()
        self.assertEqual(device.virtual_chassis, vc2)
        self.assertEqual(device.vc_position, 1)

    @tag('regression')  # Ref: #23669
    def test_edit_ignores_changes_to_restricted_members(self):
        self.add_permissions('dcim.change_virtualchassis', 'dcim.view_device')
        vc = VirtualChassis.objects.get(name='VC1')
        member = Device.objects.get(name='Device 2')

        # Members the user cannot change are read-only, so submitted values are ignored
        response = self.client.post(self._get_url('edit', vc), self._get_edit_data(vc, **{'Device 2': (5, 10)}))
        self.assertHttpStatus(response, 302)

        member.refresh_from_db()
        self.assertEqual(member.vc_position, 2)
        self.assertIsNone(member.vc_priority)
        self.assertFalse(self._get_member_changes(member).exists())

    @tag('regression')  # Ref: #23669
    def test_edit_members_shows_restricted_members_read_only(self):
        self.add_permissions('dcim.change_virtualchassis')
        self._add_constrained_permission(Device, ['change'], {'name': 'Device 1'})
        vc = VirtualChassis.objects.get(name='VC1')

        response = self.client.get(self._get_url('edit', vc))
        self.assertHttpStatus(response, 200)
        disabled = {
            form.instance.name: form.fields['vc_position'].disabled and form.fields['vc_priority'].disabled
            for form in response.context['formset'].forms
        }
        self.assertEqual(disabled, {'Device 1': False, 'Device 2': True, 'Device 3': True})

    @tag('regression')  # Ref: #23669
    def test_edit_members_checks_constrained_change_device_permission_before_save(self):
        self.add_permissions('dcim.change_virtualchassis')
        self._add_constrained_permission(Device, ['change'], {'vc_priority__isnull': True})
        vc = VirtualChassis.objects.get(name='VC1')
        member = Device.objects.get(name='Device 2')
        other_member = Device.objects.get(name='Device 3')
        Device.objects.filter(pk=member.pk).update(vc_priority=50)

        # A member's submitted changes cannot grant permission to modify it
        response = self.client.post(
            self._get_url('edit', vc),
            self._get_edit_data(vc, **{'Device 2': (2, None), 'Device 3': (5, None)})
        )
        self.assertHttpStatus(response, 302)

        member.refresh_from_db()
        self.assertEqual(member.vc_priority, 50)
        self.assertFalse(self._get_member_changes(member).exists())
        other_member.refresh_from_db()
        self.assertEqual(other_member.vc_position, 5)

    @tag('regression')  # Ref: #23669
    def test_edit_members_checks_device_permission_against_stored_chassis(self):
        self.add_permissions('dcim.change_virtualchassis')
        self._add_constrained_permission(Device, ['change'], {'virtual_chassis__domain': 'lab'})
        vc = VirtualChassis.objects.get(name='VC1')
        member = Device.objects.get(name='Device 2')

        # Moving the chassis into the permitted domain must not grant change permission on its members
        data = self._get_edit_data(vc, **{'Device 2': (2, 10)})
        data['domain'] = 'lab'
        response = self.client.post(self._get_url('edit', vc), data)
        self.assertHttpStatus(response, 302)

        vc.refresh_from_db()
        self.assertEqual(vc.domain, 'lab')
        member.refresh_from_db()
        self.assertIsNone(member.vc_priority)
        self.assertFalse(self._get_member_changes(member).exists())

    @tag('regression')  # Ref: #23669
    def test_edit_members_blocked_by_constrained_change_device_permission_after_save(self):
        self.add_permissions('dcim.change_virtualchassis')
        self._add_constrained_permission(Device, ['change'], {'vc_position__lte': 5})
        vc = VirtualChassis.objects.get(name='VC1')
        member = Device.objects.get(name='Device 2')

        response = self.client.post(self._get_url('edit', vc), self._get_edit_data(vc, **{'Device 2': (9, None)}))
        self.assertHttpStatus(response, 200)
        self.assertIn(PermissionsViolation.message, response.context['vc_form'].non_field_errors())
        self.assertEqual(response.context['object'], vc)

        # The change is rolled back
        member.refresh_from_db()
        self.assertEqual(member.vc_position, 2)
        self.assertFalse(self._get_member_changes(member).exists())

    @tag('regression')  # Ref: #23669
    def test_edit_blocked_by_constrained_change_virtualchassis_permission(self):
        self._add_constrained_permission(VirtualChassis, ['view', 'change'], {'name': 'VC1'})
        vc = VirtualChassis.objects.get(name='VC1')

        data = self._get_edit_data(vc)
        data['name'] = 'VC-renamed'
        response = self.client.post(self._get_url('edit', vc), data)
        self.assertHttpStatus(response, 200)
        self.assertIn(PermissionsViolation.message, response.context['vc_form'].non_field_errors())

        # The change is rolled back
        vc.refresh_from_db()
        self.assertEqual(vc.name, 'VC1')
        self.assertFalse(ObjectChange.objects.filter(
            changed_object_type=ContentType.objects.get_for_model(VirtualChassis),
            changed_object_id=vc.pk,
        ).exists())

    @tag('regression')  # Ref: #23669
    def test_remove_member_requires_change_virtualchassis_permission(self):
        self.add_permissions('dcim.view_device', 'dcim.change_device')
        member = Device.objects.get(name='Device 2')
        url = reverse('dcim:virtualchassis_remove_member', kwargs={'pk': member.pk})

        response = self.client.post(url, {'confirm': True})
        self.assertHttpStatus(response, 403)

        # The member's chassis must also be one the user can change
        self._add_constrained_permission(VirtualChassis, ['change'], {'name': 'VC2'})
        response = self.client.post(url, {'confirm': True})
        self.assertHttpStatus(response, 404)

        member.refresh_from_db()
        self.assertEqual(member.virtual_chassis.name, 'VC1')
        self.assertEqual(member.vc_position, 2)

    @tag('regression')  # Ref: #23669
    def test_remove_member_blocked_by_constrained_change_device_permission(self):
        self.add_permissions('dcim.change_virtualchassis')
        self._add_constrained_permission(Device, ['view', 'change'], {'virtual_chassis__isnull': False})
        member = Device.objects.get(name='Device 2')

        url = reverse('dcim:virtualchassis_remove_member', kwargs={'pk': member.pk})
        response = self.client.post(url, {'confirm': True})
        self.assertHttpStatus(response, 302)
        self.assertIn(PermissionsViolation.message, [str(m) for m in get_messages(response.wsgi_request)])

        # The change is rolled back
        member.refresh_from_db()
        self.assertEqual(member.virtual_chassis.name, 'VC1')
        self.assertEqual(member.vc_position, 2)
        self.assertFalse(self._get_member_changes(member).exists())

    @tag('regression')  # Ref: #23669
    def test_remove_member_blocked_by_constrained_change_virtualchassis_permission(self):
        self.add_permissions('dcim.change_device')
        self._add_constrained_permission(VirtualChassis, ['change'], {'members__name': 'Device 2'})
        member = Device.objects.get(name='Device 2')

        # Removing the member takes the chassis outside the user's permitted set
        url = reverse('dcim:virtualchassis_remove_member', kwargs={'pk': member.pk})
        response = self.client.post(url, {'confirm': True})
        self.assertHttpStatus(response, 302)
        self.assertIn(PermissionsViolation.message, [str(m) for m in get_messages(response.wsgi_request)])

        # The change is rolled back
        member.refresh_from_db()
        self.assertEqual(member.virtual_chassis.name, 'VC1')
        self.assertEqual(member.vc_position, 2)
        self.assertFalse(self._get_member_changes(member).exists())


class PowerPanelTestCase(ViewTestCases.PrimaryObjectViewTestCase):
    model = PowerPanel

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

        power_panels = (
            PowerPanel(site=sites[0], location=locations[0], name='Power Panel 1'),
            PowerPanel(site=sites[0], location=locations[0], name='Power Panel 2'),
            PowerPanel(site=sites[0], location=locations[0], name='Power Panel 3'),
        )
        PowerPanel.objects.bulk_create(power_panels)

        tags = create_tags('Alpha', 'Bravo', 'Charlie')

        cls.form_data = {
            'site': sites[1].pk,
            'location': locations[1].pk,
            'name': 'Power Panel X',
            'tags': [t.pk for t in tags],
        }

        cls.csv_data = (
            "site,location,name",
            "Site 1,Location 1,Power Panel 4",
            "Site 1,Location 1,Power Panel 5",
            "Site 1,Location 1,Power Panel 6",
        )

        cls.csv_update_data = (
            "id,name",
            f"{power_panels[0].pk},Power Panel 7",
            f"{power_panels[1].pk},Power Panel 8",
            f"{power_panels[2].pk},Power Panel 9",
        )

        cls.bulk_edit_data = {
            'site': sites[1].pk,
            'location': locations[1].pk,
        }


class PowerFeedTestCase(ViewTestCases.PrimaryObjectViewTestCase):
    model = PowerFeed

    @classmethod
    def setUpTestData(cls):

        site = Site.objects.create(name='Site 1', slug='site-1')

        powerpanels = (
            PowerPanel(site=site, name='Power Panel 1'),
            PowerPanel(site=site, name='Power Panel 2'),
        )
        PowerPanel.objects.bulk_create(powerpanels)

        racks = (
            Rack(site=site, name='Rack 1'),
            Rack(site=site, name='Rack 2'),
        )
        Rack.objects.bulk_create(racks)

        power_feeds = (
            PowerFeed(name='Power Feed 1', power_panel=powerpanels[0], rack=racks[0]),
            PowerFeed(name='Power Feed 2', power_panel=powerpanels[0], rack=racks[0]),
            PowerFeed(name='Power Feed 3', power_panel=powerpanels[0], rack=racks[0]),
        )
        PowerFeed.objects.bulk_create(power_feeds)

        tags = create_tags('Alpha', 'Bravo', 'Charlie')

        cls.form_data = {
            'name': 'Power Feed X',
            'power_panel': powerpanels[1].pk,
            'rack': racks[1].pk,
            'status': PowerFeedStatusChoices.STATUS_PLANNED,
            'type': PowerFeedTypeChoices.TYPE_REDUNDANT,
            'supply': PowerFeedSupplyChoices.SUPPLY_DC,
            'phase': PowerFeedPhaseChoices.PHASE_3PHASE,
            'voltage': 100,
            'amperage': 100,
            'max_utilization': 50,
            'comments': 'New comments',
            'tags': [t.pk for t in tags],
        }

        cls.csv_data = (
            "site,power_panel,name,status,type,supply,phase,voltage,amperage,max_utilization",
            "Site 1,Power Panel 1,Power Feed 4,active,primary,ac,single-phase,120,20,80",
            "Site 1,Power Panel 1,Power Feed 5,active,primary,ac,single-phase,120,20,80",
            "Site 1,Power Panel 1,Power Feed 6,active,primary,ac,single-phase,120,20,80",
        )

        cls.csv_update_data = (
            "id,name,status",
            f"{power_feeds[0].pk},Power Feed 7,{PowerFeedStatusChoices.STATUS_PLANNED}",
            f"{power_feeds[1].pk},Power Feed 8,{PowerFeedStatusChoices.STATUS_PLANNED}",
            f"{power_feeds[2].pk},Power Feed 9,{PowerFeedStatusChoices.STATUS_PLANNED}",
        )

        cls.bulk_edit_data = {
            'power_panel': powerpanels[1].pk,
            'rack': racks[1].pk,
            'status': PowerFeedStatusChoices.STATUS_PLANNED,
            'type': PowerFeedTypeChoices.TYPE_REDUNDANT,
            'supply': PowerFeedSupplyChoices.SUPPLY_DC,
            'phase': PowerFeedPhaseChoices.PHASE_3PHASE,
            'voltage': 100,
            'amperage': 100,
            'max_utilization': 50,
            'comments': 'New comments',
        }

    def test_trace(self):
        self.add_permissions(
            'dcim.view_powerfeed',
            'dcim.view_powerport',
            'dcim.view_cable',
            'dcim.view_device',
        )
        manufacturer = Manufacturer.objects.create(name='Manufacturer', slug='manufacturer-1')
        device_type = DeviceType.objects.create(
            manufacturer=manufacturer, model='Device Type 1', slug='device-type-1'
        )
        role = DeviceRole.objects.create(
            name='Device Role', slug='device-role-1'
        )
        device = Device.objects.create(
            site=Site.objects.first(), device_type=device_type, role=role
        )

        powerfeed = PowerFeed.objects.first()
        powerport = PowerPort.objects.create(
            device=device,
            name='Power Port 1'
        )
        Cable(a_terminations=[powerfeed], b_terminations=[powerport]).save()

        response = self.client.get(reverse('dcim:powerfeed_trace', kwargs={'pk': powerfeed.pk}))
        self.assertHttpStatus(response, 200)


class CoolingIntakeTemplateTestCase(ViewTestCases.DeviceComponentTemplateViewTestCase):
    model = CoolingIntakeTemplate
    bulk_create_permissions = ('dcim.view_devicetype',)
    validation_excluded_fields = ('name', 'label')

    @classmethod
    def setUpTestData(cls):
        manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1')
        devicetype = DeviceType.objects.create(manufacturer=manufacturer, model='Device Type 1', slug='device-type-1')

        CoolingIntakeTemplate.objects.bulk_create((
            CoolingIntakeTemplate(device_type=devicetype, name='Cooling Port Template 1'),
            CoolingIntakeTemplate(device_type=devicetype, name='Cooling Port Template 2'),
            CoolingIntakeTemplate(device_type=devicetype, name='Cooling Port Template 3'),
        ))

        cls.form_data = {
            'device_type': devicetype.pk,
            'name': 'Cooling Port Template X',
            'type': CoolingConnectorTypeChoices.TYPE_UQD,
            'diameter': Decimal('25'),
            'diameter_unit': DiameterUnitChoices.UNIT_MILLIMETER,
            'max_flow': 100,
            'max_flow_unit': FlowRateUnitChoices.UNIT_LITERS_PER_MINUTE,
        }

        cls.bulk_create_data = {
            'device_type': devicetype.pk,
            'name': 'Cooling Port Template [4-6]',
            'type': CoolingConnectorTypeChoices.TYPE_UQD,
            'diameter': Decimal('25'),
            'diameter_unit': DiameterUnitChoices.UNIT_MILLIMETER,
            'max_flow': 100,
            'max_flow_unit': FlowRateUnitChoices.UNIT_LITERS_PER_MINUTE,
        }

        cls.bulk_edit_data = {
            'type': CoolingConnectorTypeChoices.TYPE_UQD,
            'diameter': Decimal('25'),
            'diameter_unit': DiameterUnitChoices.UNIT_MILLIMETER,
            'max_flow': 100,
            'max_flow_unit': FlowRateUnitChoices.UNIT_LITERS_PER_MINUTE,
        }


class CoolingOutflowTemplateTestCase(ViewTestCases.DeviceComponentTemplateViewTestCase):
    model = CoolingOutflowTemplate
    bulk_create_permissions = ('dcim.view_coolingintaketemplate', 'dcim.view_devicetype')
    validation_excluded_fields = ('name', 'label')

    @classmethod
    def setUpTestData(cls):
        manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1')
        devicetype = DeviceType.objects.create(manufacturer=manufacturer, model='Device Type 1', slug='device-type-1')

        CoolingOutflowTemplate.objects.bulk_create((
            CoolingOutflowTemplate(device_type=devicetype, name='Cooling Outlet Template 1'),
            CoolingOutflowTemplate(device_type=devicetype, name='Cooling Outlet Template 2'),
            CoolingOutflowTemplate(device_type=devicetype, name='Cooling Outlet Template 3'),
        ))

        coolingintakes = (
            CoolingIntakeTemplate(device_type=devicetype, name='Cooling Port Template 1'),
        )
        CoolingIntakeTemplate.objects.bulk_create(coolingintakes)

        cls.form_data = {
            'device_type': devicetype.pk,
            'name': 'Cooling Outlet Template X',
            'type': CoolingConnectorTypeChoices.TYPE_UQD,
            'diameter': Decimal('25'),
            'diameter_unit': DiameterUnitChoices.UNIT_MILLIMETER,
            'cooling_intake': coolingintakes[0].pk,
        }

        cls.bulk_create_data = {
            'device_type': devicetype.pk,
            'name': 'Cooling Outlet Template [4-6]',
            'type': CoolingConnectorTypeChoices.TYPE_UQD,
            'diameter': Decimal('25'),
            'diameter_unit': DiameterUnitChoices.UNIT_MILLIMETER,
            'cooling_intake': coolingintakes[0].pk,
        }

        cls.bulk_edit_data = {
            'type': CoolingConnectorTypeChoices.TYPE_UQD,
            'diameter': Decimal('25'),
            'diameter_unit': DiameterUnitChoices.UNIT_MILLIMETER,
        }


class CoolingIntakeTestCase(ViewTestCases.DeviceComponentViewTestCase):
    model = CoolingIntake
    bulk_create_permissions = ('dcim.view_device', 'extras.view_tag')
    validation_excluded_fields = ('name', 'label')

    @classmethod
    def setUpTestData(cls):
        device = create_test_device('Device 1')

        cooling_intakes = (
            CoolingIntake(device=device, name='Cooling Port 1'),
            CoolingIntake(device=device, name='Cooling Port 2'),
            CoolingIntake(device=device, name='Cooling Port 3'),
        )
        CoolingIntake.objects.bulk_create(cooling_intakes)

        tags = create_tags('Alpha', 'Bravo', 'Charlie')

        cls.form_data = {
            'device': device.pk,
            'name': 'Cooling Port X',
            'type': CoolingConnectorTypeChoices.TYPE_UQD,
            'diameter': Decimal('25'),
            'diameter_unit': DiameterUnitChoices.UNIT_MILLIMETER,
            'max_flow': 100,
            'max_flow_unit': FlowRateUnitChoices.UNIT_LITERS_PER_MINUTE,
            'description': 'A cooling port',
            'tags': [t.pk for t in tags],
        }

        cls.bulk_create_data = {
            'device': device.pk,
            'name': 'Cooling Port [4-6]]',
            'type': CoolingConnectorTypeChoices.TYPE_UQD,
            'diameter': Decimal('25'),
            'diameter_unit': DiameterUnitChoices.UNIT_MILLIMETER,
            'max_flow': 100,
            'max_flow_unit': FlowRateUnitChoices.UNIT_LITERS_PER_MINUTE,
            'description': 'A cooling port',
            'tags': [t.pk for t in tags],
        }

        cls.bulk_edit_data = {
            'type': CoolingConnectorTypeChoices.TYPE_UQD,
            'diameter': Decimal('25'),
            'diameter_unit': DiameterUnitChoices.UNIT_MILLIMETER,
            'max_flow': 100,
            'max_flow_unit': FlowRateUnitChoices.UNIT_LITERS_PER_MINUTE,
            'description': 'New description',
        }

        cls.csv_data = (
            "device,name",
            "Device 1,Cooling Port 4",
            "Device 1,Cooling Port 5",
            "Device 1,Cooling Port 6",
        )

        cls.csv_update_data = (
            "id,name,description",
            f"{cooling_intakes[0].pk},Cooling Port 7,New description7",
            f"{cooling_intakes[1].pk},Cooling Port 8,New description8",
            f"{cooling_intakes[2].pk},Cooling Port 9,New description9",
        )


class CoolingOutflowTestCase(ViewTestCases.DeviceComponentViewTestCase):
    model = CoolingOutflow
    bulk_create_permissions = ('dcim.view_coolingintake', 'dcim.view_device', 'extras.view_tag')
    validation_excluded_fields = ('name', 'label')

    @classmethod
    def setUpTestData(cls):
        device = create_test_device('Device 1')

        coolingintakes = (
            CoolingIntake(device=device, name='Cooling Port 1'),
            CoolingIntake(device=device, name='Cooling Port 2'),
        )
        CoolingIntake.objects.bulk_create(coolingintakes)

        cooling_outflows = (
            CoolingOutflow(device=device, name='Cooling Outlet 1', cooling_intake=coolingintakes[0]),
            CoolingOutflow(device=device, name='Cooling Outlet 2', cooling_intake=coolingintakes[0]),
            CoolingOutflow(device=device, name='Cooling Outlet 3', cooling_intake=coolingintakes[0]),
        )
        CoolingOutflow.objects.bulk_create(cooling_outflows)

        tags = create_tags('Alpha', 'Bravo', 'Charlie')

        cls.form_data = {
            'device': device.pk,
            'name': 'Cooling Outlet X',
            'type': CoolingConnectorTypeChoices.TYPE_UQD,
            'diameter': Decimal('25'),
            'diameter_unit': DiameterUnitChoices.UNIT_MILLIMETER,
            'cooling_intake': coolingintakes[1].pk,
            'description': 'A cooling outlet',
            'tags': [t.pk for t in tags],
        }

        cls.bulk_create_data = {
            'device': device.pk,
            'name': 'Cooling Outlet [4-6]',
            'type': CoolingConnectorTypeChoices.TYPE_UQD,
            'diameter': Decimal('25'),
            'diameter_unit': DiameterUnitChoices.UNIT_MILLIMETER,
            'cooling_intake': coolingintakes[1].pk,
            'description': 'A cooling outlet',
            'tags': [t.pk for t in tags],
        }

        cls.bulk_edit_data = {
            'cooling_intake': coolingintakes[1].pk,
            'description': 'New description',
        }

        cls.csv_data = (
            "device,name",
            "Device 1,Cooling Outlet 4",
            "Device 1,Cooling Outlet 5",
            "Device 1,Cooling Outlet 6",
        )

        cls.csv_update_data = (
            "id,name,description",
            f"{cooling_outflows[0].pk},Cooling Outlet 7,New description7",
            f"{cooling_outflows[1].pk},Cooling Outlet 8,New description8",
            f"{cooling_outflows[2].pk},Cooling Outlet 9,New description9",
        )


class CoolingSourceTestCase(ViewTestCases.PrimaryObjectViewTestCase):
    model = CoolingSource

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

        cooling_sources = (
            CoolingSource(
                site=sites[0], location=locations[0], name='Cooling Source 1',
                type=CoolingSourceTypeChoices.TYPE_CHILLER
            ),
            CoolingSource(
                site=sites[0], location=locations[0], name='Cooling Source 2',
                type=CoolingSourceTypeChoices.TYPE_CHILLER
            ),
            CoolingSource(
                site=sites[0], location=locations[0], name='Cooling Source 3',
                type=CoolingSourceTypeChoices.TYPE_CHILLER
            ),
        )
        CoolingSource.objects.bulk_create(cooling_sources)

        tags = create_tags('Alpha', 'Bravo', 'Charlie')

        cls.form_data = {
            'site': sites[1].pk,
            'location': locations[1].pk,
            'name': 'Cooling Source X',
            'type': CoolingSourceTypeChoices.TYPE_COOLING_TOWER,
            'status': CoolingSourceStatusChoices.STATUS_ACTIVE,
            'fluid_type': FluidTypeChoices.FLUID_WATER,
            'tags': [t.pk for t in tags],
        }

        cls.csv_data = (
            "site,location,name,type,status",
            "Site 1,Location 1,Cooling Source 4,chiller,active",
            "Site 1,Location 1,Cooling Source 5,chiller,active",
            "Site 1,Location 1,Cooling Source 6,chiller,active",
        )

        cls.csv_update_data = (
            "id,name",
            f"{cooling_sources[0].pk},Cooling Source 7",
            f"{cooling_sources[1].pk},Cooling Source 8",
            f"{cooling_sources[2].pk},Cooling Source 9",
        )

        cls.bulk_edit_data = {
            'site': sites[1].pk,
            'location': locations[1].pk,
        }


class CoolingFeedTestCase(ViewTestCases.PrimaryObjectViewTestCase):
    model = CoolingFeed

    @classmethod
    def setUpTestData(cls):

        site = Site.objects.create(name='Site 1', slug='site-1')

        cooling_sources = (
            CoolingSource(site=site, name='Cooling Source 1', type=CoolingSourceTypeChoices.TYPE_CHILLER),
            CoolingSource(site=site, name='Cooling Source 2', type=CoolingSourceTypeChoices.TYPE_CHILLER),
        )
        CoolingSource.objects.bulk_create(cooling_sources)

        racks = (
            Rack(site=site, name='Rack 1'),
            Rack(site=site, name='Rack 2'),
        )
        Rack.objects.bulk_create(racks)

        cooling_feeds = (
            CoolingFeed(name='Cooling Feed 1', cooling_source=cooling_sources[0], rack=racks[0]),
            CoolingFeed(name='Cooling Feed 2', cooling_source=cooling_sources[0], rack=racks[0]),
            CoolingFeed(name='Cooling Feed 3', cooling_source=cooling_sources[0], rack=racks[0]),
        )
        CoolingFeed.objects.bulk_create(cooling_feeds)

        tags = create_tags('Alpha', 'Bravo', 'Charlie')

        cls.form_data = {
            'name': 'Cooling Feed X',
            'cooling_source': cooling_sources[1].pk,
            'rack': racks[1].pk,
            'status': CoolingFeedStatusChoices.STATUS_PLANNED,
            'cooling_capacity': 100,
            'max_flow': 50,
            'max_flow_unit': FlowRateUnitChoices.UNIT_LITERS_PER_MINUTE,
            'comments': 'New comments',
            'tags': [t.pk for t in tags],
        }

        cls.csv_data = (
            "site,cooling_source,name,status",
            "Site 1,Cooling Source 1,Cooling Feed 4,active",
            "Site 1,Cooling Source 1,Cooling Feed 5,active",
            "Site 1,Cooling Source 1,Cooling Feed 6,active",
        )

        cls.csv_update_data = (
            "id,name,status",
            f"{cooling_feeds[0].pk},Cooling Feed 7,{CoolingFeedStatusChoices.STATUS_PLANNED}",
            f"{cooling_feeds[1].pk},Cooling Feed 8,{CoolingFeedStatusChoices.STATUS_PLANNED}",
            f"{cooling_feeds[2].pk},Cooling Feed 9,{CoolingFeedStatusChoices.STATUS_PLANNED}",
        )

        cls.bulk_edit_data = {
            'cooling_source': cooling_sources[1].pk,
            'rack': racks[1].pk,
            'status': CoolingFeedStatusChoices.STATUS_PLANNED,
            'cooling_capacity': 100,
            'max_flow': 50,
            'max_flow_unit': FlowRateUnitChoices.UNIT_LITERS_PER_MINUTE,
            'comments': 'New comments',
        }


class VirtualDeviceContextTestCase(ViewTestCases.PrimaryObjectViewTestCase):
    model = VirtualDeviceContext

    @classmethod
    def setUpTestData(cls):
        devices = [create_test_device(name='Device 1')]

        vdcs = (
            VirtualDeviceContext(name='VDC 1', identifier=1, device=devices[0], status='active'),
            VirtualDeviceContext(name='VDC 2', identifier=2, device=devices[0], status='active'),
            VirtualDeviceContext(name='VDC 3', identifier=3, device=devices[0], status='active'),
        )
        VirtualDeviceContext.objects.bulk_create(vdcs)

        tags = create_tags('Alpha', 'Bravo', 'Charlie')

        cls.form_data = {
            'device': devices[0].pk,
            'status': 'active',
            'name': 'VDC 4',
            'identifier': 4,
            'primary_ip4': None,
            'primary_ip6': None,
            'tags': [t.pk for t in tags],
        }

        cls.csv_data = (
            "device,status,name,identifier",
            "Device 1,active,VDC 5,5",
            "Device 1,active,VDC 6,6",
            "Device 1,active,VDC 7,7",
        )

        cls.csv_update_data = (
            "id,status",
            f"{vdcs[0].pk},{VirtualDeviceContextStatusChoices.STATUS_PLANNED}",
            f"{vdcs[1].pk},{VirtualDeviceContextStatusChoices.STATUS_PLANNED}",
            f"{vdcs[2].pk},{VirtualDeviceContextStatusChoices.STATUS_PLANNED}",
        )

        cls.bulk_edit_data = {
            'status': VirtualDeviceContextStatusChoices.STATUS_OFFLINE,
        }

    def test_bulk_edit_device_context_preserves_device(self):
        """
        Regression test: Bulk editing VDCs from the Device's VDCs tab (URL contains
        ?device=<id>) must not clear the device field on those VDCs.
        """
        self.add_permissions('dcim.view_virtualdevicecontext', 'dcim.change_virtualdevicecontext')

        device = VirtualDeviceContext.objects.filter(device__isnull=False).first().device
        vdcs = list(VirtualDeviceContext.objects.filter(device=device)[:3])
        pk_list = [vdc.pk for vdc in vdcs]

        data = {
            'pk': pk_list,
            '_apply': True,
            # Only change status — device is intentionally omitted
            'status': VirtualDeviceContextStatusChoices.STATUS_PLANNED,
        }

        # Simulate navigation from Device -> VDCs tab by passing ?device=<id> as GET param
        url = reverse('dcim:virtualdevicecontext_bulk_edit') + f'?device={device.pk}'
        response = self.client.post(url, data)
        self.assertHttpStatus(response, 302)

        for vdc in VirtualDeviceContext.objects.filter(pk__in=pk_list):
            self.assertEqual(vdc.device, device, msg=f"Device was unexpectedly cleared on VDC '{vdc.name}'")
            self.assertEqual(vdc.status, VirtualDeviceContextStatusChoices.STATUS_PLANNED)

    @tag('regression')  # Ref: #23275
    def test_create_with_primary_ip_without_device(self):
        """A direct add POST with a primary IP but no device re-renders the form with an error."""
        self.add_permissions('dcim.add_virtualdevicecontext', 'ipam.view_ipaddress')
        ip = IPAddress.objects.create(address='192.0.2.1/24')

        response = self.client.post(reverse('dcim:virtualdevicecontext_add'), {
            'name': 'VDC 4',
            'status': 'active',
            'primary_ip4': ip.pk,
        })
        self.assertHttpStatus(response, 200)
        self.assertContains(response, 'Primary IP address must belong to an interface on the assigned device.')
        self.assertFalse(VirtualDeviceContext.objects.filter(name='VDC 4').exists())

    @tag('regression')  # Ref: #23275
    def test_bulk_edit_clear_device_with_primary_ip(self):
        """Bulk clearing the device of a context with a primary IP fails validation and changes nothing."""
        self.add_permissions('dcim.view_virtualdevicecontext', 'dcim.change_virtualdevicecontext')
        device = Device.objects.get(name='Device 1')
        interface = Interface.objects.create(device=device, name='Interface 1', type='1000base-t')
        vdc = VirtualDeviceContext.objects.get(name='VDC 1')
        vdc.primary_ip4 = IPAddress.objects.create(address='192.0.2.1/24', assigned_object=interface)
        vdc.save()

        response = self.client.post(reverse('dcim:virtualdevicecontext_bulk_edit'), {
            'pk': [vdc.pk],
            '_apply': True,
            '_nullify': ['device'],
        })
        self.assertHttpStatus(response, 200)
        self.assertContains(response, 'Primary IP address must belong to an interface on the assigned device.')
        vdc.refresh_from_db()
        self.assertEqual(vdc.device, device)


class MACAddressTestCase(ViewTestCases.PrimaryObjectViewTestCase):
    model = MACAddress

    @classmethod
    def setUpTestData(cls):
        device = create_test_device(name='Device 1')
        interfaces = (
            Interface(device=device, name='Interface 1', type='1000base-t'),
            Interface(device=device, name='Interface 2', type='1000base-t'),
            Interface(device=device, name='Interface 3', type='1000base-t'),
            Interface(device=device, name='Interface 4', type='1000base-t'),
            Interface(device=device, name='Interface 5', type='1000base-t'),
            Interface(device=device, name='Interface 6', type='1000base-t'),
        )
        Interface.objects.bulk_create(interfaces)

        mac_addresses = (
            MACAddress(mac_address='00:00:00:00:00:01', assigned_object=interfaces[0]),
            MACAddress(mac_address='00:00:00:00:00:02', assigned_object=interfaces[1]),
            MACAddress(mac_address='00:00:00:00:00:03', assigned_object=interfaces[2]),
        )
        MACAddress.objects.bulk_create(mac_addresses)

        tags = create_tags('Alpha', 'Bravo', 'Charlie')

        cls.form_data = {
            'mac_address': EUI('00:00:00:00:00:04'),
            'description': 'New MAC address',
            'interface_id': interfaces[3].pk,
            'tags': [t.pk for t in tags],
        }

        cls.csv_data = (
            "mac_address,device,interface",
            "00:00:00:00:00:04,Device 1,Interface 4",
            "00:00:00:00:00:05,Device 1,Interface 5",
            "00:00:00:00:00:06,Device 1,Interface 6",
        )

        cls.csv_update_data = (
            "id,mac_address",
            f"{mac_addresses[0].pk},00:00:00:00:00:0a",
            f"{mac_addresses[1].pk},00:00:00:00:00:0b",
            f"{mac_addresses[2].pk},00:00:00:00:00:0c",
        )

        cls.bulk_edit_data = {
            'description': 'New description',
        }

    def test_set_primary(self):
        """
        Test that MACAddressSetPrimaryView promotes a non-primary MAC to primary and
        redirects to the assigned interface's detail page.
        """
        self.add_permissions('dcim.view_macaddress', 'dcim.change_interface')

        # Use the first MAC fixture which is assigned to an interface but not yet primary
        mac = MACAddress.objects.first()
        interface = mac.assigned_object
        self.assertIsNotNone(interface)
        self.assertIsNone(interface.primary_mac_address)

        url = reverse('dcim:macaddress_set_primary', kwargs={'pk': mac.pk})
        response = self.client.post(url)

        self.assertHttpStatus(response, 302)
        self.assertEqual(response['Location'], interface.get_absolute_url())
        interface.refresh_from_db()
        self.assertEqual(interface.primary_mac_address_id, mac.pk)

    def test_set_primary_already_primary(self):
        """
        Clicking Set as primary on the current primary MAC is a no-op and still
        redirects to the interface.
        """
        self.add_permissions('dcim.view_macaddress', 'dcim.change_interface')

        mac = MACAddress.objects.first()
        interface = mac.assigned_object
        interface.primary_mac_address = mac
        interface.save()

        url = reverse('dcim:macaddress_set_primary', kwargs={'pk': mac.pk})
        response = self.client.post(url)

        self.assertHttpStatus(response, 302)
        self.assertEqual(response['Location'], interface.get_absolute_url())
        interface.refresh_from_db()
        self.assertEqual(interface.primary_mac_address_id, mac.pk)

    def test_set_primary_requires_interface_change_permission(self):
        """
        Attempting to set a primary MAC without change_interface permission
        redirects to the MAC's detail page with an error.
        """
        self.add_permissions('dcim.view_macaddress')

        mac = MACAddress.objects.first()
        url = reverse('dcim:macaddress_set_primary', kwargs={'pk': mac.pk})
        response = self.client.post(url)

        self.assertHttpStatus(response, 302)
        self.assertEqual(response['Location'], mac.get_absolute_url())
        mac.assigned_object.refresh_from_db()
        self.assertIsNone(mac.assigned_object.primary_mac_address)

    def test_set_primary_enforces_object_level_change_permission(self):
        """
        A user with model-level change_interface but a constrained ObjectPermission that excludes the
        target interface cannot set its primary MAC: object-level constraints are enforced, not just
        the model-level permission.
        """
        self.add_permissions('dcim.view_macaddress')
        mac = MACAddress.objects.filter(assigned_object_id__isnull=False).first()
        interface = mac.assigned_object

        # Grant change_interface constrained to a different interface (id != target), so the target
        # is invisible to the change-restricted queryset.
        obj_perm = ObjectPermission(
            name='Constrained interface change',
            actions=['change'],
            constraints={'id__gt': interface.pk},
        )
        obj_perm.save()
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(Interface))

        url = reverse('dcim:macaddress_set_primary', kwargs={'pk': mac.pk})
        response = self.client.post(url)

        self.assertHttpStatus(response, 302)
        self.assertEqual(response['Location'], mac.get_absolute_url())
        interface.refresh_from_db()
        self.assertIsNone(interface.primary_mac_address_id)

    def test_set_primary_get_redirects(self):
        """
        A direct GET (bookmark, prefetch) degrades to the MAC's detail page rather than a 405.
        """
        self.add_permissions('dcim.view_macaddress')
        mac = MACAddress.objects.first()
        url = reverse('dcim:macaddress_set_primary', kwargs={'pk': mac.pk})
        response = self.client.get(url)

        self.assertHttpStatus(response, 302)
        self.assertEqual(response['Location'], mac.get_absolute_url())

    def test_set_primary_anonymous_redirects_to_login(self):
        """
        With LOGIN_REQUIRED, an unauthenticated request is redirected to the login page (via
        LoginRequiredMiddleware) rather than 404ing or acting, for both GET and POST.
        """
        self.client.logout()
        mac = MACAddress.objects.first()
        url = reverse('dcim:macaddress_set_primary', kwargs={'pk': mac.pk})

        with override_settings(LOGIN_REQUIRED=True):
            for method in (self.client.get, self.client.post):
                response = method(url)
                self.assertHttpStatus(response, 302)
                self.assertTrue(response['Location'].startswith(reverse('login')))

    def test_set_primary_honors_return_url(self):
        """
        With a safe return_url supplied (as the list-view action does), the view redirects there
        rather than to the interface, so setting a primary MAC from the list keeps the user on it.
        """
        self.add_permissions('dcim.view_macaddress', 'dcim.change_interface')

        mac = MACAddress.objects.first()
        return_url = reverse('dcim:macaddress_list')
        url = reverse('dcim:macaddress_set_primary', kwargs={'pk': mac.pk})
        response = self.client.post(f'{url}?return_url={return_url}')

        self.assertHttpStatus(response, 302)
        self.assertEqual(response['Location'], return_url)

    @tag('regression')  # Issue #18821
    def test_set_primary_action_list_view_request(self):
        """
        Request-level coverage of the real list-view wiring: GET the MAC list and confirm the
        table is served inside the bulk-edit <form> with the Set as primary action riding it via
        formaction, and no nested <form>. This fails if the list view stops wrapping the table in
        a form or the column's context detection breaks (the class of regression #18821 was).
        """
        self.add_permissions('dcim.view_macaddress')
        mac = MACAddress.objects.filter(assigned_object_id__isnull=False).first()
        list_url = reverse('dcim:macaddress_list')
        set_primary_url = reverse('dcim:macaddress_set_primary', kwargs={'pk': mac.pk})
        action_url = f'{set_primary_url}?return_url={quote(list_url)}'

        response = self.client.get(list_url)
        self.assertHttpStatus(response, 200)
        content = response.content.decode()

        # The action rides the bulk form via a formaction button; it injects no nested <form> of its
        # own (which the parser would drop, producing the original 405).
        self.assertInHTML(
            f'<button type="submit" formaction="{action_url}" formmethod="post" '
            f'class="dropdown-item"><i class="mdi mdi-star-outline"></i> Set as primary</button>',
            content,
        )
        self.assertNotIn(f'<form method="post" action="{set_primary_url}', content)

    @tag('regression')  # Issue #18821
    def test_set_primary_action_embedded_request(self):
        """
        Request-level coverage of the embedded panel wiring: GET the MAC list as ObjectsTablePanel
        does (?embedded=True with the parent object's return_url) and confirm the action renders a
        self-contained <form> (no surrounding form to ride) that returns the user to that object.
        """
        self.add_permissions('dcim.view_macaddress')
        mac = MACAddress.objects.filter(assigned_object_id__isnull=False).first()
        interface_url = mac.assigned_object.get_absolute_url()
        set_primary_url = reverse('dcim:macaddress_set_primary', kwargs={'pk': mac.pk})
        action_url = f'{set_primary_url}?return_url={quote(interface_url)}'

        response = self.client.get(
            reverse('dcim:macaddress_list') + f'?embedded=True&return_url={quote(interface_url)}',
            headers={'hx-request': 'true'},
        )
        self.assertHttpStatus(response, 200)
        content = response.content.decode()

        # A self-contained POST <form> to the returning action URL (valid here, no surrounding form)
        # wraps the submit button. Assert the button structurally; the form's action carries the
        # return_url so the user lands back on the interface.
        self.assertInHTML(
            '<button type="submit" class="dropdown-item">'
            '<i class="mdi mdi-star-outline"></i> Set as primary</button>',
            content,
        )
        self.assertIn(f'<form method="post" action="{action_url}">', content)

    @tag('regression')  # Issue #18821
    def test_set_primary_from_embedded_redirects_to_interface(self):
        """
        A set-primary POST with no return_url falls back to the assigned object's detail page, so
        the action always lands the user on the interface even absent an explicit return target.
        """
        self.add_permissions('dcim.view_macaddress', 'dcim.change_interface')
        mac = MACAddress.objects.filter(assigned_object_id__isnull=False).first()
        interface = mac.assigned_object

        url = reverse('dcim:macaddress_set_primary', kwargs={'pk': mac.pk})
        response = self.client.post(url)

        self.assertHttpStatus(response, 302)
        self.assertEqual(response['Location'], interface.get_absolute_url())

    @tag('regression')  # Issue #20542
    def test_create_macaddress_via_quickadd(self):
        """
        Test creating a MAC address via the quick-add modal mechanism.
        Regression test for issue #20542 where form prefix was missing in POST handler.
        """
        self.add_permissions('dcim.view_macaddress', 'dcim.view_interface', 'extras.view_tag')
        obj_perm = ObjectPermission(name='Test permission', actions=['add'])
        obj_perm.save()
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(self.model))

        # Simulate quick-add form submission with 'quickadd-' prefix
        formatted_data = post_data(self.form_data)
        quickadd_data = {f'quickadd-{k}': v for k, v in formatted_data.items()}
        quickadd_data['_quickadd'] = 'True'

        initial_count = self._get_queryset().count()
        url = f"{self._get_url('add')}?_quickadd=True&target=id_primary_mac_address"
        response = self.client.post(url, data=quickadd_data)

        # Should successfully create the MAC address and return the quick_add_created template
        self.assertHttpStatus(response, 200)
        self.assertIn(b'quick-add-object', response.content)
        self.assertEqual(initial_count + 1, self._get_queryset().count())

    def test_mac_blocks_panel(self):
        """
        The MAC address page lists the MAC blocks containing it, only if the user can view MAC blocks.
        """
        MACBlock.objects.create(prefix='BC:24:11:00:00:00', prefix_length=24, name='Block 1')
        mac_address = MACAddress.objects.create(mac_address='BC:24:11:00:00:01')
        panel_url = 'contains=BC%3A24%3A11%3A00%3A00%3A01'

        self.add_permissions('dcim.view_macaddress')
        response = self.client.get(mac_address.get_absolute_url())
        self.assertHttpStatus(response, 200)
        self.assertNotContains(response, panel_url)

        self.add_permissions('dcim.view_macblock')
        response = self.client.get(mac_address.get_absolute_url())
        self.assertHttpStatus(response, 200)
        self.assertContains(response, panel_url)


class MACBlockTestCase(ViewTestCases.PrimaryObjectViewTestCase):
    model = MACBlock

    @classmethod
    def setUpTestData(cls):
        mac_blocks = (
            MACBlock.objects.create(prefix='BC:24:11:00:00:00', prefix_length=24, name='Block 1'),
            MACBlock.objects.create(prefix='BC:24:12:00:00:00', prefix_length=24, name='Block 2'),
            MACBlock.objects.create(prefix='BC:24:13:00:00:00', prefix_length=24, name='Block 3'),
        )

        tags = create_tags('Alpha', 'Bravo', 'Charlie')

        cls.form_data = {
            'prefix': EUI('BC:24:14:50:00:00'),
            'prefix_length': 28,
            'name': 'Block X',
            'enforce_unique': True,
            'description': 'New MAC block',
            'tags': [t.pk for t in tags],
        }

        cls.csv_data = (
            "prefix,prefix_length,name",
            "BC:24:15:00:00:00,24,Block 4",
            "BC:24:16:00:00:00,28,Block 5",
            "BC:24:17:00:00:00,36,Block 6",
        )

        cls.csv_update_data = (
            "id,name,enforce_unique",
            f"{mac_blocks[0].pk},Block 7,true",
            f"{mac_blocks[1].pk},Block 8,true",
            f"{mac_blocks[2].pk},Block 9,false",
        )

        cls.bulk_edit_data = {
            'name': 'New name',
            'enforce_unique': True,
            'description': 'New description',
        }

    def test_create_duplicate_prefix_with_host_bits(self):
        self.add_permissions('dcim.add_macblock')
        response = self.client.post(
            reverse('dcim:macblock_add'), {'prefix': 'BC:24:11:AA:BB:CC', 'prefix_length': 24}
        )
        self.assertHttpStatus(response, 200)
        self.assertEqual(MACBlock.objects.filter(prefix='BC:24:11:00:00:00', prefix_length=24).count(), 1)

    def test_mac_addresses_panel(self):
        """
        The MAC block page offers to add the first available MAC address within the block.
        """
        self.add_permissions('dcim.view_macblock', 'dcim.view_macaddress', 'dcim.add_macaddress')
        mac_block = MACBlock.objects.get(name='Block 1')
        MACAddress.objects.create(mac_address='BC:24:11:00:00:00')

        response = self.client.get(mac_block.get_absolute_url())
        self.assertHttpStatus(response, 200)
        self.assertContains(response, 'mac_address=BC%3A24%3A11%3A00%3A00%3A01')
