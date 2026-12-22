import datetime
import hashlib
import uuid
from unittest.mock import Mock, patch

from django.contrib.contenttypes.models import ContentType
from django.contrib.staticfiles import finders
from django.core.exceptions import NON_FIELD_ERRORS, ImproperlyConfigured
from django.db import DEFAULT_DB_ALIAS, connection, connections
from django.db.backends.postgresql.psycopg_any import NumericRange
from django.db.models import ProtectedError
from django.http import Http404
from django.test import RequestFactory, TestCase, TransactionTestCase, override_settings, tag
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils.timezone import now
from netaddr import IPNetwork
from rest_framework import serializers, status
from rest_framework.exceptions import ValidationError
from rest_framework.request import Request
from rest_framework.serializers import Serializer
from rest_framework.settings import api_settings
from rest_framework.test import APIClient

from circuits.models import Provider
from core.models import DataFile, DataSource, ObjectType
from dcim.api.serializers import DeviceSerializer, InterfaceSerializer, RackSerializer, SiteSerializer
from dcim.api.views import DeviceTypeViewSet, SiteViewSet
from dcim.models import (
    Cable,
    ConsolePort,
    ConsoleServerPort,
    Device,
    DeviceRole,
    DeviceType,
    Interface,
    InterfaceTemplate,
    Location,
    Manufacturer,
    Rack,
    Region,
    Site,
    VirtualChassis,
)
from extras.api.serializers import JournalEntrySerializer
from extras.models import ExportTemplate, JournalEntry
from ipam.api.serializers import IPAddressSerializer, RouteTargetSerializer, VRFSerializer
from ipam.models import ASN, VRF, IPAddress, RouteTarget
from netbox.api.exceptions import QuerySetNotOrdered, SerializerNotFound
from netbox.api.fields import (
    ContentTypeField,
    IntegerRangeSerializer,
    RelatedObjectCountField,
    RelatedObjectsField,
    get_nested_serializer_context,
)
from netbox.api.pagination import NetBoxPagination
from netbox.api.serializers import ValidatedModelSerializer, WritableNestedSerializer
from netbox.api.viewsets.mixins import BulkUpdateModelMixin
from users.api.serializers import TokenSerializer
from users.constants import TOKEN_PREFIX
from users.models import ObjectPermission, Token, User
from utilities.api import get_serializer_for_model
from utilities.testing import APITestCase, create_test_device, create_test_virtualmachine
from virtualization.api.serializers import VMInterfaceSerializer
from virtualization.models import VMInterface
from vpn.api.serializers import L2VPNSerializer
from vpn.choices import L2VPNTypeChoices
from vpn.models import L2VPN, L2VPNTermination


class AppTestCase(APITestCase):

    def test_http_headers(self):
        response = self.client.get(reverse('api-root'), **self.header)

        # Check that all custom response headers are present and valid
        self.assertEqual(response.status_code, 200)
        request_id = response.headers['X-Request-ID']
        uuid.UUID(request_id)

    def test_root(self):
        url = reverse('api-root')
        response = self.client.get(f'{url}?format=api', **self.header)

        self.assertEqual(response.status_code, 200)

    def test_status(self):
        url = reverse('api-status')
        response = self.client.get(f'{url}?format=api', **self.header)

        self.assertEqual(response.status_code, 200)

    def test_authentication_check(self):
        url = reverse('api-authentication-check')

        # Test an unauthenticated request
        response = self.client.get(f'{url}')
        self.assertEqual(response.status_code, 403)

        # Test an authenticated request
        response = self.client.get(f'{url}', **self.header)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['id'], self.user.pk)


class BrowsableAPITestCase(APITestCase):

    def test_root(self):
        response = self.client.get(f'{reverse("api-root")}?format=api', **self.header)
        content = response.content.decode()

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'rest_framework/api.html')
        self.assertTemplateNotUsed(response, 'rest_framework/base.html')
        self.assertIn('netbox.css', content)
        self.assertIn('<meta name="robots" content="NONE,NOARCHIVE" />', content)
        self.assertNotIn('static/rest_framework/', content)
        # The notifications menu is omitted
        self.assertNotIn(reverse('extras:notifications'), content)
        self.assertIn('data-api-method="OPTIONS"', content)

    @override_settings(COPILOT_ENABLED=True, NETBOX_COPILOT_URL='https://copilot.example.com/load.js')
    def test_ui_extensions_omitted(self):
        self.user.config.set('ui.copilot_enabled', 'true', commit=True)

        # Plugin <head> content and the Copilot script are present on UI pages...
        self.client.force_login(self.user)
        content = self.client.get(reverse('home')).content.decode()
        self.assertIn('<!-- HEAD CONTENT -->', content)
        self.assertIn('copilot.example.com', content)

        # ...but not in the browsable API
        content = self.client.get(f'{reverse("api-root")}?format=api').content.decode()
        self.assertNotIn('<!-- HEAD CONTENT -->', content)
        self.assertNotIn('copilot.example.com', content)

    def test_paginated_list(self):
        Site.objects.bulk_create([
            Site(name=f'Site {i}', slug=f'site-{i}') for i in range(1, 4)
        ])
        self.add_permissions('dcim.view_site')
        url = reverse('dcim-api:site-list')

        response = self.client.get(f'{url}?format=api&limit=1', **self.header)
        content = response.content.decode()

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'rest_framework/pagination/numbers.html')
        self.assertIn('class="page-link"', content)
        # URLs in the response body are linked
        self.assertIn(f'<a href="http://testserver{url}?format=api&amp;limit=1&amp;offset=1"', content)

    def test_extra_actions(self):
        device = create_test_device('Device 1')
        self.add_permissions('dcim.view_device')
        url = reverse('dcim-api:device-detail', kwargs={'pk': device.pk})

        response = self.client.get(f'{url}?format=api', **self.header)
        content = response.content.decode()

        self.assertEqual(response.status_code, 200)
        self.assertIn(reverse('dcim-api:device-render-config', kwargs={'pk': device.pk}), content)

    def test_static_files_excluded(self):
        # REST framework's bundled assets are not collected
        self.assertIsNone(finders.find('rest_framework/css/bootstrap.min.css'))
        # Other apps' assets are
        self.assertIsNotNone(finders.find('django_htmx/django-htmx.js'))


class NonFieldErrorKeyTestCase(APITestCase):
    """
    REST framework's key for errors which pertain to no particular field is configured to match
    Django's, so that the API reports such an error under `__all__` regardless of which layer
    rejected the request (see REST_FRAMEWORK['NON_FIELD_ERRORS_KEY'] in settings). Model validation
    errors are keyed by Django, having reached the response by way of full_clean(); errors raised by
    a serializer or field are keyed by REST framework.
    """
    def setUp(self):
        super().setUp()
        self.add_permissions('dcim.add_site', 'dcim.view_site', 'dcim.change_site')
        self.url = reverse('dcim-api:site-list')

    def test_setting_matches_django(self):
        self.assertEqual(api_settings.NON_FIELD_ERRORS_KEY, NON_FIELD_ERRORS)

    def test_serializer_error_uses_all_key(self):
        """An error from REST framework's own machinery (here, a non-dictionary item)."""
        response = self.client.post(self.url, ['not an object'], format='json', **self.header)

        self.assertEqual(response.status_code, 400)
        self.assertIn(NON_FIELD_ERRORS, response.data['errors'][0]['errors'])

    def test_model_validation_error_uses_all_key(self):
        """An error from Django's full_clean(), which uses this key of its own accord."""
        site = Site.objects.create(name='Site 1', slug='site-1')
        # A Location's name must be unique within its Site, enforced by a model constraint
        location_url = reverse('dcim-api:location-list')
        self.add_permissions('dcim.add_location', 'dcim.view_location')
        data = {'name': 'Location 1', 'slug': 'location-1', 'site': site.pk}
        self.assertEqual(self.client.post(location_url, data, format='json', **self.header).status_code, 201)

        response = self.client.post(location_url, data, format='json', **self.header)

        self.assertEqual(response.status_code, 400)
        self.assertIn(NON_FIELD_ERRORS, response.data)


