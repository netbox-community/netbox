import csv
import io
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.context_processors import PermWrapper
from django.contrib.auth.models import AnonymousUser
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils.html import escape

from core.models import ObjectType
from dcim.models import Site
from dcim.tables import SiteTable
from extras.models import CustomLink
from extras.templatetags.custom_links import custom_links
from tenancy.models import Tenant, TenantGroup
from users.models import ObjectPermission
from utilities.template_objects import _load_objects, get_template_objects

User = get_user_model()


class CustomLinkTemplateTagTest(TestCase):
    """
    The custom_links template tag must honor object-level permissions on CustomLink (see #22439).
    """

    @classmethod
    def setUpTestData(cls):
        cls.site = Site.objects.create(name='Site 1', slug='site-1')
        cls.custom_link = CustomLink.objects.create(
            name='Custom Link 1',
            enabled=True,
            weight=100,
            new_window=False,
            link_text='Link 1',
            link_url='http://example.com/'
        )
        cls.custom_link.object_types.set([ObjectType.objects.get_for_model(Site)])

    def render(self, user):
        request = RequestFactory().get('/')
        request.user = user
        context = {
            'request': request,
            'user': user,
            'perms': PermWrapper(user),
        }
        return custom_links(context, self.site)

    def test_no_permission_hides_link(self):
        # A user without the view_customlink permission must not see the link.
        user = User.objects.create_user(username='user1')
        self.assertNotIn('Link 1', self.render(user))

    def test_constrained_permission_hides_link(self):
        # A user granted view_customlink via a constraint that excludes the link must not see it (#22439).
        user = User.objects.create_user(username='user2')
        permission = ObjectPermission.objects.create(
            name='Constrained custom links',
            actions=['view'],
            constraints={'name': 'Some Other Link'}  # Does not match Custom Link 1
        )
        permission.object_types.set([ObjectType.objects.get_for_model(CustomLink)])
        permission.users.set([user])

        # Re-fetch to clear any cached permissions
        user = User.objects.get(pk=user.pk)
        self.assertNotIn('Link 1', self.render(user))

    def test_permitted_link_is_shown(self):
        # A user granted view_customlink covering the link must see it.
        user = User.objects.create_user(username='user3')
        permission = ObjectPermission.objects.create(
            name='Custom links',
            actions=['view'],
            constraints={'name': 'Custom Link 1'}  # Matches Custom Link 1
        )
        permission.object_types.set([ObjectType.objects.get_for_model(CustomLink)])
        permission.users.set([user])

        # Re-fetch to clear any cached permissions
        user = User.objects.get(pk=user.pk)
        self.assertIn('Link 1', self.render(user))


class CustomLinkRequestSanitizationTest(TestCase):
    """
    The custom_links template tag must not expose sensitive request attributes (cookies, headers,
    session state) to custom link templates (see #22607 / CVE-2026-56715).
    """
    SECRET = 'super-secret-session-value'

    @classmethod
    def setUpTestData(cls):
        cls.site = Site.objects.create(name='Site 1', slug='site-1')
        cls.user = User.objects.create_superuser(username='admin')

    def render_link(self, link_text):
        custom_link = CustomLink.objects.create(
            name=f'Custom Link for {link_text!r}',
            enabled=True,
            weight=100,
            new_window=False,
            link_text=link_text,
            link_url='http://example.com/'
        )
        custom_link.object_types.set([ObjectType.objects.get_for_model(Site)])

        request = RequestFactory().get('/dcim/sites/1/?foo=bar')
        request.user = self.user
        request.COOKIES['sessionid'] = self.SECRET
        context = {
            'request': request,
            'user': self.user,
            'perms': PermWrapper(self.user),
        }
        return custom_links(context, self.site)

    def test_cookies_not_exposed(self):
        # A link interpolating request.COOKIES must not leak the session cookie value.
        output = self.render_link("{{ request.COOKIES.get('sessionid') }}")
        self.assertNotIn(self.SECRET, output)

    def test_meta_not_exposed(self):
        # request.META (which carries cookies, auth headers, etc.) must not be accessible.
        output = self.render_link('{{ request.META }}')
        self.assertNotIn(self.SECRET, output)

    def test_headers_not_exposed(self):
        # request.headers must not be accessible.
        output = self.render_link('{{ request.headers }}')
        self.assertNotIn(self.SECRET, output)

    def test_safe_attributes_still_available(self):
        # Benign attributes remain accessible for backward compatibility.
        self.assertIn('/dcim/sites/1/', self.render_link('{{ request.path }}'))
        self.assertIn('bar', self.render_link("{{ request.GET.get('foo') }}"))
        self.assertIn('admin', self.render_link('{{ request.user }}'))


