import urllib.parse
from contextlib import contextmanager
from unittest.mock import patch

from django.contrib.contenttypes.models import ContentType
from django.contrib.messages import get_messages
from django.core.exceptions import ImproperlyConfigured
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db.models.signals import pre_delete
from django.http import HttpResponse
from django.template import TemplateDoesNotExist
from django.test import Client, TransactionTestCase, override_settings, tag
from django.urls import reverse
from django.utils import timezone

from core.models import DataFile, DataSource, ObjectChange, ObjectType
from dcim import forms as dcim_forms
from dcim.choices import DeviceStatusChoices, InterfaceTypeChoices, SiteStatusChoices
from dcim.models import Device, DeviceRole, DeviceType, Interface, Manufacturer, ModuleType, Site, VirtualChassis
from dcim.tables import SiteTable
from extras.events import enqueue_event
from extras.models import ImageAttachment, JournalEntry
from extras.validators import CustomValidator
from ipam.choices import VLANStatusChoices
from ipam.models import VLAN, VLANGroup
from ipam.views import VLANGroupVLANsView
from netbox.choices import CSVDelimiterChoices, ImportFormatChoices, ImportMethodChoices
from netbox.constants import EMPTY_TABLE_TEXT
from netbox.search.backends import search_backend
from netbox.views import generic
from users.constants import TOKEN_PREFIX
from users.models import ObjectPermission, Token, User
from utilities.exceptions import AbortRequest
from utilities.testing import TestCase, create_test_device
from utilities.views import get_action_url


class HomeViewTestCase(TestCase):

    def test_home(self):
        url = reverse('home')
        response = self.client.get(url)
        self.assertHttpStatus(response, 200)


class BulkImportViewTabsTestCase(TestCase):
    """
    Verify which bulk import tab is rendered active.
    """

    def test_get_activates_direct_import(self):
        """An initial GET activates the Direct Import tab."""
        self.add_permissions('dcim.add_site')

        response = self.client.get(reverse('dcim:site_bulk_import'))

        self.assertHttpStatus(response, 200)
        content = response.content.decode()
        self.assertIn('<div class="tab-pane show active" id="import-form"', content)
        self.assertIn('<div class="tab-pane show" id="upload-form"', content)

    def test_rejected_upload_activates_its_tab(self):
        """A rejected file upload activates the Upload File tab rather than the default."""
        self.add_permissions('dcim.add_site')
        upload_file = SimpleUploadedFile('sites.csv', b'no delimiters here', content_type='text/plain')

        response = self.client.post(reverse('dcim:site_bulk_import'), {
            'import_method': ImportMethodChoices.UPLOAD,
            'upload_file': upload_file,
            'format': ImportFormatChoices.AUTO,
            'csv_delimiter': CSVDelimiterChoices.AUTO,
        })

        self.assertHttpStatus(response, 200)
        content = response.content.decode()
        self.assertIn('<div class="tab-pane show active" id="upload-form"', content)
        self.assertIn('<div class="tab-pane show" id="import-form"', content)

    def test_rejected_json_upload_reports_on_the_upload_field(self):
        """A malformed JSON upload reports its parse error inside the Upload File tab."""
        self.add_permissions('dcim.add_site')
        upload_file = SimpleUploadedFile('sites.json', b'{', content_type='application/json')

        response = self.client.post(reverse('dcim:site_bulk_import'), {
            'import_method': ImportMethodChoices.UPLOAD,
            'upload_file': upload_file,
            'format': ImportFormatChoices.AUTO,
            'csv_delimiter': CSVDelimiterChoices.AUTO,
        })

        self.assertHttpStatus(response, 200)
        content = response.content.decode()
        self.assertIn('<div class="tab-pane show active" id="upload-form"', content)
        self.assertIn('id="id_upload_file_errors"', content)
        self.assertIn('Invalid JSON data', content)

    def test_rejected_json_data_file_reports_on_the_data_file_field(self):
        """A malformed JSON data file reports its parse error inside the Data File tab."""
        self.add_permissions('dcim.add_site')
        data_source = DataSource.objects.create(
            name='Data Source 1',
            type='local',
            source_url='file:///var/tmp/source1/'
        )
        data_file = DataFile.objects.create(
            source=data_source,
            path='sites.json',
            last_updated=timezone.now(),
            size=1,
            hash='442da078f0111cbdf42f21903724f6597c692535f55bdfbbea758a1ae99ad9e1',
            data=b'{'
        )

        response = self.client.post(reverse('dcim:site_bulk_import'), {
            'import_method': ImportMethodChoices.DATA_FILE,
            'data_source': data_source.pk,
            'data_file': data_file.pk,
            'format': ImportFormatChoices.AUTO,
            'csv_delimiter': CSVDelimiterChoices.AUTO,
        })

        self.assertHttpStatus(response, 200)
        content = response.content.decode()
        self.assertIn('<div class="tab-pane show active" id="datafile-form"', content)
        self.assertIn('id="id_data_file_errors"', content)
        self.assertIn('Invalid JSON data', content)

    def test_unknown_import_method_falls_back_to_direct(self):
        """An unrecognised import method leaves the Direct Import tab active."""
        self.add_permissions('dcim.add_site')

        response = self.client.post(reverse('dcim:site_bulk_import'), {
            'import_method': 'bogus',
            'format': ImportFormatChoices.AUTO,
            'csv_delimiter': CSVDelimiterChoices.AUTO,
        })

        self.assertHttpStatus(response, 200)
        content = response.content.decode()
        self.assertIn('<div class="tab-pane show active" id="import-form"', content)


