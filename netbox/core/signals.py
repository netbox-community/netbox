import logging
from threading import local

from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.core.signals import request_finished
from django.db import DEFAULT_DB_ALIAS, transaction
from django.db.models import CASCADE, RESTRICT
from django.db.models.fields.reverse_related import ManyToManyRel, ManyToOneRel
from django.db.models.signals import m2m_changed, post_migrate, post_save, pre_delete, pre_save
from django.dispatch import Signal, receiver
from django.utils.translation import gettext_lazy as _
from django.utils.translation import ngettext
from django_prometheus.models import model_deletes, model_inserts, model_updates
from rq.timeouts import JobTimeoutException

from core.choices import JobStatusChoices, ObjectChangeActionChoices
from core.events import *
from core.exceptions import SyncError
from core.models import ObjectType
from extras.events import enqueue_event
from extras.models import Tag
from extras.utils import run_validators
from netbox.config import get_config
from netbox.context import current_request, events_queue
from netbox.models.deletion import model_is_managed
from netbox.models.features import ChangeLoggingMixin, get_model_features, model_is_public
from utilities.data import get_config_value_ci
from utilities.exceptions import AbortRequest

from .models import ConfigRevision, DataSource, ObjectChange

logger = logging.getLogger('netbox.core.signals')

__all__ = (
    'clear_events',
    'job_end',
    'job_start',
    'post_sync',
    'pre_sync',
)

# Job signals
job_start = Signal()
job_end = Signal()

# DataSource signals
pre_sync = Signal()
post_sync = Signal()

# Event signals
clear_events = Signal()


#
# Object types
#

@receiver(post_migrate)
def update_object_types(sender, **kwargs):
    """
    Create or update the corresponding ObjectType for each model within the migrated app.
    """
    for model in sender.get_models():
        app_label, model_name = model._meta.label_lower.split('.')

        # Determine whether model is public and its supported features
        is_public = model_is_public(model)
        features = get_model_features(model)

        # Create/update the ObjectType for the model
        try:
            ot = ObjectType.objects.get_by_natural_key(app_label=app_label, model=model_name)
            ot.public = is_public
            ot.features = features
            ot.save()
        except ObjectDoesNotExist:
            ObjectType.objects.create(
                app_label=app_label,
                model=model_name,
                public=is_public,
                features=features,
            )


#
# Change logging & event handling
#

# Used to track received signals per object
_signals_received = local()


@receiver(pre_save)
def snapshot_unsnapshotted_object(sender, instance, raw=False, using=None, **kwargs):
    """
    Generate a pre-change snapshot from the database for an existing object being saved without one.
    """
    if raw or not isinstance(instance, ChangeLoggingMixin) or current_request.get() is None:
        return
    if instance._state.adding or instance.pk is None or hasattr(instance, '_prechange_snapshot'):
        return

    instance.snapshot_from_db(using=using)


@receiver((post_save, m2m_changed))
def handle_changed_object(sender, instance, **kwargs):
    """
    Fires when an object is created or updated.
    """
    m2m_changed = False

    if not hasattr(instance, 'to_objectchange'):
        return

    # Get the current request, or bail if not set
    request = current_request.get()
    if request is None:
        return

    # Determine the type of change being made
    if kwargs.get('created'):
        event_type = OBJECT_CREATED
    elif 'created' in kwargs:
        event_type = OBJECT_UPDATED
    elif kwargs.get('action') in ['post_add', 'post_remove'] and kwargs['pk_set']:
        # m2m_changed with objects added or removed
        m2m_changed = True
        event_type = OBJECT_UPDATED
    elif kwargs.get('action') == 'post_clear':
        # Handle clearing of an M2M field
        if kwargs.get('model') == Tag and getattr(instance, '_prechange_snapshot', {}).get('tags'):
            # Handle generation of M2M changes for Tags which have a previous value (ignoring changes where the
            # prechange snapshot is empty)
            m2m_changed = True
            event_type = OBJECT_UPDATED
        else:
            # Other endpoints are unimpacted as they send post_add and post_remove
            # This will impact changes that utilize clear() however so we may want to give consideration for this branch
            return
    else:
        return

    # Create/update an ObjectChange record for this change
    action = {
        OBJECT_CREATED: ObjectChangeActionChoices.ACTION_CREATE,
        OBJECT_UPDATED: ObjectChangeActionChoices.ACTION_UPDATE,
        OBJECT_DELETED: ObjectChangeActionChoices.ACTION_DELETE,
    }[event_type]
    objectchange = instance.to_objectchange(action)
    object_change_id = None
    # If this is a many-to-many field change, check for a previous ObjectChange instance recorded
    # for this object by this request and update it
    if m2m_changed and (
        prev_change := ObjectChange.objects.filter(
            changed_object_type=ContentType.objects.get_for_model(instance),
            changed_object_id=instance.pk,
            request_id=request.id
        ).first()
    ):
        prev_change.postchange_data = objectchange.postchange_data
        prev_change.save()
        object_change_id = prev_change.pk
    elif objectchange and objectchange.has_changes:
        objectchange.user = request.user
        objectchange.request_id = request.id
        objectchange.save()
        object_change_id = objectchange.pk

    # Ensure that we're working with fresh M2M assignments
    if m2m_changed:
        instance.refresh_from_db()

    # Enqueue the object for event processing
    queue = events_queue.get()
    enqueue_event(queue, instance, request, event_type, object_change_id=object_change_id)
    events_queue.set(queue)

    # Discard a snapshot read from the database only once the event has captured it
    if instance.__dict__.pop('_prechange_snapshot_from_db', False):
        instance.__dict__.pop('_prechange_snapshot', None)

    # Increment metric counters
    if event_type == OBJECT_CREATED:
        model_inserts.labels(instance._meta.model_name).inc()
    elif event_type == OBJECT_UPDATED:
        model_updates.labels(instance._meta.model_name).inc()


