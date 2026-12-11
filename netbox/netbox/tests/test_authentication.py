import datetime
import hashlib
import re
import sys
from types import ModuleType
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

from django.conf import settings
from django.contrib.messages.storage.fallback import FallbackStorage
from django.http import HttpResponse
from django.test import Client, RequestFactory, SimpleTestCase, tag
from django.test import TestCase as DjangoTestCase
from django.test.utils import override_settings
from django.urls import reverse
from django.utils.timezone import now
from rest_framework.test import APIClient
from social_core.backends.base import BaseAuth
from social_core.exceptions import AuthResponseError
from social_django.models import UserSocialAuth

from account.views import LoginView
from core.choices import ManagedFileRootPathChoices
from core.models import DataFile, DataSource, ManagedFile, ObjectType
from dcim.models import Rack, Site
from extras.models import ConfigTemplate, ExportTemplate, ScriptModule
from netbox.api.viewsets import NetBoxModelViewSet
from netbox.authentication import LDAPBackend
from netbox.authentication.misc import _mirror_groups
from netbox.middleware import SocialAuthExceptionMiddleware
from users.constants import TOKEN_PREFIX
from users.models import Group, ObjectPermission, Token, User
from utilities.testing import TestCase
from utilities.testing.api import APITestCase


class TokenAuthenticationTestCase(APITestCase):

    @override_settings(LOGIN_REQUIRED=True, EXEMPT_VIEW_PERMISSIONS=['*'])
    def test_no_token(self):
        # Request without a token should return a 403
        response = self.client.get(reverse('dcim-api:site-list'))
        self.assertEqual(response.status_code, 403)

    @override_settings(LOGIN_REQUIRED=True, EXEMPT_VIEW_PERMISSIONS=['*'])
    def test_v1_token_valid(self):
        # Create a v1 token
        token = Token.objects.create(version=1, user=self.user)

        # Valid token should return a 200
        header = f'Token {token.token}'
        response = self.client.get(reverse('dcim-api:site-list'), HTTP_AUTHORIZATION=header)
        self.assertEqual(response.status_code, 200, response.data)

        # Check that the token's last_used time has been updated
        token.refresh_from_db()
        self.assertIsNotNone(token.last_used)

    @override_settings(LOGIN_REQUIRED=True, EXEMPT_VIEW_PERMISSIONS=['*'])
    def test_v1_token_invalid(self):
        # Invalid token should return a 403
        header = 'Token XXXXXXXXXX'
        response = self.client.get(reverse('dcim-api:site-list'), HTTP_AUTHORIZATION=header)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data['detail'], "Invalid v1 token")

    @override_settings(LOGIN_REQUIRED=True, EXEMPT_VIEW_PERMISSIONS=['*'])
    def test_v2_token_valid(self):
        # Create a v2 token
        token = Token.objects.create(version=2, user=self.user)

        # Valid token should return a 200
        header = f'Bearer {TOKEN_PREFIX}{token.key}.{token.token}'
        response = self.client.get(reverse('dcim-api:site-list'), HTTP_AUTHORIZATION=header)
        self.assertEqual(response.status_code, 200, response.data)

        # Check that the token's last_used time has been updated
        token.refresh_from_db()
        self.assertIsNotNone(token.last_used)

    @override_settings(LOGIN_REQUIRED=True, EXEMPT_VIEW_PERMISSIONS=['*'])
    def test_v2_token_invalid(self):
        # Invalid token should return a 403
        header = f'Bearer {TOKEN_PREFIX}XXXXXX.XXXXXXXXXX'
        response = self.client.get(reverse('dcim-api:site-list'), HTTP_AUTHORIZATION=header)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data['detail'], "Invalid v2 token")

    @override_settings(LOGIN_REQUIRED=True, EXEMPT_VIEW_PERMISSIONS=['*'])
    def test_token_enabled(self):
        url = reverse('dcim-api:site-list')

        # Create v1 & v2 tokens
        token1 = Token.objects.create(version=1, user=self.user, enabled=True)
        token2 = Token.objects.create(version=2, user=self.user, enabled=True)

        # Request with an enabled token should succeed
        response = self.client.get(url, HTTP_AUTHORIZATION=f'Token {token1.token}')
        self.assertEqual(response.status_code, 200)
        response = self.client.get(url, HTTP_AUTHORIZATION=f'Bearer {TOKEN_PREFIX}{token2.key}.{token2.token}')
        self.assertEqual(response.status_code, 200)

        # Request with a disabled token should fail
        token1.enabled = False
        token1.save()
        token2.enabled = False
        token2.save()
        response = self.client.get(url, HTTP_AUTHORIZATION=f'Token {token1.token}')
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data['detail'], 'Token disabled')
        response = self.client.get(url, HTTP_AUTHORIZATION=f'Bearer {TOKEN_PREFIX}{token2.key}.{token2.token}')
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data['detail'], 'Token disabled')

    @override_settings(LOGIN_REQUIRED=True, EXEMPT_VIEW_PERMISSIONS=['*'])
    def test_token_expiration(self):
        url = reverse('dcim-api:site-list')

        # Create v1 & v2 tokens
        future = datetime.datetime(2100, 1, 1, tzinfo=datetime.UTC)
        token1 = Token.objects.create(version=1, user=self.user, expires=future)
        token2 = Token.objects.create(version=2, user=self.user, expires=future)

        # Request with a non-expired token should succeed
        response = self.client.get(url, HTTP_AUTHORIZATION=f'Token {token1.token}')
        self.assertEqual(response.status_code, 200)
        response = self.client.get(url, HTTP_AUTHORIZATION=f'Bearer {TOKEN_PREFIX}{token2.key}.{token2.token}')
        self.assertEqual(response.status_code, 200)

        # Request with an expired token should fail
        past = datetime.datetime(2020, 1, 1, tzinfo=datetime.UTC)
        token1.expires = past
        token1.save()
        token2.expires = past
        token2.save()
        response = self.client.get(url, HTTP_AUTHORIZATION=f'Token {token1.key}')
        self.assertEqual(response.status_code, 403)
        response = self.client.get(url, HTTP_AUTHORIZATION=f'Bearer {TOKEN_PREFIX}{token2.key}')
        self.assertEqual(response.status_code, 403)

    @override_settings(LOGIN_REQUIRED=True, EXEMPT_VIEW_PERMISSIONS=['*'])
    def test_token_write_enabled(self):
        url = reverse('dcim-api:site-list')
        data = [
            {
                'name': 'Site 1',
                'slug': 'site-1',
            },
            {
                'name': 'Site 2',
                'slug': 'site-2',
            },
        ]
        self.add_permissions('dcim.view_site', 'dcim.add_site')

        # Create v1 & v2 tokens
        token1 = Token.objects.create(version=1, user=self.user, write_enabled=False)
        token2 = Token.objects.create(version=2, user=self.user, write_enabled=False)

        token1_header = f'Token {token1.token}'
        token2_header = f'Bearer {TOKEN_PREFIX}{token2.key}.{token2.token}'

        # GET request with a write-disabled token should succeed
        response = self.client.get(url, HTTP_AUTHORIZATION=token1_header)
        self.assertEqual(response.status_code, 200)
        response = self.client.get(url, HTTP_AUTHORIZATION=token2_header)
        self.assertEqual(response.status_code, 200)

        # POST request with a write-disabled token should fail
        response = self.client.post(url, data[0], format='json', HTTP_AUTHORIZATION=token1_header)
        self.assertEqual(response.status_code, 403)
        response = self.client.post(url, data[1], format='json', HTTP_AUTHORIZATION=token2_header)
        self.assertEqual(response.status_code, 403)

        # POST request with a write-enabled token should succeed
        token1.write_enabled = True
        token1.save()
        token2.write_enabled = True
        token2.save()
        response = self.client.post(url, data[0], format='json', HTTP_AUTHORIZATION=token1_header)
        self.assertEqual(response.status_code, 201)
        response = self.client.post(url, data[1], format='json', HTTP_AUTHORIZATION=token2_header)
        self.assertEqual(response.status_code, 201)

    @override_settings(LOGIN_REQUIRED=True, EXEMPT_VIEW_PERMISSIONS=['*'])
    def test_token_allowed_ips(self):
        url = reverse('dcim-api:site-list')

        # Create v1 & v2 tokens
        token1 = Token.objects.create(version=1, user=self.user, allowed_ips=['192.0.2.0/24'])
        token2 = Token.objects.create(version=2, user=self.user, allowed_ips=['192.0.2.0/24'])

        # Request from a non-allowed client IP should fail
        response = self.client.get(
            url,
            HTTP_AUTHORIZATION=f'Token {token1.token}',
            REMOTE_ADDR='127.0.0.1'
        )
        self.assertEqual(response.status_code, 403)
        response = self.client.get(
            url,
            HTTP_AUTHORIZATION=f'Bearer {TOKEN_PREFIX}{token2.key}.{token2.token}',
            REMOTE_ADDR='127.0.0.1'
        )
        self.assertEqual(response.status_code, 403)

        # Request from an allowed client IP should succeed
        response = self.client.get(
            url,
            HTTP_AUTHORIZATION=f'Token {token1.token}',
            REMOTE_ADDR='192.0.2.1'
        )
        self.assertEqual(response.status_code, 200)
        response = self.client.get(
            url,
            HTTP_AUTHORIZATION=f'Bearer {TOKEN_PREFIX}{token2.key}.{token2.token}',
            REMOTE_ADDR='192.0.2.1'
        )
        self.assertEqual(response.status_code, 200)