class RelatedObjectCountFieldTestCase(TestCase):
    """
    RelatedObjectCountFields are populated by annotations applied to a viewset's queryset, which are only
    added when serializing an object via its own endpoint (including ?brief=1). They are never annotated when
    the object is rendered as a nested related object, so those without a fallback must be omitted from nested
    representations to keep the generated OpenAPI schema honest. See #22154.
    """
    def test_count_field_omitted_when_nested(self):
        """A nested serializer must drop RelatedObjectCountFields (e.g. RackSerializer.device_count)."""
        serializer = RackSerializer(nested=True)
        count_fields = [
            name for name, field in serializer.fields.items() if isinstance(field, RelatedObjectCountField)
        ]
        self.assertEqual(count_fields, [])
        self.assertNotIn('device_count', serializer.fields)

    def test_count_field_retained_in_brief_mode(self):
        """?brief=1 (fields=brief_fields, not nested) must retain RelatedObjectCountFields."""
        serializer = RackSerializer(fields=RackSerializer.Meta.brief_fields)
        self.assertIn('device_count', serializer.fields)
        self.assertIsInstance(serializer.fields['device_count'], RelatedObjectCountField)

    def test_count_field_with_fallback_retained_when_nested(self):
        """A nested serializer keeps a requested count field that has a fallback."""
        serializer = InterfaceSerializer(nested=True, fields=['id', 'count_ipaddresses'])
        self.assertEqual(set(serializer.fields), {'id', 'count_ipaddresses'})

    def test_count_field_without_fallback_omitted_when_unannotated(self):
        """A count field without a fallback is left out of an unannotated object's representation."""
        serializer = RackSerializer(Rack(pk=1), fields=['id', 'device_count'])
        self.assertEqual(serializer.data, {'id': 1})


class NetBoxPaginationTestCase(TestCase):

    def setUp(self):
        self.paginator = NetBoxPagination()
        self.factory = RequestFactory()

    def _make_drf_request(self, path='/', query_params=None):
        """Helper to create a proper DRF Request object"""
        return Request(self.factory.get(path, query_params or {}))

    def test_raises_exception_for_unordered_queryset(self):
        """Should raise QuerySetNotOrdered for unordered QuerySet"""
        queryset = Token.objects.all().order_by()
        request = self._make_drf_request()

        with self.assertRaises(QuerySetNotOrdered) as cm:
            self.paginator.paginate_queryset(queryset, request)

        error_msg = str(cm.exception)
        self.assertIn("Paginating over an unordered queryset is unreliable", error_msg)
        self.assertIn("Ensure that a minimal ordering has been applied", error_msg)

    def test_allows_ordered_queryset(self):
        """Should not raise exception for ordered QuerySet"""
        queryset = Token.objects.all().order_by('created')
        request = self._make_drf_request()

        self.paginator.paginate_queryset(queryset, request)  # Should not raise exception

    def test_allows_non_queryset_iterables(self):
        """Should not raise exception for non-QuerySet iterables"""
        iterable = [1, 2, 3, 4, 5]
        request = self._make_drf_request()

        self.paginator.paginate_queryset(iterable, request)  # Should not raise exception

    def test_get_start_returns_none_when_absent(self):
        """get_start() returns None when start param is not in the request"""
        request = self._make_drf_request()
        self.assertIsNone(self.paginator.get_start(request))

    def test_get_start_returns_integer(self):
        """get_start() returns an integer when start param is present"""
        request = self._make_drf_request(query_params={'start': '42'})
        self.assertEqual(self.paginator.get_start(request), 42)

    def test_get_start_raises_for_negative(self):
        """get_start() raises ValidationError for negative values"""
        request = self._make_drf_request(query_params={'start': '-1'})
        with self.assertRaises(ValidationError):
            self.paginator.get_start(request)

    def test_cursor_and_offset_conflict_raises_validation_error(self):
        """paginate_queryset() raises ValidationError when both start and offset are specified"""
        queryset = Token.objects.all().order_by('created')
        request = self._make_drf_request(query_params={'start': '1', 'offset': '10'})
        with self.assertRaises(ValidationError):
            self.paginator.paginate_queryset(queryset, request)

    def test_cursor_and_ordering_conflict_raises_validation_error(self):
        """paginate_queryset() raises ValidationError when both start and ordering are specified"""
        queryset = Token.objects.all().order_by('created')
        request = self._make_drf_request(query_params={'start': '1', 'ordering': 'created'})
        with self.assertRaises(ValidationError):
            self.paginator.paginate_queryset(queryset, request)


class IntegerRangeSerializerTestCase(TestCase):

    def test_to_representation_emits_inclusive_bounds_for_non_canonical_range(self):
        """A NumericRange with bounds='[]' must serialize to its inclusive (lower, upper) pair."""
        serializer = IntegerRangeSerializer()
        self.assertEqual(
            serializer.to_representation(NumericRange(100, 199, bounds='[]')),
            (100, 199)
        )
        self.assertEqual(
            serializer.to_representation(NumericRange(100, 200, bounds='[)')),
            (100, 199)
        )

    def test_to_internal_value_produces_canonical_half_open_range(self):
        """An inclusive [lo, hi] pair is normalized to NumericRange(lo, hi+1, '[)')."""
        serializer = IntegerRangeSerializer()
        self.assertEqual(
            serializer.to_internal_value([100, 199]),
            NumericRange(100, 200, bounds='[)')
        )

    def test_to_internal_value_rejects_malformed_input(self):
        """Input must be a two-element list or tuple of ints."""
        serializer = IntegerRangeSerializer()
        with self.assertRaises(ValidationError):
            serializer.to_internal_value('100-200')
        with self.assertRaises(ValidationError):
            serializer.to_internal_value([100])
        with self.assertRaises(ValidationError):
            serializer.to_internal_value([100, 200, 300])

    def test_to_internal_value_rejects_non_integer_bounds(self):
        """Range boundaries must be integers, not strings or floats."""
        serializer = IntegerRangeSerializer()
        with self.assertRaises(ValidationError):
            serializer.to_internal_value(['100', '200'])
        with self.assertRaises(ValidationError):
            serializer.to_internal_value([100.5, 200.5])


