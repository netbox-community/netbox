import re
from contextlib import contextmanager

from django import forms
from django.test import RequestFactory, TestCase

from core.models import ObjectType
from dcim.forms import SiteImportForm
from dcim.models import *
from extras.models import CustomField, JournalEntry, Tag
from netbox.choices import CSVDelimiterChoices, ImportFormatChoices
from netbox.context import current_request
from tenancy.models import Tenant, TenantGroup
from users.models import ObjectPermission, Owner, User
from utilities.forms import CSVModelForm
from utilities.testing import ModelViewTestCase, create_tags


class CSVImportTestCase(ModelViewTestCase):
    model = Region

    @classmethod
    def setUpTestData(cls):
        create_tags('Alpha', 'Bravo', 'Charlie', 'Delta', 'Echo')

    def _get_csv_data(self, csv_data):
        return '\n'.join(csv_data)

    def test_invalid_headers(self):
        """
        Test that import form validation fails when an unknown CSV header is present.
        """
        self.add_permissions('dcim.add_region')

        csv_data = [
            'name,slug,INVALIDHEADER',
            'Region 1,region-1,abc',
            'Region 2,region-2,def',
            'Region 3,region-3,ghi',
        ]
        data = {
            'format': ImportFormatChoices.CSV,
            'data': self._get_csv_data(csv_data),
            'csv_delimiter': CSVDelimiterChoices.AUTO,
        }

        # Form validation should fail with invalid header present
        self.assertHttpStatus(self.client.post(self._get_url('bulk_import'), data), 200)
        self.assertEqual(Region.objects.count(), 0)

        # Correct the CSV header name
        csv_data[0] = 'name,slug,description'
        data['data'] = self._get_csv_data(csv_data)

        # Validation should succeed
        self.assertHttpStatus(self.client.post(self._get_url('bulk_import'), data), 302)
        self.assertEqual(Region.objects.count(), 3)

    def test_valid_tags(self):
        self.add_permissions('dcim.view_region', 'extras.view_tag')
        csv_data = (
            'name,slug,tags',
            'Region 1,region-1,"alpha,bravo"',
            'Region 2,region-2,"charlie,delta"',
            'Region 3,region-3,echo',
            'Region 4,region-4,',
        )

        data = {
            'format': ImportFormatChoices.CSV,
            'data': self._get_csv_data(csv_data),
            'csv_delimiter': CSVDelimiterChoices.AUTO,
        }

        # Assign model-level permission
        obj_perm = ObjectPermission(name='Test permission', actions=['add'])
        obj_perm.save()
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(self.model))

        # Try GET with model-level permission
        self.assertHttpStatus(self.client.get(self._get_url('bulk_import')), 200)

        # Test POST with permission
        self.assertHttpStatus(self.client.post(self._get_url('bulk_import'), data), 302)
        regions = Region.objects.all()
        self.assertEqual(regions.count(), 4)
        self.assertEqual(
            list(regions[0].tags.values_list('name', flat=True)),
            ['Alpha', 'Bravo']
        )
        self.assertEqual(
            list(regions[1].tags.values_list('name', flat=True)),
            ['Charlie', 'Delta']
        )
        self.assertEqual(
            list(regions[2].tags.values_list('name', flat=True)),
            ['Echo']
        )
        self.assertEqual(regions[3].tags.count(), 0)

    def test_invalid_tags(self):
        self.add_permissions('dcim.view_region', 'extras.view_tag')
        csv_data = (
            'name,slug,tags',
            'Region 1,region-1,"Alpha,Bravo"',  # Valid
            'Region 2,region-2,"Alpha,Tango"',  # Invalid
        )

        data = {
            'format': ImportFormatChoices.CSV,
            'data': self._get_csv_data(csv_data),
        }

        # Assign model-level permission
        obj_perm = ObjectPermission(name='Test permission', actions=['add'])
        obj_perm.save()
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(self.model))

        # Try GET with model-level permission
        self.assertHttpStatus(self.client.get(self._get_url('bulk_import')), 200)

        # Test POST with permission
        self.assertHttpStatus(self.client.post(self._get_url('bulk_import'), data), 200)
        self.assertEqual(Region.objects.count(), 0)

    def test_custom_field_defaults(self):
        self.add_permissions('dcim.view_region', 'dcim.add_region')
        csv_data = [
            'name,slug,description',
            'Region 1,region-1,abc',
        ]
        data = {
            'format': ImportFormatChoices.CSV,
            'data': self._get_csv_data(csv_data),
            'csv_delimiter': CSVDelimiterChoices.AUTO,
        }

        cf = CustomField.objects.create(
            name='tcf',
            type='text',
            required=False,
            default='def-cf-text'
        )
        cf.object_types.set([ObjectType.objects.get_for_model(self.model)])

        self.assertHttpStatus(self.client.post(self._get_url('bulk_import'), data), 302)
        region = Region.objects.get(slug='region-1')
        self.assertEqual(region.cf['tcf'], 'def-cf-text')