class ExternalAuthenticationTestCase(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create(username='remoteuser1')

    def setUp(self):
        self.client = Client()

    @override_settings(
        LOGIN_REQUIRED=True
    )
    def test_remote_auth_disabled(self):
        """
        Test enabling remote authentication with the default configuration.
        """
        headers = {
            'HTTP_REMOTE_USER': 'remoteuser1',
        }

        self.assertFalse(settings.REMOTE_AUTH_ENABLED)
        self.assertEqual(settings.REMOTE_AUTH_HEADER, 'HTTP_REMOTE_USER')

        # Client should not be authenticated
        self.client.get(reverse('home'), follow=True, **headers)
        self.assertNotIn('_auth_user_id', self.client.session)

    @override_settings(
        REMOTE_AUTH_ENABLED=True,
        LOGIN_REQUIRED=True
    )
    def test_remote_auth_enabled(self):
        """
        Test enabling remote authentication with the default configuration.
        """
        headers = {
            'HTTP_REMOTE_USER': 'remoteuser1',
        }

        self.assertTrue(settings.REMOTE_AUTH_ENABLED)
        self.assertEqual(settings.REMOTE_AUTH_HEADER, 'HTTP_REMOTE_USER')

        response = self.client.get(reverse('home'), follow=True, **headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(int(self.client.session.get(
            '_auth_user_id')), self.user.pk, msg='Authentication failed')

    @override_settings(
        REMOTE_AUTH_ENABLED=True,
        REMOTE_AUTH_HEADER='HTTP_FOO',
        LOGIN_REQUIRED=True
    )
    def test_remote_auth_custom_header(self):
        """
        Test enabling remote authentication with a custom HTTP header.
        """
        headers = {
            'HTTP_FOO': 'remoteuser1',
        }

        self.assertTrue(settings.REMOTE_AUTH_ENABLED)
        self.assertEqual(settings.REMOTE_AUTH_HEADER, 'HTTP_FOO')

        response = self.client.get(reverse('home'), follow=True, **headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(int(self.client.session.get(
            '_auth_user_id')), self.user.pk, msg='Authentication failed')

    @override_settings(
        REMOTE_AUTH_ENABLED=True,
        LOGIN_REQUIRED=True
    )
    def test_remote_auth_user_profile(self):
        """
        Test remote authentication with user profile details.
        """
        headers = {
            'HTTP_REMOTE_USER': 'remoteuser1',
            'HTTP_REMOTE_USER_FIRST_NAME': 'John',
            'HTTP_REMOTE_USER_LAST_NAME': 'Smith',
            'HTTP_REMOTE_USER_EMAIL': 'johnsmith@example.com',
        }

        response = self.client.get(reverse('home'), follow=True, **headers)
        self.assertEqual(response.status_code, 200)

        self.user = User.objects.get(username='remoteuser1')
        self.assertEqual(self.user.first_name, "John", msg='User first name was not updated')
        self.assertEqual(self.user.last_name, "Smith", msg='User last name was not updated')
        self.assertEqual(self.user.email, "johnsmith@example.com", msg='User email was not updated')

    @override_settings(
        REMOTE_AUTH_ENABLED=True,
        REMOTE_AUTH_AUTO_CREATE_USER=True,
        LOGIN_REQUIRED=True
    )
    def test_remote_auth_auto_create(self):
        """
        Test enabling remote authentication with automatic user creation disabled.
        """
        headers = {
            'HTTP_REMOTE_USER': 'remoteuser2',
        }

        self.assertTrue(settings.REMOTE_AUTH_ENABLED)
        self.assertTrue(settings.REMOTE_AUTH_AUTO_CREATE_USER)
        self.assertEqual(settings.REMOTE_AUTH_HEADER, 'HTTP_REMOTE_USER')

        response = self.client.get(reverse('home'), follow=True, **headers)
        self.assertEqual(response.status_code, 200)

        # Local user should have been automatically created
        new_user = User.objects.get(username='remoteuser2')
        self.assertEqual(int(self.client.session.get(
            '_auth_user_id')), new_user.pk, msg='Authentication failed')

    @override_settings(
        REMOTE_AUTH_ENABLED=True,
        REMOTE_AUTH_AUTO_CREATE_USER=True,
        REMOTE_AUTH_DEFAULT_GROUPS=['Group 1', 'Group 2'],
        LOGIN_REQUIRED=True
    )
    def test_remote_auth_default_groups(self):
        """
        Test enabling remote authentication with the default configuration.
        """
        headers = {
            'HTTP_REMOTE_USER': 'remoteuser2',
        }

        self.assertTrue(settings.REMOTE_AUTH_ENABLED)
        self.assertTrue(settings.REMOTE_AUTH_AUTO_CREATE_USER)
        self.assertEqual(settings.REMOTE_AUTH_HEADER, 'HTTP_REMOTE_USER')
        self.assertEqual(settings.REMOTE_AUTH_DEFAULT_GROUPS,
                         ['Group 1', 'Group 2'])

        # Create required groups
        groups = (
            Group(name='Group 1'),
            Group(name='Group 2'),
            Group(name='Group 3'),
        )
        Group.objects.bulk_create(groups)

        response = self.client.get(reverse('home'), follow=True, **headers)
        self.assertEqual(response.status_code, 200)

        new_user = User.objects.get(username='remoteuser2')
        self.assertEqual(int(self.client.session.get(
            '_auth_user_id')), new_user.pk, msg='Authentication failed')
        self.assertListEqual(
            [groups[0], groups[1]],
            list(new_user.groups.all())
        )

    @override_settings(
        REMOTE_AUTH_ENABLED=True,
        REMOTE_AUTH_AUTO_CREATE_USER=True,
        REMOTE_AUTH_DEFAULT_PERMISSIONS={
            'dcim.add_site': None, 'dcim.change_site': None},
        LOGIN_REQUIRED=True
    )
    def test_remote_auth_default_permissions(self):
        """
        Test enabling remote authentication with the default configuration.
        """
        headers = {
            'HTTP_REMOTE_USER': 'remoteuser2',
        }

        self.assertTrue(settings.REMOTE_AUTH_ENABLED)
        self.assertTrue(settings.REMOTE_AUTH_AUTO_CREATE_USER)
        self.assertEqual(settings.REMOTE_AUTH_HEADER, 'HTTP_REMOTE_USER')
        self.assertEqual(settings.REMOTE_AUTH_DEFAULT_PERMISSIONS, {
                         'dcim.add_site': None, 'dcim.change_site': None})

        response = self.client.get(reverse('home'), follow=True, **headers)
        self.assertEqual(response.status_code, 200)

        new_user = User.objects.get(username='remoteuser2')
        self.assertEqual(int(self.client.session.get(
            '_auth_user_id')), new_user.pk, msg='Authentication failed')
        self.assertTrue(new_user.has_perms(
            ['dcim.add_site', 'dcim.change_site']))

    @override_settings(
        REMOTE_AUTH_ENABLED=True,
        REMOTE_AUTH_AUTO_CREATE_USER=True,
        REMOTE_AUTH_GROUP_SYNC_ENABLED=True,
        LOGIN_REQUIRED=True
    )
    def test_remote_auth_remote_groups_default(self):
        """
        Test enabling remote authentication with group sync enabled with the default configuration.
        """
        headers = {
            'HTTP_REMOTE_USER': 'remoteuser2',
            'HTTP_REMOTE_USER_GROUP': 'Group 1|Group 2',
        }

        self.assertTrue(settings.REMOTE_AUTH_ENABLED)
        self.assertTrue(settings.REMOTE_AUTH_AUTO_CREATE_USER)
        self.assertTrue(settings.REMOTE_AUTH_GROUP_SYNC_ENABLED)
        self.assertEqual(settings.REMOTE_AUTH_HEADER, 'HTTP_REMOTE_USER')
        self.assertEqual(settings.REMOTE_AUTH_GROUP_HEADER,
                         'HTTP_REMOTE_USER_GROUP')
        self.assertEqual(settings.REMOTE_AUTH_GROUP_SEPARATOR, '|')

        # Create required groups
        groups = (
            Group(name='Group 1'),
            Group(name='Group 2'),
            Group(name='Group 3'),
        )
        Group.objects.bulk_create(groups)

        response = self.client.get(reverse('home'), follow=True, **headers)
        self.assertEqual(response.status_code, 200)

        new_user = User.objects.get(username='remoteuser2')
        self.assertEqual(int(self.client.session.get(
            '_auth_user_id')), new_user.pk, msg='Authentication failed')
        self.assertListEqual(
            [groups[0], groups[1]],
            list(new_user.groups.all())
        )

    @override_settings(
        REMOTE_AUTH_ENABLED=True,
        REMOTE_AUTH_AUTO_CREATE_USER=True,
        REMOTE_AUTH_GROUP_SYNC_ENABLED=True,
        REMOTE_AUTH_AUTO_CREATE_GROUPS=True,
        LOGIN_REQUIRED=True,
    )
    def test_remote_auth_remote_groups_autocreate(self):
        """
        Test enabling remote authentication with group sync and autocreate
        enabled with the default configuration.
        """
        headers = {
            "HTTP_REMOTE_USER": "remoteuser2",
            "HTTP_REMOTE_USER_GROUP": "Group 1|Group 2",
        }

        self.assertTrue(settings.REMOTE_AUTH_ENABLED)
        self.assertTrue(settings.REMOTE_AUTH_AUTO_CREATE_USER)
        self.assertTrue(settings.REMOTE_AUTH_AUTO_CREATE_GROUPS)
        self.assertTrue(settings.REMOTE_AUTH_GROUP_SYNC_ENABLED)
        self.assertEqual(settings.REMOTE_AUTH_HEADER, "HTTP_REMOTE_USER")
        self.assertEqual(settings.REMOTE_AUTH_GROUP_HEADER, "HTTP_REMOTE_USER_GROUP")
        self.assertEqual(settings.REMOTE_AUTH_GROUP_SEPARATOR, "|")

        groups = (
            Group(name="Group 1"),
            Group(name="Group 2"),
        )

        response = self.client.get(reverse("home"), follow=True, **headers)
        self.assertEqual(response.status_code, 200)

        new_user = User.objects.get(username="remoteuser2")
        self.assertEqual(
            int(self.client.session.get("_auth_user_id")),
            new_user.pk,
            msg="Authentication failed",
        )
        self.assertListEqual(
            [group.name for group in groups],
            [group.name for group in list(new_user.groups.all())],
        )

    @override_settings(
        REMOTE_AUTH_ENABLED=True,
        REMOTE_AUTH_AUTO_CREATE_USER=True,
        REMOTE_AUTH_GROUP_SYNC_ENABLED=True,
        REMOTE_AUTH_HEADER='HTTP_FOO',
        REMOTE_AUTH_GROUP_HEADER='HTTP_BAR',
        LOGIN_REQUIRED=True
    )
    def test_remote_auth_remote_groups_custom_header(self):
        """
        Test enabling remote authentication with group sync enabled with the default configuration.
        """
        headers = {
            'HTTP_FOO': 'remoteuser2',
            'HTTP_BAR': 'Group 1|Group 2',
        }

        self.assertTrue(settings.REMOTE_AUTH_ENABLED)
        self.assertTrue(settings.REMOTE_AUTH_AUTO_CREATE_USER)
        self.assertTrue(settings.REMOTE_AUTH_GROUP_SYNC_ENABLED)
        self.assertEqual(settings.REMOTE_AUTH_HEADER, 'HTTP_FOO')
        self.assertEqual(settings.REMOTE_AUTH_GROUP_HEADER, 'HTTP_BAR')
        self.assertEqual(settings.REMOTE_AUTH_GROUP_SEPARATOR, '|')

        # Create required groups
        groups = (
            Group(name='Group 1'),
            Group(name='Group 2'),
            Group(name='Group 3'),
        )
        Group.objects.bulk_create(groups)

        response = self.client.get(reverse('home'), follow=True, **headers)
        self.assertEqual(response.status_code, 200)

        new_user = User.objects.get(username='remoteuser2')
        self.assertEqual(int(self.client.session.get(
            '_auth_user_id')), new_user.pk, msg='Authentication failed')
        self.assertListEqual(
            [groups[0], groups[1]],
            list(new_user.groups.all())
        )


class LDAPMirrorGroupsTestCase(TestCase):
    """
    Test the custom _mirror_groups() patched onto django-auth-ldap's _LDAPUser.
    """

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create(username='ldapuser')
        Group.objects.create(name='Group 1')

    def _build_ldap_user(self, group_names):
        """
        Construct a mock _LDAPUser whose LDAP group search returns the given names.
        """
        ldap_user = MagicMock()
        ldap_user._user = self.user
        ldap_user._get_groups.return_value.get_group_names.return_value = group_names
        # Disable allow/deny list handling
        ldap_user.settings.MIRROR_GROUPS_EXCEPT = None
        ldap_user.settings.MIRROR_GROUPS = None
        return ldap_user

    def test_mirror_groups_ignores_empty_names(self):
        """
        An LDAP group search returning an empty or null name must not attempt to
        create a Group with a null name (see #21310).
        """
        ldap_user = self._build_ldap_user({'Group 1', '', None})

        _mirror_groups(ldap_user)

        # No group with a null or empty name should have been created
        self.assertFalse(Group.objects.filter(name__isnull=True).exists())
        self.assertFalse(Group.objects.filter(name='').exists())
        # The user should be mirrored into the one valid, matching group
        self.assertListEqual(
            ['Group 1'],
            list(self.user.groups.values_list('name', flat=True))
        )


class LDAPBackendTest(SimpleTestCase):
    """The LDAP backend reads ldap_config.py from the active configuration directory."""

    def test_backend_loads_ldap_config_from_configuration_dir(self):
        with override_settings(CONFIGURATION_DIR='/srv/netbox/conf', NETBOX_INSTALL_MODE='checkout'):
            backend, loader = self._build_backend()
        loader.assert_called_once_with('/srv/netbox/conf', allow_legacy_fallback=True)
        self.assertEqual(backend.settings.SERVER_URI, 'ldaps://example')

    def test_backend_disables_legacy_fallback_for_wheel_installs(self):
        with override_settings(CONFIGURATION_DIR='/opt/netbox/conf', NETBOX_INSTALL_MODE='wheel'):
            backend, loader = self._build_backend()
        loader.assert_called_once_with('/opt/netbox/conf', allow_legacy_fallback=False)
        self.assertEqual(backend.settings.SERVER_URI, 'ldaps://example')

    def _build_backend(self):
        fake_ldap = ModuleType('ldap')
        fake_ldap.set_option = MagicMock()
        backend_module = ModuleType('django_auth_ldap.backend')
        backend_module.LDAPSettings = type('LDAPSettings', (), {'_prefix': 'AUTH_LDAP_'})
        package = ModuleType('django_auth_ldap')
        package.backend = backend_module
        ldap_config = ModuleType('netbox.ldap_config')
        ldap_config.AUTH_LDAP_SERVER_URI = 'ldaps://example'
        with (
            patch.dict(sys.modules, {
                'ldap': fake_ldap,
                'django_auth_ldap': package,
                'django_auth_ldap.backend': backend_module,
            }),
            patch('netbox.authentication.NBLDAPBackend', MagicMock(), create=True),
            patch('netbox.authentication.load_ldap_config', return_value=ldap_config) as loader,
        ):
            backend = LDAPBackend()
        return backend, loader


class ObjectPermissionAPIViewTestCase(TestCase):
    client_class = APIClient

    @classmethod
    def setUpTestData(cls):

        cls.sites = (
            Site(name='Site 1', slug='site-1'),
            Site(name='Site 2', slug='site-2'),
            Site(name='Site 3', slug='site-3'),
        )
        Site.objects.bulk_create(cls.sites)

        cls.racks = (
            Rack(name='Rack 1', site=cls.sites[0]),
            Rack(name='Rack 2', site=cls.sites[0]),
            Rack(name='Rack 3', site=cls.sites[0]),
            Rack(name='Rack 4', site=cls.sites[1]),
            Rack(name='Rack 5', site=cls.sites[1]),
            Rack(name='Rack 6', site=cls.sites[1]),
            Rack(name='Rack 7', site=cls.sites[2]),
            Rack(name='Rack 8', site=cls.sites[2]),
            Rack(name='Rack 9', site=cls.sites[2]),
        )
        Rack.objects.bulk_create(cls.racks)

    def setUp(self):
        """
        Create a test user and token for API calls.
        """
        self.user = User.objects.create(username='testuser')
        self.token = Token.objects.create(user=self.user)
        self.header = {'HTTP_AUTHORIZATION': f'Bearer {TOKEN_PREFIX}{self.token.key}.{self.token.token}'}

    @override_settings(EXEMPT_VIEW_PERMISSIONS=[])
    def test_get_object(self):

        # Attempt to retrieve object without permission
        url = reverse('dcim-api:rack-detail', kwargs={'pk': self.racks[0].pk})
        response = self.client.get(url, **self.header)
        self.assertEqual(response.status_code, 403)

        # Assign object permission
        obj_perm = ObjectPermission(
            name='Test permission',
            constraints={'site__name': 'Site 1'},
            actions=['view']
        )
        obj_perm.save()
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(Rack))

        # Retrieve permitted object
        url = reverse('dcim-api:rack-detail', kwargs={'pk': self.racks[0].pk})
        response = self.client.get(url, **self.header)
        self.assertEqual(response.status_code, 200)

        # Attempt to retrieve non-permitted object
        url = reverse('dcim-api:rack-detail', kwargs={'pk': self.racks[3].pk})
        response = self.client.get(url, **self.header)
        self.assertEqual(response.status_code, 404)

    @override_settings(EXEMPT_VIEW_PERMISSIONS=[])
    def test_list_objects(self):
        url = reverse('dcim-api:rack-list')

        # Attempt to list objects without permission
        response = self.client.get(url, **self.header)
        self.assertEqual(response.status_code, 403)

        # Assign object permission
        obj_perm = ObjectPermission(
            name='Test permission',
            constraints={'site__name': 'Site 1'},
            actions=['view']
        )
        obj_perm.save()
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(Rack))

        # Retrieve all objects. Only permitted objects should be returned.
        response = self.client.get(url, **self.header)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['count'], 3)

    @override_settings(EXEMPT_VIEW_PERMISSIONS=[])
    def test_create_object(self):
        url = reverse('dcim-api:rack-list')
        data = {
            'name': 'Rack 10',
            'site': self.sites[1].pk,
        }
        initial_count = Rack.objects.count()

        # Attempt to create an object without permission
        response = self.client.post(url, data, format='json', **self.header)
        self.assertEqual(response.status_code, 403)

        # Assign object permission
        obj_perm = ObjectPermission(
            name='Test permission',
            constraints={'site__name': 'Site 1'},
            actions=['add']
        )
        obj_perm.save()
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(Rack))

        # Attempt to create a non-permitted object
        response = self.client.post(url, data, format='json', **self.header)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(Rack.objects.count(), initial_count)

        # Create a permitted object
        data['site'] = self.sites[0].pk
        response = self.client.post(url, data, format='json', **self.header)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(Rack.objects.count(), initial_count + 1)

    @override_settings(EXEMPT_VIEW_PERMISSIONS=[])
    def test_edit_object(self):

        # Attempt to edit an object without permission
        data = {'site': self.sites[0].pk}
        url = reverse('dcim-api:rack-detail', kwargs={'pk': self.racks[0].pk})
        response = self.client.patch(url, data, format='json', **self.header)
        self.assertEqual(response.status_code, 403)

        # Assign object permission
        obj_perm = ObjectPermission(
            name='Test permission',
            constraints={'site__name': 'Site 1'},
            actions=['change']
        )
        obj_perm.save()
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(Rack))

        # Attempt to edit a non-permitted object
        data = {'site': self.sites[0].pk}
        url = reverse('dcim-api:rack-detail', kwargs={'pk': self.racks[3].pk})
        response = self.client.patch(url, data, format='json', **self.header)
        self.assertEqual(response.status_code, 404)

        # Edit a permitted object
        data['status'] = 'reserved'
        url = reverse('dcim-api:rack-detail', kwargs={'pk': self.racks[0].pk})
        response = self.client.patch(url, data, format='json', **self.header)
        self.assertEqual(response.status_code, 200)

        # Attempt to modify a permitted object to a non-permitted object
        data['site'] = self.sites[1].pk
        url = reverse('dcim-api:rack-detail', kwargs={'pk': self.racks[0].pk})
        response = self.client.patch(url, data, format='json', **self.header)
        self.assertEqual(response.status_code, 403)

    @override_settings(EXEMPT_VIEW_PERMISSIONS=[])
    def test_delete_object(self):

        # Attempt to delete an object without permission
        url = reverse('dcim-api:rack-detail', kwargs={'pk': self.racks[0].pk})
        response = self.client.delete(url, format='json', **self.header)
        self.assertEqual(response.status_code, 403)

        # Assign object permission
        obj_perm = ObjectPermission(
            name='Test permission',
            constraints={'site__name': 'Site 1'},
            actions=['delete']
        )
        obj_perm.save()
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(Rack))

        # Attempt to delete a non-permitted object
        url = reverse('dcim-api:rack-detail', kwargs={'pk': self.racks[3].pk})
        response = self.client.delete(url, format='json', **self.header)
        self.assertEqual(response.status_code, 404)

        # Delete a permitted object
        url = reverse('dcim-api:rack-detail', kwargs={'pk': self.racks[0].pk})
        response = self.client.delete(url, format='json', **self.header)
        self.assertEqual(response.status_code, 204)

    @tag('regression')  # Ref: #23765
    @override_settings(DEBUG=False)
    def test_create_object_save_error(self):
        self.add_permissions('dcim.add_rack')
        self.client.raise_request_exception = False
        url = reverse('dcim-api:rack-list')
        initial_count = Rack.objects.count()
        rack_save = Rack.save

        def save(rack, *args, **kwargs):
            rack_save(rack, *args, **kwargs)
            if rack.name == 'Rack 11':
                raise Site.DoesNotExist('Simulated save error')

        with patch.object(Rack, 'save', autospec=True, side_effect=save):
            # Create a single object
            data = {'name': 'Rack 11', 'site': self.sites[0].pk}
            response = self.client.post(url, data, format='json', **self.header)
            self.assertEqual(response.status_code, 500)
            self.assertEqual(response.json()['exception'], 'DoesNotExist')
            self.assertEqual(response.json()['error'], 'Simulated save error')
            self.assertEqual(Rack.objects.count(), initial_count)

            # Create multiple objects (only the second fails)
            data = [
                {'name': 'Rack 10', 'site': self.sites[0].pk},
                {'name': 'Rack 11', 'site': self.sites[0].pk},
            ]
            response = self.client.post(url, data, format='json', **self.header)
            self.assertEqual(response.status_code, 500)
            self.assertEqual(response.json()['exception'], 'DoesNotExist')
            self.assertEqual(Rack.objects.count(), initial_count)

    @tag('regression')  # Ref: #23765
    @override_settings(DEBUG=False)
    def test_edit_object_save_error(self):
        self.add_permissions('dcim.change_rack')
        self.client.raise_request_exception = False
        rack_save = Rack.save

        def save(rack, *args, **kwargs):
            rack_save(rack, *args, **kwargs)
            if rack.pk == self.racks[1].pk:
                raise Site.DoesNotExist('Simulated save error')

        with patch.object(Rack, 'save', autospec=True, side_effect=save):
            # Edit a single object
            url = reverse('dcim-api:rack-detail', kwargs={'pk': self.racks[1].pk})
            response = self.client.patch(url, {'description': 'New description'}, format='json', **self.header)
            self.assertEqual(response.status_code, 500)
            self.assertEqual(response.json()['exception'], 'DoesNotExist')

            # Edit multiple objects (only the second fails)
            data = [{'id': rack.pk, 'description': 'New description'} for rack in self.racks[:2]]
            response = self.client.patch(reverse('dcim-api:rack-list'), data, format='json', **self.header)
            self.assertEqual(response.status_code, 500)
            self.assertEqual(response.json()['exception'], 'DoesNotExist')

        self.assertFalse(Rack.objects.filter(description='New description').exists())

    @tag('regression')  # Ref: #23765
    @override_settings(DEBUG=False)
    def test_delete_object_delete_error(self):
        self.add_permissions('dcim.delete_rack')
        self.client.raise_request_exception = False
        rack_delete = Rack.delete

        def delete(rack, *args, **kwargs):
            pk = rack.pk
            rack_delete(rack, *args, **kwargs)
            if pk == self.racks[1].pk:
                raise Site.DoesNotExist('Simulated delete error')

        with patch.object(Rack, 'delete', autospec=True, side_effect=delete):
            # Delete a single object
            url = reverse('dcim-api:rack-detail', kwargs={'pk': self.racks[1].pk})
            response = self.client.delete(url, format='json', **self.header)
            self.assertEqual(response.status_code, 500)
            self.assertEqual(response.json()['exception'], 'DoesNotExist')

            # Delete multiple objects (only the second fails)
            data = [{'id': rack.pk} for rack in self.racks[:2]]
            response = self.client.delete(reverse('dcim-api:rack-list'), data, format='json', **self.header)
            self.assertEqual(response.status_code, 500)
            self.assertEqual(response.json()['exception'], 'DoesNotExist')

        self.assertEqual(Rack.objects.filter(pk__in=[rack.pk for rack in self.racks[:2]]).count(), 2)

    @tag('regression')  # Ref: #23765
    def test_delete_object_deleted_concurrently(self):
        self.add_permissions('dcim.delete_rack')
        racks = Rack.objects.filter(pk__in=[rack.pk for rack in self.racks[:2]])
        header = {**self.header, 'HTTP_IF_MATCH': ', '.join(NetBoxModelViewSet._get_etag(rack) for rack in racks)}
        perform_destroy = NetBoxModelViewSet.perform_destroy

        def delete_then_perform_destroy(viewset, instance):
            # Delete the second Rack after the view has retrieved it, before its row is locked
            if instance.pk == self.racks[1].pk:
                Rack.objects.filter(pk=instance.pk).delete()
            return perform_destroy(viewset, instance)

        with patch.object(NetBoxModelViewSet, 'perform_destroy', delete_then_perform_destroy):
            # Delete multiple objects
            data = [{'id': rack.pk} for rack in racks]
            response = self.client.delete(reverse('dcim-api:rack-list'), data, format='json', **header)
            self.assertEqual(response.status_code, 400)
            self.assertEqual([e['id'] for e in response.data['errors']], [self.racks[1].pk])
            self.assertIn('id', response.data['errors'][0]['errors'])
            self.assertEqual(Rack.objects.filter(pk__in=[rack.pk for rack in self.racks[:2]]).count(), 2)

            # Delete a single object
            url = reverse('dcim-api:rack-detail', kwargs={'pk': self.racks[1].pk})
            response = self.client.delete(url, format='json', **header)
            self.assertEqual(response.status_code, 404)

    @override_settings(EXEMPT_VIEW_PERMISSIONS=[])
    def test_sync_object(self):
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
        # Bind the file without calling clean(), leaving the stored content unsynchronized
        allowed = ExportTemplate.objects.create(
            name='Allowed',
            template_code='{# placeholder #}',
            data_source=datasource,
            data_file=datafile,
            data_path=datafile.path,
        )
        forbidden = ExportTemplate.objects.create(
            name='Forbidden',
            template_code='{# placeholder #}',
            data_source=datasource,
            data_file=datafile,
            data_path=datafile.path,
        )
        url_allowed = reverse('extras-api:exporttemplate-sync', kwargs={'pk': allowed.pk})
        url_forbidden = reverse('extras-api:exporttemplate-sync', kwargs={'pk': forbidden.pk})

        # Attempt to sync an object without permission
        response = self.client.post(url_allowed, **self.header)
        self.assertEqual(response.status_code, 403)

        # Assign object permission. No add permission is granted: the sync action is governed by its own.
        obj_perm = ObjectPermission(
            name='Test permission',
            constraints={'name': 'Allowed'},
            actions=['sync']
        )
        obj_perm.save()
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(ExportTemplate))

        # Attempt to sync a non-permitted object
        response = self.client.post(url_forbidden, **self.header)
        self.assertEqual(response.status_code, 404)
        forbidden.refresh_from_db()
        self.assertEqual(forbidden.template_code, '{# placeholder #}')
        self.assertIsNone(forbidden.data_synced)

        # Sync a permitted object
        response = self.client.post(url_allowed, **self.header)
        self.assertEqual(response.status_code, 200)
        allowed.refresh_from_db()
        self.assertEqual(allowed.template_code, '{{ synced }}')
        self.assertIsNotNone(allowed.data_synced)

        # Session authentication is permitted alongside token authentication
        self.client.force_login(self.user)
        response = self.client.post(url_allowed)
        self.assertEqual(response.status_code, 200)
        self.client.logout()

        # A read-only token cannot sync, and is refused before the object is touched
        allowed.refresh_from_db()
        data_synced = allowed.data_synced
        self.token.write_enabled = False
        self.token.save()
        response = self.client.post(url_allowed, **self.header)
        self.assertEqual(response.status_code, 403)
        allowed.refresh_from_db()
        self.assertEqual(allowed.data_synced, data_synced)

    @override_settings(EXEMPT_VIEW_PERMISSIONS=[])
    def test_sync_object_with_permissions_override(self):
        """A viewset declaring its own get_permissions() still reaches the mixin's sync branch."""
        datasource = DataSource.objects.create(
            name='Data Source 1',
            type='local',
            source_url='file:///tmp/netbox-datasource/',
        )
        file_data = b'{{ synced }}'
        datafile = DataFile.objects.create(
            source=datasource,
            path='configs/device.j2',
            last_updated=now(),
            size=len(file_data),
            hash=hashlib.sha256(file_data).hexdigest(),
            data=file_data,
        )
        configtemplate = ConfigTemplate.objects.create(
            name='Config Template 1',
            template_code='{# placeholder #}',
            data_source=datasource,
            data_file=datafile,
            data_path=datafile.path,
        )

        obj_perm = ObjectPermission(
            name='Test permission',
            actions=['sync']
        )
        obj_perm.save()
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(ConfigTemplate))

        url = reverse('extras-api:configtemplate-sync', kwargs={'pk': configtemplate.pk})
        response = self.client.post(url, **self.header)
        self.assertEqual(response.status_code, 200)
        configtemplate.refresh_from_db()
        self.assertEqual(configtemplate.template_code, '{{ synced }}')
        self.assertIsNotNone(configtemplate.data_synced)