class ContentTypeFieldTestCase(TestCase):

    def test_to_internal_value_resolves_content_type_within_queryset(self):
        """A content type present in the field's declared queryset resolves successfully."""
        site_ct = ContentType.objects.get_for_model(Site)
        field = ContentTypeField(queryset=ContentType.objects.filter(pk=site_ct.pk))
        self.assertEqual(field.to_internal_value('dcim.site'), site_ct)

    def test_to_internal_value_rejects_content_type_outside_queryset(self):
        """
        Regression test for #22748: ContentTypeField.to_internal_value() previously resolved
        against the raw, unfiltered ContentType table via get_by_natural_key(), ignoring the
        field's own declared queryset entirely. A content type that is real and resolvable in
        general, but falls outside the specific queryset a given field declares, must be
        rejected rather than silently accepted.
        """
        site_ct = ContentType.objects.get_for_model(Site)
        device_ct = ContentType.objects.get_for_model(Device)

        # Scope the field to a single, unrelated content type so `dcim.site` is guaranteed to
        # fall outside it.
        field = ContentTypeField(queryset=ContentType.objects.filter(pk=device_ct.pk))
        with self.assertRaises(ValidationError):
            field.to_internal_value('dcim.site')

        # Sanity check: the rejected content type is a genuine, generally-resolvable content
        # type, so the rejection above is attributable to queryset scoping and not a bogus value.
        self.assertTrue(ContentType.objects.filter(pk=site_ct.pk).exists())

    def test_to_internal_value_rejects_malformed_input(self):
        """Input must be exactly '<app_label>.<model>'."""
        field = ContentTypeField(queryset=ContentType.objects.all())
        with self.assertRaises(ValidationError):
            field.to_internal_value('not-a-valid-format')
        with self.assertRaises(ValidationError):
            field.to_internal_value('too.many.dots')

    def test_to_internal_value_rejects_nonexistent_content_type(self):
        """A syntactically valid but nonexistent content type must be rejected."""
        field = ContentTypeField(queryset=ContentType.objects.all())
        with self.assertRaises(ValidationError):
            field.to_internal_value('nonexistent_app.nonexistent_model')

    def test_to_internal_value_many_rejects_content_type_outside_queryset(self):
        """
        many=True wraps the field in a ManyRelatedField, which delegates per-item validation to
        the child field's to_internal_value() unconditionally; the same queryset scoping must
        hold there too.
        """
        device_ct = ContentType.objects.get_for_model(Device)
        field = ContentTypeField(queryset=ContentType.objects.filter(pk=device_ct.pk), many=True)

        self.assertEqual(field.to_internal_value(['dcim.device']), [device_ct])
        with self.assertRaises(ValidationError):
            field.to_internal_value(['dcim.device', 'dcim.site'])


class SerializedPKRelatedFieldTestCase(APITestCase):

    @classmethod
    def setUpTestData(cls):
        route_targets = (
            RouteTarget(name='65000:1'),
            RouteTarget(name='65000:2'),
            RouteTarget(name='65000:3'),
        )
        RouteTarget.objects.bulk_create(route_targets)

        vrfs = (
            VRF(name='VRF 1'),
            VRF(name='VRF 2'),
        )
        VRF.objects.bulk_create(vrfs)
        vrfs[0].import_targets.set(route_targets[:2])
        vrfs[1].import_targets.set(route_targets[1:])

    def test_to_representation_reuses_nested_serializer(self):
        """A field builds one nested serializer for all its objects, lazily, in nested and full mode."""
        context = {'request': RequestFactory().get('/')}
        route_targets = RouteTarget.objects.order_by('name')
        for serializer_class, nested in ((L2VPNSerializer, True), (VRFSerializer, False)):
            with self.subTest(serializer=serializer_class.__name__):
                expected = [
                    RouteTargetSerializer(route_target, nested=nested, context=context).data
                    for route_target in route_targets
                ]
                with patch.object(
                    RouteTargetSerializer, '__init__', autospec=True, side_effect=RouteTargetSerializer.__init__
                ) as init:
                    field = serializer_class(context=context).fields['import_targets']
                    self.assertEqual(field.to_representation([]), [])
                    self.assertEqual(init.call_count, 0)
                    self.assertEqual(field.to_representation(route_targets), expected)
                self.assertEqual(init.call_count, 1)

    def test_list_reuses_nested_serializer_per_request(self):
        """Each list request builds its own nested serializer, also through the browsable API."""
        self.add_permissions('ipam.view_vrf')
        url = reverse('ipam-api:vrf-list')

        def get(params, host):
            with patch.object(
                RouteTargetSerializer, '__init__', autospec=True, side_effect=RouteTargetSerializer.__init__
            ) as init:
                response = self.client.get(
                    url, {'fields': 'name,import_targets', **params}, HTTP_HOST=host, **self.header
                )
            self.assertEqual(response.status_code, 200)
            return init.call_count, response.data['results']

        one, _ = get({'name': 'VRF 1'}, 'a.example.com')
        two, vrfs = get({}, 'b.example.com')
        self.assertEqual(one, two)
        self.assertEqual(
            {vrf['name']: [target['name'] for target in vrf['import_targets']] for vrf in vrfs},
            {'VRF 1': ['65000:1', '65000:2'], 'VRF 2': ['65000:2', '65000:3']},
        )
        for vrf in vrfs:
            for target in vrf['import_targets']:
                self.assertTrue(target['url'].startswith('http://b.example.com/'))

        response = self.client.get(url, {'format': 'api'}, **self.header)
        self.assertContains(response, '65000:3')


class ValidatedModelSerializerTestCase(TestCase):

    def test_serializers_declare_model_clean_fields(self):
        """Serializers accepting a data file must declare the fields SyncedDataMixin.clean() normalizes."""
        normalized_fields = {'data_source', 'data_path', 'auto_sync_enabled', 'data_synced'}

        for object_type in ObjectType.objects.with_feature('synced_data'):
            model = object_type.model_class()
            if model is None:
                continue
            try:
                serializer = get_serializer_for_model(model)
            except SerializerNotFound:
                continue
            # Only serializers that let a client bind a data file have normalization to preserve
            data_file = serializer().fields.get('data_file')
            if data_file is None or data_file.read_only:
                continue
            with self.subTest(model=model._meta.label):
                declared = set(getattr(serializer.Meta, 'model_clean_fields', ()))
                self.assertTrue(
                    normalized_fields.issubset(declared),
                    f'{serializer.__name__}.Meta.model_clean_fields is missing '
                    f'{sorted(normalized_fields - declared)}'
                )

    def test_model_clean_fields_is_opt_in(self):
        """A declared field takes its value from the cleaned instance, while an undeclared one keeps the input."""
        datasource = DataSource.objects.create(
            name='Data Source 1',
            type='local',
            source_url='file:///tmp/netbox-datasource/',
        )
        file_data = b'{{ synced }}'
        datafile = DataFile.objects.create(
            source=datasource,
            path='exports/devices.j2',
            last_updated=now(),
            size=len(file_data),
            hash=hashlib.sha256(file_data).hexdigest(),
            data=file_data,
        )

        class PlainSerializer(ValidatedModelSerializer):
            class Meta:
                model = ExportTemplate
                fields = ['name', 'template_code', 'data_file']

        class OptedInSerializer(PlainSerializer):
            class Meta(PlainSerializer.Meta):
                model_clean_fields = ('template_code',)

        payload = {
            'name': 'Export Template X',
            'template_code': '{# placeholder #}',
            'data_file': datafile.pk,
        }

        plain = PlainSerializer(data=payload)
        self.assertTrue(plain.is_valid(), plain.errors)
        self.assertEqual(plain.validated_data['template_code'], '{# placeholder #}')

        opted_in = OptedInSerializer(data=payload)
        self.assertTrue(opted_in.is_valid(), opted_in.errors)
        self.assertEqual(opted_in.validated_data['template_code'], '{{ synced }}')

    def test_nested_serializer_skips_model_validation(self):
        """A serializer representing a nested object resolves its input without calling validate()."""

        class OptedInSerializer(ValidatedModelSerializer):
            class Meta:
                model = ExportTemplate
                fields = ['name', 'template_code']
                brief_fields = ('name',)
                model_clean_fields = ('template_code',)

        export_template = ExportTemplate.objects.create(name='Export Template 1', template_code='{# untouched #}')
        serializer = OptedInSerializer(nested=True)

        with patch.object(OptedInSerializer, 'validate') as validate:
            self.assertEqual(serializer.run_validation(export_template.pk), export_template)
        validate.assert_not_called()