class BulkImportViewRelatedObjectPermissionsTestCase(TestCase):
    """
    Verify resolution of the permissions required to import related objects.
    """

    def test_public_model_defaults_to_add_permission(self):
        class TestImportView(generic.BulkImportView):
            queryset = DeviceType.objects.all()
            related_object_forms = {'console-ports': dcim_forms.ConsolePortTemplateImportForm}

        self.assertEqual(
            TestImportView()._related_object_permissions,
            {'console-ports': ('dcim.add_consoleporttemplate',)}
        )

    def test_permission_may_be_a_string(self):
        class TestImportView(generic.BulkImportView):
            queryset = DeviceType.objects.all()
            related_object_forms = {'port-mappings': dcim_forms.PortTemplateMappingImportForm}
            related_object_permissions = {'port-mappings': 'dcim.add_frontporttemplate'}

        self.assertEqual(
            TestImportView()._related_object_permissions,
            {'port-mappings': ('dcim.add_frontporttemplate',)}
        )

    def test_private_model_requires_declaration(self):
        class TestImportView(generic.BulkImportView):
            queryset = DeviceType.objects.all()
            related_object_forms = {'port-mappings': dcim_forms.PortTemplateMappingImportForm}

        with self.assertRaises(ImproperlyConfigured):
            TestImportView()


class BulkActionButtonsTestCase(TestCase):
    """
    Verify when list and child object views render their bulk action buttons.
    """

    @classmethod
    def setUpTestData(cls):
        cls.vlan_group = VLANGroup.objects.create(name='VLAN Group 1', slug='vlan-group-1')

    @tag('regression')  # Ref: #23240
    def test_object_list_without_bulk_actions(self):
        """A list view without bulk actions renders no bulk action container."""
        self.add_permissions('core.view_objectchange')

        response = self.client.get(reverse('core:objectchange_list'))

        self.assertHttpStatus(response, 200)
        content = response.content.decode()
        self.assertNotIn('data-sticky-when="selection"', content)

    def test_object_list_with_bulk_actions(self):
        """A list view with a permitted bulk action renders the bulk action container and its button."""
        self.add_permissions('dcim.view_site', 'dcim.change_site')

        response = self.client.get(reverse('dcim:site_list'))

        self.assertHttpStatus(response, 200)
        content = response.content.decode()
        self.assertIn('data-sticky-when="selection"', content)
        self.assertIn('name="_edit"', content)

    @tag('regression')  # Ref: #23240
    def test_object_children_without_bulk_actions(self):
        """A child object view without permitted bulk actions renders no bulk action container."""
        self.add_permissions('ipam.view_vlangroup', 'ipam.add_vlan')

        response = self.client.get(reverse('ipam:vlangroup_vlans', kwargs={'pk': self.vlan_group.pk}))

        self.assertHttpStatus(response, 200)
        content = response.content.decode()
        self.assertNotIn('data-sticky-when="selection"', content)

    def test_object_children_with_bulk_actions(self):
        """A child object view with a permitted bulk action renders the bulk action container and its button."""
        self.add_permissions('ipam.view_vlangroup', 'ipam.change_vlan')

        response = self.client.get(reverse('ipam:vlangroup_vlans', kwargs={'pk': self.vlan_group.pk}))

        self.assertHttpStatus(response, 200)
        content = response.content.decode()
        self.assertIn('data-sticky-when="selection"', content)
        self.assertIn('name="_edit"', content)

    @tag('regression')  # Ref: #23240
    def test_object_children_without_child_model(self):
        """A child object view without a child model renders no bulk action container."""
        self.add_permissions('ipam.view_vlangroup', 'ipam.change_vlangroup')

        with patch.object(VLANGroupVLANsView, 'child_model', None):
            response = self.client.get(reverse('ipam:vlangroup_vlans', kwargs={'pk': self.vlan_group.pk}))

        self.assertHttpStatus(response, 200)
        content = response.content.decode()
        self.assertNotIn('data-sticky-when="selection"', content)

    @tag('regression')  # Ref: #23240
    def test_htmx_table_without_bulk_actions(self):
        """An HTMX table response without bulk actions carries no bulk action button update."""
        self.add_permissions('core.view_objectchange')

        response = self.client.get(reverse('core:objectchange_list'), headers={'HX-Request': 'true'})

        self.assertHttpStatus(response, 200)
        content = response.content.decode()
        self.assertNotIn('hx-swap-oob="outerHTML:.bulk-action-buttons"', content)

    def test_htmx_table_with_bulk_actions(self):
        """An HTMX table response with a permitted bulk action carries the bulk action button update."""
        self.add_permissions('dcim.view_site', 'dcim.change_site')

        response = self.client.get(reverse('dcim:site_list'), headers={'HX-Request': 'true'})

        self.assertHttpStatus(response, 200)
        content = response.content.decode()
        self.assertIn('hx-swap-oob="outerHTML:.bulk-action-buttons"', content)
        self.assertIn('name="_edit"', content)