class ObjectPermissionProxyModelTestCase(TestCase):
    """
    Object-level permission checks against proxy models (e.g. extras.ScriptModule proxying
    core.ManagedFile) must evaluate the permission rather than raise ValueError.
    """
    @classmethod
    def setUpTestData(cls):
        cls.managed_file = ManagedFile.objects.create(
            file_root=ManagedFileRootPathChoices.SCRIPTS,
            file_path='proxy_permission_test.py'
        )
        cls.script_module = ScriptModule.objects.get(pk=cls.managed_file.pk)

    def _grant_scriptmodule_permission(self, constraints=None):
        obj_perm = ObjectPermission(name='ScriptModule change', actions=['change'], constraints=constraints)
        obj_perm.save()
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(ScriptModule, for_concrete_model=False))

    def test_has_perm_cross_app_proxy_model(self):
        """An unconstrained proxy-model permission grants access to a proxy instance."""
        self._grant_scriptmodule_permission()
        self.assertTrue(self.user.has_perm('extras.change_scriptmodule', self.script_module))

    def test_has_perm_cross_app_proxy_model_matching_constraints(self):
        """A constrained proxy-model permission grants access when the instance matches."""
        self._grant_scriptmodule_permission(constraints={'file_path': 'proxy_permission_test.py'})
        self.assertTrue(self.user.has_perm('extras.change_scriptmodule', self.script_module))

    def test_has_perm_cross_app_proxy_model_nonmatching_constraints(self):
        """A constrained proxy-model permission denies access when the instance does not match."""
        self._grant_scriptmodule_permission(constraints={'file_path': 'other.py'})
        self.assertFalse(self.user.has_perm('extras.change_scriptmodule', self.script_module))

    def test_has_perm_invalid_permission_object_pair(self):
        """A permission checked against an object of an unrelated model denies instead of raising."""
        site = Site.objects.create(name='Proxy Test Site', slug='proxy-test-site')
        self._grant_scriptmodule_permission()
        self.assertFalse(self.user.has_perm('extras.change_scriptmodule', site))

    @override_settings(DEFAULT_PERMISSIONS={'extras.change_nosuchmodel': None})
    def test_has_perm_unknown_model_permission(self):
        """A permission naming a nonexistent model denies and logs a warning instead of raising."""
        self._grant_scriptmodule_permission()
        with self.assertLogs('netbox.auth.ObjectPermissionBackend', level='WARNING'):
            self.assertFalse(self.user.has_perm('extras.change_nosuchmodel', self.script_module))