class CSVImportRelatedObjectAttributeTestCase(ModelViewTestCase):
    """
    A CSV column header of the form `<field>.<attribute>` references related objects by an attribute. Only objects
    and fields the user could read through the REST API may be compared.
    """
    model = Site

    @classmethod
    def setUpTestData(cls):
        tenant_group = TenantGroup.objects.create(name='Tenant Group 1', slug='tenant-group-1')
        cls.tenant = Tenant.objects.create(name='Tenant 1', slug='tenant-1', group=tenant_group)
        cls.region = Region.objects.create(name='Region 1', slug='region-1')
        Tag.objects.create(name='Tag 1', slug='tag-1', description='First')

    def setUp(self):
        super().setUp()
        self.add_permissions('dcim.add_site')

    def import_site(self, header, value):
        """
        Import a single site with the related object column `header` set to `value`, returning the response.
        """
        data = {
            'format': ImportFormatChoices.CSV,
            'data': f'name,slug,status,{header}\nSite 1,site-1,active,"{value}"',
            'csv_delimiter': CSVDelimiterChoices.COMMA,
        }
        return self.client.post(self._get_url('bulk_import'), data)

    def assertImported(self, response):
        self.assertHttpStatus(response, 302)
        self.assertTrue(Site.objects.filter(name='Site 1').exists())
        Site.objects.all().delete()

    def assertNotImported(self, response, message):
        self.assertHttpStatus(response, 200)
        self.assertIn(message, response.content.decode())
        self.assertFalse(Site.objects.exists())

    def test_reference_by_attribute(self):
        self.add_permissions('dcim.view_region', 'tenancy.view_tenant', 'tenancy.view_tenantgroup', 'extras.view_tag')

        for header, value in (
            ('region.name', 'Region 1'),
            ('region.slug', 'region-1'),
            ('region.name__iexact', 'region 1'),
            ('tenant.group__name', 'Tenant Group 1'),
            ('tenant.group__slug__startswith', 'tenant-group'),
            ('tags.name', 'Tag 1'),
            ('tags.description', 'First'),
        ):
            with self.subTest(header=header):
                self.assertImported(self.import_site(header, value))

    def test_reference_by_attribute_of_object_without_view_permission(self):
        self.add_permissions('tenancy.view_tenant')

        for value in ('Tenant Group 1', 'Tenant Group 2'):
            with self.subTest(value=value):
                self.assertNotImported(self.import_site('tenant.group__name', value), 'Object not found')

        self.add_permissions('tenancy.view_tenantgroup')
        self.assertImported(self.import_site('tenant.group__name', 'Tenant Group 1'))

    def test_reference_by_attribute_with_constrained_view_permission(self):
        obj_perm = ObjectPermission.objects.create(
            name='Constrained view', constraints={'name': 'Region 2'}, actions=['view']
        )
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(Region))

        self.assertNotImported(self.import_site('region.slug', 'region-1'), 'Object not found')

        obj_perm.constraints = {'name': 'Region 1'}
        obj_perm.save()
        self.assertImported(self.import_site('region.slug', 'region-1'))

    def test_reference_by_attribute_not_in_rest_api(self):
        self.add_permissions('tenancy.view_tenant', 'tenancy.view_tenantgroup')

        self.assertImported(self.import_site('tenant.group__slug', 'tenant-group-1'))
        # The tree path of a nested group is not returned by the REST API
        for value in ('True', 'False'):
            with self.subTest(value=value):
                self.assertNotImported(
                    self.import_site('tenant.group__path__isnull', value), 'is not a permitted lookup field'
                )

    def test_reference_through_many_valued_relation(self):
        JournalEntry.objects.create(assigned_object=self.tenant, comments='Entry 1')
        self.add_permissions('tenancy.view_tenant', 'extras.view_journalentry')

        self.assertNotImported(
            self.import_site('tenant.journal_entries__comments', 'Entry 1'), 'cannot be traversed'
        )

    def test_many_to_many_reference_by_attribute_of_object_without_view_permission(self):
        Tag.objects.filter(slug='tag-1').update(owner=Owner.objects.create(name='Owner 1'))
        self.add_permissions('extras.view_tag')

        for value in ('Owner 1', 'Owner 2'):
            with self.subTest(value=value):
                self.assertNotImported(self.import_site('tags.owner__name', value), 'Object not found')

        self.add_permissions('users.view_owner')
        self.assertImported(self.import_site('tags.owner__name', 'Owner 1'))
        self.assertEqual(Tag.objects.filter(slug='tag-1').count(), 1)

    def test_many_to_many_reference_by_attribute_not_in_rest_api(self):
        self.add_permissions('extras.view_tag')

        for header, message in (
            ('tags.nonexistent', 'is not a permitted lookup field'),
            ('tags.object_types__model', 'cannot be traversed'),
        ):
            with self.subTest(header=header):
                self.assertNotImported(self.import_site(header, 'site'), message)


