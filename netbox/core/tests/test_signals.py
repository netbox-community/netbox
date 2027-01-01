import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.core.signals import request_finished
from django.db import IntegrityError, transaction
from django.db.models import SET, SET_DEFAULT
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.utils import timezone
from rq.timeouts import JobTimeoutException

from core import signals
from core.choices import DataSourceStatusChoices, JobStatusChoices, ObjectChangeActionChoices
from core.exceptions import SyncError
from core.models import AutoSyncRecord, ConfigRevision, DataFile, DataSource, ObjectChange, ObjectType
from core.signals import _signals_received, clear_events, post_sync
from dcim.choices import InterfaceTypeChoices
from dcim.models import (
    Device,
    DeviceRole,
    DeviceType,
    Interface,
    Location,
    Manufacturer,
    Platform,
    Rack,
    Site,
    SiteGroup,
)
from extras.models import ConfigContext, Tag
from extras.validators import CustomValidator
from netbox.context import events_queue
from netbox.context_managers import event_tracking
from users.models import User
from utilities.exceptions import AbortRequest
from utilities.testing import PinnedConnectionRouter, create_test_device
from virtualization.models import Cluster, ClusterType


def _build_request(user):
    request = RequestFactory().get('/')
    request.id = uuid.uuid4()
    request.user = user
    return request


class UpdateObjectTypesSignalTestCase(TestCase):
    """
    Verify core.signals.update_object_types has registered an ObjectType for known
    models, with the expected public flag and feature set.
    """

    def test_public_model_object_type_is_registered(self):
        ot = ObjectType.objects.get(app_label='dcim', model='site')
        self.assertTrue(ot.public)
        # Site supports several features — verify a couple representative ones.
        self.assertIn('custom_fields', ot.features)
        self.assertIn('tags', ot.features)

    def test_private_model_object_type_is_registered_as_non_public(self):
        ot = ObjectType.objects.get(app_label='dcim', model='cablepath')
        self.assertFalse(ot.public)


class HandleChangedObjectSignalTestCase(TestCase):
    """
    Verify core.signals.handle_changed_object writes an ObjectChange and increments
    metric counters whenever a tracked object is created or updated within a request.
    """

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(username='alice', password='pw')

    def test_create_records_an_objectchange(self):
        request = _build_request(self.user)
        with event_tracking(request):
            site = Site.objects.create(name='Site 1', slug='site-1')

        oc = ObjectChange.objects.get(
            changed_object_type=ContentType.objects.get_for_model(Site),
            changed_object_id=site.pk,
        )
        self.assertEqual(oc.action, ObjectChangeActionChoices.ACTION_CREATE)
        self.assertEqual(oc.user, self.user)
        self.assertEqual(oc.request_id, request.id)

    def test_update_records_an_objectchange(self):
        site = Site.objects.create(name='Site 1', slug='site-1')
        request = _build_request(self.user)

        with event_tracking(request):
            site.snapshot()
            site.description = 'updated'
            site.save()

        ocs = ObjectChange.objects.filter(
            changed_object_type=ContentType.objects.get_for_model(Site),
            changed_object_id=site.pk,
        ).order_by('-pk')
        oc = ocs.first()
        self.assertEqual(oc.action, ObjectChangeActionChoices.ACTION_UPDATE)
        self.assertEqual(oc.prechange_data['description'], '')
        self.assertEqual(oc.postchange_data['description'], 'updated')
        self.assertEqual(
            {k: v for k, v in oc.prechange_data.items() if k not in ('description', 'last_updated')},
            {k: v for k, v in oc.postchange_data.items() if k not in ('description', 'last_updated')},
        )

    def test_update_without_snapshot_records_prechange_from_database(self):
        """An update saved without a snapshot records its pre-change data from the database. Ref: #23617"""
        site = Site.objects.create(name='Site 1', slug='site-1')
        request = _build_request(self.user)

        with self.assertLogs('netbox.models.features', level='WARNING'), event_tracking(request):
            site.description = 'first'
            site.save()
            site.description = 'second'
            site.save()

        ocs = ObjectChange.objects.filter(
            changed_object_type=ContentType.objects.get_for_model(Site),
            changed_object_id=site.pk,
        ).order_by('pk')
        self.assertEqual([oc.prechange_data['description'] for oc in ocs], ['', 'first'])
        self.assertEqual([oc.postchange_data['description'] for oc in ocs], ['first', 'second'])
        self.assertFalse(hasattr(site, '_prechange_snapshot'))

    def test_update_without_snapshot_enqueues_prechange_from_database(self):
        """The event for an update saved without a snapshot carries its pre-change data. Ref: #23617"""
        site = Site.objects.create(name='Site 1', slug='site-1')
        request = _build_request(self.user)

        with self.assertLogs('netbox.models.features', level='WARNING'), event_tracking(request):
            site.description = 'updated'
            site.save()
            snapshots = events_queue.get()[f'dcim.site:{site.pk}']['snapshots']

        self.assertEqual(snapshots['prechange']['description'], '')
        self.assertEqual(snapshots['postchange']['description'], 'updated')
        self.assertFalse(hasattr(site, '_prechange_snapshot'))

    def test_update_keeps_existing_snapshot(self):
        site = Site.objects.create(name='Site 1', slug='site-1')
        request = _build_request(self.user)

        with self.assertNoLogs('netbox.models.features', level='WARNING'), event_tracking(request):
            site.snapshot()
            site.description = 'first'
            site.save()

        oc = ObjectChange.objects.get(
            changed_object_type=ContentType.objects.get_for_model(Site),
            changed_object_id=site.pk,
        )
        self.assertEqual(oc.prechange_data['description'], '')
        self.assertEqual(oc.postchange_data['description'], 'first')

    def test_no_request_skips_objectchange(self):
        # Saving outside a request context (no event_tracking) should not record any
        # ObjectChange entries.
        Site.objects.create(name='Site 1', slug='site-1')
        self.assertEqual(ObjectChange.objects.count(), 0)

    def test_m2m_tag_change_records_objectchange_with_postchange_tags(self):
        site = Site.objects.create(name='Site 1', slug='site-1')
        tag = Tag.objects.create(name='Important', slug='important')
        request = _build_request(self.user)

        with event_tracking(request):
            site.tags.add(tag)

        oc = ObjectChange.objects.filter(
            changed_object_type=ContentType.objects.get_for_model(Site),
            changed_object_id=site.pk,
        ).first()
        self.assertEqual(oc.postchange_data['tags'], ['Important'])


