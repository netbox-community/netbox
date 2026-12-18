import uuid
from unittest import skipIf

from django.conf import settings
from django.db import transaction
from django.test import RequestFactory, TestCase, override_settings

from circuits.models import Circuit, CircuitTermination, CircuitType, Provider
from core.models import ObjectChange, ObjectType
from core.signals import _signals_received
from dcim.choices import InterfaceTypeChoices
from dcim.models import Device, Interface, Location, MACAddress, Platform, Site, VirtualChassis
from extras.models import Bookmark, ConfigContext, Subscription
from ipam.models import IPAddress
from netbox.context_managers import event_tracking
from netbox.models.deletion import ConfirmCollector
from netbox.tests.dummy_plugin.models import DummyNetBoxModel
from users.models import User
from utilities.testing import create_test_device


class ModelTestCase(TestCase):

    def test_get_absolute_url(self):
        m = ObjectChange()
        m.pk = 123

        self.assertEqual(m.get_absolute_url(), f'/core/changelog/{m.pk}/')

    @skipIf('netbox.tests.dummy_plugin' not in settings.PLUGINS, "dummy_plugin not in settings.PLUGINS")
    def test_get_absolute_url_plugin(self):
        m = DummyNetBoxModel()
        m.pk = 123

        self.assertEqual(m.get_absolute_url(), f'/plugins/dummy-plugin/netboxmodel/{m.pk}/')


class DeleteMixinTestCase(TestCase):

    def test_delete_unsaved_instance_raises_value_error(self):
        """Deleting an instance with no primary key raises ValueError."""
        site = Site(name='Site 1', slug='site-1')
        with self.assertRaises(ValueError):
            site.delete()


class UnmanagedModelsRouter:
    """
    Reports the given models (and their automatic many-to-many tables) as stored outside every database, as a
    branch's connection does for models which are not branched.
    """
    def __init__(self, *models):
        self.models = models

    def allow_migrate(self, db, app_label, model_name=None, model=None, **hints):
        if model is not None and (model in self.models or model._meta.auto_created in self.models):
            return False
        return None