class CustomLinkRenderErrorEscapingTest(TestCase):
    """
    When CustomLink.render() raises, the exception-fallback markup must escape the (attacker-controllable)
    CustomLink name before it is returned via mark_safe() (see NB-3004).
    """

    XSS_NAME = '<img src=x onerror=alert(1)>'
    ESCAPED_NAME = '&lt;img src=x onerror=alert(1)&gt;'

    # Subscripting a string with a nonexistent attribute yields an Undefined, and operating on it raises
    # UndefinedError. These tests depend on Jinja2 quoting the subscript verbatim in that message (currently
    # "'str object' has no attribute '<payload>'"); a change to Jinja2's message format would break them.
    XSS_PAYLOAD = '" ></span><script>alert(1)</script>'
    FAILING_TEMPLATE = f"{{{{ ''['{XSS_PAYLOAD}'] + 1 }}}}"

    @classmethod
    def setUpTestData(cls):
        cls.site = Site.objects.create(name='Site 1', slug='site-1')

    def render(self, user):
        request = RequestFactory().get('/')
        request.user = user
        context = {
            'request': request,
            'user': user,
            'perms': PermWrapper(user),
        }
        return custom_links(context, self.site)

    def make_user_with_view_permission(self, username):
        user = User.objects.create_user(username=username)
        permission = ObjectPermission.objects.create(name=f'{username} custom links', actions=['view'])
        permission.object_types.set([ObjectType.objects.get_for_model(CustomLink)])
        permission.users.set([user])
        # Re-fetch to clear any cached permissions
        return User.objects.get(pk=user.pk)

    def test_render_error_escapes_name(self):
        # A CustomLink whose render() raises must have its name escaped in the error fallback.
        custom_link = CustomLink.objects.create(
            name=self.XSS_NAME,
            enabled=True,
            link_text='{{ 1 / 0 }}',  # Raises ZeroDivisionError during render
            link_url='http://example.com/',
        )
        custom_link.object_types.set([ObjectType.objects.get_for_model(Site)])

        rendered = self.render(self.make_user_with_view_permission('user1'))
        self.assertNotIn(self.XSS_NAME, rendered)
        self.assertIn(self.ESCAPED_NAME, rendered)

    def test_render_error_escapes_grouped_name(self):
        # The grouped-link error fallback must likewise escape the name.
        custom_link = CustomLink.objects.create(
            name=self.XSS_NAME,
            enabled=True,
            group_name='Group 1',
            link_text='{{ 1 / 0 }}',  # Raises ZeroDivisionError during render
            link_url='http://example.com/',
        )
        custom_link.object_types.set([ObjectType.objects.get_for_model(Site)])

        rendered = self.render(self.make_user_with_view_permission('user2'))
        self.assertNotIn(self.XSS_NAME, rendered)
        self.assertIn(self.ESCAPED_NAME, rendered)

    def test_render_error_escapes_exception_message(self):
        # The exception message reproduces the (attacker-controlled) template code, so it must be escaped
        # in the error fallback as well (NB-3311).
        custom_link = CustomLink.objects.create(
            name='Custom Link 1',
            enabled=True,
            link_text=self.FAILING_TEMPLATE,
            link_url='http://example.com/',
        )
        custom_link.object_types.set([ObjectType.objects.get_for_model(Site)])

        rendered = self.render(self.make_user_with_view_permission('user3'))
        self.assertNotIn(self.XSS_PAYLOAD, rendered)
        self.assertIn(escape(self.XSS_PAYLOAD), rendered)

    def test_render_error_escapes_grouped_exception_message(self):
        # The grouped-link error fallback must likewise escape the exception message (NB-3311).
        custom_link = CustomLink.objects.create(
            name='Custom Link 1',
            enabled=True,
            group_name='Group 1',
            link_text=self.FAILING_TEMPLATE,
            link_url='http://example.com/',
        )
        custom_link.object_types.set([ObjectType.objects.get_for_model(Site)])

        rendered = self.render(self.make_user_with_view_permission('user4'))
        self.assertNotIn(self.XSS_PAYLOAD, rendered)
        self.assertIn(escape(self.XSS_PAYLOAD), rendered)