@receiver(pre_delete)
def handle_deleted_object(sender, instance, using=None, **kwargs):
    """
    Fires when an object is deleted.
    """
    # Run any deletion protection rules for the object. Note that this must occur prior
    # to queueing any events for the object being deleted, in case a validation error is
    # raised, causing the deletion to fail.
    model_name = f'{sender._meta.app_label}.{sender._meta.model_name}'
    validators = get_config_value_ci(get_config().PROTECTION_RULES, model_name, default=[])
    try:
        # Validate the object as it was before any references were released ahead of its deletion
        run_validators(getattr(instance, '_pre_release_state', instance), validators)
    except ValidationError as e:
        raise AbortRequest(
            _("Deletion is prevented by a protection rule: {message}").format(message=e)
        )

    # Get the current request, or bail if not set
    request = current_request.get()
    if request is None:
        return

    # Check whether we've already processed a pre_delete signal for this object. (This can
    # happen e.g. when both a parent object and its child are deleted simultaneously, due
    # to cascading deletion.)
    if not hasattr(_signals_received, 'pre_delete'):
        _signals_received.pre_delete = set()
    signature = (ContentType.objects.get_for_model(instance), instance.pk)
    if signature in _signals_received.pre_delete:
        return
    _signals_received.pre_delete.add(signature)

    # Capture the object's state before any related objects are detached from it below
    if hasattr(instance, 'to_objectchange'):
        if hasattr(instance, 'snapshot') and not getattr(instance, '_prechange_snapshot', None):
            instance.snapshot()

    # Django does not automatically send an m2m_changed signal for the reverse direction of a
    # many-to-many relationship (see https://code.djangoproject.com/ticket/17688), so we need to
    # trigger one manually. We do this by checking for any reverse M2M relationships on the
    # instance being deleted, and explicitly call .remove() on the remote M2M field to delete
    # the association. This triggers an m2m_changed signal with the `post_remove` action type
    # for the forward direction of the relationship, ensuring that the change is recorded.
    # Similarly, for many-to-one relationships, we set the value on the related object to None
    # and save it to trigger a change record on that object.
    #
    # Skip this for private models (e.g. CablePath) whose lifecycle is an internal
    # implementation detail. Django's on_delete handlers (e.g. SET_NULL) already take
    # care of the database integrity; recording changelog entries for the related
    # objects would be spurious. (Ref: #21390)
    if not getattr(instance, '_netbox_private', False):
        for relation in instance._meta.related_objects:
            if type(relation) not in [ManyToManyRel, ManyToOneRel]:
                continue
            related_model = relation.related_model
            related_field_name = relation.remote_field.name
            if not issubclass(related_model, ChangeLoggingMixin):
                # We only care about triggering the m2m_changed signal for models which support
                # change logging
                continue
            if not model_is_managed(related_model, using or DEFAULT_DB_ALIAS):
                # The related objects are stored outside the database this deletion runs in
                continue
            related_object_type = ContentType.objects.get_for_model(related_model)
            for obj in related_model.objects.using(using).filter(**{related_field_name: instance.pk}):
                # Skip any related object that is itself being deleted as part of this same
                # operation (e.g. a sibling caught up in the same cascade). Its deletion has
                # already been recorded, so nulling the FK and saving here would record an
                # UPDATE ObjectChange *after* the object's DELETE, corrupting the changelog and
                # breaking branch replay. (Ref: #22270)
                #
                # Note this is order-dependent: it only fires once the related object's own
                # pre_delete has run (adding it to the set). If the cascade happens to delete
                # this instance *before* the related object, the guard won't trigger and the
                # related object still gets an UPDATE — but in the harmless UPDATE-then-DELETE
                # order, not the corrupting DELETE-then-UPDATE order. Fully suppressing it in
                # every ordering would require the complete deletion set, which isn't available
                # from a pre_delete signal.
                if (related_object_type, obj.pk) in _signals_received.pre_delete:
                    continue
                obj.snapshot()  # Ensure the change record includes the "before" state
                if type(relation) is ManyToManyRel:
                    getattr(obj, related_field_name).remove(instance)
                elif (
                    type(relation) is ManyToOneRel
                    and relation.field.null  # relation.null is always True
                    and relation.on_delete not in (CASCADE, RESTRICT)
                ):
                    setattr(obj, related_field_name, None)
                    # Prevent recreation of concurrently deleted objects without aborting the deletion transaction
                    try:
                        with transaction.atomic(using=using):
                            obj.save(using=using, force_update=True)
                    except related_model.NotUpdated:
                        continue

    # Record an ObjectChange if applicable. It follows the changes recorded above, so that each reference to
    # the object is released before its deletion (and restored after it when the log is replayed in reverse).
    object_change_id = None
    if hasattr(instance, 'to_objectchange'):
        objectchange = instance.to_objectchange(ObjectChangeActionChoices.ACTION_DELETE)
        objectchange.user = request.user
        objectchange.request_id = request.id
        objectchange.save()
        object_change_id = objectchange.pk

    # Enqueue the object for event processing
    queue = events_queue.get()
    enqueue_event(queue, instance, request, OBJECT_DELETED, object_change_id=object_change_id)
    events_queue.set(queue)

    # Increment metric counters
    model_deletes.labels(instance._meta.model_name).inc()