class HandleDeletedObjectSignalTestCase(TestCase):
    """
    Verify core.signals.handle_deleted_object writes a delete-type ObjectChange and
    respects PROTECTION_RULES.
    """

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(username='alice', password='pw')

    def setUp(self):
        # Reset the in-memory pre_delete bookkeeping; the signal's de-dup set lives in a
        # threading.local that is not rolled back between TestCase methods.
        _signals_received.pre_delete = set()

    def assert_related_object_not_recreated(self, parent, deleted, remaining, field):
        """Verify that deletion continues when a related object disappears before saving."""
        model = type(deleted)
        parent_pk = parent.pk
        snapshot = model.snapshot
        request = _build_request(self.user)
        handled = []

        def snapshot_then_delete(obj):
            snapshot(obj)
            if obj.pk in (deleted.pk, remaining.pk):
                handled.append(obj.pk)
            if obj.pk == deleted.pk:
                # Simulate a concurrent deletion without dispatching signals in this request
                model.objects.filter(pk=obj.pk)._raw_delete(using=obj._state.db)

        with event_tracking(request), patch.object(model, 'snapshot', snapshot_then_delete):
            parent.delete()
            self.assertNotIn(f'{model._meta.label_lower}:{deleted.pk}', events_queue.get())

        # In any other order, a skip that ended the loop would go unnoticed
        self.assertEqual(handled, [deleted.pk, remaining.pk])
        self.assertFalse(model.objects.filter(pk=deleted.pk).exists())
        remaining.refresh_from_db()
        self.assertIsNone(getattr(remaining, field))
        changes = ObjectChange.objects.filter(
            request_id=request.id,
            changed_object_type=ContentType.objects.get_for_model(model),
        )
        self.assertFalse(changes.filter(changed_object_id=deleted.pk).exists())
        change = changes.get(changed_object_id=remaining.pk)
        self.assertEqual(change.action, ObjectChangeActionChoices.ACTION_UPDATE)
        self.assertEqual(change.prechange_data[field], parent_pk)
        self.assertIsNone(change.postchange_data[field])

    def test_delete_records_an_objectchange(self):
        site = Site.objects.create(name='Site 1', slug='site-1')
        site_pk = site.pk
        site_type = ContentType.objects.get_for_model(Site)
        request = _build_request(self.user)

        with event_tracking(request):
            site.delete()

        oc = ObjectChange.objects.get(changed_object_type=site_type, changed_object_id=site_pk)
        self.assertEqual(oc.action, ObjectChangeActionChoices.ACTION_DELETE)
        self.assertIsNone(oc.postchange_data)

    @override_settings(PROTECTION_RULES={'dcim.site': [CustomValidator({'name': {'neq': 'protected'}})]})
    def test_protection_rule_violation_aborts_deletion(self):
        site = Site.objects.create(name='protected', slug='protected')
        request = _build_request(self.user)

        with event_tracking(request):
            # The signal raises AbortRequest from a pre_delete handler, which can poison
            # the surrounding transaction; isolate the delete in its own atomic block.
            with self.assertRaises((AbortRequest, ValidationError)):
                with transaction.atomic():
                    site.delete()

        self.assertTrue(Site.objects.filter(pk=site.pk).exists())

    def test_delete_records_single_objectchange(self):
        # A delete should record exactly one ObjectChange for the deleted object.
        site = Site.objects.create(name='Site 1', slug='site-1')
        site_pk = site.pk
        site_type = ContentType.objects.get_for_model(Site)
        request = _build_request(self.user)

        with event_tracking(request):
            site.delete()

        ocs = ObjectChange.objects.filter(changed_object_type=site_type, changed_object_id=site_pk)
        self.assertEqual(ocs.count(), 1)

    def test_duplicate_pre_delete_for_same_instance_is_ignored(self):
        # Exercise the dedup short-circuit by invoking the handler twice for the
        # same instance, mirroring what happens when a parent and its child are
        # deleted simultaneously and the same pre_delete fires more than once.
        # Only the first invocation should record an ObjectChange.
        site = Site.objects.create(name='Site 1', slug='site-1')
        site_pk = site.pk
        site_type = ContentType.objects.get_for_model(Site)
        request = _build_request(self.user)

        with event_tracking(request):
            signals.handle_deleted_object(sender=Site, instance=site)
            signals.handle_deleted_object(sender=Site, instance=site)

        ocs = ObjectChange.objects.filter(
            changed_object_type=site_type,
            changed_object_id=site_pk,
            action=ObjectChangeActionChoices.ACTION_DELETE,
        )
        self.assertEqual(ocs.count(), 1)

    def test_delete_records_change_for_objects_with_nulled_fk(self):
        # When a parent is deleted, related objects with on_delete=SET_NULL have
        # their FK cleared by the signal *and* receive a change-log entry via
        # snapshot()+save(). Without the signal, Django's SET_NULL would clear
        # the FK silently with no ObjectChange.
        group = SiteGroup.objects.create(name='Group', slug='group')
        group_pk = group.pk
        site = Site.objects.create(name='Site', slug='site', group=group)
        site_type = ContentType.objects.get_for_model(Site)
        request = _build_request(self.user)

        with event_tracking(request):
            group.delete()

        site.refresh_from_db()
        self.assertIsNone(site.group)
        oc = ObjectChange.objects.get(
            changed_object_type=site_type,
            changed_object_id=site.pk,
            action=ObjectChangeActionChoices.ACTION_UPDATE,
        )
        self.assertEqual(oc.prechange_data['group'], group_pk)
        self.assertIsNone(oc.postchange_data['group'])

    def test_delete_honors_on_delete_for_required_fk(self):
        # A required FK can't be nulled, so its own on_delete behavior must apply. No core model has a
        # required FK which reassigns its value on deletion, so alter one to simulate a plugin model.
        fallback = ClusterType.objects.create(name='Fallback', slug='fallback')
        field = Cluster._meta.get_field('type')

        for name, on_delete in (('SET', SET(lambda: fallback.pk)), ('SET_DEFAULT', SET_DEFAULT)):
            with self.subTest(on_delete=name):
                cluster_type = ClusterType.objects.create(name=name, slug=name.lower())
                cluster = Cluster.objects.create(name=name, type=cluster_type)

                with (
                    patch.object(field.remote_field, 'on_delete', on_delete),
                    patch.object(field, 'get_default', return_value=fallback.pk),
                    event_tracking(_build_request(self.user)),
                    transaction.atomic(),
                ):
                    cluster_type.delete()

                self.assertFalse(ClusterType.objects.filter(slug=name.lower()).exists())
                cluster.refresh_from_db()
                self.assertEqual(cluster.type, fallback)

    def test_delete_does_not_recreate_concurrently_deleted_rack(self):
        site = Site.objects.create(name='Site', slug='site')
        location = Location.objects.create(name='Location', slug='location', site=site)
        rack1 = Rack.objects.create(name='Rack 1', site=site, location=location)
        rack2 = Rack.objects.create(name='Rack 2', site=site, location=location)

        self.assert_related_object_not_recreated(location, deleted=rack1, remaining=rack2, field='location')

    def test_delete_does_not_recreate_concurrently_deleted_interface(self):
        device = create_test_device('Device')
        lag = Interface.objects.create(device=device, name='lag0', type=InterfaceTypeChoices.TYPE_LAG)
        member1 = Interface.objects.create(
            device=device, name='eth0', type=InterfaceTypeChoices.TYPE_1GE_FIXED, lag=lag
        )
        member2 = Interface.objects.create(
            device=device, name='eth1', type=InterfaceTypeChoices.TYPE_1GE_FIXED, lag=lag
        )

        self.assert_related_object_not_recreated(lag, deleted=member1, remaining=member2, field='lag')

    def test_delete_does_not_recreate_concurrently_deleted_device(self):
        platform = Platform.objects.create(name='Platform', slug='platform')
        device1 = create_test_device('Device 1', platform=platform)
        device2 = create_test_device('Device 2', platform=platform)

        self.assert_related_object_not_recreated(platform, deleted=device1, remaining=device2, field='platform')

    def test_delete_propagates_related_save_errors(self):
        group = SiteGroup.objects.create(name='Group', slug='group')
        Site.objects.create(name='Site', slug='site', group=group)
        request = _build_request(self.user)

        # Only a missing row is skipped, so any other error still aborts the deletion
        with (
            self.assertRaisesMessage(IntegrityError, 'Simulated save error'),
            event_tracking(request),
            transaction.atomic(),
            patch.object(Site, 'save', side_effect=IntegrityError('Simulated save error')),
        ):
            group.delete()

        self.assertTrue(SiteGroup.objects.filter(pk=group.pk).exists())

    def test_delete_pins_related_queries_to_deleting_connection(self):
        group = SiteGroup.objects.create(name='Group', slug='group')
        site = Site.objects.create(name='Site', slug='site', group=group)
        request = _build_request(self.user)

        with override_settings(DATABASE_ROUTERS=[PinnedConnectionRouter(Site)]), event_tracking(request):
            group.delete()

        oc = ObjectChange.objects.get(
            changed_object_type=ContentType.objects.get_for_model(Site),
            changed_object_id=site.pk,
            action=ObjectChangeActionChoices.ACTION_UPDATE,
        )
        self.assertIsNone(oc.postchange_data['group'])

    def test_cascade_delete_does_not_record_update_after_delete(self):
        # Regression test for #22270. Deleting a device cascades to all of its interfaces.
        # When the LAG interface's pre_delete fires, it clears the `lag` FK (SET_NULL) on its
        # member interfaces and records a change. If a member is itself being deleted in the
        # same cascade, that update must not be written *after* the member's delete record —
        # an UPDATE-after-DELETE corrupts the changelog and breaks branch replay.
        manufacturer = Manufacturer.objects.create(name='Manufacturer', slug='manufacturer')
        device_type = DeviceType.objects.create(manufacturer=manufacturer, model='Device Type', slug='device-type')
        role = DeviceRole.objects.create(name='Role', slug='role')
        site = Site.objects.create(name='Site', slug='site')
        device = Device.objects.create(name='Device', site=site, device_type=device_type, role=role)
        # Members are created before the LAG so their PKs are lower; the cascade fires their
        # pre_delete (and records their DELETE) before the LAG's pre_delete runs.
        member1 = Interface.objects.create(device=device, name='eth0', type=InterfaceTypeChoices.TYPE_1GE_FIXED)
        member2 = Interface.objects.create(device=device, name='eth1', type=InterfaceTypeChoices.TYPE_1GE_FIXED)
        lag = Interface.objects.create(device=device, name='lag0', type=InterfaceTypeChoices.TYPE_LAG)
        member1.lag = lag
        member1.save()
        member2.lag = lag
        member2.save()
        member_pks = (member1.pk, member2.pk)
        interface_type = ContentType.objects.get_for_model(Interface)

        request = _build_request(self.user)
        with event_tracking(request):
            device.delete()

        for member_pk in member_pks:
            actions = list(
                ObjectChange.objects.filter(
                    request_id=request.id,
                    changed_object_type=interface_type,
                    changed_object_id=member_pk,
                ).order_by('time', 'pk').values_list('action', flat=True)
            )
            # In this ordering the member's pre_delete fires before the LAG's, so the LAG
            # skips it: the member's only change record for the request is its own deletion.
            # Pre-fix, a spurious UPDATE was appended *after* this DELETE — assert the exact
            # sequence so any trailing (or leading) update fails the test.
            self.assertEqual(actions, [ObjectChangeActionChoices.ACTION_DELETE])


