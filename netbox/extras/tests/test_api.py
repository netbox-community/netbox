import datetime
import hashlib
import io
import json
import uuid
from contextlib import contextmanager
from unittest.mock import MagicMock, PropertyMock, patch

from django.contrib.contenttypes.models import ContentType
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError
from django.test import override_settings, tag
from django.urls import reverse
from django.utils.timezone import make_aware, now
from rest_framework import status

from core.choices import JobNotificationChoices, ManagedFileRootPathChoices
from core.events import *
from core.models import AutoSyncRecord, DataFile, DataSource, Job, ObjectType
from dcim.api.serializers import SiteSerializer
from dcim.choices import PortTypeChoices
from dcim.models import (
    Device,
    DeviceRole,
    DeviceType,
    FrontPort,
    Location,
    Manufacturer,
    PortMapping,
    Rack,
    RackRole,
    RearPort,
    Site,
)
from extras.api.serializers import EventRuleSerializer, ScriptSerializer
from extras.api.views import TaggedItemViewSet
from extras.choices import *
from extras.models import *
from extras.scripts import BooleanVar, IntegerVar, MultiObjectVar, ObjectVar, StringVar
from extras.scripts import Script as PythonClass
from netbox.event_rules import EventRuleAction, register_event_rule_action
from netbox.registry import registry
from netbox.tests.dummy_plugin.models import DummyNetBoxModel
from users.constants import TOKEN_PREFIX
from users.models import Group, ObjectPermission, Token, User
from utilities.tables import get_table_for_model
from utilities.testing import APITestCase, APIViewTestCases, create_test_device, disable_warnings


class AppTestCase(APITestCase):

    def test_root(self):

        url = reverse('extras-api:api-root')
        response = self.client.get('{}?format=api'.format(url), **self.header)

        self.assertEqual(response.status_code, 200)


class WebhookTestCase(APIViewTestCases.APIViewTestCase):
    model = Webhook
    brief_fields = ['description', 'display', 'id', 'name', 'url']
    create_data = [
        {
            'name': 'Webhook 4',
            'payload_url': 'http://example.com/?4',
            'timeout': 15,
        },
        {
            'name': 'Webhook 5',
            'payload_url': 'http://example.com/?5',
        },
        {
            'name': 'Webhook 6',
            'payload_url': 'http://example.com/?6',
            'restricted': True,
        },
    ]
    bulk_update_data = {
        'description': 'New description',
        'ssl_verification': False,
        'restricted': True,
    }
    bulk_update_invalid_data = {
        'http_method': 'not-a-valid-http-method',
    }

    @classmethod
    def setUpTestData(cls):

        webhooks = (
            Webhook(
                name='Webhook 1',
                payload_url='http://example.com/?1',
            ),
            Webhook(
                name='Webhook 2',
                payload_url='http://example.com/?1',
            ),
            Webhook(
                name='Webhook 3',
                payload_url='http://example.com/?1',
            ),
        )
        Webhook.objects.bulk_create(webhooks)


class EventRuleTestCase(APIViewTestCases.APIViewTestCase):
    model = EventRule
    brief_fields = ['description', 'display', 'id', 'name', 'url']
    bulk_update_data = {
        'enabled': False,
        'description': 'New description',
    }
    bulk_update_invalid_data = {
        'action_type': 'not-a-valid-action-type',
    }
    update_data = {
        'name': 'Event Rule X',
        'enabled': False,
        'description': 'New description',
    }

    @classmethod
    def setUpTestData(cls):
        webhooks = (
            Webhook(
                name='Webhook 1',
                payload_url='http://example.com/?1',
            ),
            Webhook(
                name='Webhook 2',
                payload_url='http://example.com/?1',
            ),
            Webhook(
                name='Webhook 3',
                payload_url='http://example.com/?1',
            ),
            Webhook(
                name='Webhook 4',
                payload_url='http://example.com/?1',
            ),
            Webhook(
                name='Webhook 5',
                payload_url='http://example.com/?1',
            ),
            Webhook(
                name='Webhook 6',
                payload_url='http://example.com/?1',
            ),
        )
        Webhook.objects.bulk_create(webhooks)

        event_rules = (
            EventRule(name='EventRule 1', event_types=[OBJECT_CREATED], action_object=webhooks[0]),
            EventRule(name='EventRule 2', event_types=[OBJECT_CREATED], action_object=webhooks[1]),
            EventRule(name='EventRule 3', event_types=[OBJECT_CREATED], action_object=webhooks[2]),
        )
        EventRule.objects.bulk_create(event_rules)

        cls.create_data = [
            {
                'name': 'EventRule 4',
                'object_types': ['dcim.device', 'dcim.devicetype'],
                'event_types': [OBJECT_CREATED],
                'action_type': EventRuleActionChoices.WEBHOOK,
                'action_object_type': 'extras.webhook',
                'action_object_id': webhooks[3].pk,
            },
            {
                'name': 'EventRule 5',
                'object_types': ['dcim.device', 'dcim.devicetype'],
                'event_types': [OBJECT_CREATED],
                'action_type': EventRuleActionChoices.WEBHOOK,
                'action_object_type': 'extras.webhook',
                'action_object_id': webhooks[4].pk,
            },
            {
                'name': 'EventRule 6',
                'object_types': ['dcim.device', 'dcim.devicetype'],
                'event_types': [OBJECT_CREATED],
                'action_type': EventRuleActionChoices.WEBHOOK,
                'action_object_type': 'extras.webhook',
                'action_object_id': webhooks[5].pk,
            },
        ]