class WritableNestedSerializerTestCase(TestCase):

    def test_skips_validation(self):
        """A WritableNestedSerializer resolves its input without running validators or validate()."""

        class NestedExportTemplateSerializer(WritableNestedSerializer):
            class Meta:
                model = ExportTemplate
                fields = ['id', 'name']

        export_template = ExportTemplate.objects.create(name='Export Template 1', template_code='{# untouched #}')
        serializer = NestedExportTemplateSerializer()

        with (
            patch.object(NestedExportTemplateSerializer, 'run_validators') as run_validators,
            patch.object(NestedExportTemplateSerializer, 'validate') as validate,
        ):
            self.assertEqual(serializer.run_validation(export_template.pk), export_template)
        run_validators.assert_not_called()
        validate.assert_not_called()


ROUTED_ALIAS = 'routed'


class SiteRouter:
    """
    Route Site queries to a second connection, as a plugin's router may.
    """
    def db_for_read(self, model, **hints):
        return ROUTED_ALIAS if model is Site else None

    db_for_write = db_for_read

    def allow_relation(self, obj1, obj2, **hints):
        return True


@override_settings(DATABASE_ROUTERS=[SiteRouter()])
class BulkOperationRoutingTestCase(TransactionTestCase):
    """
    Exercise the bulk operations on a connection which DATABASE_ROUTERS selects in place of the default one, as
    netbox-branching does for an active branch. Uses TransactionTestCase so that the default connection is not in
    a transaction while the request is served, as is the case outside of tests.

    Note: TransactionTestCase teardown flushes all tables, which removes rows seeded by data migrations from a
    --keepdb database (e.g. the dcim.0206 ModuleTypeProfiles). A fresh test database restores them.
    """
    client_class = APIClient

    def setUp(self):
        # A second connection to the test database, standing in for e.g. a branch schema
        routed = connections[DEFAULT_DB_ALIAS].copy(ROUTED_ALIAS)
        connections[ROUTED_ALIAS] = routed
        self.addCleanup(connections.__delitem__, ROUTED_ALIAS)
        self.addCleanup(routed.close)

        # A superuser, as this case covers transaction handling rather than permission enforcement
        user = User.objects.create_user(username='testuser', is_superuser=True)
        token = Token.objects.create(user=user)
        self.header = {'HTTP_AUTHORIZATION': f'Bearer {TOKEN_PREFIX}{token.key}.{token.token}'}
        self.url = reverse('dcim-api:site-list')

    @tag('regression')  # Ref: #23367
    def test_bulk_create_rollback(self):
        """Roll back a bulk create on the routed connection when one object is invalid."""
        data = [
            {'name': 'Site 1', 'slug': 'site-1'},
            {'name': 'Site 2'},
        ]
        with patch('netbox.context_managers.flush_events') as flush_events:
            response = self.client.post(self.url, data, format='json', **self.header)

        self.assertEqual(response.status_code, 400)
        self.assertEqual([e['index'] for e in response.data['errors']], [1])
        self.assertIn('slug', response.data['errors'][0]['errors'])
        self.assertFalse(Site.objects.exists())
        flush_events.assert_not_called()

    @tag('regression')  # Ref: #23367
    def test_bulk_update_rollback(self):
        """Roll back a bulk update on the routed connection when one object is invalid."""
        sites = (
            Site(name='Site 1', slug='site-1'),
            Site(name='Site 2', slug='site-2'),
        )
        Site.objects.bulk_create(sites)
        data = [
            {'id': sites[0].pk, 'description': 'Updated'},
            {'id': sites[1].pk, 'status': 'invalid'},
        ]
        with patch('netbox.context_managers.flush_events') as flush_events:
            response = self.client.patch(self.url, data, format='json', **self.header)

        self.assertEqual(response.status_code, 400)
        self.assertEqual([e['id'] for e in response.data['errors']], [sites[1].pk])
        self.assertIn('status', response.data['errors'][0]['errors'])
        self.assertEqual(Site.objects.get(pk=sites[0].pk).description, '')
        flush_events.assert_not_called()

    @tag('regression')  # Ref: #23367
    def test_bulk_delete_rollback(self):
        """Roll back a bulk delete on the routed connection when one object is protected."""
        sites = (
            Site(name='Site 1', slug='site-1'),
            Site(name='Site 2', slug='site-2'),
        )
        Site.objects.bulk_create(sites)
        # Protect the first Site, as its failed delete clears the event queue before the second is deleted
        create_test_device('Device 1', site=sites[0])
        data = [{'id': site.pk} for site in sites]
        with patch('netbox.context_managers.flush_events') as flush_events:
            response = self.client.delete(self.url, data, format='json', **self.header)

        self.assertEqual(response.status_code, 409)
        self.assertEqual([e['id'] for e in response.data['errors']], [sites[0].pk])
        self.assertEqual(Site.objects.count(), 2)
        flush_events.assert_not_called()