class ObjectViewTemplateNameTestCase(TestCase):
    """
    Verify how ObjectView resolves its template name.
    """
    def test_explicit_template_name(self):
        view = generic.ObjectView(queryset=Site.objects.all(), template_name='dcim/device.html')
        self.assertEqual(view.get_template_name(), 'dcim/device.html')

    def test_model_template(self):
        view = generic.ObjectView(queryset=Site.objects.all())
        self.assertEqual(view.get_template_name(), 'dcim/site.html')

    @patch('utilities.views.get_template', side_effect=TemplateDoesNotExist('dcim/site.html'))
    def test_generic_template_fallback(self, mock_get_template):
        view = generic.ObjectView(queryset=Site.objects.all())
        self.assertEqual(view.get_template_name(), 'generic/object.html')
        mock_get_template.assert_called_once_with('dcim/site.html')


# TODO: Remove in NetBox v5.0
class ObjectListViewExportDeprecationTestCase(TestCase):
    """
    Verify that the deprecated export methods of ObjectListView raise deprecation warnings. (Ref: #23539)
    """
    def test_export_table(self):
        view = generic.ObjectListView()
        view.queryset = Site.objects.all()

        with self.assertWarnsRegex(DeprecationWarning, r'export_table\(\)'):
            view.export_table(SiteTable(Site.objects.all()))

    def test_export_yaml(self):
        view = generic.ObjectListView()
        view.queryset = DeviceType.objects.all()

        with self.assertWarnsRegex(DeprecationWarning, r'export_yaml\(\)'):
            view.export_yaml()

    def test_override_export_table(self):
        with self.assertWarnsRegex(DeprecationWarning, r'export_table\(\)'):
            class TestListView(generic.ObjectListView):
                def export_table(self, table, columns=None, filename=None, delimiter=None):
                    pass

    def test_override_export_yaml(self):
        with self.assertWarnsRegex(DeprecationWarning, r'export_yaml\(\)'):
            class TestListView(generic.ObjectListView):
                def export_yaml(self):
                    pass