class EventRuleActionAPITestCase(APITestCase):
    """
    REST API tests for EventRule's registry-driven action_type.
    """

    def test_create_event_rule_with_unregistered_action_type_fails(self):
        self.add_permissions('extras.add_eventrule')
        url = reverse('extras-api:eventrule-list')
        data = {
            'name': 'API Bad Action Rule',
            'object_types': ['dcim.site'],
            'event_types': [OBJECT_CREATED],
            'action_type': 'this.is.not.registered',
        }
        response = self.client.post(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertIn('action_type', response.data)

    def test_update_unrelated_field_on_unavailable_action_rule_fails(self):
        """PATCHing a rule with an unavailable action_type is rejected, even for an unrelated field."""
        rule = EventRule.objects.create(
            name='API Unavailable Rule',
            event_types=[OBJECT_CREATED],
            action_type='some.plugin.not_installed',
        )
        rule.object_types.set([ObjectType.objects.get_for_model(Site)])

        self.add_permissions('extras.change_eventrule')
        url = reverse('extras-api:eventrule-detail', kwargs={'pk': rule.pk})
        response = self.client.patch(url, {'enabled': False}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertIn('action_type', response.data)

        rule.refresh_from_db()
        self.assertTrue(rule.enabled)

    def test_action_is_available_exposed_via_api(self):
        """action_is_available is exposed as a read-only field, so unavailable rules can be found in bulk."""
        available_rule = EventRule.objects.create(
            name='API Available Rule', event_types=[OBJECT_CREATED], action_type='webhook',
        )
        available_rule.object_types.set([ObjectType.objects.get_for_model(Site)])

        unavailable_rule = EventRule.objects.create(
            name='API Unavailable Flag Rule',
            event_types=[OBJECT_CREATED],
            action_type='some.plugin.not_installed_flag_test',
        )
        unavailable_rule.object_types.set([ObjectType.objects.get_for_model(Site)])

        self.add_permissions('extras.view_eventrule')
        url = reverse('extras-api:eventrule-detail', kwargs={'pk': available_rule.pk})
        response = self.client.get(url, **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertTrue(response.data['action_is_available'])

        url = reverse('extras-api:eventrule-detail', kwargs={'pk': unavailable_rule.pk})
        response = self.client.get(url, **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertFalse(response.data['action_is_available'])

    def test_create_event_rule_with_runtime_registered_action(self):
        """An action registered after this serializer's module was imported must still be a valid action_type."""
        class NoObjectAction(EventRuleAction):
            slug = 'test.api_no_object_action'
            label = 'API No-Object Action'

        register_event_rule_action(NoObjectAction)
        self.addCleanup(registry['event_rule_actions'].pop, NoObjectAction.slug, None)

        self.add_permissions('extras.add_eventrule')
        url = reverse('extras-api:eventrule-list')
        data = {
            'name': 'API No-Object Rule',
            'object_types': ['dcim.site'],
            'event_types': [OBJECT_CREATED],
            'action_type': NoObjectAction.slug,
        }
        response = self.client.post(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_201_CREATED)

        rule = EventRule.objects.get(pk=response.data['id'])
        self.assertEqual(rule.action_type, NoObjectAction.slug)
        self.assertIsNone(rule.action_object_type)
        self.assertIsNone(rule.action_object_id)

    def test_create_event_rule_with_object_for_no_object_action_fails(self):
        """An action with no object_model must reject a target object rather than storing it."""
        class NoObjectAction(EventRuleAction):
            slug = 'test.api_no_object_action'
            label = 'API No-Object Action'

        register_event_rule_action(NoObjectAction)
        self.addCleanup(registry['event_rule_actions'].pop, NoObjectAction.slug, None)

        site = Site.objects.create(name='Action Object Site', slug='action-object-site')

        self.add_permissions('extras.add_eventrule')
        url = reverse('extras-api:eventrule-list')
        data = {
            'name': 'API Bogus Object Rule',
            'object_types': ['dcim.site'],
            'event_types': [OBJECT_CREATED],
            'action_type': NoObjectAction.slug,
            'action_object_type': 'dcim.site',
            'action_object_id': site.pk,
        }
        response = self.client.post(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertIn('action_object_id', response.data)
        self.assertFalse(EventRule.objects.filter(name='API Bogus Object Rule').exists())

    def test_action_object_type_field_accepts_any_content_type(self):
        """action_object_type's queryset must not be restricted to the with_feature('event_rules') set."""
        field = EventRuleSerializer().fields['action_object_type']
        user_ct = ObjectType.objects.get_for_model(User)
        self.assertFalse(
            ObjectType.objects.with_feature('event_rules').filter(pk=user_ct.pk).exists(),
            "auth.user must not support event_rules for this test to be meaningful; pick another type.",
        )
        self.assertIn(user_ct, field.queryset)

    @tag('regression')  # Ref: #23372
    def test_action_object_without_serializer(self):
        """A rule whose action targets an object without a REST API serializer has a null action object."""
        class PluginObjectAction(EventRuleAction):
            slug = 'test.api_plugin_object_action'
            label = 'API Plugin Object Action'
            object_model = DummyNetBoxModel

        register_event_rule_action(PluginObjectAction)
        self.addCleanup(registry['event_rule_actions'].pop, PluginObjectAction.slug, None)

        self.add_permissions('extras.view_eventrule')
        webhook = Webhook.objects.create(name='Webhook 1', payload_url='http://example.com/')
        EventRule.objects.create(name='Webhook Rule', event_types=[OBJECT_CREATED], action_object=webhook)
        dummy = DummyNetBoxModel.objects.create()
        event_rule = EventRule(
            name='Plugin Rule', event_types=[OBJECT_CREATED], action_type=PluginObjectAction.slug, action_object=dummy
        )
        event_rule.full_clean()
        event_rule.save()

        response = self.client.get(reverse('extras-api:eventrule-list'), **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        results = {item['id']: item for item in response.data['results']}
        self.assertIsNone(results.pop(event_rule.pk)['action_object'])
        for item in results.values():
            self.assertEqual(item['action_object']['id'], item['action_object_id'])

        response = self.client.get(reverse('extras-api:eventrule-detail', kwargs={'pk': event_rule.pk}), **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertIsNone(response.data['action_object'])
        self.assertEqual(response.data['action_object_type'], 'dummy_plugin.dummynetboxmodel')
        self.assertEqual(response.data['action_object_id'], dummy.pk)


class CustomFieldTestCase(APIViewTestCases.APIViewTestCase):
    model = CustomField
    brief_fields = ['description', 'display', 'id', 'name', 'url']
    create_data = [
        {
            'object_types': ['dcim.site'],
            'name': 'cf4',
            'type': 'date',
        },
        {
            'object_types': ['dcim.site'],
            'name': 'cf5',
            'type': 'url',
        },
        {
            'object_types': ['dcim.site'],
            'name': 'cf6',
            'type': 'text',
        },
    ]
    bulk_update_data = {
        'description': 'New description',
        'nulls_first': False,
    }
    bulk_update_invalid_data = {
        'filter_logic': 'not-a-valid-filter-logic',
    }
    update_data = {
        'object_types': ['dcim.device'],
        'name': 'New_Name',
        'description': 'New description',
    }

    @classmethod
    def setUpTestData(cls):
        site_ct = ObjectType.objects.get_for_model(Site)

        custom_fields = (
            CustomField(
                name='cf1',
                type='text'
            ),
            CustomField(
                name='cf2',
                type='integer',
                nulls_first=False
            ),
            CustomField(
                name='cf3',
                type='boolean'
            ),
        )
        CustomField.objects.bulk_create(custom_fields)
        for cf in custom_fields:
            cf.object_types.add(site_ct)


class CustomFieldChoiceSetTestCase(APIViewTestCases.APIViewTestCase):
    model = CustomFieldChoiceSet
    brief_fields = ['choices_count', 'description', 'display', 'id', 'name', 'url']
    create_data = [
        {
            'name': 'Choice Set 4',
            'extra_choices': [
                ['4A', 'Choice 1'],
                ['4B', 'Choice 2'],
                ['4C', 'Choice 3'],
            ],
            'choice_colors': {
                '4A': 'red',
                '4B': 'green',
            },
        },
        {
            'name': 'Choice Set 5',
            'extra_choices': [
                ['5A', 'Choice 1'],
                ['5B', 'Choice 2'],
                ['5C', 'Choice 3'],
            ],
            'choice_colors': {
                '5C': 'blue',
            },
        },
        {
            'name': 'Choice Set 6',
            'extra_choices': [
                ['6A', 'Choice 1'],
                ['6B', 'Choice 2'],
                ['6C', 'Choice 3'],
            ],
        },
    ]
    bulk_update_data = {
        'description': 'New description',
    }
    bulk_update_invalid_data = {
        'base_choices': 'not-a-valid-base-choices',
    }
    update_data = {
        'name': 'Choice Set X',
        'extra_choices': [
            ['X1', 'Choice 1'],
            ['X2', 'Choice 2'],
            ['X3', 'Choice 3'],
        ],
        'choice_colors': {
            'X1': 'red',
            'X3': 'green',
        },
        'description': 'New description',
    }

    @classmethod
    def setUpTestData(cls):
        choice_sets = (
            CustomFieldChoiceSet(
                name='Choice Set 1',
                extra_choices=[['1A', '1A'], ['1B', '1B'], ['1C', '1C'], ['1D', '1D'], ['1E', '1E']],
            ),
            CustomFieldChoiceSet(
                name='Choice Set 2',
                extra_choices=[['2A', '2A'], ['2B', '2B'], ['2C', '2C'], ['2D', '2D'], ['2E', '2E']],
            ),
            CustomFieldChoiceSet(
                name='Choice Set 3',
                extra_choices=[['3A', '3A'], ['3B', '3B'], ['3C', '3C'], ['3D', '3D'], ['3E', '3E']],
            ),
        )
        CustomFieldChoiceSet.objects.bulk_create(choice_sets)

    def test_invalid_choice_items(self):
        """
        Attempting to define each choice as a single-item list should return a 400 error.
        """
        self.add_permissions('extras.add_customfieldchoiceset')
        data = {
            "name": "test",
            "extra_choices": [
                ["choice1"],
                ["choice2"],
                ["choice3"],
            ]
        }

        response = self.client.post(self._get_list_url(), data, format='json', **self.header)
        self.assertEqual(response.status_code, 400)

    def test_null_base_choices(self):
        """
        A null value for base_choices should be accepted, as returned by the API for a choice set which defines
        only extra choices.
        """
        self.add_permissions('extras.add_customfieldchoiceset', 'extras.change_customfieldchoiceset')
        data = {
            'name': 'test',
            'base_choices': None,
            'extra_choices': [
                ['choice1', 'Choice 1'],
            ],
        }

        response = self.client.post(self._get_list_url(), data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_201_CREATED)
        self.assertIsNone(response.data['base_choices'])
        choice_set = CustomFieldChoiceSet.objects.get(pk=response.data['id'])
        self.assertIsNone(choice_set.base_choices)

        # A choice set with base choices assigned can be reverted to null
        choice_set.base_choices = CustomFieldChoiceSetBaseChoices.IATA
        choice_set.save()
        response = self.client.patch(
            self._get_detail_url(choice_set), {'base_choices': None}, format='json', **self.header
        )
        self.assertHttpStatus(response, status.HTTP_200_OK)
        choice_set.refresh_from_db()
        self.assertIsNone(choice_set.base_choices)

    def test_invalid_choice_color(self):
        self.add_permissions('extras.add_customfieldchoiceset')
        data = {
            'name': 'test',
            'extra_choices': [
                ['choice1', 'Choice 1'],
                ['choice2', 'Choice 2'],
            ],
            'choice_colors': {
                'choice1': 'magenta',
            },
        }

        response = self.client.post(self._get_list_url(), data, format='json', **self.header)
        self.assertEqual(response.status_code, 400)

    def test_invalid_choice_color_reference(self):
        self.add_permissions('extras.add_customfieldchoiceset')
        data = {
            'name': 'test',
            'extra_choices': [
                ['choice1', 'Choice 1'],
                ['choice2', 'Choice 2'],
            ],
            'choice_colors': {
                'choice3': 'red',
            },
        }

        response = self.client.post(self._get_list_url(), data, format='json', **self.header)
        self.assertEqual(response.status_code, 400)

    def test_graphql_filter_extra_choices(self):
        """Filter choice sets by choice value and by number of choices."""
        self.add_permissions('extras.view_customfieldchoiceset')

        # '1A' appears here only as a label, so it must not match contains
        CustomFieldChoiceSet.objects.create(
            name='Choice Set Labels',
            extra_choices=[['sel1', 'Selection 1'], ['other', '1A']],
        )

        def run(lookup):
            query = '{ custom_field_choice_set_list(filters: {extra_choices: ' + lookup + '}) { name } }'
            response = self.client.post(reverse('graphql'), data={'query': query}, format='json', **self.header)
            self.assertHttpStatus(response, status.HTTP_200_OK)
            data = response.json()
            self.assertNotIn('errors', data)
            return sorted(row['name'] for row in data['data']['custom_field_choice_set_list'])

        # contains matches choice values only, never labels
        self.assertEqual(run('{contains: "1A"}'), ['Choice Set 1'])
        self.assertEqual(run('{contains: "sel1"}'), ['Choice Set Labels'])
        self.assertEqual(run('{contains: "Selection 1"}'), [])
        # length is the number of [value, label] pairs
        self.assertEqual(run('{length: 2}'), ['Choice Set Labels'])
        self.assertEqual(run('{length: 1}'), [])

    def test_graphql_filter_extra_choices_rejects_array_operands(self):
        """The legacy flat and nested array operand shapes fail schema validation."""
        self.add_permissions('extras.view_customfieldchoiceset')

        def run_invalid(lookup):
            query = '{ custom_field_choice_set_list(filters: {extra_choices: ' + lookup + '}) { name } }'
            response = self.client.post(reverse('graphql'), data={'query': query}, format='json', **self.header)
            self.assertHttpStatus(response, status.HTTP_200_OK)
            self.assertIn('errors', response.json())

        # shapes advertised or attempted before #22324
        run_invalid('{contains: ["1A"]}')
        run_invalid('{contains: [["1A", "Choice 1A"]]}')

    def test_graphql_filter_extra_choices_via_relation(self):
        """The extra_choices lookup composes through the choice_set relation prefix."""
        self.add_permissions('extras.view_customfield', 'extras.view_customfieldchoiceset')

        for choice_set in CustomFieldChoiceSet.objects.filter(name__in=['Choice Set 1', 'Choice Set 2']):
            CustomField.objects.create(
                name=f'cf_{choice_set.name[-1]}',
                type=CustomFieldTypeChoices.TYPE_SELECT,
                choice_set=choice_set,
            )

        query = '{ custom_field_list(filters: {choice_set: {extra_choices: {contains: "1A"}}}) { name } }'
        response = self.client.post(reverse('graphql'), data={'query': query}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = response.json()
        self.assertNotIn('errors', data)
        self.assertEqual([row['name'] for row in data['data']['custom_field_list']], ['cf_1'])


class CustomLinkTestCase(APIViewTestCases.APIViewTestCase):
    model = CustomLink
    brief_fields = ['display', 'id', 'name', 'url']
    create_data = [
        {
            'object_types': ['dcim.site'],
            'name': 'Custom Link 4',
            'enabled': True,
            'link_text': 'Link 4',
            'link_url': 'http://example.com/?4',
        },
        {
            'object_types': ['dcim.site'],
            'name': 'Custom Link 5',
            'enabled': True,
            'link_text': 'Link 5',
            'link_url': 'http://example.com/?5',
        },
        {
            'object_types': ['dcim.site'],
            'name': 'Custom Link 6',
            'enabled': False,
            'link_text': 'Link 6',
            'link_url': 'http://example.com/?6',
            'restricted': True,
        },
    ]
    bulk_update_data = {
        'new_window': True,
        'enabled': False,
        'restricted': True,
    }
    bulk_update_invalid_data = {
        'button_class': 'not-a-valid-button-class',
    }

    @classmethod
    def setUpTestData(cls):
        site_type = ObjectType.objects.get_for_model(Site)

        custom_links = (
            CustomLink(
                name='Custom Link 1',
                enabled=True,
                link_text='Link 1',
                link_url='http://example.com/?1',
            ),
            CustomLink(
                name='Custom Link 2',
                enabled=True,
                link_text='Link 2',
                link_url='http://example.com/?2',
            ),
            CustomLink(
                name='Custom Link 3',
                enabled=False,
                link_text='Link 3',
                link_url='http://example.com/?3',
            ),
        )
        CustomLink.objects.bulk_create(custom_links)
        for i, custom_link in enumerate(custom_links):
            custom_link.object_types.set([site_type])


class SharedObjectAPITestMixin:
    """
    Helpers for testing the shared/owner visibility enforced on SavedFilter and TableConfig.
    """
    def _grant_view_permission_and_authenticate(self, user, model):
        """
        Grant `user` an unconstrained view permission on `model`, create an API token, and return the
        corresponding authentication header.
        """
        obj_perm = ObjectPermission(name=f'{model._meta.model_name} view', actions=['view'])
        obj_perm.save()
        obj_perm.users.add(user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(model))
        token = Token.objects.create(user=user)
        return {'HTTP_AUTHORIZATION': f'Bearer {TOKEN_PREFIX}{token.key}.{token.token}'}


class SavedFilterTestCase(SharedObjectAPITestMixin, APIViewTestCases.APIViewTestCase):
    model = SavedFilter
    brief_fields = ['description', 'display', 'id', 'name', 'slug', 'url']
    create_data = [
        {
            'object_types': ['dcim.site'],
            'name': 'Saved Filter 4',
            'slug': 'saved-filter-4',
            'weight': 100,
            'enabled': True,
            'shared': True,
            'parameters': {'status': ['active']},
        },
        {
            'object_types': ['dcim.site'],
            'name': 'Saved Filter 5',
            'slug': 'saved-filter-5',
            'weight': 200,
            'enabled': True,
            'shared': True,
            'parameters': {'status': ['planned']},
        },
        {
            'object_types': ['dcim.site'],
            'name': 'Saved Filter 6',
            'slug': 'saved-filter-6',
            'weight': 300,
            'enabled': True,
            'shared': True,
            'parameters': {'status': ['retired']},
        },
    ]
    bulk_update_data = {
        'weight': 1000,
        'enabled': False,
        'shared': False,
    }
    bulk_update_invalid_data = {
        'object_types': ['dcim.notamodel'],
    }

    @classmethod
    def setUpTestData(cls):
        site_type = ObjectType.objects.get_for_model(Site)

        saved_filters = (
            SavedFilter(
                name='Saved Filter 1',
                slug='saved-filter-1',
                weight=100,
                enabled=True,
                shared=True,
                parameters={'status': ['active']}
            ),
            SavedFilter(
                name='Saved Filter 2',
                slug='saved-filter-2',
                weight=200,
                enabled=True,
                shared=True,
                parameters={'status': ['planned']}
            ),
            SavedFilter(
                name='Saved Filter 3',
                slug='saved-filter-3',
                weight=300,
                enabled=True,
                shared=True,
                parameters={'status': ['retired']}
            ),
        )
        SavedFilter.objects.bulk_create(saved_filters)
        for i, savedfilter in enumerate(saved_filters):
            savedfilter.object_types.set([site_type])

    def test_private_filter_not_visible_to_other_users(self):
        """
        A private (shared=False) SavedFilter owned by another user must not be exposed via the REST API, even to
        a user holding an unconstrained view permission.
        """
        site_type = ObjectType.objects.get_for_model(Site)
        owner = User.objects.create_user(username='filter-owner')
        private_filter = SavedFilter.objects.create(
            name='Private Filter',
            slug='private-filter',
            user=owner,
            shared=False,
            parameters={'status': ['active']},
        )
        private_filter.object_types.set([site_type])

        # Grant an unconstrained view permission (the common case)
        self.add_permissions('extras.view_savedfilter')

        # The private filter must not appear in the list
        response = self.client.get(self._get_list_url(), **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        returned_ids = [obj['id'] for obj in response.data['results']]
        self.assertNotIn(private_filter.pk, returned_ids)

        # The private filter must not be retrievable directly
        response = self.client.get(self._get_detail_url(private_filter), **self.header)
        self.assertHttpStatus(response, status.HTTP_404_NOT_FOUND)

        # The private filter must not be exposed via GraphQL either
        query = '{ saved_filter_list { id } }'
        response = self.client.post(reverse('graphql'), data={'query': query}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = json.loads(response.content)
        returned_ids = [int(obj['id']) for obj in data['data']['saved_filter_list']]
        self.assertNotIn(private_filter.pk, returned_ids)

        # The owner, however, must still be able to access their own private filter
        owner_header = self._grant_view_permission_and_authenticate(owner, SavedFilter)
        response = self.client.get(self._get_detail_url(private_filter), **owner_header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        response = self.client.post(reverse('graphql'), data={'query': query}, format='json', **owner_header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = json.loads(response.content)
        returned_ids = [int(obj['id']) for obj in data['data']['saved_filter_list']]
        self.assertIn(private_filter.pk, returned_ids)


class TableConfigTestCase(SharedObjectAPITestMixin, APIViewTestCases.APIViewTestCase):
    model = TableConfig
    brief_fields = ['description', 'display', 'id', 'name', 'object_type', 'table', 'url']
    bulk_update_data = {
        'description': 'New description',
        'weight': 999,
        'enabled': False,
        'shared': False,
    }
    bulk_update_invalid_data = {
        'object_type': 'dcim.notamodel',
    }

    @classmethod
    def setUpTestData(cls):
        site_type = ObjectType.objects.get_for_model(Site)
        site_table_name = get_table_for_model(Site).__name__

        users = (
            User(username='User 1'),
            User(username='User 2'),
            User(username='User 3'),
        )
        User.objects.bulk_create(users)

        table_configs = (
            TableConfig(
                name='Table Config 1',
                object_type=site_type,
                table=site_table_name,
                user=users[0],
                shared=True,
                columns=['name', 'status'],
            ),
            TableConfig(
                name='Table Config 2',
                object_type=site_type,
                table=site_table_name,
                user=users[1],
                shared=True,
                columns=['name', 'region'],
            ),
            TableConfig(
                name='Table Config 3',
                object_type=site_type,
                table=site_table_name,
                user=users[2],
                shared=True,
                columns=['name', 'tenant'],
            ),
        )
        TableConfig.objects.bulk_create(table_configs)

        cls.create_data = [
            {
                'object_type': 'dcim.site',
                'table': site_table_name,
                'name': 'Table Config 4',
                'columns': ['name', 'status'],
                'ordering': ['name'],
            },
            {
                'object_type': 'dcim.site',
                'table': site_table_name,
                'name': 'Table Config 5',
                'columns': ['name', 'region'],
                'ordering': ['-name'],
            },
            {
                'object_type': 'dcim.site',
                'table': site_table_name,
                'name': 'Table Config 6',
                'columns': ['name', 'tenant'],
            },
        ]

    def test_private_table_config_not_visible_to_other_users(self):
        """
        A private (shared=False) TableConfig owned by another user must not be exposed via the REST API, even to
        a user holding an unconstrained view permission.
        """
        site_type = ObjectType.objects.get_for_model(Site)
        site_table_name = get_table_for_model(Site).__name__
        owner = User.objects.create_user(username='tableconfig-owner')
        private_config = TableConfig.objects.create(
            name='Private Table Config',
            object_type=site_type,
            table=site_table_name,
            user=owner,
            shared=False,
            columns=['name', 'status'],
        )

        # Grant an unconstrained view permission (the common case)
        self.add_permissions('extras.view_tableconfig')

        # The private table config must not appear in the list
        response = self.client.get(self._get_list_url(), **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        returned_ids = [obj['id'] for obj in response.data['results']]
        self.assertNotIn(private_config.pk, returned_ids)

        # The private table config must not be retrievable directly
        response = self.client.get(self._get_detail_url(private_config), **self.header)
        self.assertHttpStatus(response, status.HTTP_404_NOT_FOUND)

        # The private table config must not be exposed via GraphQL either
        query = '{ table_config_list { id } }'
        response = self.client.post(reverse('graphql'), data={'query': query}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = json.loads(response.content)
        returned_ids = [int(obj['id']) for obj in data['data']['table_config_list']]
        self.assertNotIn(private_config.pk, returned_ids)

        # The owner, however, must still be able to access their own private table config
        owner_header = self._grant_view_permission_and_authenticate(owner, TableConfig)
        response = self.client.get(self._get_detail_url(private_config), **owner_header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        response = self.client.post(reverse('graphql'), data={'query': query}, format='json', **owner_header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = json.loads(response.content)
        returned_ids = [int(obj['id']) for obj in data['data']['table_config_list']]
        self.assertIn(private_config.pk, returned_ids)


class BookmarkTestCase(
    APIViewTestCases.GetObjectViewTestCase,
    APIViewTestCases.ListObjectsViewTestCase,
    APIViewTestCases.CreateObjectViewTestCase,
    APIViewTestCases.DeleteObjectViewTestCase
):
    model = Bookmark
    brief_fields = ['display', 'id', 'object_id', 'object_type', 'url']

    @classmethod
    def setUpTestData(cls):
        sites = (
            Site(name='Site 1', slug='site-1'),
            Site(name='Site 2', slug='site-2'),
            Site(name='Site 3', slug='site-3'),
            Site(name='Site 4', slug='site-4'),
            Site(name='Site 5', slug='site-5'),
            Site(name='Site 6', slug='site-6'),
        )
        Site.objects.bulk_create(sites)

    def setUp(self):
        super().setUp()

        sites = Site.objects.all()

        bookmarks = (
            Bookmark(object=sites[0], user=self.user),
            Bookmark(object=sites[1], user=self.user),
            Bookmark(object=sites[2], user=self.user),
        )
        Bookmark.objects.bulk_create(bookmarks)

        self.create_data = [
            {
                'object_type': 'dcim.site',
                'object_id': sites[3].pk,
                'user': self.user.pk,
            },
            {
                'object_type': 'dcim.site',
                'object_id': sites[4].pk,
                'user': self.user.pk,
            },
            {
                'object_type': 'dcim.site',
                'object_id': sites[5].pk,
                'user': self.user.pk,
            },
        ]

    @tag('regression')  # Ref: #23372
    def test_object_without_serializer(self):
        """A bookmark of an object without a REST API serializer has a null object."""
        self.add_permissions('extras.view_bookmark')
        dummy = DummyNetBoxModel.objects.create()
        bookmark = Bookmark(object=dummy, user=self.user)
        bookmark.full_clean()
        bookmark.save()

        response = self.client.get(reverse('extras-api:bookmark-list'), **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        results = {item['id']: item for item in response.data['results']}
        self.assertIsNone(results.pop(bookmark.pk)['object'])
        for item in results.values():
            self.assertEqual(item['object']['id'], item['object_id'])

        response = self.client.get(reverse('extras-api:bookmark-detail', kwargs={'pk': bookmark.pk}), **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertIsNone(response.data['object'])
        self.assertEqual(response.data['object_type'], 'dummy_plugin.dummynetboxmodel')
        self.assertEqual(response.data['object_id'], dummy.pk)


class ExportTemplateTestCase(APIViewTestCases.APIViewTestCase):
    model = ExportTemplate
    brief_fields = ['description', 'display', 'id', 'name', 'url']
    create_data = [
        {
            'object_types': ['dcim.device'],
            'name': 'Test Export Template 4',
            'template_code': '{% for obj in queryset %}{{ obj.name }}\n{% endfor %}',
        },
        {
            'object_types': ['dcim.device'],
            'name': 'Test Export Template 5',
            'template_code': '{% for obj in queryset %}{{ obj.name }}\n{% endfor %}',
        },
        {
            'object_types': ['dcim.device'],
            'name': 'Test Export Template 6',
            'template_code': '{% for obj in queryset %}{{ obj.name }}\n{% endfor %}',
            'file_name': 'test_export_template_6',
            'restricted': True,
        },
    ]
    bulk_update_data = {
        'description': 'New description',
        'restricted': True,
    }
    bulk_update_invalid_data = {
        'object_types': ['dcim.notamodel'],
    }

    @classmethod
    def setUpTestData(cls):
        export_templates = (
            ExportTemplate(
                name='Export Template 1',
                template_code='{% for obj in queryset %}{{ obj.name }}\n{% endfor %}'
            ),
            ExportTemplate(
                name='Export Template 2',
                template_code='{% for obj in queryset %}{{ obj.name }}\n{% endfor %}',
                file_name='export_template_2',
                file_extension='test',
            ),
            ExportTemplate(
                name='Export Template 3',
                template_code='{% for obj in queryset %}{{ obj.name }}\n{% endfor %}'
            ),
        )
        ExportTemplate.objects.bulk_create(export_templates)

        device_object_type = ObjectType.objects.get_for_model(Device)
        for et in export_templates:
            et.object_types.set([device_object_type])

    def test_create_with_data_file(self):
        """Creating a template from a data file persists the synced content and metadata."""
        self.add_permissions(
            'core.view_datafile',
            'extras.add_exporttemplate',
            'extras.view_exporttemplate',
        )
        datasource = DataSource.objects.create(
            name='Data Source 1',
            type='local',
            source_url='file:///tmp/netbox-datasource/',
        )
        file_data = b'{% for obj in queryset %}{{ obj.name }}\n{% endfor %}'
        datafile = DataFile.objects.create(
            source=datasource,
            path='exports/devices.j2',
            last_updated=now(),
            size=len(file_data),
            hash=hashlib.sha256(file_data).hexdigest(),
            data=file_data,
        )
        object_type = ObjectType.objects.get_for_model(ExportTemplate)

        # data_source is omitted deliberately: clean() must derive it from the file
        for auto_sync_enabled in (False, True):
            with self.subTest(auto_sync_enabled=auto_sync_enabled):
                payload = {
                    'name': f'Export Template {auto_sync_enabled}',
                    'object_types': ['dcim.device'],
                    'template_code': '{# placeholder #}',
                    'data_file': datafile.pk,
                    'auto_sync_enabled': auto_sync_enabled,
                }
                response = self.client.post(self._get_list_url(), payload, format='json', **self.header)
                self.assertHttpStatus(response, status.HTTP_201_CREATED)

                export_template = ExportTemplate.objects.get(pk=response.data['id'])
                self.assertEqual(export_template.data_file_id, datafile.pk)
                self.assertEqual(export_template.data_source_id, datasource.pk)
                self.assertEqual(export_template.data_path, datafile.path)
                self.assertEqual(export_template.template_code, file_data.decode('utf-8'))
                self.assertIsNotNone(export_template.data_synced)
                self.assertEqual(export_template.auto_sync_enabled, auto_sync_enabled)
                self.assertEqual(response.data['data_file']['id'], datafile.pk)
                self.assertEqual(response.data['template_code'], export_template.template_code)
                self.assertEqual(response.data['auto_sync_enabled'], auto_sync_enabled)
                self.assertEqual(
                    AutoSyncRecord.objects.filter(
                        object_type=object_type,
                        object_id=export_template.pk,
                        datafile=datafile,
                    ).exists(),
                    auto_sync_enabled,
                )

    def test_create_with_unreadable_data_file(self):
        """A data file with no readable content is rejected rather than raising a server error."""
        self.add_permissions(
            'core.view_datafile',
            'extras.add_exporttemplate',
            'extras.view_exporttemplate',
        )
        datasource = DataSource.objects.create(
            name='Data Source 1',
            type='local',
            source_url='file:///tmp/netbox-datasource/',
        )
        file_data = b''
        datafile = DataFile.objects.create(
            source=datasource,
            path='exports/empty.j2',
            last_updated=now(),
            size=len(file_data),
            hash=hashlib.sha256(file_data).hexdigest(),
            data=file_data,
        )

        payload = {
            'name': 'Export Template X',
            'object_types': ['dcim.device'],
            'template_code': '{# placeholder #}',
            'data_file': datafile.pk,
        }
        response = self.client.post(self._get_list_url(), payload, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertIn('data_file', response.data)

    def test_update_with_data_file(self):
        """Assigning a data file on update replaces submitted template code with the file content."""
        self.add_permissions(
            'core.view_datafile',
            'extras.change_exporttemplate',
            'extras.view_exporttemplate',
        )
        datasource = DataSource.objects.create(
            name='Data Source 1',
            type='local',
            source_url='file:///tmp/netbox-datasource/',
        )
        file_data = b'{% for obj in queryset %}{{ obj.name }}\n{% endfor %}'
        datafile = DataFile.objects.create(
            source=datasource,
            path='exports/devices.j2',
            last_updated=now(),
            size=len(file_data),
            hash=hashlib.sha256(file_data).hexdigest(),
            data=file_data,
        )
        export_template = ExportTemplate.objects.first()

        payload = {
            'data_file': datafile.pk,
            'template_code': '{# placeholder #}',
        }
        response = self.client.patch(
            self._get_detail_url(export_template), payload, format='json', **self.header
        )
        self.assertHttpStatus(response, status.HTTP_200_OK)

        export_template.refresh_from_db()
        self.assertEqual(export_template.data_file_id, datafile.pk)
        self.assertEqual(export_template.data_source_id, datasource.pk)
        self.assertEqual(export_template.data_path, datafile.path)
        self.assertEqual(export_template.template_code, file_data.decode('utf-8'))
        self.assertIsNotNone(export_template.data_synced)

    def test_update_with_unreadable_data_file_is_atomic(self):
        """A rejected rebind leaves the stored content, binding and auto sync record untouched."""
        self.add_permissions(
            'core.view_datafile',
            'extras.change_exporttemplate',
            'extras.view_exporttemplate',
        )
        datasource = DataSource.objects.create(
            name='Data Source 1',
            type='local',
            source_url='file:///tmp/netbox-datasource/',
        )
        file_data = b'{{ original }}'
        datafile = DataFile.objects.create(
            source=datasource,
            path='exports/original.j2',
            last_updated=now(),
            size=len(file_data),
            hash=hashlib.sha256(file_data).hexdigest(),
            data=file_data,
        )
        empty_datafile = DataFile.objects.create(
            source=datasource,
            path='exports/empty.j2',
            last_updated=now(),
            size=0,
            hash=hashlib.sha256(b'').hexdigest(),
            data=b'',
        )

        export_template = ExportTemplate.objects.first()
        export_template.data_file = datafile
        export_template.auto_sync_enabled = True
        export_template.clean()
        export_template.save()
        synced_at = ExportTemplate.objects.get(pk=export_template.pk).data_synced
        object_type = ObjectType.objects.get_for_model(ExportTemplate)

        response = self.client.patch(
            self._get_detail_url(export_template), {'data_file': empty_datafile.pk}, format='json', **self.header
        )
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)

        export_template.refresh_from_db()
        self.assertEqual(export_template.data_file_id, datafile.pk)
        self.assertEqual(export_template.data_path, datafile.path)
        self.assertEqual(export_template.template_code, '{{ original }}')
        self.assertEqual(export_template.data_synced, synced_at)

        autosync_record = AutoSyncRecord.objects.get(object_type=object_type, object_id=export_template.pk)
        self.assertEqual(autosync_record.datafile_id, datafile.pk)

    def test_update_rebinds_data_file(self):
        """Rebinding to a different file moves the content, the metadata and the auto sync record."""
        self.add_permissions(
            'core.view_datafile',
            'extras.change_exporttemplate',
            'extras.view_exporttemplate',
        )
        datasource = DataSource.objects.create(
            name='Data Source 1',
            type='local',
            source_url='file:///tmp/netbox-datasource/',
        )
        datafiles = []
        for index, file_data in enumerate((b'{{ first }}', b'{{ second }}'), start=1):
            datafiles.append(DataFile.objects.create(
                source=datasource,
                path=f'exports/file{index}.j2',
                last_updated=now(),
                size=len(file_data),
                hash=hashlib.sha256(file_data).hexdigest(),
                data=file_data,
            ))
        first_file, second_file = datafiles

        export_template = ExportTemplate.objects.first()
        export_template.data_file = first_file
        export_template.auto_sync_enabled = True
        export_template.clean()
        export_template.save()
        object_type = ObjectType.objects.get_for_model(ExportTemplate)

        response = self.client.patch(
            self._get_detail_url(export_template), {'data_file': second_file.pk}, format='json', **self.header
        )
        self.assertHttpStatus(response, status.HTTP_200_OK)

        export_template.refresh_from_db()
        self.assertEqual(export_template.data_file_id, second_file.pk)
        self.assertEqual(export_template.data_path, second_file.path)
        self.assertEqual(export_template.template_code, '{{ second }}')
        self.assertTrue(export_template.auto_sync_enabled)

        autosync_record = AutoSyncRecord.objects.get(object_type=object_type, object_id=export_template.pk)
        self.assertEqual(autosync_record.datafile_id, second_file.pk)

    def test_update_clears_data_file(self):
        """Clearing the data file drops the sync metadata but retains the synced content."""
        self.add_permissions(
            'extras.change_exporttemplate',
            'extras.view_exporttemplate',
        )
        datasource = DataSource.objects.create(
            name='Data Source 1',
            type='local',
            source_url='file:///tmp/netbox-datasource/',
        )
        file_data = b'{% for obj in queryset %}{{ obj.name }}\n{% endfor %}'
        datafile = DataFile.objects.create(
            source=datasource,
            path='exports/devices.j2',
            last_updated=now(),
            size=len(file_data),
            hash=hashlib.sha256(file_data).hexdigest(),
            data=file_data,
        )
        export_template = ExportTemplate.objects.first()
        export_template.data_file = datafile
        export_template.auto_sync_enabled = True
        export_template.clean()
        export_template.save()
        object_type = ObjectType.objects.get_for_model(ExportTemplate)

        response = self.client.patch(
            self._get_detail_url(export_template), {'data_file': None}, format='json', **self.header
        )
        self.assertHttpStatus(response, status.HTTP_200_OK)

        export_template.refresh_from_db()
        self.assertIsNone(export_template.data_file_id)
        self.assertIsNone(export_template.data_source_id)
        self.assertEqual(export_template.data_path, '')
        self.assertIsNone(export_template.data_synced)
        self.assertFalse(export_template.auto_sync_enabled)
        self.assertEqual(export_template.template_code, file_data.decode('utf-8'))
        self.assertFalse(
            AutoSyncRecord.objects.filter(object_type=object_type, object_id=export_template.pk).exists()
        )


class TagTestCase(APIViewTestCases.APIViewTestCase):
    model = Tag
    brief_fields = ['color', 'description', 'display', 'id', 'name', 'slug', 'url']
    create_data = [
        {
            'name': 'Tag 4',
            'slug': 'tag-4',
            'weight': 1000,
        },
        {
            'name': 'Tag 5',
            'slug': 'tag-5',
        },
        {
            'name': 'Tag 6',
            'slug': 'tag-6',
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

        tags = (
            Tag(name='Tag 1', slug='tag-1'),
            Tag(name='Tag 2', slug='tag-2'),
            Tag(name='Tag 3', slug='tag-3', weight=26),
        )
        Tag.objects.bulk_create(tags)


class TaggedItemTestCase(
    APIViewTestCases.GetObjectViewTestCase,
    APIViewTestCases.ListObjectsViewTestCase
):
    model = TaggedItem
    brief_fields = ['display', 'id', 'object', 'object_id', 'object_type', 'tag', 'url']

    @classmethod
    def setUpTestData(cls):

        tags = (
            Tag(name='Tag 1', slug='tag-1'),
            Tag(name='Tag 2', slug='tag-2'),
            Tag(name='Tag 3', slug='tag-3'),
        )
        Tag.objects.bulk_create(tags)

        sites = (
            Site(name='Site 1', slug='site-1'),
            Site(name='Site 2', slug='site-2'),
            Site(name='Site 3', slug='site-3'),
        )
        Site.objects.bulk_create(sites)
        sites[0].tags.set([tags[0], tags[1]])
        sites[1].tags.set([tags[1], tags[2]])
        sites[2].tags.set([tags[2], tags[0]])

    def test_list_objects_reuse_object_serializer(self):
        """Tagged items share one nested serializer per object type per request."""
        self.add_permissions('extras.view_taggeditem')
        rack = Rack.objects.create(name='Rack 1', site=Site.objects.first())
        rack.tags.set([Tag.objects.get(slug='tag-1')])
        url = reverse('extras-api:taggeditem-list')

        def get(params, host):
            with patch.object(SiteSerializer, '__init__', autospec=True, side_effect=SiteSerializer.__init__) as init:
                response = self.client.get(url, params, HTTP_HOST=host, **self.header)
            self.assertHttpStatus(response, status.HTTP_200_OK)
            return init.call_count, response.data['results']

        rack_item = TaggedItem.objects.get(content_type=ContentType.objects.get_for_model(Rack), object_id=rack.pk)
        # Both sizes hold the rack row, whose serializer copies a declared SiteSerializer field
        one, _ = get({'id': [TaggedItem.objects.first().pk, rack_item.pk]}, 'a.example.com')
        seven, tagged_items = get({}, 'b.example.com')
        self.assertEqual(one, seven)
        self.assertEqual(len(tagged_items), 7)
        for tagged_item in tagged_items:
            self.assertEqual(tagged_item['object']['id'], tagged_item['object_id'])
            self.assertTrue(tagged_item['object']['url'].startswith('http://b.example.com/'))
            # Only the site serializer's brief fields carry a slug
            self.assertEqual('slug' in tagged_item['object'], tagged_item['object_type'] == 'dcim.site')
            self.assertNotIn('custom_fields', tagged_item['object'])

    @tag('regression')  # Ref: #23310
    def test_list_objects_without_serializer(self):
        """A tagged item whose object has no REST API serializer lists a null object."""
        self.add_permissions('extras.view_taggeditem')
        device = create_test_device('Device 1')
        front_port = FrontPort.objects.create(device=device, name='Front Port 1', type=PortTypeChoices.TYPE_8P8C)
        rear_port = RearPort.objects.create(device=device, name='Rear Port 1', type=PortTypeChoices.TYPE_8P8C)
        port_mapping = PortMapping.objects.create(device=device, front_port=front_port, rear_port=rear_port)
        tagged_item = TaggedItem.objects.create(tag=Tag.objects.get(slug='tag-1'), content_object=port_mapping)

        response = self.client.get(reverse('extras-api:taggeditem-list'), **self.header)

        self.assertHttpStatus(response, status.HTTP_200_OK)
        results = {item['id']: item for item in response.data['results']}
        self.assertIsNone(results.pop(tagged_item.pk)['object'])
        for item in results.values():
            self.assertEqual(item['object']['id'], item['object_id'])

    @tag('regression')  # Ref: #23818
    def test_list_objects_duplicate_tag_pagination(self):
        """Tagged items sharing a tag are listed once each across pages, in tag and then primary key order."""
        self.add_permissions('extras.view_taggeditem')
        # Weight order differs from name order
        Tag.objects.filter(slug='tag-3').update(weight=0)
        tags = [Tag.objects.get(slug='tag-1'), Tag.objects.get(slug='tag-2')]
        for site in Site.objects.bulk_create(Site(name=f'Site {i}', slug=f'site-{i}') for i in range(4, 10)):
            site.tags.set(tags)
        expected = [
            obj.pk for obj in sorted(
                TaggedItem.objects.select_related('tag'), key=lambda obj: (obj.tag.weight, obj.tag.name, obj.pk)
            )
        ]

        url = reverse('extras-api:taggeditem-list')
        pks = []
        for offset in range(0, len(expected), 5):
            response = self.client.get(url, {'limit': 5, 'offset': offset}, **self.header)
            self.assertHttpStatus(response, status.HTTP_200_OK)
            pks.extend(item['id'] for item in response.data['results'])
        self.assertEqual(pks, expected)
        self.assertTrue(TaggedItemViewSet.queryset.totally_ordered)


# TODO: Standardize to APIViewTestCase (needs create & update tests)
class ImageAttachmentTestCase(
    APIViewTestCases.GetObjectViewTestCase,
    APIViewTestCases.ListObjectsViewTestCase,
    APIViewTestCases.DeleteObjectViewTestCase,
    APIViewTestCases.GraphQLTestCase
):
    model = ImageAttachment
    brief_fields = ['description', 'display', 'id', 'image', 'name', 'url']

    @classmethod
    def setUpTestData(cls):
        ct = ContentType.objects.get_for_model(Site)

        site = Site.objects.create(name='Site 1', slug='site-1')

        image_attachments = (
            ImageAttachment(
                object_type=ct,
                object_id=site.pk,
                name='Image Attachment 1',
                image='http://example.com/image1.png',
                image_height=100,
                image_width=100,
                image_size=1024
            ),
            ImageAttachment(
                object_type=ct,
                object_id=site.pk,
                name='Image Attachment 2',
                image='http://example.com/image2.png',
                image_height=100,
                image_width=100,
                image_size=2048
            ),
            ImageAttachment(
                object_type=ct,
                object_id=site.pk,
                name='Image Attachment 3',
                image='http://example.com/image3.png',
                image_height=100,
                image_width=100,
                image_size=4096
            )
        )
        ImageAttachment.objects.bulk_create(image_attachments)

    @tag('regression')  # Ref: #23372
    def test_parent_without_serializer(self):
        """An image attachment whose parent has no REST API serializer has a null parent."""
        self.add_permissions('extras.view_imageattachment')
        dummy = DummyNetBoxModel.objects.create()
        image_attachment = ImageAttachment(
            parent=dummy,
            name='Image Attachment 4',
            image='http://example.com/image4.png',
            image_height=100,
            image_width=100,
        )
        # The placeholder image is not a stored file
        image_attachment.full_clean(exclude=['image'])
        image_attachment.save()

        response = self.client.get(reverse('extras-api:imageattachment-list'), **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        results = {item['id']: item for item in response.data['results']}
        self.assertIsNone(results.pop(image_attachment.pk)['parent'])
        for item in results.values():
            self.assertEqual(item['parent']['id'], item['object_id'])

        response = self.client.get(
            reverse('extras-api:imageattachment-detail', kwargs={'pk': image_attachment.pk}), **self.header
        )
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertIsNone(response.data['parent'])
        self.assertEqual(response.data['object_type'], 'dummy_plugin.dummynetboxmodel')
        self.assertEqual(response.data['object_id'], dummy.pk)


class JournalEntryTestCase(APIViewTestCases.APIViewTestCase):
    model = JournalEntry
    brief_fields = ['created', 'display', 'id', 'url']
    bulk_update_data = {
        'comments': 'Overwritten',
    }
    bulk_update_invalid_data = {
        'kind': 'not-a-valid-kind',
    }

    @classmethod
    def setUpTestData(cls):
        users = (
            User(username='User 1'),
            User(username='User 2'),
        )
        User.objects.bulk_create(users)

        user = User.objects.first()
        site = Site.objects.create(name='Site 1', slug='site-1')

        journal_entries = (
            JournalEntry(
                created_by=user,
                assigned_object=site,
                comments='Fourth entry',
            ),
            JournalEntry(
                created_by=user,
                assigned_object=site,
                comments='Fifth entry',
            ),
            JournalEntry(
                created_by=user,
                assigned_object=site,
                comments='Sixth entry',
            ),
        )
        JournalEntry.objects.bulk_create(journal_entries)

        cls.create_data = [
            {
                'assigned_object_type': 'dcim.site',
                'assigned_object_id': site.pk,
                'comments': 'First entry',
            },
            {
                'assigned_object_type': 'dcim.site',
                'assigned_object_id': site.pk,
                'comments': 'Second entry',
            },
            {
                'assigned_object_type': 'dcim.site',
                'assigned_object_id': site.pk,
                'comments': 'Third entry',
            },
        ]

    def test_immutable_created_by(self):
        """
        Verify that created_by can't be changed for existing objects
        """
        entry = JournalEntry.objects.first()
        created_by_before = entry.created_by_id
        # select user different from the one currently set
        change_user = User.objects.exclude(pk=created_by_before).only('id').first()

        url = reverse('extras-api:journalentry-detail', kwargs={'pk': entry.pk})
        self.add_permissions('extras.change_journalentry')
        response = self.client.patch(url, {'created_by': change_user.id}, format='json', **self.header)

        self.assertEqual(response.status_code, 200)

        entry.refresh_from_db()
        created_by_after = entry.created_by_id
        self.assertEqual(created_by_before, created_by_after)

    @tag('regression')  # Ref: #23372
    def test_assigned_object_without_serializer(self):
        """A journal entry on an object without a REST API serializer has a null assigned object."""
        self.add_permissions('extras.add_journalentry', 'extras.view_journalentry', 'extras.delete_journalentry')
        dummy = DummyNetBoxModel.objects.create()
        data = {
            'assigned_object_type': 'dummy_plugin.dummynetboxmodel',
            'assigned_object_id': dummy.pk,
            'comments': 'Seventh entry',
        }

        response = self.client.post(reverse('extras-api:journalentry-list'), data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_201_CREATED)
        self.assertIsNone(response.data['assigned_object'])
        journal_entry_id = response.data['id']
        detail_url = reverse('extras-api:journalentry-detail', kwargs={'pk': journal_entry_id})

        response = self.client.get(reverse('extras-api:journalentry-list'), **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        results = {item['id']: item for item in response.data['results']}
        self.assertIsNone(results.pop(journal_entry_id)['assigned_object'])
        for item in results.values():
            self.assertEqual(item['assigned_object']['id'], item['assigned_object_id'])

        response = self.client.get(detail_url, **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertIsNone(response.data['assigned_object'])
        self.assertEqual(response.data['assigned_object_type'], 'dummy_plugin.dummynetboxmodel')
        self.assertEqual(response.data['assigned_object_id'], dummy.pk)

        response = self.client.delete(detail_url, **self.header)
        self.assertHttpStatus(response, status.HTTP_204_NO_CONTENT)


class ConfigContextProfileTestCase(APIViewTestCases.APIViewTestCase):
    model = ConfigContextProfile
    brief_fields = ['description', 'display', 'id', 'name', 'url']
    create_data = [
        {
            'name': 'Config Context Profile 4',
        },
        {
            'name': 'Config Context Profile 5',
        },
        {
            'name': 'Config Context Profile 6',
        },
    ]
    bulk_update_data = {
        'description': 'New description',
    }
    bulk_update_invalid_data = {
        'data_source': 99999,
    }

    @classmethod
    def setUpTestData(cls):
        profiles = (
            ConfigContextProfile(
                name='Config Context Profile 1',
                schema={
                    "properties": {
                        "foo": {
                            "type": "string"
                        }
                    },
                    "required": [
                        "foo"
                    ]
                }
            ),
            ConfigContextProfile(
                name='Config Context Profile 2',
                schema={
                    "properties": {
                        "bar": {
                            "type": "string"
                        }
                    },
                    "required": [
                        "bar"
                    ]
                }
            ),
            ConfigContextProfile(
                name='Config Context Profile 3',
                schema={
                    "properties": {
                        "baz": {
                            "type": "string"
                        }
                    },
                    "required": [
                        "baz"
                    ]
                }
            ),
        )
        ConfigContextProfile.objects.bulk_create(profiles)

    def test_create_with_invalid_schema_data_file(self):
        """A data file holding an invalid JSON schema is rejected rather than persisted."""
        self.add_permissions(
            'core.view_datafile',
            'extras.add_configcontextprofile',
            'extras.view_configcontextprofile',
        )
        datasource = DataSource.objects.create(
            name='Data Source 1',
            type='local',
            source_url='file:///tmp/netbox-datasource/',
        )
        file_data = b'type: definitely-not-a-json-type\n'
        datafile = DataFile.objects.create(
            source=datasource,
            path='dir1/bad-schema.yml',
            last_updated=now(),
            size=len(file_data),
            hash=hashlib.sha256(file_data).hexdigest(),
            data=file_data,
        )

        payload = {
            'name': 'Config Context Profile X',
            'data_file': datafile.pk,
        }
        response = self.client.post(self._get_list_url(), payload, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(ConfigContextProfile.objects.filter(name='Config Context Profile X').exists())

    def test_create_with_data_file(self):
        """Creating a profile from a data file persists the synced schema and metadata."""
        self.add_permissions(
            'core.view_datafile',
            'extras.add_configcontextprofile',
            'extras.view_configcontextprofile',
        )
        datasource = DataSource.objects.create(
            name='Data Source 1',
            type='local',
            source_url='file:///tmp/netbox-datasource/',
        )
        file_data = b'profile: configcontext\n'
        datafile = DataFile.objects.create(
            source=datasource,
            path='dir1/file1.yml',
            last_updated=now(),
            size=len(file_data),
            hash=hashlib.sha256(file_data).hexdigest(),
            data=file_data,
        )

        payload = {
            'name': 'Config Context Profile X',
            'data_file': datafile.pk,
        }
        response = self.client.post(self._get_list_url(), payload, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_201_CREATED)

        profile = ConfigContextProfile.objects.get(pk=response.data['id'])
        self.assertEqual(profile.data_source_id, datasource.pk)
        self.assertEqual(profile.data_path, datafile.path)
        self.assertEqual(profile.schema, {'profile': 'configcontext'})
        self.assertIsNotNone(profile.data_synced)

    def test_update_data_source_and_data_file(self):
        """
        Regression test: Ensure data_source and data_file can be assigned via the API.

        This specifically covers PATCHing a ConfigContext with integer IDs for both fields.
        """
        self.add_permissions(
            'core.view_datafile',
            'core.view_datasource',
            'extras.view_configcontextprofile',
            'extras.change_configcontextprofile',
        )
        config_context_profile = ConfigContextProfile.objects.first()

        # Create a data source and file
        datasource = DataSource.objects.create(
            name='Data Source 1',
            type='local',
            source_url='file:///tmp/netbox-datasource/',
        )
        # Generate a valid dummy YAML file
        file_data = b'profile: configcontext\n'
        datafile = DataFile.objects.create(
            source=datasource,
            path='dir1/file1.yml',
            last_updated=now(),
            size=len(file_data),
            hash=hashlib.sha256(file_data).hexdigest(),
            data=file_data,
        )

        url = self._get_detail_url(config_context_profile)
        payload = {
            'data_source': datasource.pk,
            'data_file': datafile.pk,
        }
        response = self.client.patch(url, payload, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)

        config_context_profile.refresh_from_db()
        self.assertEqual(config_context_profile.data_source_id, datasource.pk)
        self.assertEqual(config_context_profile.data_file_id, datafile.pk)
        self.assertEqual(response.data['data_source']['id'], datasource.pk)
        self.assertEqual(response.data['data_file']['id'], datafile.pk)


class ConfigContextTestCase(APIViewTestCases.APIViewTestCase):
    model = ConfigContext
    brief_fields = ['description', 'display', 'id', 'name', 'url']
    create_data = [
        {
            'name': 'Config Context 4',
            'data': {'more_foo': True},
        },
        {
            'name': 'Config Context 5',
            'data': {'more_bar': False},
        },
        {
            'name': 'Config Context 6',
            'data': {'more_baz': None},
        },
    ]
    bulk_update_data = {
        'description': 'New description',
    }
    bulk_update_invalid_data = {
        'data_source': 99999,
    }

    @classmethod
    def setUpTestData(cls):

        config_contexts = (
            ConfigContext(name='Config Context 1', weight=100, data={'foo': 123}),
            ConfigContext(name='Config Context 2', weight=200, data={'bar': 456}),
            ConfigContext(name='Config Context 3', weight=300, data={'baz': 789}),
        )
        ConfigContext.objects.bulk_create(config_contexts)

    def test_create_with_unserializable_data_file(self):
        """A data file parsing to a non-JSON type is rejected rather than raising a server error."""
        self.add_permissions(
            'core.view_datafile',
            'extras.add_configcontext',
            'extras.view_configcontext',
        )
        datasource = DataSource.objects.create(
            name='Data Source 1',
            type='local',
            source_url='file:///tmp/netbox-datasource/',
        )
        file_data = b'activation_date: 2026-09-18\n'
        datafile = DataFile.objects.create(
            source=datasource,
            path='dir1/dates.yml',
            last_updated=now(),
            size=len(file_data),
            hash=hashlib.sha256(file_data).hexdigest(),
            data=file_data,
        )

        payload = {
            'name': 'Config Context X',
            'data': {'placeholder': True},
            'data_file': datafile.pk,
        }
        response = self.client.post(self._get_list_url(), payload, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(ConfigContext.objects.filter(name='Config Context X').exists())

    def test_update_with_unserializable_data_file_is_atomic(self):
        """A rejected rebind leaves the stored data and binding untouched."""
        self.add_permissions(
            'core.view_datafile',
            'extras.change_configcontext',
            'extras.view_configcontext',
        )
        datasource = DataSource.objects.create(
            name='Data Source 1',
            type='local',
            source_url='file:///tmp/netbox-datasource/',
        )
        good_data = b'foo: 123\n'
        good_file = DataFile.objects.create(
            source=datasource,
            path='dir1/good.yml',
            last_updated=now(),
            size=len(good_data),
            hash=hashlib.sha256(good_data).hexdigest(),
            data=good_data,
        )
        bad_data = b'activation_date: 2026-09-18\n'
        bad_file = DataFile.objects.create(
            source=datasource,
            path='dir1/dates.yml',
            last_updated=now(),
            size=len(bad_data),
            hash=hashlib.sha256(bad_data).hexdigest(),
            data=bad_data,
        )

        config_context = ConfigContext.objects.first()
        config_context.data_file = good_file
        config_context.auto_sync_enabled = True
        config_context.clean()
        config_context.save()
        synced_at = ConfigContext.objects.get(pk=config_context.pk).data_synced
        object_type = ObjectType.objects.get_for_model(ConfigContext)

        response = self.client.patch(
            self._get_detail_url(config_context), {'data_file': bad_file.pk}, format='json', **self.header
        )
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)

        config_context.refresh_from_db()
        self.assertEqual(config_context.data_file_id, good_file.pk)
        self.assertEqual(config_context.data_path, good_file.path)
        self.assertEqual(config_context.data, {'foo': 123})
        self.assertEqual(config_context.data_synced, synced_at)

        autosync_record = AutoSyncRecord.objects.get(object_type=object_type, object_id=config_context.pk)
        self.assertEqual(autosync_record.datafile_id, good_file.pk)

    def test_create_with_data_file(self):
        """Creating a config context from a data file persists the synced data and metadata."""
        self.add_permissions(
            'core.view_datafile',
            'extras.add_configcontext',
            'extras.view_configcontext',
        )
        datasource = DataSource.objects.create(
            name='Data Source 1',
            type='local',
            source_url='file:///tmp/netbox-datasource/',
        )
        file_data = b'foo: 123\n'
        datafile = DataFile.objects.create(
            source=datasource,
            path='dir1/context1.yml',
            last_updated=now(),
            size=len(file_data),
            hash=hashlib.sha256(file_data).hexdigest(),
            data=file_data,
        )

        # {} counts as blank for a required JSONField
        payload = {
            'name': 'Config Context X',
            'data': {'placeholder': True},
            'data_file': datafile.pk,
        }
        response = self.client.post(self._get_list_url(), payload, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_201_CREATED)

        config_context = ConfigContext.objects.get(pk=response.data['id'])
        self.assertEqual(config_context.data_source_id, datasource.pk)
        self.assertEqual(config_context.data_path, datafile.path)
        self.assertEqual(config_context.data, {'foo': 123})
        self.assertIsNotNone(config_context.data_synced)

    def test_render_configcontext_for_object(self):
        """
        Test rendering config context data for a device.
        """
        manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1')
        devicetype = DeviceType.objects.create(manufacturer=manufacturer, model='Device Type 1', slug='device-type-1')
        role = DeviceRole.objects.create(name='Device Role 1', slug='device-role-1')
        site = Site.objects.create(name='Site-1', slug='site-1')
        device = Device.objects.create(name='Device 1', device_type=devicetype, role=role, site=site)

        # Test default config contexts (created at test setup)
        rendered_context = device.get_config_context()
        self.assertEqual(rendered_context['foo'], 123)
        self.assertEqual(rendered_context['bar'], 456)
        self.assertEqual(rendered_context['baz'], 789)

        # Add another context specific to the site
        configcontext4 = ConfigContext(
            name='Config Context 4',
            data={'site_data': 'ABC'}
        )
        configcontext4.save()
        configcontext4.sites.add(site)
        rendered_context = device.get_config_context()
        self.assertEqual(rendered_context['site_data'], 'ABC')

        # Override one of the default contexts
        configcontext5 = ConfigContext(
            name='Config Context 5',
            weight=2000,
            data={'foo': 999}
        )
        configcontext5.save()
        configcontext5.sites.add(site)
        rendered_context = device.get_config_context()
        self.assertEqual(rendered_context['foo'], 999)

        # Add a context which does NOT match our device and ensure it does not apply
        site2 = Site.objects.create(name='Site 2', slug='site-2')
        configcontext6 = ConfigContext(
            name='Config Context 6',
            weight=2000,
            data={'bar': 999}
        )
        configcontext6.save()
        configcontext6.sites.add(site2)
        rendered_context = device.get_config_context()
        self.assertEqual(rendered_context['bar'], 456)

    def test_update_data_source_and_data_file(self):
        """
        Regression test: Ensure data_source and data_file can be assigned via the API.

        This specifically covers PATCHing a ConfigContext with integer IDs for both fields.
        """
        self.add_permissions(
            'core.view_datafile',
            'core.view_datasource',
            'extras.view_configcontext',
            'extras.change_configcontext',
        )
        config_context = ConfigContext.objects.first()

        # Create a data source and file
        datasource = DataSource.objects.create(
            name='Data Source 1',
            type='local',
            source_url='file:///tmp/netbox-datasource/',
        )
        # Generate a valid dummy YAML file
        file_data = b'context: config\n'
        datafile = DataFile.objects.create(
            source=datasource,
            path='dir1/file1.yml',
            last_updated=now(),
            size=len(file_data),
            hash=hashlib.sha256(file_data).hexdigest(),
            data=file_data,
        )

        url = self._get_detail_url(config_context)
        payload = {
            'data_source': datasource.pk,
            'data_file': datafile.pk,
        }
        response = self.client.patch(url, payload, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)

        config_context.refresh_from_db()
        self.assertEqual(config_context.data_source_id, datasource.pk)
        self.assertEqual(config_context.data_file_id, datafile.pk)
        self.assertEqual(response.data['data_source']['id'], datasource.pk)
        self.assertEqual(response.data['data_file']['id'], datafile.pk)


class ConfigTemplateTestCase(APIViewTestCases.APIViewTestCase):
    model = ConfigTemplate
    brief_fields = ['description', 'display', 'id', 'name', 'url']
    create_data = [
        {
            'name': 'Config Template 4',
            'template_code': 'Foo: {{ foo }}',
            'mime_type': 'text/plain',
            'file_name': 'output4',
            'file_extension': 'txt',
            'as_attachment': True,
        },
        {
            'name': 'Config Template 5',
            'template_code': 'Bar: {{ bar }}',
        },
        {
            'name': 'Config Template 6',
            'template_code': 'Baz: {{ baz }}',
            'restricted': True,
        },
    ]
    bulk_update_data = {
        'description': 'New description',
        'restricted': True,
    }
    bulk_update_invalid_data = {
        'data_source': 99999,
    }

    @classmethod
    def setUpTestData(cls):
        config_templates = (
            ConfigTemplate(
                name='Config Template 1',
                template_code='Foo: {{ foo }}'
            ),
            ConfigTemplate(
                name='Config Template 2',
                template_code='Bar: {{ bar }}',
            ),
            ConfigTemplate(
                name='Config Template 3',
                template_code='Baz: {{ baz }}'
            ),
        )
        ConfigTemplate.objects.bulk_create(config_templates)

    def test_create_with_data_file(self):
        """Creating a template from a data file persists the synced content and metadata."""
        self.add_permissions(
            'core.view_datafile',
            'extras.add_configtemplate',
            'extras.view_configtemplate',
        )
        datasource = DataSource.objects.create(
            name='Data Source 1',
            type='local',
            source_url='file:///tmp/netbox-datasource/',
        )
        file_data = b'Foo: {{ foo }}'
        datafile = DataFile.objects.create(
            source=datasource,
            path='configs/foo.j2',
            last_updated=now(),
            size=len(file_data),
            hash=hashlib.sha256(file_data).hexdigest(),
            data=file_data,
        )

        payload = {
            'name': 'Config Template X',
            'template_code': '{# placeholder #}',
            'data_file': datafile.pk,
        }
        response = self.client.post(self._get_list_url(), payload, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_201_CREATED)

        config_template = ConfigTemplate.objects.get(pk=response.data['id'])
        self.assertEqual(config_template.data_source_id, datasource.pk)
        self.assertEqual(config_template.data_path, datafile.path)
        self.assertEqual(config_template.template_code, file_data.decode('utf-8'))
        self.assertIsNotNone(config_template.data_synced)

    def test_render(self):
        configtemplate = ConfigTemplate.objects.first()

        self.add_permissions('extras.render_configtemplate', 'extras.view_configtemplate')
        url = reverse('extras-api:configtemplate-render', kwargs={'pk': configtemplate.pk})
        response = self.client.post(url, {'foo': 'bar'}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(response.data['content'], 'Foo: bar')

    @override_settings(TEMPLATE_RENDERING={'config_templates': 'restricted'})
    def test_render_restricted(self):
        configtemplate = ConfigTemplate.objects.first()
        configtemplate.template_code = 'Foo: {{ foo.upper() }} {{ query("extras.configtemplate").count() }}'
        configtemplate.save()

        self.add_permissions('extras.render_configtemplate', 'extras.view_configtemplate')
        url = reverse('extras-api:configtemplate-render', kwargs={'pk': configtemplate.pk})
        response = self.client.post(url, {'foo': 'bar'}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(response.data['content'], f'Foo: BAR {ConfigTemplate.objects.count()}')

    def test_render_without_permission(self):
        configtemplate = ConfigTemplate.objects.first()

        # No permissions added - user has no render permission
        url = reverse('extras-api:configtemplate-render', kwargs={'pk': configtemplate.pk})
        response = self.client.post(url, {'foo': 'bar'}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_404_NOT_FOUND)

    def test_render_token_write_enabled(self):
        configtemplate = ConfigTemplate.objects.first()

        self.add_permissions('extras.render_configtemplate', 'extras.view_configtemplate')
        url = reverse('extras-api:configtemplate-render', kwargs={'pk': configtemplate.pk})

        # Request without token auth should fail with PermissionDenied
        response = self.client.post(url, {'foo': 'bar'}, format='json')
        self.assertHttpStatus(response, status.HTTP_403_FORBIDDEN)

        # Create token with write_enabled=False
        token = Token.objects.create(version=2, user=self.user, write_enabled=False)
        token_header = f'Bearer {TOKEN_PREFIX}{token.key}.{token.token}'

        # Request with write-disabled token should fail
        response = self.client.post(url, {'foo': 'bar'}, format='json', HTTP_AUTHORIZATION=token_header)
        self.assertHttpStatus(response, status.HTTP_403_FORBIDDEN)

        # Enable write and retry
        token.write_enabled = True
        token.save()
        response = self.client.post(url, {'foo': 'bar'}, format='json', HTTP_AUTHORIZATION=token_header)
        self.assertHttpStatus(response, status.HTTP_200_OK)


class ScriptTestCase(APITestCase):

    class TestScriptClass(PythonClass):
        class Meta:
            name = 'Test script'
            commit = True
            scheduling_enabled = True

        var1 = StringVar()
        var2 = IntegerVar()
        var3 = BooleanVar()

        def run(self, data, commit=True):
            self.log_info(data['var1'])
            self.log_success(data['var2'])
            self.log_failure(data['var3'])

            return 'Script complete'

    @classmethod
    def setUpTestData(cls):
        # Avoid trying to import a non-existent on-disk module during setup.
        # This test creates the Script row explicitly and monkey-patches
        # Script.python_class below.
        with patch.object(ScriptModule, 'sync_classes'):
            module = ScriptModule.objects.create(
                file_root=ManagedFileRootPathChoices.SCRIPTS,
                file_path='script.py',
            )
        script = Script.objects.create(
            module=module,
            name='Test script',
            is_executable=True,
        )
        cls.url = reverse('extras-api:script-detail', kwargs={'pk': script.pk})

    def setUp(self):
        super().setUp()
        self.add_permissions('extras.view_script')

        # Monkey-patch the Script model to return our TestScriptClass above
        python_class_patch = patch.object(Script, 'python_class', new=self.TestScriptClass)
        python_class_patch.start()
        self.addCleanup(python_class_patch.stop)

        # The script-run endpoint gates on a live RQ worker. Tests run without
        # one, so bypass the check to exercise validation and the enqueue path.
        worker_patch = patch('extras.api.views.any_workers_for_queue', return_value=True)
        worker_patch.start()
        self.addCleanup(worker_patch.stop)

    def test_get_script(self):
        response = self.client.get(self.url, **self.header)

        self.assertEqual(response.data['name'], self.TestScriptClass.Meta.name)
        self.assertEqual(response.data['vars']['var1'], 'StringVar')
        self.assertEqual(response.data['vars']['var2'], 'IntegerVar')
        self.assertEqual(response.data['vars']['var3'], 'BooleanVar')

    def test_list_scripts(self):
        """
        The list route is served by BaseViewSet, which resolves the QuerySet's prefetches & annotations (and
        any fields/omit request parameters) from the serializer.
        """
        url = reverse('extras-api:script-list')

        response = self.client.get(url, **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(response.data['count'], 1)
        self.assertEqual(response.data['results'][0]['name'], self.TestScriptClass.Meta.name)

        response = self.client.get(f'{url}?fields=id,name', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(sorted(response.data['results'][0]), ['id', 'name'])

    def test_get_script_by_module_and_name(self):
        """
        A script may also be identified by its module & name, e.g. /api/extras/scripts/example.MyReport/.
        """
        script = Script.objects.first()
        url = reverse('extras-api:script-detail', kwargs={'pk': f'script.{script.name}'})

        response = self.client.get(url, **self.header)

        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(response.data['id'], script.pk)

    def test_schedule_script_past_time_rejected(self):
        """
        Scheduling with past schedule_at should fail.
        """
        self.add_permissions('extras.run_script')

        payload = {
            'data': {'var1': 'hello', 'var2': 1, 'var3': False},
            'commit': True,
            'schedule_at': now() - datetime.timedelta(hours=1),
        }
        response = self.client.post(self.url, payload, format='json', **self.header)

        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertIn('schedule_at', response.data)
        # Be tolerant of exact wording but ensure we failed on schedule_at being in the past
        self.assertIn('future', str(response.data['schedule_at']).lower())

    def test_schedule_script_interval_only(self):
        """
        Interval without schedule_at should auto-set schedule_at now.
        """
        self.add_permissions('extras.run_script')

        payload = {
            'data': {'var1': 'hello', 'var2': 1, 'var3': False},
            'commit': True,
            'interval': 60,
        }
        response = self.client.post(self.url, payload, format='json', **self.header)

        self.assertHttpStatus(response, status.HTTP_200_OK)
        # The latest job is returned in the script detail serializer under "result"
        self.assertIn('result', response.data)
        self.assertEqual(response.data['result']['interval'], 60)
        # Ensure a start time was autopopulated
        self.assertIsNotNone(response.data['result']['scheduled'])

    def test_schedule_script_when_disabled(self):
        """
        Scheduling should fail when script.scheduling_enabled=False.
        """
        self.add_permissions('extras.run_script')

        # Temporarily disable scheduling on the in-test Python class
        original = getattr(self.TestScriptClass.Meta, 'scheduling_enabled', True)
        self.TestScriptClass.Meta.scheduling_enabled = False
        base = {
            'data': {'var1': 'hello', 'var2': 1, 'var3': False},
            'commit': True,
        }
        # Check both schedule_at and interval paths
        cases = [
            {**base, 'schedule_at': now() + datetime.timedelta(minutes=5)},
            {**base, 'interval': 60},
        ]
        try:
            for case in cases:
                with self.subTest(case=list(case.keys())):
                    response = self.client.post(self.url, case, format='json', **self.header)

                    self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
                    # Error should be attached to whichever field we used
                    key = 'schedule_at' if 'schedule_at' in case else 'interval'
                    self.assertIn(key, response.data)
                    self.assertIn('scheduling is not enabled', str(response.data[key]).lower())
        finally:
            # Restore the original setting for other tests
            self.TestScriptClass.Meta.scheduling_enabled = original

    def test_run_script_without_permission(self):
        """
        A user permitted to view a script but not to run it must not be able to enqueue it. (The script is
        excluded from the restricted QuerySet, so the request yields a 404.)
        """
        payload = {'data': {'var1': 'hello', 'var2': 1, 'var3': False}, 'commit': True}

        # setUp() grants only extras.view_script
        with disable_warnings('django.request'):
            response = self.client.post(self.url, payload, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_404_NOT_FOUND)
        self.assertFalse(Job.objects.exists())

        # Granting the run permission permits the same request
        self.add_permissions('extras.run_script')
        response = self.client.post(self.url, payload, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertTrue(Job.objects.exists())

    @override_settings(LOGIN_REQUIRED=False, EXEMPT_VIEW_PERMISSIONS=['*'])
    def test_run_script_anonymous(self):
        """
        An unauthenticated user must be told that running a script is not permitted, rather than that the
        script does not exist.
        """
        payload = {'data': {'var1': 'hello', 'var2': 1, 'var3': False}, 'commit': True}

        with disable_warnings('django.request'):
            response = self.client.post(self.url, payload, format='json')
        self.assertHttpStatus(response, status.HTTP_403_FORBIDDEN)
        self.assertFalse(Job.objects.exists())

    def test_run_script_read_only_token(self):
        """
        Running a script is a write operation and must be rejected for a read-only token.
        """
        self.add_permissions('extras.run_script')
        payload = {'data': {'var1': 'hello', 'var2': 1, 'var3': False}, 'commit': True}

        # A write-disabled token should be rejected
        ro_token = Token.objects.create(version=2, user=self.user, write_enabled=False)
        ro_header = {'HTTP_AUTHORIZATION': f'Bearer {TOKEN_PREFIX}{ro_token.key}.{ro_token.token}'}
        response = self.client.post(self.url, payload, format='json', **ro_header)
        self.assertHttpStatus(response, status.HTTP_403_FORBIDDEN)

        # The default (write-enabled) token should succeed
        response = self.client.post(self.url, payload, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)

    def test_run_script_read_only_token_without_permission(self):
        """
        A read-only token is rejected before the script is resolved, so an insufficient token is reported as
        such regardless of the user's permission to run the script.
        """
        payload = {'data': {'var1': 'hello', 'var2': 1, 'var3': False}, 'commit': True}

        # setUp() grants only extras.view_script
        ro_token = Token.objects.create(version=2, user=self.user, write_enabled=False)
        ro_header = {'HTTP_AUTHORIZATION': f'Bearer {TOKEN_PREFIX}{ro_token.key}.{ro_token.token}'}
        response = self.client.post(self.url, payload, format='json', **ro_header)
        self.assertHttpStatus(response, status.HTTP_403_FORBIDDEN)

    def test_run_script_session_auth(self):
        """
        The token write-ability check applies only to token authentication. Session-authenticated requests
        (where request.auth is not a Token) must still be permitted to run scripts.
        """
        self.add_permissions('extras.run_script')
        payload = {'data': {'var1': 'hello', 'var2': 1, 'var3': False}, 'commit': True}

        # Authenticate via session rather than a token; request.auth is None
        self.client.force_authenticate(user=self.user)
        response = self.client.post(self.url, payload, format='json')
        self.assertHttpStatus(response, status.HTTP_200_OK)

    def test_run_script_not_executable(self):
        """
        A script whose Python class cannot be resolved must be rejected, not raise an exception.
        """
        self.add_permissions('extras.run_script')
        payload = {'data': {'var1': 'hello', 'var2': 1, 'var3': False}, 'commit': True}

        # Simulate a script whose class can no longer be found in its module
        class_patch = patch.object(Script, 'python_class', None)
        class_patch.start()
        self.addCleanup(class_patch.stop)

        response = self.client.post(self.url, payload, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(Job.objects.exists())

    def test_run_script_by_module_and_name(self):
        """
        A script identified by its module & name (rather than by its PK) must also be runnable.
        """
        self.add_permissions('extras.run_script')
        payload = {'data': {'var1': 'hello', 'var2': 1, 'var3': False}, 'commit': True}
        script = Script.objects.first()
        url = reverse('extras-api:script-detail', kwargs={'pk': f'script.{script.name}'})

        response = self.client.post(url, payload, format='json', **self.header)

        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(response.data['id'], script.pk)
        self.assertTrue(Job.objects.exists())

    def test_run_script_format_suffix(self):
        """
        The format-suffix variants of the detail route (e.g. /1.json) must dispatch to run().
        """
        self.add_permissions('extras.run_script')
        payload = {'data': {'var1': 'hello', 'var2': 1, 'var3': False}, 'commit': True}
        script = Script.objects.first()
        lookups = (script.pk, f'script.{script.name}')

        for lookup in lookups:
            with self.subTest(lookup=lookup):
                url = reverse('extras-api:script-detail', kwargs={'pk': lookup, 'format': 'json'})

                response = self.client.post(url, payload, format='json', **self.header)

                self.assertHttpStatus(response, status.HTTP_200_OK)
                self.assertEqual(response.data['id'], script.pk)

        self.assertEqual(Job.objects.count(), len(lookups))

    def test_run_script_invalid_job_timeout(self):
        """
        A script whose Meta.job_timeout is invalid must be rejected with a 400, not raise an unhandled exception
        (#22872).
        """
        self.add_permissions('extras.run_script')

        class BadTimeoutScript(PythonClass):
            class Meta:
                name = 'Bad Timeout'
                job_timeout = 'not-a-timeout'

            def run(self, data, commit=True):
                pass

        payload = {'data': {}, 'commit': True}
        with patch.object(Script, 'python_class', new_callable=PropertyMock) as mock_python_class:
            mock_python_class.return_value = BadTimeoutScript
            with disable_warnings('django.request'):
                response = self.client.post(self.url, payload, format='json', **self.header)

        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(Job.objects.exists())

    def test_run_script_invalid_notifications_default(self):
        """
        A script whose Meta.notifications_default is invalid must be rejected with a 400, not raise an unhandled
        exception (#22872).
        """
        self.add_permissions('extras.run_script')

        class BadNotificationsScript(PythonClass):
            class Meta:
                name = 'Bad Notifications'
                notifications_default = 'on_error'

            def run(self, data, commit=True):
                pass

        payload = {'data': {}, 'commit': True}
        with patch.object(Script, 'python_class', new_callable=PropertyMock) as mock_python_class:
            mock_python_class.return_value = BadNotificationsScript
            with disable_warnings('django.request'):
                response = self.client.post(self.url, payload, format='json', **self.header)

        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(Job.objects.exists())

    def test_modify_script_methods_disabled(self):
        """
        Individual scripts are created, modified, and deleted through their module, so PUT/PATCH/DELETE on
        the script endpoint are not supported (even for a user holding the corresponding permissions).
        """
        self.add_permissions('extras.change_script', 'extras.delete_script')
        script = Script.objects.first()

        for method in ('put', 'patch', 'delete'):
            with self.subTest(method=method):
                with disable_warnings('django.request'):
                    response = getattr(self.client, method)(self.url, {}, format='json', **self.header)
                self.assertHttpStatus(response, status.HTTP_405_METHOD_NOT_ALLOWED)

        # The script must remain untouched
        self.assertTrue(Script.objects.filter(pk=script.pk).exists())

    def test_create_script_disabled(self):
        """
        Scripts cannot be created via the API: POST is mapped only on the detail route (to run a script),
        and must be neither permitted nor advertised on the list route.
        """
        self.add_permissions('extras.add_script')
        list_url = reverse('extras-api:script-list')

        with disable_warnings('django.request'):
            response = self.client.post(list_url, {}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_405_METHOD_NOT_ALLOWED)

        # OPTIONS must not advertise a create action for the list route
        response = self.client.options(list_url, **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertNotIn('POST', response.data.get('actions', {}))

    def test_options_detail_route(self):
        """
        POST on the detail route runs a script, so its OPTIONS metadata must describe the run input
        rather than the Script model's own fields.
        """
        self.add_permissions('extras.run_script')

        response = self.client.options(self.url, **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        post_fields = response.data['actions']['POST']
        self.assertIn('data', post_fields)
        self.assertIn('commit', post_fields)
        self.assertNotIn('module', post_fields)
        self.assertNotIn('name', post_fields)

    def test_options_detail_route_dynamic_fields(self):
        """
        The run input serializer does not support the fields/omit query parameters, but their presence must
        not break the generation of OPTIONS metadata.
        """
        self.add_permissions('extras.run_script')

        for query in ('fields=id', 'omit=id'):
            with self.subTest(query=query):
                response = self.client.options(f'{self.url}?{query}', **self.header)

                self.assertHttpStatus(response, status.HTTP_200_OK)
                self.assertIn('data', response.data['actions']['POST'])

    def test_unsupported_method(self):
        """
        A request using an HTTP method which maps to no action must be rejected with a 405.
        """
        with disable_warnings('django.request'):
            response = self.client.trace(self.url, **self.header)
        self.assertHttpStatus(response, status.HTTP_405_METHOD_NOT_ALLOWED)

    def test_get_script_invalid_pk(self):
        """
        A PK which cannot be cast to an integer must yield a 404, not a server error. This covers numeric (but
        non-decimal) characters, as well as a decimal value too long for Python to convert.
        """
        for pk in ('½', '1' * 5000):
            with self.subTest(pk=pk[:10]):
                url = reverse('extras-api:script-detail', kwargs={'pk': pk})

                with disable_warnings('django.request'):
                    response = self.client.get(url, **self.header)
                self.assertHttpStatus(response, status.HTTP_404_NOT_FOUND)


class ScriptRunExecutionTestCase(APITestCase):
    """
    Exercises ScriptViewSet.run() end-to-end: request -> serializer -> form -> enqueue.
    """

    class TestScriptClass(PythonClass):
        class Meta:
            name = 'Test run script'

        site = ObjectVar(model=Site)
        sites = MultiObjectVar(model=Site, required=False)
        label = StringVar(default='hello')
        flag = BooleanVar(default=True)

        def run(self, data, commit=True):
            return 'ok'

    @classmethod
    def setUpTestData(cls):
        cls.sites = [
            Site.objects.create(name=f'Test Site {i}', slug=f'test-site-{i}') for i in range(1, 3)
        ]
        with patch.object(ScriptModule, 'sync_classes'):
            module = ScriptModule.objects.create(
                file_root=ManagedFileRootPathChoices.SCRIPTS,
                file_path='run_script.py',
            )
        cls.script = Script.objects.create(
            module=module,
            name='Test run script',
            is_executable=True,
        )
        cls.url = reverse('extras-api:script-detail', kwargs={'pk': cls.script.pk})

    def setUp(self):
        super().setUp()
        self.add_permissions('extras.run_script')

        # A saved Job for the mocked ScriptJob.enqueue() to return, as run() serializes the enqueued job
        self.job = Job.objects.create(
            object_type=ObjectType.objects.get_for_model(Script),
            object_id=self.script.pk,
            name='Test run script',
            job_id=uuid.uuid4(),
            user=self.user,
        )

        # Monkey-patch the Script model to return our TestScriptClass above, restoring
        # the real property afterwards so later tests aren't left with our stub.
        python_class_patch = patch.object(Script, 'python_class', new=self.TestScriptClass)
        python_class_patch.start()
        self.addCleanup(python_class_patch.stop)

        # The script-run endpoint gates on a live RQ worker. Tests run without one, so
        # bypass the check to exercise validation and the enqueue path.
        worker_patch = patch('extras.api.views.any_workers_for_queue', return_value=True)
        worker_patch.start()
        self.addCleanup(worker_patch.stop)

    @patch('extras.jobs.ScriptJob.enqueue')
    def test_run_forwards_commit_value(self, mock_enqueue):
        mock_enqueue.return_value = self.job
        for commit_value in (True, False):
            with self.subTest(commit=commit_value):
                mock_enqueue.reset_mock()
                payload = {'data': {'site': self.sites[0].pk}, 'commit': commit_value}

                response = self.client.post(self.url, payload, format='json', **self.header)

                self.assertHttpStatus(response, status.HTTP_200_OK)
                mock_enqueue.assert_called_once()
                self.assertIs(mock_enqueue.call_args.kwargs['commit'], commit_value)

    @patch('extras.jobs.ScriptJob.enqueue')
    def test_run_forwards_notifications_value(self, mock_enqueue):
        mock_enqueue.return_value = self.job
        # Regression: ScriptForm.clean() overwrites an empty '_notifications' with the
        # field's own initial, so a client-supplied value never reached ScriptJob.enqueue.
        payload = {
            'data': {'site': self.sites[0].pk},
            'commit': True,
            'notifications': JobNotificationChoices.NOTIFICATION_NEVER,
        }

        response = self.client.post(self.url, payload, format='json', **self.header)

        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(
            mock_enqueue.call_args.kwargs['notifications'],
            JobNotificationChoices.NOTIFICATION_NEVER,
        )

    @patch('extras.jobs.ScriptJob.enqueue')
    def test_run_forwards_schedule_at_and_interval(self, mock_enqueue):
        mock_enqueue.return_value = self.job
        # Regression: schedule_at/interval were likewise read from the form (always
        # absent there) instead of the validated request
        schedule_at = now() + datetime.timedelta(hours=1)
        payload = {
            'data': {'site': self.sites[0].pk},
            'commit': True,
            'schedule_at': schedule_at,
            'interval': 60,
        }

        response = self.client.post(self.url, payload, format='json', **self.header)

        self.assertHttpStatus(response, status.HTTP_200_OK)
        kwargs = mock_enqueue.call_args.kwargs
        self.assertEqual(kwargs['schedule_at'], schedule_at)
        self.assertEqual(kwargs['interval'], 60)

    @patch('extras.jobs.ScriptJob.enqueue')
    def test_run_converts_objectvar_and_multiobjectvar_ids(self, mock_enqueue):
        mock_enqueue.return_value = self.job
        payload = {
            'data': {
                'site': self.sites[0].pk,
                'sites': [site.pk for site in self.sites],
            },
            'commit': True,
        }

        response = self.client.post(self.url, payload, format='json', **self.header)

        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = mock_enqueue.call_args.kwargs['data']
        self.assertEqual(data['site'], self.sites[0])
        self.assertEqual(
            set(data['sites'].values_list('pk', flat=True)),
            {site.pk for site in self.sites},
        )

    @patch('extras.jobs.ScriptJob.enqueue')
    def test_run_backfills_default_for_omitted_required_var(self, mock_enqueue):
        mock_enqueue.return_value = self.job
        # Regression: required vars declaring `default=` were not back-filled before
        # binding the form on the API path (unlike the UI path), so they 400'd even
        # though the client legitimately omitted them.
        payload = {'data': {'site': self.sites[0].pk}, 'commit': True}  # 'label' omitted

        response = self.client.post(self.url, payload, format='json', **self.header)

        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(mock_enqueue.call_args.kwargs['data']['label'], 'hello')

    def test_run_rejects_non_dict_payload(self):
        payload = {'data': 'not-a-dict', 'commit': True}

        response = self.client.post(self.url, payload, format='json', **self.header)

        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)

    @patch('extras.jobs.ScriptJob.enqueue')
    def test_run_rejects_nonexistent_object_id(self, mock_enqueue):
        # This is the primary new failure mode introduced by converting raw IDs to model
        # instances: a PK that doesn't resolve must 400 cleanly, not enqueue a broken job
        # or raise an unhandled DoesNotExist.
        nonexistent_pk = Site.objects.order_by('-pk').first().pk + 1000
        payload = {'data': {'site': nonexistent_pk}, 'commit': True}

        response = self.client.post(self.url, payload, format='json', **self.header)

        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        mock_enqueue.assert_not_called()

    @patch('extras.jobs.ScriptJob.enqueue')
    def test_run_ignores_undeclared_keys(self, mock_enqueue):
        mock_enqueue.return_value = self.job
        # Binding 'data' to the script's form means keys which don't correspond to a declared
        # variable are dropped rather than forwarded to run(). This is the contract documented
        # under "Running Custom Scripts > Via the API"; pin it so it can't regress silently.
        payload = {
            'data': {'site': self.sites[0].pk, 'bogus': 'ignored', 'id': 99},
            'commit': True,
        }

        response = self.client.post(self.url, payload, format='json', **self.header)

        self.assertHttpStatus(response, status.HTTP_200_OK)
        data = mock_enqueue.call_args.kwargs['data']
        self.assertEqual(data['site'], self.sites[0])
        self.assertNotIn('bogus', data)
        self.assertNotIn('id', data)

    @patch('extras.jobs.ScriptJob.enqueue')
    def test_run_rejects_omitted_required_var(self, mock_enqueue):
        # 'site' is required and declares no default, so unlike 'label' it cannot be
        # back-filled: omitting it must 400 rather than enqueue a job that fails at runtime.
        payload = {'data': {'label': 'hi'}, 'commit': True}

        response = self.client.post(self.url, payload, format='json', **self.header)

        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertIn('site', response.data['data'])
        mock_enqueue.assert_not_called()

    @patch('extras.jobs.ScriptJob.enqueue')
    def test_run_resolves_booleanvar_default_and_explicit_values(self, mock_enqueue):
        mock_enqueue.return_value = self.job
        # BooleanVar renders as a checkbox, and CheckboxInput reads a missing key as False.
        # An omitted BooleanVar must therefore pick up its declared default, while an
        # explicitly supplied False must not be overwritten by that default.
        for case, supplied, expected in (
            ('omitted', {}, True),
            ('explicit False', {'flag': False}, False),
            ('explicit True', {'flag': True}, True),
        ):
            with self.subTest(case=case):
                mock_enqueue.reset_mock()
                payload = {'data': {'site': self.sites[0].pk, **supplied}, 'commit': True}

                response = self.client.post(self.url, payload, format='json', **self.header)

                self.assertHttpStatus(response, status.HTTP_200_OK)
                self.assertIs(mock_enqueue.call_args.kwargs['data']['flag'], expected)


@tag('regression')  # Ref: #23364
class ScriptJobRestrictionTestCase(APITestCase):
    """
    A script's result reports the latest job the requesting user is permitted to view (see #23364).
    """

    class TestScriptClass(PythonClass):
        class Meta:
            name = 'Restricted script'

        def run(self, data, commit=True):
            return 'ok'

    @classmethod
    def setUpTestData(cls):
        with patch.object(ScriptModule, 'sync_classes'):
            module = ScriptModule.objects.create(
                file_root=ManagedFileRootPathChoices.SCRIPTS,
                file_path='restricted_script.py',
            )
        cls.script = Script.objects.create(
            module=module,
            name='Restricted script',
            is_executable=True,
        )
        cls.list_url = reverse('extras-api:script-list')
        cls.detail_url = reverse('extras-api:script-detail', kwargs={'pk': cls.script.pk})

        cls.other_job = Job.objects.create(
            object_type=ObjectType.objects.get_for_model(Script),
            object_id=cls.script.pk,
            name='Other user job',
            job_id=uuid.uuid4(),
            user=User.objects.create_user(username='script-job-other-user'),
        )

    def setUp(self):
        super().setUp()
        self.add_permissions('extras.view_script')

        # The requesting user's own job predates the other user's, so a restricted lookup must fall
        # through to it rather than report the newest job or none at all
        self.own_job = self._create_job('Own job', self.other_job.created - datetime.timedelta(hours=1))

        python_class_patch = patch.object(Script, 'python_class', new=self.TestScriptClass)
        python_class_patch.start()
        self.addCleanup(python_class_patch.stop)

    def _create_job(self, name, created):
        job = Job.objects.create(
            object_type=ObjectType.objects.get_for_model(Script),
            object_id=self.script.pk,
            name=name,
            job_id=uuid.uuid4(),
            user=self.user,
        )
        Job.objects.filter(pk=job.pk).update(created=created)
        return job

    def _grant_view_job(self, constraints=None):
        obj_perm = ObjectPermission(name='View jobs', actions=['view'], constraints=constraints)
        obj_perm.save()
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(Job))

    @staticmethod
    def _job_path(job):
        # The list representation of a job is brief, identifying it only by URL
        return reverse('core-api:job-detail', kwargs={'pk': job.pk})

    def _get_results(self):
        list_response = self.client.get(self.list_url, **self.header)
        self.assertHttpStatus(list_response, status.HTTP_200_OK)
        detail_response = self.client.get(self.detail_url, **self.header)
        self.assertHttpStatus(detail_response, status.HTTP_200_OK)
        return list_response.data['results'][0]['result'], detail_response.data['result']

    def test_unconstrained_view_job(self):
        self._grant_view_job()

        list_result, detail_result = self._get_results()

        self.assertTrue(list_result['url'].endswith(self._job_path(self.other_job)))
        self.assertEqual(detail_result['id'], self.other_job.pk)

    def test_constrained_view_job(self):
        self._grant_view_job(constraints={'user': '$user'})

        list_result, detail_result = self._get_results()

        self.assertTrue(list_result['url'].endswith(self._job_path(self.own_job)))
        self.assertEqual(detail_result['id'], self.own_job.pk)

    def test_without_view_job(self):
        list_result, detail_result = self._get_results()

        self.assertIsNone(list_result)
        self.assertIsNone(detail_result)

    def test_serialize_without_request(self):
        # e.g. serialize_for_event(), which has no user to check permissions against
        data = ScriptSerializer(self.script, context={'request': None}).data

        self.assertIsNone(data['result'])

    @patch('extras.api.views.any_workers_for_queue', return_value=True)
    @patch('extras.jobs.ScriptJob.enqueue')
    def test_run_returns_enqueued_job(self, mock_enqueue, mock_workers):
        """
        Running a script returns the job just enqueued, even without view_job permission and when another
        user's job is newer. Polling the script thereafter reports no result without view_job permission.
        """
        self.add_permissions('extras.run_script')
        mock_enqueue.return_value = self._create_job(
            'Enqueued job', self.other_job.created - datetime.timedelta(minutes=1)
        )

        response = self.client.post(self.detail_url, {'data': {}, 'commit': True}, format='json', **self.header)

        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(response.data['result']['id'], mock_enqueue.return_value.pk)

        response = self.client.get(self.detail_url, **self.header)

        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertIsNone(response.data['result'])


class CreatedUpdatedFilterTestCase(APITestCase):

    @classmethod
    def setUpTestData(cls):
        site1 = Site.objects.create(name='Site 1', slug='site-1')
        location1 = Location.objects.create(site=site1, name='Location 1', slug='location-1')
        rackrole1 = RackRole.objects.create(name='Rack Role 1', slug='rack-role-1', color='ff0000')
        racks = (
            Rack(site=site1, location=location1, role=rackrole1, name='Rack 1', u_height=42),
            Rack(site=site1, location=location1, role=rackrole1, name='Rack 2', u_height=42)
        )
        Rack.objects.bulk_create(racks)

        # Change the created and last_updated of the second rack
        Rack.objects.filter(pk=racks[1].pk).update(
            last_updated=make_aware(datetime.datetime(2001, 2, 3, 1, 2, 3, 4)),
            created=make_aware(datetime.datetime(2001, 2, 3))
        )

    def test_get_rack_created(self):
        rack2 = Rack.objects.get(name='Rack 2')
        self.add_permissions('dcim.view_rack')
        url = reverse('dcim-api:rack-list')
        response = self.client.get('{}?created=2001-02-03'.format(url), **self.header)

        self.assertEqual(response.data['count'], 1)
        self.assertEqual(response.data['results'][0]['id'], rack2.pk)

    def test_get_rack_created_gte(self):
        rack1 = Rack.objects.get(name='Rack 1')
        self.add_permissions('dcim.view_rack')
        url = reverse('dcim-api:rack-list')
        response = self.client.get('{}?created__gte=2001-02-04'.format(url), **self.header)

        self.assertEqual(response.data['count'], 1)
        self.assertEqual(response.data['results'][0]['id'], rack1.pk)

    def test_get_rack_created_lte(self):
        rack2 = Rack.objects.get(name='Rack 2')
        self.add_permissions('dcim.view_rack')
        url = reverse('dcim-api:rack-list')
        response = self.client.get('{}?created__lte=2001-02-04'.format(url), **self.header)

        self.assertEqual(response.data['count'], 1)
        self.assertEqual(response.data['results'][0]['id'], rack2.pk)

    def test_get_rack_last_updated(self):
        rack2 = Rack.objects.get(name='Rack 2')
        self.add_permissions('dcim.view_rack')
        url = reverse('dcim-api:rack-list')
        response = self.client.get('{}?last_updated=2001-02-03%2001:02:03.000004'.format(url), **self.header)

        self.assertEqual(response.data['count'], 1)
        self.assertEqual(response.data['results'][0]['id'], rack2.pk)

    def test_get_rack_last_updated_gte(self):
        rack1 = Rack.objects.get(name='Rack 1')
        self.add_permissions('dcim.view_rack')
        url = reverse('dcim-api:rack-list')
        response = self.client.get('{}?last_updated__gte=2001-02-04%2001:02:03.000004'.format(url), **self.header)

        self.assertEqual(response.data['count'], 1)
        self.assertEqual(response.data['results'][0]['id'], rack1.pk)

    def test_get_rack_last_updated_lte(self):
        rack2 = Rack.objects.get(name='Rack 2')
        self.add_permissions('dcim.view_rack')
        url = reverse('dcim-api:rack-list')
        response = self.client.get('{}?last_updated__lte=2001-02-04%2001:02:03.000004'.format(url), **self.header)

        self.assertEqual(response.data['count'], 1)
        self.assertEqual(response.data['results'][0]['id'], rack2.pk)


class SubscriptionTestCase(APIViewTestCases.APIViewTestCase):
    model = Subscription
    brief_fields = ['display', 'id', 'object_id', 'object_type', 'url', 'user']
    graphql_filter = {
        'id': {'lookup': 'gt', 'value': '0'},
    }

    @classmethod
    def setUpTestData(cls):
        users = (
            User(username='User 1'),
            User(username='User 2'),
            User(username='User 3'),
            User(username='User 4'),
        )
        User.objects.bulk_create(users)
        sites = (
            Site(name='Site 1', slug='site-1'),
            Site(name='Site 2', slug='site-2'),
            Site(name='Site 3', slug='site-3'),
        )
        Site.objects.bulk_create(sites)

        subscriptions = (
            Subscription(
                object=sites[0],
                user=users[0],
            ),
            Subscription(
                object=sites[1],
                user=users[1],
            ),
            Subscription(
                object=sites[2],
                user=users[2],
            ),
        )
        Subscription.objects.bulk_create(subscriptions)

        cls.create_data = [
            {
                'object_type': 'dcim.site',
                'object_id': sites[0].pk,
                'user': users[3].pk,
            },
            {
                'object_type': 'dcim.site',
                'object_id': sites[1].pk,
                'user': users[3].pk,
            },
            {
                'object_type': 'dcim.site',
                'object_id': sites[2].pk,
                'user': users[3].pk,
            },
        ]

        cls.bulk_update_data = {
            'user': users[3].pk,
        }
        cls.bulk_update_invalid_data = {
            'object_type': 'dcim.notamodel',
        }

    @tag('regression')  # Ref: #23372
    def test_object_without_serializer(self):
        """A subscription to an object without a REST API serializer has a null object."""
        self.add_permissions('extras.view_subscription')
        dummy = DummyNetBoxModel.objects.create()
        subscription = Subscription(object=dummy, user=self.user)
        subscription.full_clean()
        subscription.save()

        response = self.client.get(reverse('extras-api:subscription-list'), **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        results = {item['id']: item for item in response.data['results']}
        self.assertIsNone(results.pop(subscription.pk)['object'])
        for item in results.values():
            self.assertEqual(item['object']['id'], item['object_id'])

        response = self.client.get(
            reverse('extras-api:subscription-detail', kwargs={'pk': subscription.pk}), **self.header
        )
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertIsNone(response.data['object'])
        self.assertEqual(response.data['object_type'], 'dummy_plugin.dummynetboxmodel')
        self.assertEqual(response.data['object_id'], dummy.pk)


class NotificationGroupTestCase(APIViewTestCases.APIViewTestCase):
    model = NotificationGroup
    brief_fields = ['description', 'display', 'id', 'name', 'url']
    create_data = [
        {
            'object_types': ['dcim.site'],
            'name': 'Custom Link 4',
            'enabled': True,
            'link_text': 'Link 4',
            'link_url': 'http://example.com/?4',
        },
        {
            'object_types': ['dcim.site'],
            'name': 'Custom Link 5',
            'enabled': True,
            'link_text': 'Link 5',
            'link_url': 'http://example.com/?5',
        },
        {
            'object_types': ['dcim.site'],
            'name': 'Custom Link 6',
            'enabled': False,
            'link_text': 'Link 6',
            'link_url': 'http://example.com/?6',
        },
    ]
    bulk_update_data = {
        'description': 'New description',
    }
    bulk_update_invalid_data = {
        'users': [99999],
    }

    @classmethod
    def setUpTestData(cls):
        users = (
            User(username='User 1'),
            User(username='User 2'),
            User(username='User 3'),
        )
        User.objects.bulk_create(users)
        groups = (
            Group(name='Group 1'),
            Group(name='Group 2'),
            Group(name='Group 3'),
        )
        Group.objects.bulk_create(groups)

        notification_groups = (
            NotificationGroup(name='Notification Group 1'),
            NotificationGroup(name='Notification Group 2'),
            NotificationGroup(name='Notification Group 3'),
        )
        NotificationGroup.objects.bulk_create(notification_groups)
        for i, notification_group in enumerate(notification_groups):
            notification_group.users.add(users[i])
            notification_group.groups.add(groups[i])

        cls.create_data = [
            {
                'name': 'Notification Group 4',
                'description': 'Foo',
                'users': [users[0].pk],
                'groups': [groups[0].pk],
            },
            {
                'name': 'Notification Group 5',
                'description': 'Bar',
                'users': [users[1].pk],
                'groups': [groups[1].pk],
            },
            {
                'name': 'Notification Group 6',
                'description': 'Baz',
                'users': [users[2].pk],
                'groups': [groups[2].pk],
            },
        ]


class NotificationTestCase(APIViewTestCases.APIViewTestCase):
    model = Notification
    brief_fields = ['display', 'event_type', 'id', 'object_id', 'object_type', 'read', 'url', 'user']
    bulk_update_data = {
        'read': now(),
    }
    bulk_update_invalid_data = {
        'event_type': 'not-a-valid-event-type',
    }
    graphql_filter = {
        'event_type': {'lookup': 'exact', 'value': OBJECT_CREATED},
    }

    @classmethod
    def setUpTestData(cls):
        users = (
            User(username='User 1'),
            User(username='User 2'),
            User(username='User 3'),
            User(username='User 4'),
        )
        User.objects.bulk_create(users)
        sites = (
            Site(name='Site 1', slug='site-1'),
            Site(name='Site 2', slug='site-2'),
            Site(name='Site 3', slug='site-3'),
        )
        Site.objects.bulk_create(sites)

        notifications = (
            Notification(
                object=sites[0],
                event_type=OBJECT_CREATED,
                user=users[0],
            ),
            Notification(
                object=sites[1],
                event_type=OBJECT_UPDATED,
                user=users[1],
            ),
            Notification(
                object=sites[2],
                event_type=OBJECT_DELETED,
                user=users[2],
            ),
        )
        Notification.objects.bulk_create(notifications)

        cls.create_data = [
            {
                'object_type': 'dcim.site',
                'object_id': sites[0].pk,
                'user': users[3].pk,
                'event_type': OBJECT_CREATED,
            },
            {
                'object_type': 'dcim.site',
                'object_id': sites[1].pk,
                'user': users[3].pk,
                'event_type': OBJECT_UPDATED,
            },
            {
                'object_type': 'dcim.site',
                'object_id': sites[2].pk,
                'user': users[3].pk,
                'event_type': OBJECT_DELETED,
            },
        ]

    @tag('regression')  # Ref: #23372
    def test_object_without_serializer(self):
        """A notification about an object without a REST API serializer has a null object."""
        self.add_permissions('extras.view_notification')
        dummy = DummyNetBoxModel.objects.create()
        notification = Notification(object=dummy, object_repr=str(dummy), event_type=OBJECT_CREATED, user=self.user)
        notification.full_clean()
        notification.save()

        response = self.client.get(reverse('extras-api:notification-list'), **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        results = {item['id']: item for item in response.data['results']}
        self.assertIsNone(results.pop(notification.pk)['object'])
        for item in results.values():
            self.assertEqual(item['object']['id'], item['object_id'])

        response = self.client.get(
            reverse('extras-api:notification-detail', kwargs={'pk': notification.pk}), **self.header
        )
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertIsNone(response.data['object'])
        self.assertEqual(response.data['object_type'], 'dummy_plugin.dummynetboxmodel')
        self.assertEqual(response.data['object_id'], dummy.pk)


class _InMemoryScriptStorage:
    """Stateful stand-in for the scripts storage backend; mirrors its allow_overwrite option."""

    def __init__(self, allow_overwrite=True):
        self.files = {}
        self.allow_overwrite = allow_overwrite

    def save(self, name, content):
        if not self.allow_overwrite and name in self.files:
            name = f'{name}.1'
        content.seek(0)
        self.files[name] = content.read()
        return name

    def open(self, name, mode='rb'):
        if name not in self.files:
            raise FileNotFoundError(name)
        return io.BytesIO(self.files[name])

    def delete(self, name):
        self.files.pop(name, None)

    def exists(self, name):
        return name in self.files


class ScriptModuleTestCase(APITestCase):
    """
    Tests for the POST /api/extras/scripts/upload/ endpoint.

    ScriptModule is a proxy of core.ManagedFile (a different app) so the standard
    APIViewTestCases mixins cannot be used directly. All tests use add_permissions()
    with explicit Django model-level permissions.
    """

    def setUp(self):
        super().setUp()
        self.url = reverse('extras-api:scriptmodule-list')  # /api/extras/scripts/upload/

    @contextmanager
    def _patched_script_storage(self, fake_storage):
        """Patch both storage entry points (serializer writes, module imports) to the given fake."""
        with (
            patch('extras.api.serializers_.scripts.storages') as serializer_storages,
            patch('extras.models.mixins.storages') as module_storages,
        ):
            serializer_storages.create_storage.return_value = fake_storage
            serializer_storages.backends = {'scripts': {}}
            module_storages.__getitem__.return_value = fake_storage
            yield

    def test_upload_script_module_without_permission(self):
        script_content = b"from extras.scripts import Script\nclass TestScript(Script):\n    pass\n"
        upload_file = SimpleUploadedFile('test_upload.py', script_content, content_type='text/plain')
        response = self.client.post(
            self.url,
            {'file': upload_file},
            format='multipart',
            **self.header,
        )
        self.assertHttpStatus(response, status.HTTP_403_FORBIDDEN)

    @tag('regression')  # Ref: #23828
    def test_upload_script_module_with_partial_permissions(self):
        """Reject uploads when either required add permission is missing."""
        script_content = b"from extras.scripts import Script\nclass TestScript(Script):\n    pass\n"
        for permission in ('extras.add_scriptmodule', 'core.add_managedfile'):
            with self.cleanupSubTest(permission=permission):
                self.add_permissions(permission)
                fake_storage = _InMemoryScriptStorage()
                with (
                    self._patched_script_storage(fake_storage),
                    patch('extras.api.serializers_.scripts.validate_script_content') as validate_script_content,
                ):
                    response = self.client.post(
                        self.url,
                        {'file': SimpleUploadedFile('zz_partial.py', script_content, content_type='text/plain')},
                        format='multipart',
                        **self.header,
                    )
                self.assertHttpStatus(response, status.HTTP_403_FORBIDDEN)
                validate_script_content.assert_not_called()
                self.assertEqual(fake_storage.files, {})

    def test_upload_script_module_with_read_only_token(self):
        """A read-only token cannot upload a script module."""
        self.add_permissions('extras.add_scriptmodule', 'core.add_managedfile')
        self.token.write_enabled = False
        self.token.save()
        script_content = b"from extras.scripts import Script\nclass TestScript(Script):\n    pass\n"
        fake_storage = _InMemoryScriptStorage()

        with self._patched_script_storage(fake_storage):
            response = self.client.post(
                self.url,
                {'file': SimpleUploadedFile('zz_read_only.py', script_content, content_type='text/plain')},
                format='multipart',
                **self.header,
            )

        self.assertHttpStatus(response, status.HTTP_403_FORBIDDEN)
        self.assertEqual(fake_storage.files, {})

    def test_upload_script_module(self):
        # ScriptModule is a proxy of core.ManagedFile; both permissions required.
        self.add_permissions('extras.add_scriptmodule', 'core.add_managedfile')
        script_content = b"from extras.scripts import Script\nclass TestScript(Script):\n    pass\n"
        upload_file = SimpleUploadedFile('test_upload.py', script_content, content_type='text/plain')
        mock_storage = MagicMock()
        mock_storage.save.return_value = 'test_upload.py'

        # The upload serializer writes the file via storages.create_storage(...).save(),
        # but ScriptModule.sync_classes() later imports it via storages["scripts"].open().
        # Provide both behaviors so the uploaded module can actually be loaded during the test.
        mock_storage.open.side_effect = lambda *args, **kwargs: io.BytesIO(script_content)

        with (
            patch('extras.api.serializers_.scripts.storages') as mock_serializer_storages,
            patch('extras.models.mixins.storages') as mock_module_storages,
        ):
            mock_serializer_storages.create_storage.return_value = mock_storage
            mock_serializer_storages.backends = {'scripts': {}}
            mock_module_storages.__getitem__.return_value = mock_storage

            response = self.client.post(
                self.url,
                {'file': upload_file},
                format='multipart',
                **self.header,
            )
        self.assertHttpStatus(response, status.HTTP_201_CREATED)
        self.assertEqual(response.data['file_path'], 'test_upload.py')
        mock_storage.save.assert_called_once()
        self.assertTrue(ScriptModule.objects.filter(file_path='test_upload.py').exists())
        self.assertTrue(Script.objects.filter(module__file_path='test_upload.py', name='TestScript').exists())

    def test_upload_faulty_script_module(self):
        """Uploading a script with an import error should return 400 and not create a DB record."""
        self.add_permissions('extras.add_scriptmodule', 'core.add_managedfile')
        # 'extras.script' is invalid; the correct module is 'extras.scripts'
        script_content = b"from extras.script import Script\nclass TestScript(Script):\n    pass\n"
        upload_file = SimpleUploadedFile('test_faulty.py', script_content, content_type='text/plain')
        response = self.client.post(
            self.url,
            {'file': upload_file},
            format='multipart',
            **self.header,
        )
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(ScriptModule.objects.filter(file_path='test_faulty.py').exists())

    def test_upload_duplicate_script_module_preserves_existing_file(self):
        """A duplicate-filename upload returns 400 and leaves the existing file unchanged."""
        self.add_permissions('extras.add_scriptmodule', 'core.add_managedfile')
        original_content = (
            b"from extras.scripts import Script\n\n\n"
            b"class ProbeScript(Script):\n    def run(self, data, commit):\n        return 'v1'\n"
        )
        updated_content = original_content.replace(b"'v1'", b"'v2'")

        fake_storage = _InMemoryScriptStorage()

        with (
            patch('extras.api.serializers_.scripts.storages') as mock_serializer_storages,
            patch('extras.models.mixins.storages') as mock_module_storages,
        ):
            mock_serializer_storages.create_storage.return_value = fake_storage
            mock_serializer_storages.backends = {'scripts': {}}
            mock_module_storages.__getitem__.return_value = fake_storage

            # First upload succeeds and writes the file
            response = self.client.post(
                self.url,
                {'file': SimpleUploadedFile('zz_probe.py', original_content, content_type='text/plain')},
                format='multipart',
                **self.header,
            )
            self.assertHttpStatus(response, status.HTTP_201_CREATED)
            self.assertEqual(fake_storage.files['zz_probe.py'], original_content)

            # Re-uploading the same filename with different content must be rejected
            response = self.client.post(
                self.url,
                {'file': SimpleUploadedFile('zz_probe.py', updated_content, content_type='text/plain')},
                format='multipart',
                **self.header,
            )
            self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
            self.assertIn('already exists', str(response.data))

            # Existing file must survive intact: neither deleted nor overwritten with v2
            self.assertTrue(fake_storage.exists('zz_probe.py'))
            self.assertEqual(fake_storage.files['zz_probe.py'], original_content)

        # Exactly one ScriptModule remains, still pointing at the original file
        self.assertEqual(ScriptModule.objects.filter(file_path='zz_probe.py').count(), 1)

    def test_upload_script_module_without_file_fails(self):
        self.add_permissions('extras.add_scriptmodule', 'core.add_managedfile')
        response = self.client.post(self.url, {}, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)

    def test_update_script_module(self):
        """A PATCH with a new file replaces the stored content and re-syncs the module's scripts."""
        self.add_permissions(
            'extras.add_scriptmodule', 'core.add_managedfile',
            'extras.change_scriptmodule', 'core.change_managedfile',
        )
        original_content = (
            b"from extras.scripts import Script\n\n\n"
            b"class ProbeScript(Script):\n    def run(self, data, commit):\n        return 'v1'\n"
        )
        updated_content = (
            b"from extras.scripts import Script\n\n\n"
            b"class ProbeScriptV2(Script):\n    def run(self, data, commit):\n        return 'v2'\n"
        )
        fake_storage = _InMemoryScriptStorage()

        with self._patched_script_storage(fake_storage):
            response = self.client.post(
                self.url,
                {'file': SimpleUploadedFile('zz_update.py', original_content, content_type='text/plain')},
                format='multipart',
                **self.header,
            )
            self.assertHttpStatus(response, status.HTTP_201_CREATED)
            module_id = response.data['id']
            detail_url = reverse('extras-api:scriptmodule-detail', kwargs={'pk': module_id})

            response = self.client.patch(
                detail_url,
                {'file': SimpleUploadedFile('zz_update.py', updated_content, content_type='text/plain')},
                format='multipart',
                **self.header,
            )
            self.assertHttpStatus(response, status.HTTP_200_OK)

        self.assertEqual(response.data['id'], module_id)
        self.assertEqual(response.data['file_path'], 'zz_update.py')
        self.assertIsNotNone(response.data['last_updated'])
        self.assertEqual(fake_storage.files['zz_update.py'], updated_content)
        # Script classes are re-synced from the new content
        self.assertFalse(Script.objects.filter(module_id=module_id, name='ProbeScript').exists())
        self.assertTrue(Script.objects.filter(module_id=module_id, name='ProbeScriptV2').exists())
        self.assertEqual(ScriptModule.objects.filter(file_path='zz_update.py').count(), 1)

    def test_update_script_module_without_file_fails(self):
        """A PATCH without a file upload is rejected and leaves the stored content unchanged."""
        self.add_permissions(
            'extras.add_scriptmodule', 'core.add_managedfile',
            'extras.change_scriptmodule', 'core.change_managedfile',
        )
        script_content = b"from extras.scripts import Script\nclass TestScript(Script):\n    pass\n"
        fake_storage = _InMemoryScriptStorage()

        with self._patched_script_storage(fake_storage):
            response = self.client.post(
                self.url,
                {'file': SimpleUploadedFile('zz_nofile.py', script_content, content_type='text/plain')},
                format='multipart',
                **self.header,
            )
            self.assertHttpStatus(response, status.HTTP_201_CREATED)
            detail_url = reverse('extras-api:scriptmodule-detail', kwargs={'pk': response.data['id']})

            response = self.client.patch(detail_url, {}, format='json', **self.header)

        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertIn('file', response.data)
        self.assertEqual(fake_storage.files['zz_nofile.py'], script_content)

    def test_update_script_module_without_permission(self):
        """A PATCH without change permissions returns 403 and leaves the stored content unchanged."""
        self.add_permissions('extras.add_scriptmodule', 'core.add_managedfile')
        script_content = b"from extras.scripts import Script\nclass TestScript(Script):\n    pass\n"
        fake_storage = _InMemoryScriptStorage()

        with self._patched_script_storage(fake_storage):
            response = self.client.post(
                self.url,
                {'file': SimpleUploadedFile('zz_forbidden.py', script_content, content_type='text/plain')},
                format='multipart',
                **self.header,
            )
            self.assertHttpStatus(response, status.HTTP_201_CREATED)
            detail_url = reverse('extras-api:scriptmodule-detail', kwargs={'pk': response.data['id']})

            response = self.client.patch(
                detail_url,
                {'file': SimpleUploadedFile('zz_forbidden.py', script_content, content_type='text/plain')},
                format='multipart',
                **self.header,
            )

        self.assertHttpStatus(response, status.HTTP_403_FORBIDDEN)
        self.assertEqual(fake_storage.files['zz_forbidden.py'], script_content)

    @tag('regression')  # Ref: #23828
    def test_update_script_module_with_partial_permissions(self):
        """Reject updates when either required change permission is missing."""
        original_content = b"from extras.scripts import Script\nclass TestScript(Script):\n    pass\n"
        updated_content = b"from extras.scripts import Script\nclass UpdatedScript(Script):\n    pass\n"
        with patch.object(ScriptModule, 'sync_classes'):
            module = ScriptModule.objects.create(
                file_root=ManagedFileRootPathChoices.SCRIPTS,
                file_path='zz_partial.py',
            )
        detail_url = reverse('extras-api:scriptmodule-detail', kwargs={'pk': module.pk})
        for method in ('put', 'patch'):
            for permission in ('extras.change_scriptmodule', 'core.change_managedfile'):
                with self.cleanupSubTest(method=method, permission=permission):
                    self.add_permissions(permission)
                    fake_storage = _InMemoryScriptStorage()
                    fake_storage.files['zz_partial.py'] = original_content
                    with (
                        self._patched_script_storage(fake_storage),
                        patch('extras.api.serializers_.scripts.validate_script_content') as validate_script_content,
                    ):
                        response = getattr(self.client, method)(
                            detail_url,
                            {'file': SimpleUploadedFile('zz_partial.py', updated_content, content_type='text/plain')},
                            format='multipart',
                            **self.header,
                        )
                    self.assertHttpStatus(response, status.HTTP_403_FORBIDDEN)
                    validate_script_content.assert_not_called()
                    self.assertEqual(fake_storage.files, {'zz_partial.py': original_content})

    def test_update_script_module_by_file_name(self):
        """A module can be updated by addressing it with its file name instead of its numeric ID."""
        self.add_permissions(
            'extras.add_scriptmodule', 'core.add_managedfile',
            'extras.change_scriptmodule', 'core.change_managedfile',
        )
        original_content = (
            b"from extras.scripts import Script\n\n\n"
            b"class ProbeScript(Script):\n    def run(self, data, commit):\n        return 'v1'\n"
        )
        updated_content = original_content.replace(b"'v1'", b"'v2'")
        fake_storage = _InMemoryScriptStorage()

        with self._patched_script_storage(fake_storage):
            response = self.client.post(
                self.url,
                {'file': SimpleUploadedFile('zz_by_name.py', original_content, content_type='text/plain')},
                format='multipart',
                **self.header,
            )
            self.assertHttpStatus(response, status.HTTP_201_CREATED)
            module_id = response.data['id']
            detail_url = reverse('extras-api:scriptmodule-detail', kwargs={'pk': 'zz_by_name.py'})

            response = self.client.put(
                detail_url,
                {'file': SimpleUploadedFile('zz_by_name.py', updated_content, content_type='text/plain')},
                format='multipart',
                **self.header,
            )
            self.assertHttpStatus(response, status.HTTP_200_OK)

        self.assertEqual(response.data['id'], module_id)
        self.assertEqual(fake_storage.files['zz_by_name.py'], updated_content)

    def test_update_script_module_rejects_mismatched_file_name(self):
        """An update whose uploaded file name differs from the module's file path is rejected."""
        self.add_permissions(
            'extras.add_scriptmodule', 'core.add_managedfile',
            'extras.change_scriptmodule', 'core.change_managedfile',
        )
        original_content = (
            b"from extras.scripts import Script\n\n\n"
            b"class ProbeScript(Script):\n    def run(self, data, commit):\n        return 'v1'\n"
        )
        fake_storage = _InMemoryScriptStorage()

        with self._patched_script_storage(fake_storage):
            response = self.client.post(
                self.url,
                {'file': SimpleUploadedFile('zz_mismatch.py', original_content, content_type='text/plain')},
                format='multipart',
                **self.header,
            )
            self.assertHttpStatus(response, status.HTTP_201_CREATED)
            detail_url = reverse('extras-api:scriptmodule-detail', kwargs={'pk': response.data['id']})

            response = self.client.patch(
                detail_url,
                {'file': SimpleUploadedFile('zz_other.py', original_content, content_type='text/plain')},
                format='multipart',
                **self.header,
            )

        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(fake_storage.files['zz_mismatch.py'], original_content)
        self.assertNotIn('zz_other.py', fake_storage.files)

    def test_update_script_module_storage_name_mismatch_fails(self):
        """If the storage backend saves under an alternate name, the update is rejected and rolled back."""
        self.add_permissions(
            'extras.add_scriptmodule', 'core.add_managedfile',
            'extras.change_scriptmodule', 'core.change_managedfile',
        )
        original_content = (
            b"from extras.scripts import Script\n\n\n"
            b"class ProbeScript(Script):\n    def run(self, data, commit):\n        return 'v1'\n"
        )
        updated_content = original_content.replace(b"'v1'", b"'v2'")
        fake_storage = _InMemoryScriptStorage(allow_overwrite=False)

        with self._patched_script_storage(fake_storage):
            response = self.client.post(
                self.url,
                {'file': SimpleUploadedFile('zz_suffix.py', original_content, content_type='text/plain')},
                format='multipart',
                **self.header,
            )
            self.assertHttpStatus(response, status.HTTP_201_CREATED)
            module = ScriptModule.objects.get(file_path='zz_suffix.py')
            detail_url = reverse('extras-api:scriptmodule-detail', kwargs={'pk': module.pk})

            response = self.client.patch(
                detail_url,
                {'file': SimpleUploadedFile('zz_suffix.py', updated_content, content_type='text/plain')},
                format='multipart',
                **self.header,
            )

        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        # Original file intact, alternate-name orphan removed
        self.assertEqual(fake_storage.files['zz_suffix.py'], original_content)
        self.assertNotIn('zz_suffix.py.1', fake_storage.files)
        module.refresh_from_db()
        self.assertEqual(module.file_path, 'zz_suffix.py')

    def test_update_faulty_script_module_preserves_existing_module(self):
        """An update with invalid script content is rejected before storage or Script rows change."""
        self.add_permissions(
            'extras.add_scriptmodule', 'core.add_managedfile',
            'extras.change_scriptmodule', 'core.change_managedfile',
        )
        original_content = (
            b"from extras.scripts import Script\n\n\n"
            b"class ProbeScript(Script):\n    def run(self, data, commit):\n        return 'v1'\n"
        )
        # 'extras.script' is invalid; the correct module is 'extras.scripts'
        faulty_content = b"from extras.script import Script\nclass TestScript(Script):\n    pass\n"
        fake_storage = _InMemoryScriptStorage()

        with self._patched_script_storage(fake_storage):
            response = self.client.post(
                self.url,
                {'file': SimpleUploadedFile('zz_faulty_update.py', original_content, content_type='text/plain')},
                format='multipart',
                **self.header,
            )
            self.assertHttpStatus(response, status.HTTP_201_CREATED)
            module_id = response.data['id']
            detail_url = reverse('extras-api:scriptmodule-detail', kwargs={'pk': module_id})

            response = self.client.patch(
                detail_url,
                {'file': SimpleUploadedFile('zz_faulty_update.py', faulty_content, content_type='text/plain')},
                format='multipart',
                **self.header,
            )

        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(fake_storage.files['zz_faulty_update.py'], original_content)
        self.assertTrue(Script.objects.filter(module_id=module_id, name='ProbeScript').exists())

    def test_update_script_module_not_found(self):
        """An update addressing a nonexistent module returns 404 for both lookup styles."""
        self.add_permissions('extras.change_scriptmodule', 'core.change_managedfile')
        for lookup in ('999999', 'zz_missing.py', '½'):
            detail_url = reverse('extras-api:scriptmodule-detail', kwargs={'pk': lookup})
            response = self.client.patch(detail_url, {}, format='json', **self.header)
            self.assertHttpStatus(response, status.HTTP_404_NOT_FOUND)

    def test_update_script_module_via_put_without_file_fails(self):
        """A PUT without a file upload is rejected by the field-level required check."""
        self.add_permissions(
            'extras.add_scriptmodule', 'core.add_managedfile',
            'extras.change_scriptmodule', 'core.change_managedfile',
        )
        script_content = b"from extras.scripts import Script\nclass TestScript(Script):\n    pass\n"
        fake_storage = _InMemoryScriptStorage()

        with self._patched_script_storage(fake_storage):
            response = self.client.post(
                self.url,
                {'file': SimpleUploadedFile('zz_put_nofile.py', script_content, content_type='text/plain')},
                format='multipart',
                **self.header,
            )
            self.assertHttpStatus(response, status.HTTP_201_CREATED)
            detail_url = reverse('extras-api:scriptmodule-detail', kwargs={'pk': response.data['id']})

            response = self.client.put(detail_url, {}, format='json', **self.header)

        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertIn('file', response.data)
        self.assertEqual(fake_storage.files['zz_put_nofile.py'], script_content)

    def test_update_script_module_rolls_back_scripts_on_save_failure(self):
        """A failed Script sync during an update rolls back all Script row changes."""
        self.add_permissions(
            'extras.add_scriptmodule', 'core.add_managedfile',
            'extras.change_scriptmodule', 'core.change_managedfile',
        )
        original_content = (
            b"from extras.scripts import Script\n\n\n"
            b"class ProbeScript(Script):\n    def run(self, data, commit):\n        return 'v1'\n"
        )
        updated_content = (
            b"from extras.scripts import Script\n\n\n"
            b"class ProbeScriptV2(Script):\n    def run(self, data, commit):\n        return 'v2'\n"
        )
        fake_storage = _InMemoryScriptStorage()

        with self._patched_script_storage(fake_storage):
            response = self.client.post(
                self.url,
                {'file': SimpleUploadedFile('zz_rollback.py', original_content, content_type='text/plain')},
                format='multipart',
                **self.header,
            )
            self.assertHttpStatus(response, status.HTTP_201_CREATED)
            module_id = response.data['id']
            detail_url = reverse('extras-api:scriptmodule-detail', kwargs={'pk': module_id})

            # Fail the sync mid-way: the old Script row is already deleted when create() raises
            with patch(
                'extras.models.scripts.Script.objects.create',
                side_effect=IntegrityError('Simulated database error'),
            ):
                with self.assertRaises(IntegrityError):
                    self.client.patch(
                        detail_url,
                        {'file': SimpleUploadedFile('zz_rollback.py', updated_content, content_type='text/plain')},
                        format='multipart',
                        **self.header,
                    )

        # DB is all-or-nothing; storage keeps the new content and a retried update re-syncs the rows
        self.assertTrue(Script.objects.filter(module_id=module_id, name='ProbeScript').exists())
        self.assertFalse(Script.objects.filter(module_id=module_id, name='ProbeScriptV2').exists())
        self.assertEqual(fake_storage.files['zz_rollback.py'], updated_content)

    def test_update_script_module_with_missing_stored_file(self):
        """An update succeeds when the stored file is missing, re-creating it from the upload."""
        self.add_permissions(
            'extras.add_scriptmodule', 'core.add_managedfile',
            'extras.change_scriptmodule', 'core.change_managedfile',
        )
        original_content = (
            b"from extras.scripts import Script\n\n\n"
            b"class ProbeScript(Script):\n    def run(self, data, commit):\n        return 'v1'\n"
        )
        updated_content = original_content.replace(b"'v1'", b"'v2'")
        fake_storage = _InMemoryScriptStorage()

        with self._patched_script_storage(fake_storage):
            response = self.client.post(
                self.url,
                {'file': SimpleUploadedFile('zz_lost_file.py', original_content, content_type='text/plain')},
                format='multipart',
                **self.header,
            )
            self.assertHttpStatus(response, status.HTTP_201_CREATED)
            detail_url = reverse('extras-api:scriptmodule-detail', kwargs={'pk': response.data['id']})

            # Simulate a file removed from storage outside NetBox
            del fake_storage.files['zz_lost_file.py']

            response = self.client.patch(
                detail_url,
                {'file': SimpleUploadedFile('zz_lost_file.py', updated_content, content_type='text/plain')},
                format='multipart',
                **self.header,
            )

        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(fake_storage.files['zz_lost_file.py'], updated_content)


@override_settings(SCRIPTS_ENABLED=False)
class ScriptsDisabledAPITestCase(APITestCase):

    @classmethod
    def setUpTestData(cls):
        cls.module = ScriptModule.objects.create(
            file_root=ManagedFileRootPathChoices.SCRIPTS,
            file_path='test_script.py',
        )
        cls.script = Script.objects.create(module=cls.module, name='TestScript', is_executable=True)

    def setUp(self):
        super().setUp()
        self.add_permissions(
            'core.add_managedfile', 'core.change_managedfile', 'extras.add_scriptmodule', 'extras.change_scriptmodule',
            'extras.run_script', 'extras.view_script',
        )

    def test_script_endpoints_return_404(self):
        for url in (
            reverse('extras-api:script-list'),
            reverse('extras-api:script-detail', kwargs={'pk': self.script.pk}),
            reverse('extras-api:script-detail', kwargs={'pk': 'test_script.TestScript'}),
        ):
            with self.subTest(url=url):
                response = self.client.get(url, **self.header)
                self.assertHttpStatus(response, status.HTTP_404_NOT_FOUND)
                self.assertEqual(response.data['detail'], 'Custom scripts are disabled.')

    def test_run_script_returns_404(self):
        url = reverse('extras-api:script-detail', kwargs={'pk': self.script.pk})
        with patch('extras.api.views.ScriptJob.enqueue') as enqueue:
            response = self.client.post(url, {'data': {}, 'commit': True}, format='json', **self.header)

        self.assertHttpStatus(response, status.HTTP_404_NOT_FOUND)
        enqueue.assert_not_called()

    def test_upload_script_module_returns_404(self):
        upload = SimpleUploadedFile(
            'new_script.py', b"from extras.scripts import Script\nclass NewScript(Script):\n    pass\n"
        )
        with patch('extras.api.serializers_.scripts.storages') as storages:
            response = self.client.post(
                reverse('extras-api:scriptmodule-list'), {'file': upload}, format='multipart', **self.header
            )

        self.assertHttpStatus(response, status.HTTP_404_NOT_FOUND)
        storages.create_storage.assert_not_called()
        self.assertFalse(ScriptModule.objects.filter(file_path='new_script.py').exists())

    def test_create_event_rule_with_script_action_fails(self):
        self.add_permissions('extras.add_eventrule')
        data = {
            'name': 'Script Rule',
            'object_types': ['dcim.site'],
            'event_types': [OBJECT_CREATED],
            'action_type': EventRuleActionChoices.SCRIPT,
            'action_object_type': 'extras.script',
            'action_object_id': self.script.pk,
        }
        # The script action is registered at startup, so unregister it as if scripts were disabled then
        with patch.dict(registry['event_rule_actions']):
            del registry['event_rule_actions'][EventRuleActionChoices.SCRIPT]
            response = self.client.post(reverse('extras-api:eventrule-list'), data, format='json', **self.header)

        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertIn('action_type', response.data)
        self.assertFalse(EventRule.objects.filter(name='Script Rule').exists())