@receiver(request_finished)
def clear_signal_history(sender, **kwargs):
    """
    Clear out the signals history once the request is finished.
    """
    _signals_received.pre_delete = set()


@receiver(clear_events)
def clear_events_queue(sender, **kwargs):
    """
    Delete any queued events (e.g. because of an aborted bulk transaction)
    """
    logger = logging.getLogger('events')
    logger.info(f"Clearing {len(events_queue.get())} queued events ({sender})")
    events_queue.set({})


#
# DataSource handlers
#

@receiver(post_save, sender=DataSource)
def enqueue_sync_job(instance, created, **kwargs):
    """
    When a DataSource is saved, check its sync_interval and enqueue a sync job if appropriate.
    """
    from .jobs import SyncDataSourceJob

    if instance.enabled and instance.sync_interval:
        SyncDataSourceJob.enqueue_once(instance, interval=instance.sync_interval)
    elif not created:
        # Delete any previously scheduled recurring jobs for this DataSource
        for job in SyncDataSourceJob.get_jobs(instance).defer('data').filter(
            interval__isnull=False,
            status=JobStatusChoices.STATUS_SCHEDULED
        ):
            # Call delete() per instance to ensure the associated background task is deleted as well
            job.delete()


# Keeps the aggregated error readable when a whole source fails at once
_AUTO_SYNC_DETAIL_LIMIT = 10


@receiver(post_sync)
def auto_sync(instance, **kwargs):
    """
    Automatically synchronize any DataFiles with AutoSyncRecords after synchronizing a DataSource.
    """
    from .models import AutoSyncRecord

    failure_count = 0
    details = []
    first_error = None

    records = AutoSyncRecord.objects.filter(datafile__source=instance).order_by('pk')
    for autosync in records.select_related('object_type').prefetch_related('object'):
        # The object may be unresolvable or mid-failure, so identify by keys
        target = f'{autosync.object_type.app_label}.{autosync.object_type.model} ID {autosync.object_id}'
        if autosync.object_type.model_class() is None:
            # Not an orphaned row, so leave it for remove_stale_contenttypes
            logger.warning(f"Skipping AutoSyncRecord for uninstalled model {target}")
            continue
        try:
            # The try must stay outside this, so the savepoint is rolled back before the handler runs
            with transaction.atomic():
                obj = autosync.object
                if obj is None:
                    # The prefetch resolves through the default manager, so recheck with the base manager
                    try:
                        obj = autosync.object_type.get_object_for_this_type(pk=autosync.object_id)
                    except ObjectDoesNotExist:
                        logger.warning(f"Deleting stale AutoSyncRecord for {target}")
                        autosync.delete()
                        continue
                obj.sync(save=True)
        except JobTimeoutException:
            # rq arms one alarm per job, so a timeout is not an ordinary per-object failure
            raise
        except Exception as e:
            failure_count += 1
            if first_error is None:
                first_error = e
            # Not capped, unlike the raised message below
            logger.error(f"Error auto-syncing {target}: {e}", exc_info=True)
            if len(details) < _AUTO_SYNC_DETAIL_LIMIT:
                details.append(f'- {target}: {type(e).__name__}: {e}')

    if first_error is not None:
        summary = ngettext(
            'Automatic synchronization failed for {count} object:',
            'Automatic synchronization failed for {count} objects:',
            failure_count,
        ).format(count=failure_count)
        if omitted := failure_count - len(details):
            details.append(ngettext(
                '{count} additional failure is not shown.',
                '{count} additional failures are not shown.',
                omitted,
            ).format(count=omitted))
        raise SyncError('\n'.join([summary, *details])) from first_error


@receiver(post_save, sender=ConfigRevision)
def update_config(sender, instance, **kwargs):
    """
    Update the cached NetBox configuration when a new ConfigRevision is created.
    """
    instance.activate()