class ClearSignalHistorySignalTestCase(TestCase):
    """
    Verify core.signals.clear_signal_history resets the pre_delete bookkeeping at the
    end of every request.
    """

    def test_request_finished_clears_history(self):
        _signals_received.pre_delete = {('a', 1), ('b', 2)}

        request_finished.send(sender=self.__class__)

        self.assertEqual(_signals_received.pre_delete, set())


class ClearEventsQueueSignalTestCase(TestCase):
    """
    Verify core.signals.clear_events_queue empties the in-flight events queue when the
    clear_events signal fires (e.g. during a rolled-back bulk transaction).
    """

    def test_clear_events_signal_empties_the_queue(self):
        events_queue.set({'event-1': object(), 'event-2': object()})

        clear_events.send(sender='test-suite')

        self.assertEqual(events_queue.get(), {})


class EnqueueSyncJobSignalTestCase(TestCase):
    """
    Verify core.signals.enqueue_sync_job schedules a recurring sync job when a
    DataSource is saved with a sync_interval, and removes any existing schedule
    otherwise.
    """

    def test_saving_datasource_with_interval_enqueues_sync_job(self):
        with patch('core.jobs.SyncDataSourceJob') as sync_job:
            DataSource.objects.create(
                name='DS 1',
                type='local',
                source_url='/tmp/ds1',
                enabled=True,
                sync_interval=60,
            )

        sync_job.enqueue_once.assert_called_once()
        _, kwargs = sync_job.enqueue_once.call_args
        self.assertEqual(kwargs.get('interval'), 60)

    def test_disabled_datasource_clears_scheduled_jobs(self):
        class ScheduledJobQueryset:
            def __init__(self, jobs):
                self.jobs = jobs
                self.defer = Mock(return_value=self)
                self.filter = Mock(return_value=self)

            def __iter__(self):
                return iter(self.jobs)

        with patch('core.jobs.SyncDataSourceJob') as sync_job:
            ds = DataSource.objects.create(
                name='DS 1',
                type='local',
                source_url='/tmp/ds1',
                enabled=True,
                sync_interval=60,
            )
            sync_job.reset_mock()

            scheduled_job = Mock()
            scheduled_jobs = ScheduledJobQueryset([scheduled_job])
            sync_job.get_jobs.return_value = scheduled_jobs
            ds.enabled = False
            ds.sync_interval = None
            ds.save()

        sync_job.get_jobs.assert_called_once_with(ds)
        scheduled_jobs.defer.assert_called_once_with('data')
        scheduled_jobs.filter.assert_called_once_with(interval__isnull=False, status=JobStatusChoices.STATUS_SCHEDULED)
        scheduled_job.delete.assert_called_once_with()

    def test_creating_disabled_datasource_does_not_enqueue(self):
        with patch('core.jobs.SyncDataSourceJob') as sync_job:
            DataSource.objects.create(
                name='DS 1',
                type='local',
                source_url='/tmp/ds1',
                enabled=False,
                sync_interval=None,
            )

        sync_job.enqueue_once.assert_not_called()
        sync_job.get_jobs.assert_not_called()