class SSOLoginButtonTestCase(DjangoTestCase):
    """
    Verify that the SSO buttons on the login page initiate authentication via POST. The social auth
    begin view accepts only POST requests, so rendering these as plain links yields an HTTP 405
    (see #23042).
    """
    SSO_BACKENDS = [
        'social_core.backends.google.GoogleOAuth2',
        'netbox.authentication.ObjectPermissionBackend',
    ]

    def setUp(self):
        # load_backends() caches the discovered backends in a module-level dict, so isolate the
        # backends overridden below from the remainder of the test suite.
        cache_patcher = patch.dict('social_core.backends.utils.BACKENDSCACHE', {}, clear=True)
        cache_patcher.start()
        self.addCleanup(cache_patcher.stop)

    def get_sso_form(self, response):
        """
        Return the body of the rendered SSO form. The password login form renders its own hidden
        `next` field, so assertions about the SSO parameters must be scoped to this form.
        """
        begin_url = reverse('social_auth_begin', args=['google-oauth2'])
        match = re.search(
            rf'<form[^>]*action="{re.escape(begin_url)}"[^>]*>(.*?)</form>',
            response.content.decode(),
            flags=re.DOTALL,
        )
        self.assertIsNotNone(match, "No SSO form found on the login page")

        return match.group(1)

    @override_settings(AUTHENTICATION_BACKENDS=SSO_BACKENDS)
    def test_sso_button_submits_post(self):
        """
        Each SSO button must be rendered as a POST form (including a CSRF token) rather than a link.
        """
        begin_url = reverse('social_auth_begin', args=['google-oauth2'])
        response = self.client.get(reverse('login'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, f'action="{begin_url}" method="post"')
        self.assertContains(response, 'csrfmiddlewaretoken')
        # A GET request to the begin view returns an HTTP 405
        self.assertNotContains(response, f'href="{begin_url}"')

    @override_settings(AUTHENTICATION_BACKENDS=SSO_BACKENDS)
    def test_next_rendered_as_hidden_field(self):
        """
        The post-login redirect URL must be rendered as a form field: the begin view reads `next`
        only from the POST data, so a query string parameter would be ignored.
        """
        response = self.client.get(reverse('login'), {'next': '/dcim/sites/'})

        self.assertEqual(response.status_code, 200)
        self.assertInHTML(
            '<input type="hidden" name="next" value="/dcim/sites/" />',
            self.get_sso_form(response)
        )

    @override_settings(AUTHENTICATION_BACKENDS=SSO_BACKENDS)
    def test_next_retained_after_failed_login(self):
        """
        The login page is re-rendered as the response to a POST when authentication fails, at which
        point `next` must still be conveyed to the SSO forms.
        """
        response = self.client.post(reverse('login'), {
            'username': 'nonexistentuser',
            'password': 'wrongpassword',
            'next': '/dcim/sites/',
        })

        self.assertEqual(response.status_code, 200)
        self.assertInHTML(
            '<input type="hidden" name="next" value="/dcim/sites/" />',
            self.get_sso_form(response)
        )

    def get_saml_auth_backends(self, request, backends):
        """
        Return the auth backends for the given request, with two SAML IdPs configured. (The SAML
        backend cannot be loaded here, as python3-saml is an optional dependency.)
        """
        with (
            patch('account.views.load_backends', return_value={name: MagicMock() for name in backends}),
            patch('account.views.get_saml_idps', return_value=['idp1', 'idp2']),
        ):
            return LoginView().get_auth_backends(request)

    def test_saml_idp_params(self):
        """
        Each SAML IdP must be assigned its own `idp` form field.
        """
        request = RequestFactory().get(reverse('login'))
        auth_backends = self.get_saml_auth_backends(request, ['saml'])

        self.assertEqual(len(auth_backends), 2)
        self.assertEqual([b['params'] for b in auth_backends], [{'idp': 'idp1'}, {'idp': 'idp2'}])

    def test_next_retained_for_backends_after_saml(self):
        """
        Every backend must convey `next`, including those enumerated after SAML (which contributes
        one entry per configured IdP).
        """
        request = RequestFactory().get(reverse('login'), {'next': '/dcim/sites/'})
        auth_backends = self.get_saml_auth_backends(request, ['saml', 'google-oauth2'])

        self.assertEqual(len(auth_backends), 3)
        for auth_backend in auth_backends:
            self.assertEqual(auth_backend['params'].get('next'), '/dcim/sites/')


class LoginViewTestCase(DjangoTestCase):

    def test_login_missing_username(self):
        """
        A login form submission which omits the username field must be rejected as invalid (see #23665).
        """
        response = self.client.post(reverse('login'), {'password': 'wrongpassword'})

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context['form'].errors.get('username'))