class CSVImportDependentFieldTestCase(ModelViewTestCase):
    """
    Fields limited by the value of another field (such as a rack's location, limited by its site) apply the same
    rules when that field is referenced by attribute.
    """
    model = Rack

    @classmethod
    def setUpTestData(cls):
        tenant_group = TenantGroup.objects.create(name='Tenant Group 1', slug='tenant-group-1')
        tenant = Tenant.objects.create(name='Tenant 1', slug='tenant-1', group=tenant_group)
        site = Site.objects.create(name='Site 1', slug='site-1', tenant=tenant)
        Location.objects.create(name='Location 1', slug='location-1', site=site)

    def get_fields_with_errors(self, header, value):
        data = {
            'format': ImportFormatChoices.CSV,
            'data': f'name,status,width,u_height,location,{header}\nRack 1,active,19,42,Location 1,"{value}"',
            'csv_delimiter': CSVDelimiterChoices.COMMA,
        }
        response = self.client.post(self._get_url('bulk_import'), data)
        self.assertHttpStatus(response, 200)
        self.assertFalse(Rack.objects.exists())
        return re.findall(r'Record \d+ (\w+):', response.content.decode())

    def test_dependent_field_with_reference_by_attribute_of_object_without_view_permission(self):
        self.add_permissions(
            'dcim.add_rack', 'dcim.view_site', 'dcim.view_location', 'tenancy.view_tenant'
        )

        for value in ('Tenant Group 1', 'Tenant Group 2'):
            with self.subTest(value=value):
                self.assertEqual(
                    self.get_fields_with_errors('site.tenant__group__name', value), ['site', 'location']
                )

    def test_dependent_field_with_reference_by_attribute(self):
        self.add_permissions(
            'dcim.add_rack', 'dcim.view_site', 'dcim.view_location', 'tenancy.view_tenant', 'tenancy.view_tenantgroup'
        )
        data = {
            'format': ImportFormatChoices.CSV,
            'data': 'name,status,width,u_height,location,site.tenant__group__name\n'
                    'Rack 1,active,19,42,Location 1,Tenant Group 1',
            'csv_delimiter': CSVDelimiterChoices.COMMA,
        }

        self.assertHttpStatus(self.client.post(self._get_url('bulk_import'), data), 302)
        self.assertEqual(Rack.objects.get(name='Rack 1').location.name, 'Location 1')