class AutoSyncSignalTestCase(TestCase):
    """
    Verify core.signals.auto_sync re-syncs every AutoSyncRecord linked to the
    DataSource when post_sync fires.
    """

    @classmethod
    def setUpTestData(cls):
        cls.datasource = DataSource.objects.create(
            name='DS 1',
            type='local',
            source_url='/tmp/ds1',
            status=DataSourceStatusChoices.COMPLETED,
        )
        cls.object_type = ObjectType.objects.get_for_model(ConfigContext)

    def make_record(self, object_id, obj):
        """Stand in for an AutoSyncRecord, carrying the attributes the receiver reads."""
        return SimpleNamespace(object=obj, object_type=self.object_type, object_id=object_id)

    def patch_records(self, autosync_model, records):
        """Point the patched manager's queryset chain at the given stand-in records."""
        queryset = autosync_model.objects.filter.return_value.order_by.return_value.select_related.return_value
        queryset.prefetch_related.return_value = records

    def test_post_sync_resyncs_dependent_records(self):
        record_a = self.make_record(1, SimpleNamespace(synced=False))
        record_a.object.sync = lambda save: setattr(record_a.object, 'synced', save)
        record_b = self.make_record(2, SimpleNamespace(synced=False))
        record_b.object.sync = lambda save: setattr(record_b.object, 'synced', save)

        with patch('core.models.AutoSyncRecord') as autosync_model:
            self.patch_records(autosync_model, [record_a, record_b])
            post_sync.send(sender=DataSource, instance=self.datasource)

        self.assertTrue(record_a.object.synced)
        self.assertTrue(record_b.object.synced)

    def test_post_sync_continues_after_failed_record(self):
        """A failing record leaves the connection usable for the records after it."""
        record_a = self.make_record(1, MagicMock())
        record_b = self.make_record(2, MagicMock())

        def create_duplicate_datasource(save):
            # Violates the unique constraint on DataSource.name
            DataSource.objects.create(name=self.datasource.name, type='local', source_url='/tmp/duplicate')

        def create_datasource(save):
            DataSource.objects.create(name='DS 2', type='local', source_url='/tmp/ds2')

        record_a.object.sync.side_effect = create_duplicate_datasource
        record_b.object.sync.side_effect = create_datasource

        with patch('core.models.AutoSyncRecord') as autosync_model:
            self.patch_records(autosync_model, [record_a, record_b])
            with self.assertLogs('netbox.core.signals', 'ERROR'), self.assertRaises(SyncError) as cm:
                post_sync.send(sender=DataSource, instance=self.datasource)

        record_a.object.sync.assert_called_once_with(save=True)
        record_b.object.sync.assert_called_once_with(save=True)
        self.assertIsInstance(cm.exception.__cause__, IntegrityError)
        self.assertIn('Automatic synchronization failed for 1 object:', str(cm.exception))
        self.assertIn('- extras.configcontext ID 1: IntegrityError:', str(cm.exception))
        self.assertTrue(DataSource.objects.filter(name='DS 2').exists())

    def test_post_sync_reports_every_failure(self):
        """Each failed object is named in the aggregated error."""
        record_a = self.make_record(1, MagicMock())
        record_b = self.make_record(2, MagicMock())
        record_a.object.sync.side_effect = ValueError('First failure')
        record_b.object.sync.side_effect = RuntimeError('Second failure')

        with patch('core.models.AutoSyncRecord') as autosync_model:
            self.patch_records(autosync_model, [record_a, record_b])
            with self.assertLogs('netbox.core.signals', 'ERROR'), self.assertRaises(SyncError) as cm:
                post_sync.send(sender=DataSource, instance=self.datasource)

        record_a.object.sync.assert_called_once_with(save=True)
        record_b.object.sync.assert_called_once_with(save=True)
        self.assertEqual(
            str(cm.exception),
            'Automatic synchronization failed for 2 objects:\n'
            '- extras.configcontext ID 1: ValueError: First failure\n'
            '- extras.configcontext ID 2: RuntimeError: Second failure',
        )
        self.assertIsInstance(cm.exception.__cause__, ValueError)

    def test_post_sync_deletes_dangling_record(self):
        """A record whose generic relation no longer resolves is removed instead of failing the sync."""
        dangling = MagicMock(object=None, object_type=self.object_type, object_id=7)
        record = self.make_record(1, MagicMock())

        with patch('core.models.AutoSyncRecord') as autosync_model:
            self.patch_records(autosync_model, [dangling, record])
            # Pin the absence, rather than relying on no ConfigContext holding this pk
            with patch.object(self.object_type, 'get_object_for_this_type', side_effect=ConfigContext.DoesNotExist):
                with self.assertLogs('netbox.core.signals', 'WARNING'):
                    post_sync.send(sender=DataSource, instance=self.datasource)

        dangling.delete.assert_called_once_with()
        record.object.sync.assert_called_once_with(save=True)

    def make_datafile(self, path='dir1/context.yaml'):
        """Create a DataFile on the source the receiver filters by."""
        return DataFile.objects.create(
            source=self.datasource,
            path=path,
            last_updated=timezone.now(),
            size=1000,
            hash='442da078f0111cbdf42f21903724f6597c692535f55bdfbbea758a1ae99ad9e1',
            data=b'value: original',
        )

    def test_post_sync_skips_record_for_uninstalled_model(self):
        """A record whose model is no longer installed is skipped rather than deleted."""
        # get_for_id() caches the ghost type in the manager, which the rollback does not undo
        self.addCleanup(ContentType.objects.clear_cache)
        stale_type = ContentType.objects.create(app_label='ghost_plugin', model='ghostmodel')
        AutoSyncRecord.objects.create(
            datafile=self.make_datafile('dir1/ghost.yaml'),
            object_type=stale_type,
            object_id=1,
        )

        with self.assertLogs('netbox.core.signals', 'WARNING') as logs:
            post_sync.send(sender=DataSource, instance=self.datasource)

        # remove_stale_contenttypes owns this cleanup and cascades to the record
        self.assertTrue(AutoSyncRecord.objects.filter(object_type=stale_type).exists())
        self.assertIn('ghost_plugin.ghostmodel ID 1', logs.output[0])

    def test_post_sync_deletes_real_dangling_record(self):
        """The stale record is removed from the database, exercising the unmocked queryset."""
        datafile = self.make_datafile()
        AutoSyncRecord.objects.create(
            datafile=datafile,
            object_type=ObjectType.objects.get_for_model(ConfigContext),
            object_id=99999,
        )

        with self.assertLogs('netbox.core.signals', 'WARNING') as logs:
            post_sync.send(sender=DataSource, instance=self.datasource)

        self.assertFalse(AutoSyncRecord.objects.filter(datafile=datafile).exists())
        # The mocked tests must not assert a format the real content type never emits
        self.assertIn('extras.configcontext ID 99999', logs.output[0])

    def test_post_sync_syncs_record_hidden_by_default_manager(self):
        """A target the default manager excludes is synced through the base manager, not deleted."""
        datafile = self.make_datafile('dir1/hidden.yaml')
        context = ConfigContext.objects.create(
            name='CC 1',
            data={},
            data_source=self.datasource,
            data_file=datafile,
            data_path=datafile.path,
            auto_sync_enabled=True,
        )
        hidden = AutoSyncRecord.objects.get(object_type=self.object_type, object_id=context.pk)
        missing = AutoSyncRecord.objects.create(
            datafile=datafile,
            object_type=self.object_type,
            object_id=99999,
        )

        # The prefetch reads ConfigContext.objects, so an empty queryset hides a live target
        with patch.object(ConfigContext, 'objects', ConfigContext.objects.none()):
            with self.assertLogs('netbox.core.signals', 'WARNING') as logs:
                post_sync.send(sender=DataSource, instance=self.datasource)

        context.refresh_from_db()
        self.assertEqual(context.data, {'value': 'original'})
        self.assertTrue(context.is_synced)
        self.assertTrue(AutoSyncRecord.objects.filter(pk=hidden.pk).exists())
        self.assertFalse(AutoSyncRecord.objects.filter(pk=missing.pk).exists())
        self.assertIn('extras.configcontext ID 99999', logs.output[0])

    def test_post_sync_reports_dangling_record_when_cleanup_is_refused(self):
        """A stale record is reported by its target keys when its own cleanup is blocked."""
        dangling = MagicMock(object=None, object_type=self.object_type, object_id=7)
        dangling.delete.side_effect = AbortRequest('Deletion is prevented by a protection rule')

        with patch('core.models.AutoSyncRecord') as autosync_model:
            self.patch_records(autosync_model, [dangling])
            with patch.object(self.object_type, 'get_object_for_this_type', side_effect=ConfigContext.DoesNotExist):
                with self.assertLogs('netbox.core.signals', 'ERROR'), self.assertRaises(SyncError) as cm:
                    post_sync.send(sender=DataSource, instance=self.datasource)

        self.assertIn('- extras.configcontext ID 7: AbortRequest:', str(cm.exception))
        self.assertNotIn('- None:', str(cm.exception))

    def test_post_sync_caps_reported_failures(self):
        """Only the first N failures are detailed, with the remainder counted."""
        records = []
        for i in range(signals._AUTO_SYNC_DETAIL_LIMIT + 3):
            record = self.make_record(i, MagicMock())
            record.object.sync.side_effect = ValueError(f'Failure {i}')
            records.append(record)

        with patch('core.models.AutoSyncRecord') as autosync_model:
            self.patch_records(autosync_model, records)
            with self.assertLogs('netbox.core.signals', 'ERROR') as logs, self.assertRaises(SyncError) as cm:
                post_sync.send(sender=DataSource, instance=self.datasource)

        message = str(cm.exception)
        self.assertIn(f'failed for {len(records)} objects:', message)
        self.assertEqual(message.count('ValueError: Failure'), signals._AUTO_SYNC_DETAIL_LIMIT)
        self.assertIn('3 additional failures are not shown.', message)
        # Capping the message must not lose an identity, so every failure is still logged
        self.assertEqual(len(logs.records), len(records))
        # A capped list is only deterministic if the subset is ordered
        autosync_model.objects.filter.return_value.order_by.assert_called_once_with('pk')

    def test_post_sync_propagates_job_timeout(self):
        """An rq job timeout escapes the receiver instead of being recorded as a failure."""
        record_a = self.make_record(1, MagicMock())
        record_b = self.make_record(2, MagicMock())
        record_a.object.sync.side_effect = JobTimeoutException('Task exceeded maximum timeout value')

        with patch('core.models.AutoSyncRecord') as autosync_model:
            self.patch_records(autosync_model, [record_a, record_b])
            with self.assertRaises(JobTimeoutException):
                post_sync.send(sender=DataSource, instance=self.datasource)

        record_b.object.sync.assert_not_called()