class SocialAuthBeginViewTestCase(DjangoTestCase):
    """
    Verify the view which initiates an SSO login. Chromium-based browsers evaluate the CSP
    `form-action` directive against every hop in a form submission's redirect chain, so redirecting
    the submission to the identity provider is blocked wherever `form-action 'self'` is enforced.
    Clients which ask for JSON are handed the identity provider's URL to navigate to instead
    (see #23112).
    """
    SSO_BACKENDS = [
        'social_core.backends.google.GoogleOAuth2',
        'netbox.authentication.ObjectPermissionBackend',
    ]
    AUTHORIZATION_URL = 'https://accounts.google.com/o/oauth2/auth'
    # Stands in for the document rendered by a backend which does not redirect (see BaseAuth.start())
    AUTH_HTML = '<html><body><form id="openid_message" action="https://idp.example.com/"></form></body></html>'

    def setUp(self):
        # load_backends() caches the discovered backends in a module-level dict, so isolate the
        # backends overridden below from the remainder of the test suite.
        cache_patcher = patch.dict('social_core.backends.utils.BACKENDSCACHE', {}, clear=True)
        cache_patcher.start()
        self.addCleanup(cache_patcher.stop)

        self.url = reverse('social_auth_begin', args=['google-oauth2'])

    @override_settings(AUTHENTICATION_BACKENDS=SSO_BACKENDS)
    def test_json_request_returns_authorization_url(self):
        """
        A client which requests JSON receives the identity provider's URL in the response body
        rather than an HTTP redirect, so that it can navigate there itself.
        """
        response = self.client.post(self.url, headers={'accept': 'application/json'})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers['Content-Type'], 'application/json')
        self.assertNotIn('Location', response.headers)
        self.assertTrue(response.json()['url'].startswith(self.AUTHORIZATION_URL))

    @override_settings(AUTHENTICATION_BACKENDS=SSO_BACKENDS)
    def test_form_submission_returns_redirect(self):
        """
        A client which has not asked for JSON (e.g. a browser with JavaScript disabled) receives the
        unmodified redirect from python-social-auth.
        """
        response = self.client.post(self.url, headers={'accept': 'text/html'})

        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers['Location'].startswith(self.AUTHORIZATION_URL))

    @override_settings(AUTHENTICATION_BACKENDS=SSO_BACKENDS)
    def test_session_state_recorded(self):
        """
        The anti-forgery state conveyed to the identity provider must be recorded in the session, as
        the completion view compares the two. This is what makes the JSON response safe to follow:
        the session established here is the one the callback is validated against.
        """
        response = self.client.post(self.url, headers={'accept': 'application/json'})

        state = parse_qs(urlsplit(response.json()['url']).query)['state'][0]
        transaction = self.client.session[f'google-oauth2_oauth2_state_{state}']
        self.assertEqual(transaction['state'], state)

    @override_settings(AUTHENTICATION_BACKENDS=SSO_BACKENDS)
    def test_next_recorded_in_session(self):
        """
        The post-login URL is read from the POST data by do_auth() and stashed in the session; the
        wrapper must not interfere with the form fields rendered on the login page.
        """
        self.client.post(self.url, {'next': '/dcim/sites/'}, headers={'accept': 'application/json'})

        self.assertEqual(self.client.session['next'], '/dcim/sites/')

    @override_settings(AUTHENTICATION_BACKENDS=SSO_BACKENDS)
    def test_get_request_not_allowed(self):
        """
        Authentication must be initiated by POST: a GET request is trivially forgeable, which is why
        social-auth-app-django restricts its own begin view to POST.
        """
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 405)

    @override_settings(AUTHENTICATION_BACKENDS=SSO_BACKENDS)
    def test_csrf_token_required(self):
        """
        CSRF protection must be retained, so that a third party cannot silently initiate an SSO
        login on the user's behalf.
        """
        client = Client(enforce_csrf_checks=True)
        response = client.post(self.url, headers={'accept': 'application/json'})

        self.assertEqual(response.status_code, 403)

    @override_settings(AUTHENTICATION_BACKENDS=SSO_BACKENDS)
    def test_response_is_not_cached(self):
        """
        The authorization URL embeds a single-use state parameter and must never be cached.
        """
        response = self.client.post(self.url, headers={'accept': 'application/json'})

        self.assertIn('no-store', response.headers['Cache-Control'])

    @override_settings(AUTHENTICATION_BACKENDS=SSO_BACKENDS)
    def test_unknown_backend(self):
        """
        An unconfigured backend yields an HTTP 404, as it does via python-social-auth directly.
        """
        response = self.client.post(reverse('social_auth_begin', args=['nosuchbackend']))

        self.assertEqual(response.status_code, 404)

    @override_settings(AUTHENTICATION_BACKENDS=SSO_BACKENDS)
    @patch('social_core.backends.google.GoogleOAuth2.uses_redirect', return_value=False)
    @patch('social_core.backends.google.GoogleOAuth2.auth_html', return_value=AUTH_HTML)
    def test_json_request_returns_html_for_non_redirecting_backend(self, _auth_html, _uses_redirect):
        """
        A backend which renders its own HTML rather than redirecting has that document returned in
        the response body. The client renders it in place: were it made to submit the form to fetch
        the document again, the login would be initiated a second time.
        """
        response = self.client.post(self.url, headers={'accept': 'application/json'})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers['Content-Type'], 'application/json')
        self.assertNotIn('Location', response.headers)
        self.assertEqual(response.json()['html'], self.AUTH_HTML)

    @override_settings(AUTHENTICATION_BACKENDS=SSO_BACKENDS)
    @patch('social_core.backends.google.GoogleOAuth2.uses_redirect', return_value=False)
    @patch('social_core.backends.google.GoogleOAuth2.auth_html', return_value=AUTH_HTML)
    def test_html_passed_through_for_non_redirecting_backend(self, _auth_html, _uses_redirect):
        """
        A client which has not asked for JSON receives that same document unmodified.
        """
        response = self.client.post(self.url, headers={'accept': 'text/html'})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content.decode(), self.AUTH_HTML)

    @override_settings(AUTHENTICATION_BACKENDS=SSO_BACKENDS)
    @patch('account.views.social_auth_begin', side_effect=lambda *args, **kwargs: HttpResponse(status=502))
    def test_json_request_passes_through_error_response(self, _begin):
        """
        Only a redirect or a rendered document is translated to JSON. An unsuccessful response is
        passed through as-is, so that the client reports the failure rather than mistaking the
        response for a login it can act on.
        """
        response = self.client.post(self.url, headers={'accept': 'application/json'})

        self.assertEqual(response.status_code, 502)
        self.assertNotEqual(response.headers.get('Content-Type'), 'application/json')