class SearchViewTestCase(TestCase):

    @classmethod
    def setUpTestData(cls):
        sites = (
            Site(name='Site Alpha', slug='alpha', description='Red'),
            Site(name='Site Bravo', slug='bravo', description='Red'),
            Site(name='Site Charlie', slug='charlie', description='Green'),
            Site(name='Site Delta', slug='delta', description='Green'),
            Site(name='Site Echo', slug='echo', description='Blue'),
            Site(name='Site Foxtrot', slug='foxtrot', description='Blue'),
        )
        Site.objects.bulk_create(sites)
        search_backend.cache(sites)

    def test_search(self):
        url = reverse('search')
        response = self.client.get(url)
        self.assertHttpStatus(response, 200)

    def test_search_query(self):
        url = reverse('search')
        params = {
            'q': 'red',
        }
        query = urllib.parse.urlencode(params)

        # Test without view permission
        response = self.client.get(f'{url}?{query}')
        self.assertHttpStatus(response, 200)
        content = str(response.content)
        self.assertIn(EMPTY_TABLE_TEXT, content)

        # Add view permissions & query again. Only matching objects should be listed
        self.add_permissions('dcim.view_site')
        response = self.client.get(f'{url}?{query}')
        self.assertHttpStatus(response, 200)
        content = str(response.content)
        self.assertIn('Site Alpha', content)
        self.assertIn('Site Bravo', content)
        self.assertNotIn('Site Charlie', content)
        self.assertNotIn('Site Delta', content)
        self.assertNotIn('Site Echo', content)
        self.assertNotIn('Site Foxtrot', content)

    def test_search_no_results(self):
        self.add_permissions('dcim.view_site')
        url = reverse('search')
        params = {
            'q': 'xxxxxxxxx',  # Matches nothing
        }
        query = urllib.parse.urlencode(params)

        response = self.client.get(f'{url}?{query}')
        self.assertHttpStatus(response, 200)
        content = str(response.content)
        self.assertIn(EMPTY_TABLE_TEXT, content)


class MediaViewTestCase(TestCase):

    @classmethod
    def setUpTestData(cls):
        site = Site.objects.create(name='Site 1', slug='site-1')
        ct = ContentType.objects.get_for_model(Site)
        cls.image_attachment = ImageAttachment.objects.create(
            object_type=ct,
            object_id=site.pk,
            name='Test Image',
            image='image-attachments/site_1_test.jpg',
            image_height=100,
            image_width=100,
        )

        manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1')
        cls.device_type = DeviceType.objects.create(
            model='Device Type 1',
            slug='device-type-1',
            manufacturer=manufacturer,
            front_image='devicetype-images/front.jpg',
        )
        cls.module_type = ModuleType.objects.create(
            model='Module Type 1',
            manufacturer=manufacturer,
            front_image='moduletype-images/front.jpg',
            rear_image='moduletype-images/rear.jpg',
        )

    def test_media_login_required(self):
        url = reverse('media', kwargs={'path': 'foo.txt'})
        response = Client().get(url)

        # Unauthenticated request should redirect to login page
        self.assertHttpStatus(response, 302)

    @override_settings(LOGIN_REQUIRED=False)
    def test_media_login_not_required(self):
        url = reverse('media', kwargs={'path': 'foo.txt'})
        response = Client().get(url)

        # Unauthenticated request should return a 404 (not found)
        self.assertHttpStatus(response, 404)

    @override_settings(LOGIN_REQUIRED=True)
    def test_media_token_authentication(self):
        token = Token.objects.create(version=2, user=self.user)
        url = reverse('media', kwargs={'path': 'foo.txt'})
        response = Client().get(url, HTTP_AUTHORIZATION=f'Bearer {TOKEN_PREFIX}{token.key}.{token.token}')

        # Token-authenticated request should return a 404 (not found) rather than redirect to the login page
        self.assertHttpStatus(response, 404)

    def test_image_attachment_with_permission(self):
        self.add_permissions('extras.view_imageattachment')
        url = reverse('media', kwargs={'path': self.image_attachment.image.name})
        with patch('netbox.views.misc.serve', return_value=HttpResponse(status=200)):
            response = self.client.get(url)
        self.assertHttpStatus(response, 200)
        self.assertEqual(response['Content-Security-Policy'], "sandbox; default-src 'none'")
        self.assertEqual(response['X-Content-Type-Options'], "nosniff")

    def test_image_attachment_without_permission(self):
        url = reverse('media', kwargs={'path': self.image_attachment.image.name})
        response = self.client.get(url)
        self.assertHttpStatus(response, 404)

    def test_image_attachment_traversal_without_permission(self):
        # A traversal path that normalizes to a protected directory must still be denied.
        traversal_path = 'foo/../' + self.image_attachment.image.name
        url = reverse('media', kwargs={'path': traversal_path})
        response = self.client.get(url)
        self.assertHttpStatus(response, 404)

    def test_device_type_with_permission(self):
        self.add_permissions('dcim.view_devicetype')
        url = reverse('media', kwargs={'path': self.device_type.front_image.name})
        with patch('netbox.views.misc.serve', return_value=HttpResponse(status=200)):
            response = self.client.get(url)
        self.assertHttpStatus(response, 200)
        self.assertEqual(response['Content-Security-Policy'], "sandbox; default-src 'none'")
        self.assertEqual(response['X-Content-Type-Options'], "nosniff")

    def test_device_type_without_permission(self):
        url = reverse('media', kwargs={'path': self.device_type.front_image.name})
        response = self.client.get(url)
        self.assertHttpStatus(response, 404)

    def test_device_type_traversal_without_permission(self):
        # A traversal path that normalizes to a protected directory must still be denied.
        traversal_path = 'foo/../' + self.device_type.front_image.name
        url = reverse('media', kwargs={'path': traversal_path})
        response = self.client.get(url)
        self.assertHttpStatus(response, 404)

    def test_module_type_with_permission(self):
        """
        A user who can view a module type should receive both of its images.
        """
        self.add_permissions('dcim.view_moduletype')
        for image in (self.module_type.front_image, self.module_type.rear_image):
            url = reverse('media', kwargs={'path': image.name})
            with patch('netbox.views.misc.serve', return_value=HttpResponse(status=200)):
                response = self.client.get(url)
            self.assertHttpStatus(response, 200)
            self.assertEqual(response['Content-Security-Policy'], "sandbox; default-src 'none'")
            self.assertEqual(response['X-Content-Type-Options'], "nosniff")

    def test_module_type_without_permission(self):
        """
        A user who cannot view a module type should get a 404 for its image.
        """
        # serve() is stubbed because it would 404 anyway, the fixture files not being on disk
        url = reverse('media', kwargs={'path': self.module_type.front_image.name})
        with patch('netbox.views.misc.serve', return_value=HttpResponse(status=200)) as serve:
            response = self.client.get(url)
        self.assertHttpStatus(response, 404)
        serve.assert_not_called()

    def test_module_type_traversal_without_permission(self):
        """
        A traversal path that normalizes to a module type image should still be denied.
        """
        traversal_path = 'foo/../' + self.module_type.front_image.name
        url = reverse('media', kwargs={'path': traversal_path})
        with patch('netbox.views.misc.serve', return_value=HttpResponse(status=200)) as serve:
            response = self.client.get(url)
        self.assertHttpStatus(response, 404)
        serve.assert_not_called()

    def test_module_type_with_constrained_permission(self):
        """
        A constrained view permission should serve only the images of the module types it covers.
        """
        hidden_type = ModuleType.objects.create(
            model='Module Type 2',
            manufacturer=self.module_type.manufacturer,
            front_image='moduletype-images/hidden.jpg',
        )
        obj_perm = ObjectPermission(
            name='Test permission',
            actions=['view'],
            constraints={'pk': self.module_type.pk},
        )
        obj_perm.save()
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(ModuleType))

        with patch('netbox.views.misc.serve', return_value=HttpResponse(status=200)) as serve:
            response = self.client.get(reverse('media', kwargs={'path': self.module_type.front_image.name}))
            self.assertHttpStatus(response, 200)
            response = self.client.get(reverse('media', kwargs={'path': hidden_type.front_image.name}))
            self.assertHttpStatus(response, 404)
        serve.assert_called_once()