class UpdateConfigSignalTestCase(TestCase):
    """
    Verify core.signals.update_config invokes activate() on a newly-saved
    ConfigRevision.
    """

    def test_saving_config_revision_activates_it(self):
        with patch.object(ConfigRevision, 'activate') as activate:
            ConfigRevision.objects.create(data={'foo': 1}, comment='test')

        activate.assert_called_once()


class HandleChangedObjectDirectHandlerTestCase(SimpleTestCase):
    """
    Direct-call tests for handle_changed_object branches that are not naturally
    reachable through ORM operations (a real .save() always produces changes, and
    Django collapses every m2m_changed action into a single dispatch the handler
    cannot fully simulate via real m2m operations).
    """

    def _instance(self):
        objectchange = MagicMock()
        objectchange.has_changes = True
        objectchange.postchange_data = {'name': 'Device 1'}
        instance = SimpleNamespace(
            pk=123,
            _meta=SimpleNamespace(model_name='device'),
            refresh_from_db=MagicMock(),
        )
        instance.to_objectchange = MagicMock(return_value=objectchange)
        return instance, objectchange

    def test_unhandled_m2m_action_returns_without_recording(self):
        request = SimpleNamespace(id='request-id', user='alice')
        instance, _ = self._instance()
        current_request = MagicMock()
        current_request.get.return_value = request

        with patch.object(signals, 'current_request', current_request):
            signals.handle_changed_object(
                sender=None,
                instance=instance,
                action='pre_add',
                pk_set={1},
            )

        instance.to_objectchange.assert_not_called()

    def test_objectchange_without_changes_is_not_saved(self):
        request = SimpleNamespace(id='request-id', user='alice')
        instance, objectchange = self._instance()
        objectchange.has_changes = False
        current_request = MagicMock()
        current_request.get.return_value = request
        events_queue_mock = MagicMock()
        events_queue_mock.get.return_value = {}
        update_metric = MagicMock()

        with (
            patch.object(signals, 'current_request', current_request),
            patch.object(signals, 'events_queue', events_queue_mock),
            patch.object(signals, 'enqueue_event') as enqueue_event,
            patch.object(signals.model_updates, 'labels', return_value=update_metric),
        ):
            signals.handle_changed_object(sender=None, instance=instance, created=False)

        instance.to_objectchange.assert_called_once_with(ObjectChangeActionChoices.ACTION_UPDATE)
        # has_changes is False, so the ObjectChange should never be saved …
        objectchange.save.assert_not_called()
        # … but metric counters and event enqueueing still run.
        update_metric.inc.assert_called_once_with()
        enqueue_event.assert_called_once()

    def test_m2m_change_updates_existing_objectchange_in_same_request(self):
        request = SimpleNamespace(id='request-id', user='alice')
        instance, objectchange = self._instance()
        previous_change = MagicMock()
        current_request = MagicMock()
        current_request.get.return_value = request
        events_queue_mock = MagicMock()
        events_queue_mock.get.return_value = {}
        objectchange_model = MagicMock()
        objectchange_model.objects.filter.return_value.first.return_value = previous_change
        content_type_model = MagicMock()
        content_type_model.objects.get_for_model.return_value = object()

        with (
            patch.object(signals, 'current_request', current_request),
            patch.object(signals, 'events_queue', events_queue_mock),
            patch.object(signals, 'ObjectChange', objectchange_model),
            patch.object(signals, 'ContentType', content_type_model),
            patch.object(signals, 'enqueue_event'),
            patch.object(signals.model_updates, 'labels', return_value=MagicMock()),
        ):
            signals.handle_changed_object(
                sender=None,
                instance=instance,
                action='post_add',
                pk_set={1},
            )

        # The handler should update the existing ObjectChange instead of creating a new one.
        self.assertEqual(previous_change.postchange_data, objectchange.postchange_data)
        previous_change.save.assert_called_once_with()
        objectchange.save.assert_not_called()
        instance.refresh_from_db.assert_called_once_with()