class SocialAuthExceptionMiddlewareTestCase(SimpleTestCase):
    """
    Verify that SSO/SAML authentication failures are surfaced as a login-page message rather than
    bubbling up as an HTTP 500 (see #22346).
    """
    GENERIC_MESSAGE = "Single sign-on failed. Please try again or contact your administrator."

    class FakeStrategy:
        # Mirror social_core's DjangoStrategy.setting(), which reads SOCIAL_AUTH_<NAME> from Django
        # settings. This ensures the test exercises the real configured values (e.g.
        # SOCIAL_AUTH_LOGIN_ERROR_URL) rather than hardcoded stand-ins.
        def setting(self, name, default=None, backend=None):
            return getattr(settings, f'SOCIAL_AUTH_{name}', default)

    class FakeBackend:
        name = 'saml'

    def setUp(self):
        self.factory = RequestFactory()
        self.middleware = SocialAuthExceptionMiddleware(lambda request: None)

    def _make_request(self):
        request = self.factory.get('/')
        request.social_strategy = self.FakeStrategy()
        request.backend = self.FakeBackend()
        # Attach message storage (normally provided by MessageMiddleware)
        setattr(request, 'session', {})
        request._messages = FallbackStorage(request)
        return request

    def test_generic_message(self):
        """
        The raw exception text should never be surfaced to the user.
        """
        request = self._make_request()
        exception = AuthResponseError(self.FakeBackend(), 'raw internal SAML detail')
        self.assertEqual(self.middleware.get_message(request, exception), self.GENERIC_MESSAGE)

    def test_redirect_on_failure(self):
        """
        A SocialAuthBaseException should redirect to the login page with the generic message set.
        """
        request = self._make_request()
        exception = AuthResponseError(self.FakeBackend(), 'raw internal SAML detail')
        response = self.middleware.process_exception(request, exception)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, settings.SOCIAL_AUTH_LOGIN_ERROR_URL)
        self.assertEqual(response.url, settings.LOGIN_URL)
        messages = [str(m) for m in request._messages]
        self.assertEqual(messages, [self.GENERIC_MESSAGE])