class ObjectUpdateLockingTestCase(APITestCase):
    """
    An update must lock the rows of the objects being updated before retrieving them, and hold the locks until the
    objects have been saved. A concurrent update to the same objects then waits for this one to complete, rather than
    having its changes reverted when this one saves copies of the objects retrieved before they were committed.
    """

    @classmethod
    def setUpTestData(cls):
        cls.sites = (
            Site(name='Site 1', slug='site-1'),
            Site(name='Site 2', slug='site-2'),
        )
        Site.objects.bulk_create(cls.sites)

    def setUp(self):
        super().setUp()
        self.add_permissions('dcim.change_site')

    def assertLockedUntilSaved(self, queries):
        """
        Assert that the given queries lock the rows of the Sites being updated (once) before retrieving them, within a
        transaction which does not end until they have been saved.
        """
        table = Site._meta.db_table
        locks = [
            i for i, sql in enumerate(queries)
            if f'FROM "{table}"' in sql and sql.endswith(('FOR UPDATE', 'FOR NO KEY UPDATE'))
        ]
        self.assertEqual(len(locks), 1, "Expected exactly one query to lock the Sites' rows")
        lock = locks[0]
        # The first query to select the Sites' fields (rather than only their PKs)
        retrieval = next(i for i, sql in enumerate(queries) if sql.startswith(f'SELECT "{table}"."id", '))
        self.assertLess(lock, retrieval, "The Sites were retrieved before their rows were locked")
        last_save = max(i for i, sql in enumerate(queries) if sql.startswith(f'UPDATE "{table}"'))

        # Find the transaction which took the lock: the innermost savepoint open at that point (as each test runs
        # within a transaction, a transaction opened by the view appears as a savepoint)
        savepoints = []
        for sql in queries[:lock]:
            if sql.startswith('SAVEPOINT '):
                savepoints.append(sql.removeprefix('SAVEPOINT '))
            elif sql.startswith(('RELEASE SAVEPOINT ', 'ROLLBACK TO SAVEPOINT ')):
                savepoints.remove(sql.split()[-1])
        self.assertTrue(savepoints, "The Sites' rows were not locked within a transaction")
        self.assertIn(
            f'RELEASE SAVEPOINT {savepoints[-1]}',
            queries[last_save + 1:],
            "The transaction which locked the Sites' rows ended before they were saved",
        )

    @tag('regression')  # Ref: #23445
    def test_update_locks_object_before_retrieving_it(self):
        """
        Lock the row of an object before retrieving it for an update. The If-Match ETag is then checked against the
        object retrieved, rather than against a copy re-fetched under a second lock.
        """
        site = Site.objects.get(pk=self.sites[0].pk)
        url = reverse('dcim-api:site-detail', kwargs={'pk': site.pk})
        header = {**self.header, 'HTTP_IF_MATCH': SiteViewSet._get_etag(site)}

        with CaptureQueriesContext(connection) as ctx:
            response = self.client.patch(url, {'description': 'Description'}, format='json', **header)
        self.assertHttpStatus(response, 200)
        self.assertLockedUntilSaved([q['sql'] for q in ctx.captured_queries])

    @tag('regression')  # Ref: #23445
    def test_bulk_update_locks_objects_before_retrieving_them(self):
        """
        Lock the rows of all objects being updated in bulk before retrieving them. The If-Match ETag is then checked
        against each object retrieved, rather than against a copy re-fetched under a second lock.
        """
        sites = Site.objects.filter(pk__in=[site.pk for site in self.sites])
        data = [{'id': site.pk, 'description': 'Description'} for site in sites]
        header = {**self.header, 'HTTP_IF_MATCH': ', '.join(SiteViewSet._get_etag(site) for site in sites)}

        with CaptureQueriesContext(connection) as ctx:
            response = self.client.patch(reverse('dcim-api:site-list'), data, format='json', **header)
        self.assertHttpStatus(response, 200)
        self.assertLockedUntilSaved([q['sql'] for q in ctx.captured_queries])

    def test_bulk_update_with_stale_etag(self):
        """Reject a bulk update if any object's current ETag does not match the If-Match header."""
        data = [{'id': site.pk, 'description': 'Description'} for site in self.sites]
        header = {**self.header, 'HTTP_IF_MATCH': 'W/"stale"'}

        response = self.client.patch(reverse('dcim-api:site-list'), data, format='json', **header)
        self.assertHttpStatus(response, 412)
        self.assertFalse(Site.objects.filter(description='Description').exists())

    @tag('regression')  # Ref: #23445
    def test_bulk_update_with_object_deleted_concurrently(self):
        """
        Reject a bulk update if any object can no longer be found once the objects have been locked (e.g. because it
        was deleted after the view checked that each object exists), rather than silently omitting it.
        """
        data = [{'id': site.pk, 'description': 'Description'} for site in self.sites]
        perform_bulk_update = BulkUpdateModelMixin.perform_bulk_update

        def delete_then_perform_bulk_update(viewset, *args, **kwargs):
            # Delete a Site between the view's check for missing objects and the bulk update
            Site.objects.filter(pk=self.sites[1].pk).delete()
            return perform_bulk_update(viewset, *args, **kwargs)

        with patch.object(BulkUpdateModelMixin, 'perform_bulk_update', delete_then_perform_bulk_update):
            response = self.client.patch(reverse('dcim-api:site-list'), data, format='json', **self.header)
        self.assertHttpStatus(response, 400)
        self.assertEqual([e['id'] for e in response.data['errors']], [self.sites[1].pk])
        self.assertFalse(Site.objects.filter(description='Description').exists())

    @tag('regression')  # Ref: #23765
    def test_perform_update_with_object_deleted_concurrently(self):
        """Raise Http404 if the If-Match check finds that an object retrieved without a lock has been deleted."""
        site = Site.objects.get(pk=self.sites[0].pk)
        viewset = SiteViewSet()
        viewset.request = Request(RequestFactory().patch('/', HTTP_IF_MATCH=SiteViewSet._get_etag(site)))
        serializer = Mock(instance=site)
        Site.objects.filter(pk=site.pk).delete()

        with self.assertRaises(Http404):
            viewset.perform_update(serializer)
        serializer.save.assert_not_called()

    def test_lock_object(self):
        """
        Lock the requested object for the duration of the block if it can be found by its URL lookup, and otherwise
        take no lock.
        """
        for attrs, locked_pks in (
            ({'kwargs': {'pk': self.sites[0].pk}}, {self.sites[0].pk}),
            # Not a valid PK (e.g. for a viewset whose get_object() accepts a slug)
            ({'kwargs': {'pk': 'site-1'}}, set()),
            # No lookup value
            ({'kwargs': {}}, set()),
            # Not a model field (e.g. for a viewset whose get_object() filters on an annotation)
            ({'kwargs': {'circuit_count': 0}, 'lookup_field': 'circuit_count'}, set()),
        ):
            with self.subTest(**attrs):
                viewset = SiteViewSet(**attrs)
                with viewset.lock_object():
                    self.assertEqual(viewset.locked_pks, locked_pks)
                self.assertEqual(viewset.locked_pks, set())


class ProtectedObjectsMessageTestCase(APITestCase):
    """
    The error for a deletion prevented by dependent objects must name only those dependent objects which the user is
    permitted to view. (Ref: #23398)
    """

    @classmethod
    def setUpTestData(cls):
        cls.devices = (
            create_test_device('Device 1'),
            create_test_device('Device 2'),
        )
        cls.device_type = cls.devices[0].device_type
        cls.expected_message = (
            f'Unable to delete object. 2 dependent objects were found: Device 1 ({cls.devices[0].pk}), '
            '1 object you do not have permission to view'
        )

    def setUp(self):
        super().setUp()
        self.add_permissions('dcim.delete_devicetype')

        # Permit viewing only the first Device
        obj_perm = ObjectPermission.objects.create(
            name='View Device 1', actions=['view'], constraints={'pk': self.devices[0].pk}
        )
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(Device))

    def test_delete_object(self):
        url = reverse('dcim-api:devicetype-detail', kwargs={'pk': self.device_type.pk})
        with self.assertLogs('netbox.api.views.DeviceTypeViewSet', 'WARNING') as logs:
            response = self.client.delete(url, **self.header)
        self.assertHttpStatus(response, 409)
        self.assertEqual(response.data['detail'], self.expected_message)

        # The log lists all dependent objects
        self.assertIn(f'Device 2 ({self.devices[1].pk})', logs.output[0])

    def test_exception_to_response(self):
        viewset = DeviceTypeViewSet()
        viewset.request = Request(RequestFactory().delete('/'))
        viewset.request.user = self.user
        response = viewset.exception_to_response(ProtectedError('', set(self.devices)))
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data['detail'], self.expected_message)


class RelatedObjectsFieldTestCase(TestCase):

    def test_get_related_model(self):
        for model, relation, related_model in (
            (Device, 'interfaces', Interface),
            (Interface, 'ip_addresses', IPAddress),
            (Provider, 'asns', ASN),
            (ASN, 'providers', Provider),
        ):
            with self.subTest(relation=relation):
                self.assertIs(RelatedObjectsField(relation).get_related_model(model), related_model)

    def test_get_related_model_requires_to_many_relation(self):
        for relation in ('site', 'tags', 'foo'):
            with self.subTest(relation=relation), self.assertRaises(ImproperlyConfigured):
                RelatedObjectsField(relation).get_related_model(Device)