class CustomLinkRestrictedOptInTest(TestCase):
    """
    In legacy mode, a custom link which opts in renders in restricted mode, while others still render in legacy mode.
    """

    @classmethod
    def setUpTestData(cls):
        cls.site = Site.objects.create(name='Site 1', slug='site-1')
        cls.user = User.objects.create_superuser(username='admin')
        site_type = ObjectType.objects.get_for_model(Site)
        for name, restricted in (('Legacy', False), ('Restricted', True)):
            custom_link = CustomLink.objects.create(
                name=name,
                link_text=f'{name} {{{{ object.cf is defined }}}}',
                link_url='http://example.com/',
                restricted=restricted,
            )
            custom_link.object_types.set([site_type])

    def get_request(self):
        request = RequestFactory().get('/dcim/sites/')
        request.user = self.user
        return request

    def test_template_tag(self):
        request = self.get_request()
        output = custom_links({'request': request, 'user': request.user, 'perms': PermWrapper(request.user)}, self.site)
        self.assertIn('>Legacy True</a>', output)
        self.assertIn('>Restricted False</a>', output)

    def test_table(self):
        table = SiteTable(Site.objects.all())
        table.context = {'request': self.get_request()}
        table.paginate(per_page=10)
        row = table.page.object_list[0]
        self.assertIn('>Legacy True</a>', row.get_cell('cl_Legacy'))
        self.assertIn('>Restricted False</a>', row.get_cell('cl_Restricted'))