class DeleteAtomicityMixin:
    """
    Scenario shared by the transactional and autocommit variants of the ObjectDeleteView
    atomicity test (Ref: #22934).

    Core's pre_delete handler detaches each member device of a virtual chassis (clearing its
    virtual_chassis) ahead of the deletion itself, so a deletion aborted by a later pre_delete
    receiver must roll that write back. Otherwise it commits while the deletion's queued events
    are discarded, leaving a committed change which dispatches no events.
    """

    def create_virtual_chassis(self):
        site = Site.objects.create(name='Site 1', slug='site-1')
        role = DeviceRole.objects.create(name='Device Role 1', slug='device-role-1')
        manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1')
        device_type = DeviceType.objects.create(
            manufacturer=manufacturer, model='Device Type 1', slug='device-type-1'
        )
        virtual_chassis = VirtualChassis.objects.create(name='Virtual Chassis 1')
        device = Device.objects.create(
            name='Device 1', site=site, role=role, device_type=device_type,
            virtual_chassis=virtual_chassis, vc_position=1, vc_priority=10
        )

        return virtual_chassis, device

    def delete_virtual_chassis(self, virtual_chassis):
        """
        Submit the deletion, aborting it from a pre_delete receiver (as a plugin's might) which fires
        after core's handler has detached the member. A write ahead of VirtualChassis.delete() is
        covered only by the view's atomic block, not the model's or the collector's.
        """
        def abort(sender, instance, **kwargs):
            raise AbortRequest("Aborted by receiver")

        original_delete = VirtualChassis.delete

        def delete(instance, *args, **kwargs):
            instance.members.update(vc_priority=None)
            return original_delete(instance, *args, **kwargs)

        pre_delete.connect(abort, sender=VirtualChassis)
        try:
            with patch.object(VirtualChassis, 'delete', delete):
                return self.client.post(
                    get_action_url(VirtualChassis, action='delete', kwargs={'pk': virtual_chassis.pk}),
                    data={'confirm': True}
                )
        finally:
            pre_delete.disconnect(abort, sender=VirtualChassis)

    def assertDeleteRolledBack(self, virtual_chassis, device):
        self.assertTrue(VirtualChassis.objects.filter(pk=virtual_chassis.pk).exists())
        device.refresh_from_db()
        self.assertEqual(device.virtual_chassis_id, virtual_chassis.pk)
        self.assertEqual(device.vc_position, 1)
        self.assertEqual(device.vc_priority, 10)
        self.assertFalse(ObjectChange.objects.filter(
            changed_object_type=ContentType.objects.get_for_model(VirtualChassis),
            changed_object_id=virtual_chassis.pk,
        ).exists())