class CSVImportObjectTypeAttributeTestCase(ModelViewTestCase):
    model = Tag

    def test_object_types_reference_by_attribute(self):
        self.add_permissions('extras.add_tag')
        url = self._get_url('bulk_import')
        data = {
            'format': ImportFormatChoices.CSV,
            'csv_delimiter': CSVDelimiterChoices.COMMA,
        }

        data['data'] = 'name,slug,color,weight,object_types.id\nTag 1,tag-1,ff0000,1000,dcim.site'
        self.assertHttpStatus(self.client.post(url, data), 302)
        self.assertEqual(
            list(Tag.objects.get(slug='tag-1').object_types.values_list('pk', flat=True)),
            [ObjectType.objects.get_for_model(Site).pk]
        )

        data['data'] = 'name,slug,color,weight,object_types.object_permissions__name\nTag 2,tag-2,ff0000,1000,dcim.site'
        response = self.client.post(url, data)
        self.assertHttpStatus(response, 200)
        self.assertIn('cannot be traversed', response.content.decode())
        self.assertFalse(Tag.objects.filter(slug='tag-2').exists())


@contextmanager
def request_as(user):
    """
    Set the current request to one made by the given user.
    """
    request = RequestFactory().get('/')
    request.user = user
    token = current_request.set(request)
    try:
        yield
    finally:
        current_request.reset(token)