class HandleDeletedObjectDirectHandlerTestCase(SimpleTestCase):
    """
    Direct-call tests for handle_deleted_object branches that are hard to construct
    via real model operations (notably _netbox_private skip, which requires a
    private-model instance with reverse relations the test can introspect).
    """

    def setUp(self):
        _signals_received.pre_delete = set()

    def test_private_model_skips_reverse_relation_processing(self):
        # Build a relation the handler would normally process — a ManyToOneRel-typed
        # instance pointing at a ChangeLoggingMixin subclass. The handler narrows by
        # exact type (`type(relation) is ManyToOneRel`), so do not use
        # MagicMock(spec=ManyToOneRel): it would be skipped before reaching the
        # _netbox_private branch. Patching ManyToOneRel to this fake class keeps the
        # exact-type check meaningful, so related_model.objects would be queried if
        # the private-model skip failed.
        class FakeManyToOneRel:
            pass

        class FakeChangeLoggingMixin:
            pass

        class FakeRelatedModel(FakeChangeLoggingMixin):
            pass

        FakeRelatedModel.objects = MagicMock()

        fake_relation = FakeManyToOneRel()
        fake_relation.related_model = FakeRelatedModel
        fake_relation.remote_field = SimpleNamespace(name='parent')
        fake_relation.field = SimpleNamespace(null=True)
        fake_relation.on_delete = object()

        sender = SimpleNamespace(_meta=SimpleNamespace(app_label='dcim', model_name='cablepath'))
        request = SimpleNamespace(id='request-id', user='alice')
        instance = SimpleNamespace(
            pk=1,
            _meta=SimpleNamespace(model_name='cablepath', related_objects=[fake_relation]),
            _netbox_private=True,
        )
        # Private models typically don't have to_objectchange, so skip change-log too.
        config = SimpleNamespace(PROTECTION_RULES={})
        current_request = MagicMock()
        current_request.get.return_value = request
        events_queue_mock = MagicMock()
        events_queue_mock.get.return_value = {}

        with (
            patch.object(signals, 'ManyToOneRel', FakeManyToOneRel),
            patch.object(signals, 'get_config', return_value=config),
            patch.object(signals, 'get_config_value_ci', return_value=[]),
            patch.object(signals, 'run_validators'),
            patch.object(signals, 'current_request', current_request),
            patch.object(signals, 'events_queue', events_queue_mock),
            patch.object(signals, 'ContentType') as content_type_model,
            patch.object(signals, 'ChangeLoggingMixin', FakeChangeLoggingMixin),
            patch.object(signals, 'enqueue_event'),
            patch.object(signals.model_deletes, 'labels', return_value=MagicMock()),
        ):
            content_type_model.objects.get_for_model.return_value = object()
            signals.handle_deleted_object(sender=sender, instance=instance)

        self.assertEqual(FakeRelatedModel.objects.mock_calls, [])