class RolledBackWriteEventQueueTestCase(DeleteAtomicityMixin, TestCase):
    """
    Verify that UI views which roll back a write transaction and return a normal response
    discard any events queued during the aborted transaction. (Ref: #22934)
    """
    @contextmanager
    def assertNoEventsDispatched(self, expect_queued=True):
        """
        Assert that no queued events are flushed to the events pipeline while within this block.

        Unless expect_queued is disabled, also assert that at least one event *was* queued, so a
        test cannot pass merely because nothing ever reached the queue (e.g. if the order in which
        objects are processed changes, and the abort comes to precede the first event).
        """
        with patch('core.signals.enqueue_event', side_effect=enqueue_event) as enqueue:
            with patch('netbox.context_managers.flush_events') as flush_events:
                yield
        flush_events.assert_not_called()
        if expect_queued:
            self.assertGreater(enqueue.call_count, 0, "No events were queued; nothing was cleared")

    def test_bulk_create_view_rollback(self):
        # A bulk create which trips a uniqueness constraint partway through must not dispatch
        # created events for the objects written before the abort.
        group = VLANGroup.objects.create(name='Test Group', slug='test-group')
        VLAN.objects.create(group=group, vid=101, name='VLAN-101')
        self.add_permissions('ipam.add_vlan', 'ipam.view_vlan', 'ipam.view_vlangroup')

        with self.assertNoEventsDispatched():
            response = self.client.post(reverse('ipam:vlan_bulk_add'), data={
                'pattern': '100,101',
                'group': group.pk,
                'name': 'VLAN-{vid}',
                'status': VLANStatusChoices.STATUS_ACTIVE,
            })
        self.assertHttpStatus(response, 200)

        # The transaction was rolled back, so VID 100 must not exist
        self.assertFalse(VLAN.objects.filter(group=group, vid=100).exists())

    @override_settings(
        PROTECTION_RULES={'dcim.site': [CustomValidator({'status': {'eq': SiteStatusChoices.STATUS_DECOMMISSIONING}})]}
    )
    def test_bulk_delete_view_rollback_abortrequest(self):
        # A bulk delete aborted by a protection rule must not dispatch deleted events for the
        # objects deleted before the abort.
        site_a = Site.objects.create(
            name='Site A', slug='site-a', status=SiteStatusChoices.STATUS_DECOMMISSIONING
        )
        site_b = Site.objects.create(name='Site B', slug='site-b', status=SiteStatusChoices.STATUS_ACTIVE)
        self.add_permissions('dcim.delete_site', 'dcim.view_site')

        with self.assertNoEventsDispatched():
            self.client.post(reverse('dcim:site_bulk_delete'), data={
                'pk': [site_a.pk, site_b.pk],
                'confirm': True,
                '_confirm': True,
            })

        # Both sites must still exist
        self.assertEqual(Site.objects.filter(pk__in=[site_a.pk, site_b.pk]).count(), 2)

    def test_bulk_delete_view_rollback_protectederror(self):
        # A bulk delete aborted by a dependent object must not dispatch deleted events for the
        # objects deleted before the abort.
        manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1')
        device_types = (
            DeviceType(manufacturer=manufacturer, model='Device Type 1', slug='device-type-1'),
            DeviceType(manufacturer=manufacturer, model='Device Type 2', slug='device-type-2'),
        )
        DeviceType.objects.bulk_create(device_types)
        site = Site.objects.create(name='Site 1', slug='site-1')
        role = DeviceRole.objects.create(name='Device Role 1', slug='device-role-1')
        Device.objects.create(name='Device 1', site=site, role=role, device_type=device_types[1])
        self.add_permissions('dcim.delete_devicetype', 'dcim.view_devicetype')

        with self.assertNoEventsDispatched():
            self.client.post(reverse('dcim:devicetype_bulk_delete'), data={
                'pk': [dt.pk for dt in device_types],
                'confirm': True,
                '_confirm': True,
            })

        # Both device types must still exist
        self.assertEqual(DeviceType.objects.count(), 2)

    @override_settings(
        PROTECTION_RULES={'dcim.device': [CustomValidator({'status': {'eq': DeviceStatusChoices.STATUS_OFFLINE}})]}
    )
    def test_object_delete_view_rollback_abortrequest(self):
        # A cascading delete aborted by a protection rule on the parent must not dispatch deleted
        # events for the children collected before the abort. Django's collector deletes dependent
        # objects first, so the interface's pre_delete handler queues an event before the device's
        # protection rule trips.
        site = Site.objects.create(name='Site 1', slug='site-1')
        role = DeviceRole.objects.create(name='Device Role 1', slug='device-role-1')
        manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1')
        device_type = DeviceType.objects.create(
            manufacturer=manufacturer, model='Device Type 1', slug='device-type-1'
        )
        device = Device.objects.create(
            name='Device 1', site=site, role=role, device_type=device_type,
            status=DeviceStatusChoices.STATUS_ACTIVE
        )
        interface = Interface.objects.create(device=device, name='eth0', type=InterfaceTypeChoices.TYPE_VIRTUAL)
        self.add_permissions('dcim.delete_device', 'dcim.view_device')

        with self.assertNoEventsDispatched():
            self.client.post(get_action_url(Device, action='delete', kwargs={'pk': device.pk}), data={
                'confirm': True,
            })

        # Both the device and its interface must still exist
        self.assertTrue(Device.objects.filter(pk=device.pk).exists())
        self.assertTrue(Interface.objects.filter(pk=interface.pk).exists())

    def test_object_delete_view_rollback_is_atomic(self):
        # An aborted delete must not leave behind writes performed earlier in the deletion. Without
        # the view's atomic block, the write made ahead of VirtualChassis.delete() survives within
        # the harness' transaction and the assertions below fail. The committed symptom itself is
        # covered by DeleteAtomicityTestCase below.
        virtual_chassis, device = self.create_virtual_chassis()
        self.add_permissions('dcim.delete_virtualchassis', 'dcim.view_virtualchassis')

        with self.assertNoEventsDispatched():
            self.delete_virtual_chassis(virtual_chassis)

        self.assertDeleteRolledBack(virtual_chassis, device)

    def test_object_delete_view_rollback_protectederror(self):
        # A delete aborted by a dependent object must not dispatch any events. Nothing is queued
        # today, as the collector raises before any pre_delete signal fires; assert the queue is
        # clear regardless, so correctness does not rest on Django's collection order.
        manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1')
        device_type = DeviceType.objects.create(
            manufacturer=manufacturer, model='Device Type 1', slug='device-type-1'
        )
        site = Site.objects.create(name='Site 1', slug='site-1')
        role = DeviceRole.objects.create(name='Device Role 1', slug='device-role-1')
        Device.objects.create(name='Device 1', site=site, role=role, device_type=device_type)
        self.add_permissions('dcim.delete_devicetype', 'dcim.view_devicetype')

        with self.assertNoEventsDispatched(expect_queued=False):
            self.client.post(get_action_url(DeviceType, action='delete', kwargs={'pk': device_type.pk}), data={
                'confirm': True,
            })

        self.assertTrue(DeviceType.objects.filter(pk=device_type.pk).exists())