class AllowlistTestBackend(BaseAuth):
    """
    Stands in for an identity provider, confirming whichever email address the request names.
    """
    name = 'allowlist-test'
    ID_KEY = 'email'

    def auth_complete(self, *args, **kwargs):
        kwargs.update(response={'email': self.data['email']}, backend=self)
        return self.strategy.authenticate(*args, **kwargs)

    def get_user_details(self, response):
        return {'username': response['email'].split('@')[0], 'email': response['email']}


@override_settings(
    AUTHENTICATION_BACKENDS=[
        'netbox.tests.test_authentication.AllowlistTestBackend',
        'netbox.authentication.ObjectPermissionBackend',
    ],
    SOCIAL_AUTH_ALLOWLIST_TEST_WHITELISTED_DOMAINS=['example.com'],
)
class SocialAuthAllowlistTestCase(DjangoTestCase):
    """
    Verify that the SSO login pipeline enforces a backend's allowlist (see #23584).
    """

    def setUp(self):
        # load_backends() caches the discovered backends in a module-level dict, so isolate the
        # backend overridden above from the remainder of the test suite.
        cache_patcher = patch.dict('social_core.backends.utils.BACKENDSCACHE', {}, clear=True)
        cache_patcher.start()
        self.addCleanup(cache_patcher.stop)

        self.url = reverse('social:complete', args=['allowlist-test'])

    def test_email_outside_allowlist_is_refused(self):
        response = self.client.get(self.url, {'email': 'mallory@evil.test'})

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, settings.LOGIN_URL)
        self.assertNotIn('_auth_user_id', self.client.session)
        self.assertFalse(User.objects.filter(username='mallory').exists())

    def test_existing_user_outside_allowlist_is_refused(self):
        user = User.objects.create_user(username='mallory', email='mallory@evil.test')
        UserSocialAuth.objects.create(user=user, provider='allowlist-test', uid='mallory@evil.test')

        response = self.client.get(self.url, {'email': 'mallory@evil.test'})

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, settings.LOGIN_URL)
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_email_inside_allowlist_is_allowed(self):
        self.client.get(self.url, {'email': 'alice@example.com'})

        self.assertIn('_auth_user_id', self.client.session)
        self.assertTrue(User.objects.filter(username='alice').exists())

    @override_settings(SOCIAL_AUTH_ALLOWLIST_TEST_WHITELISTED_DOMAINS=[])
    def test_no_allowlist_allows_any_email(self):
        self.client.get(self.url, {'email': 'alice@evil.test'})

        self.assertIn('_auth_user_id', self.client.session)
        self.assertTrue(User.objects.filter(username='alice').exists())