@override_settings(TEMPLATE_RENDERING={'custom_links': 'restricted'})
class CustomLinkRestrictedRenderingTest(TestCase):

    @classmethod
    def setUpTestData(cls):
        tenant_group = TenantGroup.objects.create(name='Tenant Group 1', slug='corp')
        tenant = Tenant.objects.create(name='Tenant 1', slug='tenant-1', group=tenant_group)
        cls.sites = (
            Site.objects.create(name='Site 1', slug='site-1', tenant=tenant),
            Site.objects.create(name='Site 2', slug='site-2'),
            Site.objects.create(name='Site 3', slug='site-3'),
        )
        cls.user = User.objects.create_user(username='user1')
        for model, actions in ((Site, ['view']), (CustomLink, ['view']), (Tenant, ['view']), (TenantGroup, ['view'])):
            permission = ObjectPermission.objects.create(name=f'{model.__name__} permission', actions=actions)
            permission.object_types.set([ObjectType.objects.get_for_model(model)])
            permission.users.set([cls.user])

    def get_request(self):
        request = RequestFactory().get('/dcim/sites/', {'foo': 'bar'})
        request.user = User.objects.get(pk=self.user.pk)
        return request

    def render_link(self, link_text):
        custom_link = CustomLink.objects.create(
            name='Custom Link 1', enabled=True, link_text=link_text, link_url='http://example.com/'
        )
        custom_link.object_types.set([ObjectType.objects.get_for_model(Site)])
        request = self.get_request()
        context = {'request': request, 'user': request.user, 'perms': PermWrapper(request.user)}
        return custom_links(context, self.sites[0])

    def test_context(self):
        cases = (
            ('{{ object.name }} {{ object.status.value }}', 'Site 1 active'),
            ('{{ object.tenant.group.slug }}', 'corp'),
            ('{{ user.username }}', 'user1'),
            ('{{ user.is_authenticated }} {{ user.is_superuser }}', 'True False'),
            ('{% if user.is_authenticated %}in{% endif %}{% if not user.is_superuser %} user{% endif %}', 'in user'),
            ('{{ perms.dcim.view_site }} {{ perms.dcim.change_site }}', 'True False'),
            ("{{ perms['dcim']['view_site'] }} {{ 'dcim.view_site' in perms }}", 'True True'),
            ('{{ request.path }} {{ request.GET.foo }}', '/dcim/sites/ bar'),
            ('{{ query("dcim.site").count() }}', '3'),
        )
        for link_text, expected in cases:
            with self.subTest(link_text=link_text):
                try:
                    self.assertIn(f'>{expected}</a>', self.render_link(link_text))
                finally:
                    CustomLink.objects.all().delete()

    def test_context_without_auth_processor(self):
        # Restricted links don't depend on the user and perms provided by the auth context processor
        custom_link = CustomLink.objects.create(name='Link 1', link_text='{{ user.username }}', link_url='/')
        custom_link.object_types.set([ObjectType.objects.get_for_model(Site)])
        self.assertIn('>user1</a>', custom_links({'request': self.get_request()}, self.sites[0]))

    def test_permission_in_unpermitted_app(self):
        output = self.render_link('{% if perms.circuits.view_circuit %}yes{% else %}no{% endif %}')
        self.assertIn('>no</a>', output)

    def test_permission_attributes_not_reachable(self):
        # Attributes are looked up as permissions, so the wrapped user can't be reached
        self.assertIn('>False</a>', self.render_link('{{ perms.dcim.app_label }}'))
        CustomLink.objects.all().delete()
        output = self.render_link('{{ perms.dcim.user.username }}')
        self.assertIn('mdi-alert', output)
        self.assertNotIn('user1', output)

    def test_restricted_access(self):
        output = self.render_link('{{ object._model }}')
        self.assertIn('mdi-alert', output)
        self.assertIn('not permitted', output)

    def test_table_column(self):
        custom_link_type = ObjectType.objects.get_for_model(Site)
        for name, link_text in (('Link 1', '{{ object.name }}'), ('Link 2', '{{ object.tenant.name }}')):
            custom_link = CustomLink.objects.create(name=name, enabled=True, link_text=link_text, link_url='/')
            custom_link.object_types.set([custom_link_type])
        table = SiteTable(Site.objects.order_by('name'))
        table.context = {'request': self.get_request()}
        table.paginate(per_page=2)

        with patch('utilities.template_objects._load_objects', wraps=_load_objects) as load_objects:
            cells = [
                (row.get_cell('cl_Link 1'), row.get_cell('cl_Link 2')) for row in table.page.object_list
            ]
        self.assertIn('>Site 1</a>', cells[0][0])
        self.assertIn('>Tenant 1</a>', cells[0][1])
        self.assertIn('>Site 2</a>', cells[1][0])
        # The records on the page are serialized at once, for both columns
        self.assertEqual([len(call.args[1]) for call in load_objects.call_args_list], [2])

    @patch('netbox.tables.columns.TEMPLATE_OBJECTS_CHUNK_SIZE', 2)
    def test_table_export(self):
        custom_link = CustomLink.objects.create(
            name='Link 1', enabled=True, link_text='x', link_url='/{{ object.slug }}'
        )
        custom_link.object_types.set([ObjectType.objects.get_for_model(Site)])
        table = SiteTable(Site.objects.order_by('name'))
        table.context = {'request': self.get_request()}

        with patch('utilities.template_objects._load_objects', wraps=_load_objects) as load_objects:
            values = [row.get_cell_value('cl_Link 1') for row in table.rows]
        self.assertEqual(values, ['/site-1', '/site-2', '/site-3'])
        # An unpaginated table is serialized in chunks
        self.assertEqual([len(call.args[1]) for call in load_objects.call_args_list], [2, 1])

    def test_table_render_state_follows_request(self):
        custom_link = CustomLink.objects.create(
            name='Link 1', enabled=True, link_text='{{ object.name }}', link_url='/'
        )
        custom_link.object_types.set([ObjectType.objects.get_for_model(Site)])
        table = SiteTable(Site.objects.order_by('name'))
        table.context = {}
        table.paginate(per_page=3)
        self.assertIn('requires a user', table.page.object_list[0].get_cell('cl_Link 1'))
        # The render state created without a request isn't retained
        table.context = {'request': self.get_request()}
        self.assertIn('>Site 1</a>', table.page.object_list[0].get_cell('cl_Link 1'))

    @patch('netbox.tables.columns.TEMPLATE_OBJECTS_CHUNK_SIZE', 2)
    def test_table_export_from_list(self):
        custom_link = CustomLink.objects.create(
            name='Link 1', enabled=True, link_text='x', link_url='/{{ object.slug }}'
        )
        custom_link.object_types.set([ObjectType.objects.get_for_model(Site)])
        table = SiteTable(list(Site.objects.order_by('name')))
        table.context = {'request': self.get_request()}

        with patch('utilities.template_objects._load_objects', wraps=_load_objects) as load_objects:
            values = [row.get_cell_value('cl_Link 1') for row in table.rows]
        self.assertEqual(values, ['/site-1', '/site-2', '/site-3'])
        # A table built from a list is also serialized in chunks
        self.assertEqual([len(call.args[1]) for call in load_objects.call_args_list], [2, 1])

    @patch('netbox.tables.columns.TEMPLATE_OBJECTS_CHUNK_SIZE', 2)
    def test_table_export_view(self):
        custom_link = CustomLink.objects.create(
            name='Link 1', enabled=True, link_text='x', link_url='/{{ object.slug }}'
        )
        custom_link.object_types.set([ObjectType.objects.get_for_model(Site)])
        # Enough sites that the last page doesn't absorb the others as orphans
        Site.objects.bulk_create([Site(name=f'Site {i}', slug=f'site-{i}') for i in range(4, 10)])
        self.client.force_login(self.user)

        # Export all sites, beyond the first page of the table
        with patch('utilities.template_objects._load_objects', wraps=_load_objects) as load_objects:
            response = self.client.get(reverse('dcim:site_list'), {
                'export': '', 'export_format': 'csv', 'per_page': 1,
            })
            content = b''.join(response.streaming_content) if response.streaming else response.content
        self.assertEqual(response.status_code, 200)
        rows = csv.DictReader(io.StringIO(content.decode('utf-8-sig')))
        self.assertEqual([row['Link 1'] for row in rows], [f'/site-{i}' for i in range(1, 10)])
        # The page is serialized at once, and the records following it in chunks
        self.assertEqual([len(call.args[1]) for call in load_objects.call_args_list], [1, 2, 2, 2, 2])

    @override_settings(EXEMPT_VIEW_PERMISSIONS=['*'])
    def test_table_anonymous_user(self):
        custom_link = CustomLink.objects.create(
            name='Link 1',
            enabled=True,
            link_text=(
                '{{ user.username }}|{{ object.tenant.name }}|{{ user.is_authenticated }}|{{ user.is_superuser }}'
            ),
            link_url='/',
        )
        custom_link.object_types.set([ObjectType.objects.get_for_model(Site)])
        table = SiteTable(Site.objects.order_by('name'))
        request = RequestFactory().get('/dcim/sites/')
        request.user = AnonymousUser()
        table.context = {'request': request}
        table.paginate(per_page=3)
        # The link renders on behalf of the anonymous user
        self.assertIn('>|Tenant 1|False|False</a>', table.page.object_list[0].get_cell('cl_Link 1'))

    def test_table_record_not_permitted(self):
        ObjectPermission.objects.filter(name='Site permission').update(constraints={'slug': 'site-2'})
        custom_link = CustomLink.objects.create(
            name='Link 1', enabled=True, link_text='{{ object.name }}', link_url='/'
        )
        custom_link.object_types.set([ObjectType.objects.get_for_model(Site)])
        table = SiteTable(Site.objects.order_by('name'))
        table.context = {'request': self.get_request()}
        table.paginate(per_page=3)
        cells = [row.get_cell('cl_Link 1') for row in table.page.object_list]
        self.assertIn('permission', cells[0])
        self.assertIn('>Site 2</a>', cells[1])

    def test_table_load_failure(self):
        custom_link = CustomLink.objects.create(
            name='Link 1', enabled=True, link_text='{{ object.name }}', link_url='/'
        )
        custom_link.object_types.set([ObjectType.objects.get_for_model(Site)])
        table = SiteTable(Site.objects.order_by('name'))
        table.context = {'request': self.get_request()}
        table.paginate(per_page=3)
        calls = []

        def fail_once(*args, **kwargs):
            calls.append(args)
            if len(calls) == 1:
                raise RuntimeError('Load failed')
            return get_template_objects(*args, **kwargs)

        with patch('netbox.tables.columns.get_template_objects', side_effect=fail_once):
            cells = [row.get_cell('cl_Link 1') for row in table.page.object_list]
        self.assertIn('Load failed', cells[0])
        # A failed load isn't retained, so the next record loads the batch again rather than reporting it as hidden
        self.assertIn('>Site 2</a>', cells[1])
        self.assertIn('>Site 3</a>', cells[2])
        self.assertEqual(len(calls), 2)

    def test_custom_action_permissions(self):
        permission = ObjectPermission.objects.create(name='Render config', actions=['render_config'])
        permission.object_types.set([ObjectType.objects.get_for_model(Site)])
        permission.users.set([self.user])
        self.assertIn('>True</a>', self.render_link('{{ perms.dcim.render_config_site }}'))