class DeletionScopeTestCase(TestCase):
    """
    A deletion must not delete or update related objects whose model is not managed in its database (#24043).
    """

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(username='testuser')

    def setUp(self):
        # Start and end with no deletions recorded, as a request would
        _signals_received.pre_delete = set()
        self.addCleanup(setattr, _signals_received, 'pre_delete', set())
        self.site = Site.objects.create(name='Site 1', slug='site-1')
        self.request = RequestFactory().get('/')
        self.request.id = uuid.uuid4()
        self.request.user = self.user

    def assertRelatedObjectsKept(self, delete):
        site_id = self.site.pk
        object_type = ObjectType.objects.get_for_model(Site)
        Bookmark.objects.create(object_type=object_type, object_id=site_id, user=self.user)
        Subscription.objects.create(object_type=object_type, object_id=site_id, user=self.user)
        location = Location.objects.create(site=self.site, name='Location 1', slug='location-1')
        config_context = ConfigContext.objects.create(name='Config Context 1', data={})
        config_context.sites.add(self.site)
        router = UnmanagedModelsRouter(Bookmark, Subscription, Location, ConfigContext)

        # Roll back the deletion, which leaves rows referring to the site
        with transaction.atomic():
            with override_settings(DATABASE_ROUTERS=[router]):
                delete()

            self.assertFalse(Site.objects.filter(pk=site_id).exists())
            self.assertTrue(Bookmark.objects.filter(object_type=object_type, object_id=site_id).exists())
            self.assertTrue(Subscription.objects.filter(object_type=object_type, object_id=site_id).exists())
            self.assertTrue(Location.objects.filter(pk=location.pk, site_id=site_id).exists())
            self.assertTrue(config_context.sites.through.objects.filter(site_id=site_id).exists())
            transaction.set_rollback(True)

    def test_delete(self):
        self.assertRelatedObjectsKept(self.site.delete)

    def test_delete_with_request(self):
        def delete():
            with event_tracking(self.request):
                self.site.delete()

        self.assertRelatedObjectsKept(delete)

    def test_queryset_delete(self):
        self.assertRelatedObjectsKept(Site.objects.filter(pk=self.site.pk).delete)

    def test_confirm_collector(self):
        location = Location.objects.create(site=self.site, name='Location 1', slug='location-1')

        with override_settings(DATABASE_ROUTERS=[UnmanagedModelsRouter(Location)]):
            collector = ConfirmCollector(using='default')
            collector.collect([self.site])

        self.assertIn(self.site, collector.data[Site])
        self.assertNotIn(location, collector.data.get(Location, ()))

    def test_set_null(self):
        platform = Platform.objects.create(name='Platform 1', slug='platform-1')
        device = create_test_device('Device 1', site=self.site, platform=platform)
        router = UnmanagedModelsRouter(Device)

        for queryset in (False, True):
            # Forget the deletion recorded by the previous subtest, which was rolled back
            _signals_received.pre_delete = set()
            with self.subTest(queryset=queryset), transaction.atomic():
                with override_settings(DATABASE_ROUTERS=[router]), event_tracking(self.request):
                    if queryset:
                        Platform.objects.filter(pk=platform.pk).delete()
                    else:
                        Platform.objects.get(pk=platform.pk).delete()

                self.assertFalse(Platform.objects.filter(pk=platform.pk).exists())
                self.assertTrue(Device.objects.filter(pk=device.pk, platform_id=platform.pk).exists())
                transaction.set_rollback(True)

    def assertDeletionKeeps(self, queryset, models, kept):
        """
        Delete the queryset's objects, singly and as a queryset, with the given models not managed in the database.
        Each time, assert that the kept queryset still finds the objects referring to it, then roll back.
        """
        router = UnmanagedModelsRouter(*models)
        for bulk in (False, True):
            _signals_received.pre_delete = set()
            with self.subTest(bulk=bulk), transaction.atomic():
                with override_settings(DATABASE_ROUTERS=[router]), event_tracking(self.request):
                    if bulk:
                        queryset.delete()
                    else:
                        for obj in queryset.all():
                            obj.delete()

                self.assertFalse(queryset.exists())
                self.assertTrue(kept.exists())
                transaction.set_rollback(True)

    def test_primary_ip(self):
        device = create_test_device('Device 1', site=self.site)
        interface = Interface.objects.create(device=device, name='eth0', type=InterfaceTypeChoices.TYPE_OTHER)
        ip = IPAddress.objects.create(address='192.0.2.1/24', assigned_object=interface)
        oob_ip = IPAddress.objects.create(address='192.0.2.2/24', assigned_object=interface)
        device.primary_ip4 = ip
        device.oob_ip = oob_ip
        device.save()

        self.assertDeletionKeeps(
            IPAddress.objects.filter(pk__in=(ip.pk, oob_ip.pk)),
            (Device,),
            Device.objects.filter(pk=device.pk, primary_ip4_id=ip.pk, oob_ip_id=oob_ip.pk),
        )

    def test_primary_mac_address(self):
        device = create_test_device('Device 1', site=self.site)
        interface = Interface.objects.create(device=device, name='eth0', type=InterfaceTypeChoices.TYPE_OTHER)
        mac = MACAddress.objects.create(mac_address='00:00:00:00:00:01', assigned_object=interface)
        interface.primary_mac_address = mac
        interface.save()

        self.assertDeletionKeeps(
            MACAddress.objects.filter(pk=mac.pk),
            (Interface,),
            Interface.objects.filter(pk=interface.pk, primary_mac_address_id=mac.pk),
        )

    def test_circuit_termination(self):
        provider = Provider.objects.create(name='Provider 1', slug='provider-1')
        circuit_type = CircuitType.objects.create(name='Circuit Type 1', slug='circuit-type-1')
        circuit = Circuit.objects.create(cid='Circuit 1', provider=provider, type=circuit_type)
        termination = CircuitTermination.objects.create(circuit=circuit, term_side='A', termination=self.site)

        self.assertDeletionKeeps(
            CircuitTermination.objects.filter(pk=termination.pk),
            (Circuit,),
            Circuit.objects.filter(pk=circuit.pk, termination_a_id=termination.pk),
        )

    def test_virtual_chassis(self):
        virtual_chassis = VirtualChassis.objects.create(name='Virtual Chassis 1')
        device = create_test_device('Device 1', site=self.site, virtual_chassis=virtual_chassis, vc_position=1)

        self.assertDeletionKeeps(
            VirtualChassis.objects.filter(pk=virtual_chassis.pk),
            (Device,),
            Device.objects.filter(pk=device.pk, virtual_chassis_id=virtual_chassis.pk),
        )