class FullNameTestBackend(BaseAuth):
    """
    Stands in for an identity provider which supplies a user's full name but not its components.
    """
    name = 'fullname-test'
    ID_KEY = 'email'

    def auth_complete(self, *args, **kwargs):
        kwargs.update(response={'email': self.data['email'], 'name': self.data['name']}, backend=self)
        return self.strategy.authenticate(*args, **kwargs)

    def get_user_details(self, response):
        return {
            'username': response['email'].split('@')[0],
            'email': response['email'],
            'fullname': response['name'],
        }


@override_settings(
    AUTHENTICATION_BACKENDS=[
        'netbox.tests.test_authentication.FullNameTestBackend',
        'netbox.authentication.ObjectPermissionBackend',
    ],
)
class SocialAuthNamesTestCase(DjangoTestCase):
    """
    social-auth-core 6.0 moved name derivation out of the backends and into the social_names
    pipeline step, which the default pipeline must therefore include (#23661).
    """

    def setUp(self):
        # load_backends() caches the discovered backends in a module-level dict, so isolate the
        # backend overridden above from the remainder of the test suite.
        cache_patcher = patch.dict('social_core.backends.utils.BACKENDSCACHE', {}, clear=True)
        cache_patcher.start()
        self.addCleanup(cache_patcher.stop)

        self.url = reverse('social:complete', args=['fullname-test'])

    def test_first_and_last_name_derived_from_full_name(self):
        self.client.get(self.url, {'email': 'alice@example.com', 'name': 'Alice Liddell'})

        user = User.objects.get(username='alice')
        self.assertEqual(user.first_name, 'Alice')
        self.assertEqual(user.last_name, 'Liddell')