class DeleteAtomicityTestCase(DeleteAtomicityMixin, TransactionTestCase):
    """
    Exercise the autocommit path, which TestCase cannot reach: it wraps every test in a
    transaction, so a write which escapes the view's rollback is rolled back with the test and
    stays invisible to the assertions. Outside a transaction, a write performed earlier in the
    deletion genuinely commits unless the deletion runs in an atomic block. (Ref: #22934)

    Note: TransactionTestCase teardown flushes all tables, which removes rows seeded by data
    migrations from a --keepdb database (e.g. the dcim.0206 ModuleTypeProfiles). A fresh test
    database restores them.
    """
    def setUp(self):
        # A superuser, rather than the object permissions granted by utilities.testing.TestCase:
        # this case covers transaction handling, not permission enforcement.
        self.user = User.objects.create_user(username='testuser', is_superuser=True)
        self.client = Client()
        self.client.force_login(self.user)

    def test_object_delete_view_rollback_is_atomic(self):
        virtual_chassis, device = self.create_virtual_chassis()

        self.delete_virtual_chassis(virtual_chassis)

        # Without the view's atomic block, the member device's cleared vc_priority commits here,
        # leaving a change which dispatches no events
        self.assertDeleteRolledBack(virtual_chassis, device)


class ProtectedObjectsMessageTestCase(TestCase):
    """
    The error message for a deletion prevented by dependent objects must name only those dependent objects which the
    user is permitted to view. (Ref: #23398)
    """

    @classmethod
    def setUpTestData(cls):
        cls.devices = (
            create_test_device('Device 1'),
            create_test_device('Device 2'),
        )
        cls.device_type = cls.devices[0].device_type

    def setUp(self):
        super().setUp()
        self.add_permissions('dcim.view_devicetype', 'dcim.delete_devicetype')

        # Permit viewing only the first Device
        obj_perm = ObjectPermission.objects.create(
            name='View Device 1', actions=['view'], constraints={'pk': self.devices[0].pk}
        )
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(Device))

    def assertProtectedObjectsMessage(self, response):
        self.assertHttpStatus(response, 302)
        self.assertEqual([str(m) for m in get_messages(response.wsgi_request)], [
            f'Unable to delete <strong>Device Type 1</strong>. 2 dependent objects were found: '
            f'<a href="{self.devices[0].get_absolute_url()}">Device 1</a>, '
            '1 object you do not have permission to view'
        ])

    def test_get_object_delete_view(self):
        url = get_action_url(DeviceType, action='delete', kwargs={'pk': self.device_type.pk})
        self.assertProtectedObjectsMessage(self.client.get(url))

    def test_post_object_delete_view(self):
        url = get_action_url(DeviceType, action='delete', kwargs={'pk': self.device_type.pk})
        self.assertProtectedObjectsMessage(self.client.post(url, data={'confirm': True}))

    def test_post_bulk_delete_view(self):
        response = self.client.post(reverse('dcim:devicetype_bulk_delete'), data={
            'pk': [self.device_type.pk],
            'confirm': True,
            '_confirm': True,
        })
        self.assertProtectedObjectsMessage(response)