class IncludeFieldsTestCase(APITestCase):
    """
    Include optional fields in REST API responses, and include or omit the fields of nested objects by dotted path.
    """
    @classmethod
    def setUpTestData(cls):
        region = Region.objects.create(name='Region 1', slug='region-1')
        site = Site.objects.create(name='Site 1', slug='site-1', region=region)
        manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1')
        cls.device_type = DeviceType.objects.create(manufacturer=manufacturer, model='Device Type 1', slug='dt-1')
        for name in ('eth0', 'eth1'):
            InterfaceTemplate.objects.create(device_type=cls.device_type, name=name, type='1000base-t')
        cls.role = DeviceRole.objects.create(name='Device Role 1', slug='device-role-1')

        cls.devices = [
            Device.objects.create(name=f'Device {i}', site=site, device_type=cls.device_type, role=cls.role)
            for i in range(3)
        ]
        for i, device in enumerate(cls.devices):
            for j, interface in enumerate(device.interfaces.all()):
                IPAddress.objects.create(address=f'10.{i}.{j}.1/24', assigned_object=interface)

    def setUp(self):
        super().setUp()
        self.url = reverse('dcim-api:device-detail', kwargs={'pk': self.devices[0].pk})

    def get(self, url, status_code=status.HTTP_200_OK):
        response = self.client.get(url, **self.header)
        self.assertHttpStatus(response, status_code)
        return response.data

    def test_include_optional_field(self):
        self.add_permissions('dcim.view_device', 'dcim.view_interface')

        self.assertNotIn('interfaces', self.get(self.url))
        data = self.get(f'{self.url}?include=interfaces')
        self.assertEqual([interface['name'] for interface in data['interfaces']], ['eth0', 'eth1'])
        self.assertEqual(sorted(data['interfaces'][0]), sorted(InterfaceSerializer.Meta.brief_fields))

        # An optional field named in fields is rendered too
        self.assertEqual(sorted(self.get(f'{self.url}?fields=id,interfaces')), ['id', 'interfaces'])

    def test_include_combined_with_fields_omit_and_brief(self):
        self.add_permissions('dcim.view_device', 'dcim.view_interface')

        data = self.get(f'{self.url}?fields=id,name&include=interfaces')
        self.assertEqual(sorted(data), ['id', 'interfaces', 'name'])
        data = self.get(f'{self.url}?brief=1&include=interfaces')
        self.assertEqual(sorted(data), sorted(['description', 'display', 'id', 'interfaces', 'name', 'url']))
        data = self.get(f'{self.url}?omit=name&include=interfaces')
        self.assertIn('interfaces', data)
        self.assertNotIn('name', data)

        # The interface list endpoint, with selected fields and the IP addresses of each
        self.add_permissions('ipam.view_ipaddress')
        url = reverse('dcim-api:interface-list')
        data = self.get(f'{url}?device_id={self.devices[0].pk}&fields=id,name,enabled&include=ip_addresses')
        self.assertEqual(sorted(data['results'][0]), ['enabled', 'id', 'ip_addresses', 'name'])
        self.assertEqual([ip['address'] for ip in data['results'][0]['ip_addresses']], ['10.0.0.1/24'])

    def test_nested_paths(self):
        self.add_permissions('dcim.view_device', 'dcim.view_interface', 'ipam.view_ipaddress')

        data = self.get(f'{self.url}?include=interfaces.mtu,interfaces.ip_addresses&omit=interfaces.device')
        interface = data['interfaces'][0]
        self.assertEqual(
            sorted(interface),
            sorted({*InterfaceSerializer.Meta.brief_fields, 'mtu', 'ip_addresses'} - {'device'}),
        )
        self.assertEqual(sorted(interface['ip_addresses'][0]), sorted(IPAddressSerializer.Meta.brief_fields))
        self.assertEqual(interface['ip_addresses'][0]['address'], '10.0.0.1/24')

        # Paths to omit traverse forward relations too
        data = self.get(f'{self.url}?fields=id,site&omit=site.slug')
        self.assertEqual(sorted(data['site']), sorted(set(SiteSerializer.Meta.brief_fields) - {'slug'}))

        # Omitting a field supersedes omitting the fields beneath it
        data = self.get(f'{self.url}?include=interfaces&omit=interfaces,interfaces.device')
        self.assertNotIn('interfaces', data)

    def test_include_restricted_by_object_permissions(self):
        for model, name in ((Device, 'Device 0'), (Interface, 'eth1')):
            obj_perm = ObjectPermission(name=model.__name__, constraints={'name': name}, actions=['view'])
            obj_perm.save()
            obj_perm.users.add(self.user)
            obj_perm.object_types.add(ObjectType.objects.get_for_model(model))

        # Only permitted interfaces are listed, and none of their IP addresses
        data = self.get(f'{self.url}?include=interfaces.ip_addresses')
        self.assertEqual([interface['name'] for interface in data['interfaces']], ['eth1'])
        self.assertEqual(data['interfaces'][0]['ip_addresses'], [])

        # Likewise when named in fields
        data = self.get(f'{self.url}?fields=id,interfaces')
        self.assertEqual([interface['name'] for interface in data['interfaces']], ['eth1'])

        # Likewise when the objects were not prefetched
        request = RequestFactory().get('/')
        request.user = User.objects.get(pk=self.user.pk)
        data = DeviceSerializer(self.devices[0], include=['interfaces'], context={'request': request}).data
        self.assertEqual([interface['name'] for interface in data['interfaces']], ['eth1'])

    def test_include_on_write(self):
        self.add_permissions('dcim.add_device', 'dcim.view_device', 'dcim.change_interface', 'dcim.view_interface')

        # A created device returns the interfaces instantiated from its device type
        data = {
            'name': 'Device 4',
            'device_type': self.device_type.pk,
            'role': self.role.pk,
            'site': self.devices[0].site_id,
        }
        response = self.client.post(
            f'{reverse("dcim-api:device-list")}?include=interfaces', data, format='json', **self.header
        )
        self.assertHttpStatus(response, status.HTTP_201_CREATED)
        self.assertEqual([interface['name'] for interface in response.data['interfaces']], ['eth0', 'eth1'])

        # An update counts every IP address, but includes only those the user may view (both are read from the
        # same relation)
        interface = self.devices[0].interfaces.first()
        url = reverse('dcim-api:interface-detail', kwargs={'pk': interface.pk})
        response = self.client.patch(f'{url}?include=ip_addresses', {'mtu': 1500}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(response.data['count_ipaddresses'], 1)
        self.assertEqual(response.data['ip_addresses'], [])

    def test_include_query_count(self):
        self.add_permissions('dcim.view_device', 'dcim.view_interface', 'ipam.view_ipaddress')
        url = f'{reverse("dcim-api:device-list")}?include=interfaces.ip_addresses,interfaces.mtu'

        def count_queries(devices):
            with CaptureQueriesContext(connection) as queries:
                data = self.get(url + ''.join(f'&id={device.pk}' for device in devices))
            self.assertEqual(len(data['results']), len(devices))
            # Token authentication refreshes last_used once a minute
            return sum('"users_token"' not in query['sql'] for query in queries.captured_queries)

        count_queries(self.devices)
        self.assertEqual(count_queries(self.devices[:1]), count_queries(self.devices))

    def test_include_query_count_with_declared_prefetches(self):
        """
        Included objects load the lookups their own viewset declares for the fields they render.
        """
        self.add_permissions('dcim.view_site', 'dcim.view_device')

        # The display names of unnamed devices read their device types and virtual chassis
        sites = []
        for i, count in enumerate((1, 3)):
            site = Site.objects.create(name=f'Unnamed Site {i}', slug=f'unnamed-site-{i}')
            virtual_chassis = VirtualChassis.objects.create(name=f'Virtual Chassis {i}')
            for j in range(count):
                Device.objects.create(site=site, device_type=self.device_type, role=self.role)
                Device.objects.create(
                    site=site,
                    device_type=self.device_type,
                    role=self.role,
                    virtual_chassis=virtual_chassis,
                    vc_position=j + 1,
                )
            sites.append(site)

        def count_queries(site):
            url = reverse('dcim-api:site-detail', kwargs={'pk': site.pk})
            with CaptureQueriesContext(connection) as queries:
                data = self.get(f'{url}?include=devices')
            self.assertEqual(len(data['devices']), site.devices.count())
            # Token authentication refreshes last_used once a minute
            return sum('"users_token"' not in query['sql'] for query in queries.captured_queries)

        count_queries(sites[1])
        self.assertEqual(count_queries(sites[0]), count_queries(sites[1]))

    def test_include_query_count_with_viewset_lookups(self):
        """
        Included objects load the lookups of their own viewset's queryset, so they add no more queries per object than
        on their own endpoint.
        """
        self.add_permissions(
            'dcim.view_device', 'dcim.view_consoleport', 'virtualization.view_virtualmachine',
            'virtualization.view_vminterface',
        )
        peer_device = create_test_device('Peer Device', site=self.devices[0].site)
        l2vpn = L2VPN.objects.create(name='L2VPN 1', slug='l2vpn-1', type=L2VPNTypeChoices.TYPE_VXLAN)
        console_ports, virtual_machines, vm_interfaces = [], [], []
        for i in range(len(self.devices)):
            console_ports.append(ConsolePort.objects.create(device=self.devices[i], name='Console'))
            peer = ConsoleServerPort.objects.create(device=peer_device, name=f'Console Server {i}')
            Cable(a_terminations=[console_ports[i]], b_terminations=[peer]).save()
            virtual_machines.append(create_test_virtualmachine(f'Virtual Machine {i}'))
            vm_interfaces.append(VMInterface.objects.create(virtual_machine=virtual_machines[i], name='eth0'))
            L2VPNTermination.objects.create(l2vpn=l2vpn, assigned_object=vm_interfaces[i])

        def get_added_queries(url, objects):
            """Return the queries listing all the objects adds to listing the first."""
            counts = []
            for objs in (objects, objects[:1], objects):
                with CaptureQueriesContext(connection) as queries:
                    data = self.get(url + ''.join(f'&id={obj.pk}' for obj in objs))
                self.assertEqual(len(data['results']), len(objs))
                # Token authentication refreshes last_used once a minute
                counts.append(sum('"users_token"' not in query['sql'] for query in queries.captured_queries))
            # The first request warms per-process caches (e.g. ContentType)
            return counts[2] - counts[1]

        devices_url = f'{reverse("dcim-api:device-list")}?include='
        console_ports_url = f'{reverse("dcim-api:consoleport-list")}?fields=id,'
        vms_url = f'{reverse("virtualization-api:virtualmachine-list")}?include='
        vm_interfaces_url = f'{reverse("virtualization-api:vminterface-list")}?fields=id,'
        for url, objects, own_url, own_objects in (
            (f'{devices_url}console_ports.link_peers', self.devices, f'{console_ports_url}link_peers', console_ports),
            (
                f'{devices_url}console_ports.connected_endpoints', self.devices,
                f'{console_ports_url}connected_endpoints', console_ports,
            ),
            (
                f'{vms_url}interfaces.l2vpn_termination', virtual_machines,
                f'{vm_interfaces_url}l2vpn_termination', vm_interfaces,
            ),
        ):
            with self.subTest(url=url):
                self.assertEqual(get_added_queries(url, objects), get_added_queries(own_url, own_objects))
        self.assertEqual(get_added_queries(f'{devices_url}console_ports.link_peers', self.devices), 0)

    def test_included_annotations(self):
        """
        Included objects carry the annotations of their own viewset's queryset.
        """
        self.add_permissions('dcim.view_site', 'dcim.view_location')
        site = self.devices[0].site
        location = Location.objects.create(site=site, name='Location 1', slug='location-1')
        Rack.objects.create(site=site, location=location, name='Rack 1')
        Device.objects.filter(pk=self.devices[0].pk).update(location=location)

        url = reverse('dcim-api:site-detail', kwargs={'pk': site.pk})
        data = self.get(f'{url}?include=locations.device_count')
        self.assertEqual(data['locations'][0]['rack_count'], 1)
        self.assertEqual(data['locations'][0]['device_count'], 1)

    def test_invalid_paths_without_permission(self):
        # Permission is checked before the paths are validated
        self.assertHttpStatus(self.client.get(f'{self.url}?include=foo', **self.header), status.HTTP_403_FORBIDDEN)
        data = {'name': 'Device 4'}
        url = f'{reverse("dcim-api:device-list")}?include=foo'
        self.add_permissions('dcim.view_device')
        response = self.client.post(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_403_FORBIDDEN)

    def test_paths_ignored_without_rendered_fields(self):
        # Deletions render no fields, so their paths aren't validated
        self.add_permissions('dcim.delete_device')
        response = self.client.delete(f'{self.url}?include=foo&omit=site.foo', **self.header)
        self.assertHttpStatus(response, status.HTTP_204_NO_CONTENT)

        # Nor are those of a serializer which doesn't support field selection
        class PlainViewSet(SiteViewSet):
            serializer_class = Serializer

        request = Request(RequestFactory().get('/?include=foo&omit=site.foo&fields=id'))
        viewset = PlainViewSet(request=request, format_kwarg=None)
        self.assertEqual(viewset.field_kwargs, {})
        viewset.validate_field_paths()

    def test_invalid_paths(self):
        self.add_permissions('dcim.view_device')

        for params, param, path in (
            ('include=foo', 'include', 'foo'),
            ('include=interfaces.foo', 'include', 'interfaces.foo'),
            ('include=interfaces..mtu', 'include', 'interfaces..mtu'),
            ('include=interfaces.ip_addresses.vrf.rd', 'include', 'interfaces.ip_addresses.vrf.rd'),
            ('include=services.parent.name', 'include', 'services.parent.name'),
            ('include=config_context.foo', 'include', 'config_context.foo'),
            ('include=replicate_components', 'include', 'replicate_components'),
            # Fields can't be added to objects which aren't restricted to those the user may view
            ('include=site.region', 'include', 'site.region'),
            ('include=site.devices.interfaces', 'include', 'site.devices.interfaces'),
            ('include=config_template.template_code', 'include', 'config_template.template_code'),
            ('include=tags.color', 'include', 'tags.color'),
            ('omit=site.foo', 'omit', 'site.foo'),
        ):
            with self.subTest(params=params):
                data = self.get(f'{self.url}?{params}', status_code=status.HTTP_400_BAD_REQUEST)
                self.assertEqual(list(data), [param])
                self.assertTrue(data[param][0].startswith(f'{path}: '), data[param][0])

        # Unrecognized top-level names to omit are ignored, as before
        self.assertIn('name', self.get(f'{self.url}?omit=foo'))

        # Values which the viewset annotates only on its own responses aren't available on nested objects
        self.add_permissions('dcim.view_site')
        url = reverse('dcim-api:site-list')
        data = self.get(f'{url}?include=racks.device_count', status_code=status.HTTP_400_BAD_REQUEST)
        self.assertTrue(data['include'][0].startswith('racks.device_count: '), data)

        # A viewset which overrides initial() validates the paths too
        url = reverse('core-api:objecttype-list')
        data = self.get(f'{url}?include=display.foo', status_code=status.HTTP_400_BAD_REQUEST)
        self.assertTrue(data['include'][0].startswith('display.foo: '), data)

    def test_serializer_rejects_unselectable_path(self):
        request = RequestFactory().get('/')
        request.user = self.user
        serializer = DeviceSerializer(self.devices[0], include=['config_context.foo'], context={'request': request})
        with self.assertRaises(ValidationError):
            serializer.data

    def test_included_config_context(self):
        """
        Included devices load their config context only where rendered, in a fixed number of queries.
        """
        self.add_permissions('dcim.view_site', 'dcim.view_device')
        sites = []
        for i, count in enumerate((1, 3)):
            site = Site.objects.create(name=f'Config Context Site {i}', slug=f'config-context-site-{i}')
            for _ in range(count):
                Device.objects.create(site=site, device_type=self.device_type, role=self.role)
            sites.append(site)
        Device.objects.update(_config_context_data=None)

        def get_queries(site, include):
            url = reverse('dcim-api:site-detail', kwargs={'pk': site.pk})
            with CaptureQueriesContext(connection) as queries:
                data = self.get(f'{url}?include={include}')
            self.assertEqual(len(data['devices']), site.devices.count())
            # Token authentication refreshes last_used once a minute
            return [query['sql'] for query in queries.captured_queries if '"users_token"' not in query['sql']]

        queries = get_queries(sites[1], 'devices')
        self.assertFalse(any('"dcim_device"."_config_context_data"' in query for query in queries), queries)

        get_queries(sites[1], 'devices.config_context')
        self.assertEqual(
            len(get_queries(sites[0], 'devices.config_context')), len(get_queries(sites[1], 'devices.config_context'))
        )

    def test_export_skips_included_fields(self):
        self.add_permissions('dcim.view_device', 'dcim.view_interface', 'extras.view_exporttemplate')
        export_template = ExportTemplate.objects.create(
            name='Device Names', template_code='{% for device in queryset %}{{ device.name }}\n{% endfor %}'
        )
        export_template.object_types.set([ObjectType.objects.get_for_model(Device)])

        url = f'{reverse("dcim-api:device-list")}?export=Device Names&include=interfaces'
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(url, **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertFalse(any('"dcim_interface"' in query['sql'] for query in queries.captured_queries))


class NativeValuesTestCase(TestCase):
    """
    Serializers return IP values, dates and times as native objects only where the native_values context option is set.
    """
    NATIVE = {'request': None, 'native_values': True}

    @classmethod
    def setUpTestData(cls):
        IPAddress.objects.create(address='192.0.2.1/24')
        IPAddress.objects.create(address='192.0.2.2/24', nat_inside=IPAddress.objects.get(address='192.0.2.1/24'))

    def test_default_values_are_strings(self):
        ip_address = IPAddress.objects.get(address='192.0.2.2/24')
        data = IPAddressSerializer(ip_address, context={'request': None}).data
        self.assertEqual(data['address'], '192.0.2.2/24')
        self.assertIsInstance(data['created'], str)
        self.assertEqual(data['nat_inside']['address'], '192.0.2.1/24')

    def test_native_values(self):
        ip_address = IPAddress.objects.get(address='192.0.2.2/24')
        data = IPAddressSerializer(ip_address, context=self.NATIVE).data
        self.assertEqual(data['address'], IPNetwork('192.0.2.2/24'))
        self.assertIsInstance(data['address'], IPNetwork)
        self.assertEqual(data['created'], ip_address.created)
        self.assertIsInstance(data['last_updated'], datetime.datetime)
        # Declared nested serializers share the parent's context
        self.assertIsInstance(data['nat_inside']['address'], IPNetwork)

    def test_ip_network_serializer(self):
        token = Token(user=User.objects.create_user(username='user1'), allowed_ips=[IPNetwork('192.0.2.0/24')])
        token.save()
        token.refresh_from_db()
        self.assertEqual(TokenSerializer(token, context={'request': None}).data['allowed_ips'], ['192.0.2.0/24'])
        allowed_ips = TokenSerializer(token, context=self.NATIVE).data['allowed_ips']
        self.assertEqual(allowed_ips, [IPNetwork('192.0.2.0/24')])
        self.assertIsInstance(allowed_ips[0], IPNetwork)

    def test_unreloaded_instance(self):
        """
        An IP value assigned as a string (e.g. on an instance which hasn't been reloaded) is returned as an IPNetwork.
        """
        ip_address = IPAddress.objects.create(address='192.0.2.3/24')
        self.assertIsInstance(ip_address.address, str)
        self.assertIsInstance(IPAddressSerializer(ip_address, context=self.NATIVE).data['address'], IPNetwork)

    def test_instantiated_nested_serializer(self):
        """
        A serializer instantiated by another (here for a generic foreign key) receives the option.
        """
        entry = JournalEntry.objects.create(
            assigned_object=IPAddress.objects.get(address='192.0.2.1/24'), comments='Entry 1'
        )
        self.assertEqual(
            JournalEntrySerializer(entry, context={'request': None}).data['assigned_object']['address'], '192.0.2.1/24'
        )
        self.assertIsInstance(
            JournalEntrySerializer(entry, context=self.NATIVE).data['assigned_object']['address'], IPNetwork
        )

    def test_related_objects_field(self):
        """
        Related objects rendered by a RelatedObjectsField receive the option.
        """
        vm_interface = VMInterface.objects.create(virtual_machine=create_test_virtualmachine('VM 1'), name='eth0')
        ip_address = IPAddress.objects.get(address='192.0.2.1/24')
        ip_address.assigned_object = vm_interface
        ip_address.save()
        default = VMInterfaceSerializer(vm_interface, include=['ip_addresses'], context={'request': None}).data
        self.assertEqual([ip['address'] for ip in default['ip_addresses']], ['192.0.2.1/24'])
        native = VMInterfaceSerializer(vm_interface, include=['ip_addresses'], context=self.NATIVE).data
        self.assertIsInstance(native['ip_addresses'][0]['address'], IPNetwork)

    def test_explicit_format(self):
        """
        A date or time field which sets its own format keeps it.
        """
        class FormattedIPAddressSerializer(IPAddressSerializer):
            created = serializers.DateTimeField(format='%Y', read_only=True)

        ip_address = IPAddress.objects.get(address='192.0.2.1/24')
        data = FormattedIPAddressSerializer(ip_address, context=self.NATIVE).data
        self.assertEqual(data['created'], str(ip_address.created.year))
        self.assertIsInstance(data['last_updated'], datetime.datetime)

    def test_serializers_are_isolated(self):
        """
        Requesting native values from one serializer doesn't affect others of the same class.
        """
        ip_address = IPAddress.objects.get(address='192.0.2.1/24')
        native = IPAddressSerializer(ip_address, context=self.NATIVE).data
        default = IPAddressSerializer(ip_address, context={'request': None}).data
        self.assertIsInstance(native['created'], datetime.datetime)
        self.assertIsInstance(default['created'], str)
        self.assertIsInstance(default['address'], str)

    def test_get_nested_serializer_context(self):
        request = RequestFactory().get('/')
        self.assertEqual(
            get_nested_serializer_context({'request': request, 'native_values': True, 'group': 1}),
            {'request': request, 'native_values': True},
        )
        self.assertEqual(get_nested_serializer_context({'request': request, 'group': 1}), {'request': request})
        self.assertEqual(get_nested_serializer_context({}), {'request': None})