class CSVImportFormRequestingUserTestCase(TestCase):
    """
    A CSV import form given no user resolves related object attributes with the view permissions of the current
    request's user. Outside a request and without a user, they are refused with a form error.
    """
    headers = {'name': None, 'slug': None, 'status': None, 'region': 'slug'}

    @classmethod
    def setUpTestData(cls):
        cls.region = Region.objects.create(name='Region 1', slug='region-1')
        cls.viewer = User.objects.create_user(username='viewer')
        obj_perm = ObjectPermission.objects.create(name='View regions', actions=['view'])
        obj_perm.users.add(cls.viewer)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(Region))
        cls.nonviewer = User.objects.create_user(username='nonviewer')

    def get_form(self, **kwargs):
        data = {'name': 'Site 1', 'slug': 'site-1', 'status': 'active', 'region': 'region-1'}
        return SiteImportForm(data=data, headers=self.headers, **kwargs)

    def test_reference_by_attribute_uses_request_user(self):
        with request_as(User.objects.get(pk=self.nonviewer.pk)):
            form = self.get_form()
            self.assertFalse(form.is_valid())
        self.assertIn('region', form.errors)

        with request_as(User.objects.get(pk=self.viewer.pk)):
            form = self.get_form()
            self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data['region'], self.region)

    def test_reference_by_attribute_without_user_is_refused(self):
        form = self.get_form()
        self.assertFalse(form.is_valid())
        self.assertEqual(list(form.errors), ['__all__'])
        self.assertIn('No user available to enforce view permissions', form.non_field_errors()[0])

    def test_explicit_user_overrides_request_user(self):
        with request_as(User.objects.get(pk=self.nonviewer.pk)):
            form = self.get_form(user=User.objects.get(pk=self.viewer.pk))
            self.assertTrue(form.is_valid(), form.errors)

        with request_as(User.objects.get(pk=self.viewer.pk)):
            form = self.get_form(user=User.objects.get(pk=self.nonviewer.pk))
            self.assertFalse(form.is_valid())
        self.assertIn('region', form.errors)

    def test_reference_by_attribute_of_field_without_attribute_support_is_refused(self):
        class RegionImportForm(CSVModelForm):
            parent = forms.ModelChoiceField(queryset=Region.objects.all(), to_field_name='name')

            class Meta:
                model = Region
                fields = ('name', 'slug', 'parent')

        # A single field returned by the REST API is compared as before
        data = {'name': 'Region 2', 'slug': 'region-2', 'parent': 'region-1'}
        form = RegionImportForm(data=data, headers={'name': None, 'slug': None, 'parent': 'slug'}, user=self.viewer)
        self.assertTrue(form.is_valid(), form.errors)

        # The header is reported once for the whole form, whatever the cell holds
        for to_field, value in (
            ('slug__startswith', 'region'), ('parent__slug', 'region-1'), ('_path', ''), ('slug__startswith', ''),
        ):
            with self.subTest(to_field=to_field, value=value):
                data['parent'] = value
                headers = {'name': None, 'slug': None, 'parent': to_field}
                form = RegionImportForm(data=data, headers=headers, user=self.viewer)
                self.assertFalse(form.is_valid())
                self.assertEqual(list(form.errors), [forms.forms.NON_FIELD_ERRORS])
                [error] = form.non_field_errors()
                self.assertIn(f'parent.{to_field}', error)
                self.assertIn(f'parent cannot be referenced by {to_field}', error)

    def test_reference_by_attribute_of_field_without_attribute_support_requires_view_permission(self):
        class RegionImportForm(CSVModelForm):
            parent = forms.ModelChoiceField(queryset=Region.objects.all(), to_field_name='name')

            class Meta:
                model = Region
                fields = ('name', 'slug', 'parent')

        headers = {'name': None, 'slug': None, 'parent': 'slug'}
        data = {'name': 'Region 2', 'slug': 'region-2', 'parent': 'region-1'}

        form = RegionImportForm(data=data, headers=headers, user=self.nonviewer)
        self.assertFalse(form.is_valid())
        self.assertIn('parent', form.errors)

        form = RegionImportForm(data=data, headers=headers, user=self.viewer)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data['parent'], self.region)

    def test_unsupported_reference_of_required_field_reports_only_the_header(self):
        class LocationImportForm(CSVModelForm):
            site = forms.ModelChoiceField(queryset=Site.objects.all(), to_field_name='name')

            class Meta:
                model = Location
                fields = ('name', 'slug', 'site')

        Site.objects.create(name='Site 1', slug='site-1')
        for value in ('site', ''):
            with self.subTest(value=value):
                data = {'name': 'Location 1', 'slug': 'location-1', 'site': value}
                headers = {'name': None, 'slug': None, 'site': 'slug__startswith'}
                form = LocationImportForm(data=data, headers=headers, user=self.viewer)
                self.assertFalse(form.is_valid())
                self.assertEqual(list(form.errors), [forms.forms.NON_FIELD_ERRORS])

    def test_reference_by_pk_of_field_without_attribute_support(self):
        class RegionImportForm(CSVModelForm):
            parent = forms.ModelChoiceField(queryset=Region.objects.all(), to_field_name='name')

            class Meta:
                model = Region
                fields = ('name', 'slug', 'parent')

        # `pk` is an alias for the ID, as for fields which support attribute references
        for to_field in ('id', 'pk'):
            with self.subTest(to_field=to_field):
                data = {'name': 'Region 2', 'slug': 'region-2', 'parent': str(self.region.pk)}
                headers = {'name': None, 'slug': None, 'parent': to_field}
                form = RegionImportForm(data=data, headers=headers, user=self.viewer)
                self.assertTrue(form.is_valid(), form.errors)
                self.assertEqual(form.cleaned_data['parent'], self.region)


class CSVImportRackTypeTestCase(ModelViewTestCase):
    model = RackType

    def test_manufacturer_reference_by_attribute(self):
        Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1')
        self.add_permissions('dcim.add_racktype', 'dcim.view_manufacturer')
        data = {
            'format': ImportFormatChoices.CSV,
            'data': 'manufacturer.slug,model,slug,form_factor,width,u_height\n'
                    'manufacturer-1,Rack Type 1,rack-type-1,4-post-cabinet,19,42',
            'csv_delimiter': CSVDelimiterChoices.COMMA,
        }

        self.assertHttpStatus(self.client.post(self._get_url('bulk_import'), data), 302)
        self.assertEqual(RackType.objects.get(slug='rack-type-1').manufacturer.slug, 'manufacturer-1')