class ObjectDeleteReturnURLTestCase(TestCase):
    """
    After deleting an object, the delete view must redirect only to a local return URL. (Ref: #23583)
    """

    def setUp(self):
        super().setUp()
        self.add_permissions('dcim.view_site', 'dcim.delete_site')

    def test_unsafe_return_url_ignored(self):
        for i, return_url in enumerate(('//example.com', '/\\example.com'), start=1):
            with self.subTest(return_url=return_url):
                site = Site.objects.create(name=f'Site {i}', slug=f'site-{i}')
                url = reverse('dcim:site_delete', kwargs={'pk': site.pk})
                response = self.client.post(url, data={'confirm': True, 'return_url': return_url})
                self.assertHttpStatus(response, 302)
                self.assertEqual(response['Location'], reverse('dcim:site_list'))
                self.assertFalse(Site.objects.filter(pk=site.pk).exists())

    def test_local_return_url_followed(self):
        site = Site.objects.create(name='Site 1', slug='site-1')
        url = reverse('dcim:site_delete', kwargs={'pk': site.pk})
        return_url = reverse('dcim:region_list')
        response = self.client.post(url, data={'confirm': True, 'return_url': return_url})
        self.assertHttpStatus(response, 302)
        self.assertEqual(response['Location'], return_url)
        self.assertFalse(Site.objects.filter(pk=site.pk).exists())

    def test_local_return_url_precedes_get_return_url_override(self):
        """
        JournalEntryDeleteView overrides get_return_url() and ignores return_url. The delete view must check
        return_url itself, or the user lands on the parent object's journal tab.
        """
        self.add_permissions('extras.delete_journalentry')
        site = Site.objects.create(name='Site 1', slug='site-1')
        journal_entry = JournalEntry.objects.create(assigned_object=site, created_by=self.user, comments='Entry')
        url = reverse('extras:journalentry_delete', kwargs={'pk': journal_entry.pk})
        return_url = reverse('extras:journalentry_list')
        response = self.client.post(url, data={'confirm': True, 'return_url': return_url})
        self.assertHttpStatus(response, 302)
        self.assertEqual(response['Location'], return_url)
        self.assertFalse(JournalEntry.objects.filter(pk=journal_entry.pk).exists())
