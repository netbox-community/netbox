import threading
from collections import defaultdict
from contextlib import contextmanager

from django.apps import apps
from django.db import DEFAULT_DB_ALIAS, router, transaction
from django.db.models import Count, F, OuterRef, QuerySet, Subquery
from django.db.models.signals import post_delete, post_save, pre_delete

from netbox.registry import registry

from .fields import CounterCacheField
from .querysets import chunked_update

# Stacks of open counter buffers for the current thread, keyed by database alias
_buffers = threading.local()


class _SavepointDeltas:
    """
    The deltas buffered within one savepoint scope. Registered as a no-op on_commit callback so that Django prunes
    it, and the deltas with it, if any savepoint in that scope is rolled back.
    """
    def __init__(self, buffer):
        self.buffer = buffer
        self.deltas = defaultdict(int)

    def __call__(self):
        pass


def get_counters_for_model(model):
    """
    Return field mappings for all counters registered to the given model.
    """
    return registry['counter_fields'][model].items()


def _get_buffer_stack(alias):
    """
    Return the stack of delta buffers open on the current thread for the given database alias.
    """
    if not hasattr(_buffers, 'stacks'):
        _buffers.stacks = defaultdict(list)
    return _buffers.stacks[alias]


def _get_scoped_deltas(buffer, alias):
    """
    Return the deltas being buffered for the savepoint scope currently active on the given database.
    """
    connection = transaction.get_connection(alias)
    # Savepoint IDs are never reused within a transaction, so a scope which has been rolled back is never matched
    # Note: savepoint_ids is an undocumented Django internal and may change between releases
    scope = tuple(connection.savepoint_ids)
    if scope not in buffer:
        buffer[scope] = _SavepointDeltas(buffer)
        transaction.on_commit(buffer[scope], using=alias)
    return buffer[scope].deltas


def _get_live_scopes(buffer, alias):
    """
    Return the given buffer's callbacks which are still registered with the transaction. Those recorded under a
    savepoint which has since been rolled back are no longer registered, and so are excluded.
    """
    connection = transaction.get_connection(alias)
    # Note: run_on_commit and its entry layout are undocumented Django internals and may change between releases
    return [
        entry[1] for entry in connection.run_on_commit
        if isinstance(entry[1], _SavepointDeltas) and entry[1].buffer is buffer
    ]


def _sum_buffered_deltas(buffer, alias):
    """
    Return the sum of the deltas held by the given buffer's live savepoint scopes.
    """
    deltas = defaultdict(int)
    for scope in _get_live_scopes(buffer, alias):
        for key, value in scope.deltas.items():
            deltas[key] += value
    return deltas


def _pop_buffered_deltas(buffer, alias):
    """
    Remove the given buffer's callbacks from the transaction and return the sum of the deltas they hold.
    """
    deltas = _sum_buffered_deltas(buffer, alias)
    connection = transaction.get_connection(alias)
    # Note: this rewrites run_on_commit, an undocumented Django internal which may change between releases
    connection.run_on_commit = [
        entry for entry in connection.run_on_commit
        if not (isinstance(entry[1], _SavepointDeltas) and entry[1].buffer is buffer)
    ]
    return deltas


def _flush_counter_updates(deltas, using):
    """
    Write the buffered deltas, issuing one UPDATE per parent row. Rows are visited in a fixed order so that
    concurrent transactions acquire their row locks in the same sequence.
    """
    rows = defaultdict(dict)
    for (model, pk, counter_name), value in deltas.items():
        if value:
            rows[(model, pk)][counter_name] = F(counter_name) + value
    for model, pk in sorted(rows, key=lambda row: (row[0]._meta.label_lower, row[1])):
        model.objects.using(using).filter(pk=pk).update(**rows[(model, pk)])


@contextmanager
def buffer_counter_updates(using=None):
    """
    Buffer the counter updates made on the given database within this block, and write them in a single pass when
    the block exits. The lock on each parent row is then held only from that point, rather than from the first
    change to one of its children, and N changes to a parent's counter collapse into a single UPDATE.

    Must be entered *inside* the transaction whose rollback it guards: the buffered updates are discarded if the
    block raises or its transaction is marked for rollback. Outside a transaction it has no effect.

    Updates made within a nested atomic() block which is rolled back are discarded as well, while the rest are
    kept. A nested buffer_counter_updates() block defers to the outermost one.

    Buffered updates are not visible to queries until the outermost block exits, or flush_counter_updates() is
    called. A batch must call it before validating each item if that validation may read the counters. The bulk
    API actions and bulk import do so only for models with custom validators configured; validation defined
    elsewhere (e.g. a model's clean() method) sees the counts from before the batch.

    Each flush takes its row locks in a fixed order, but a batch which flushes per item takes them in the order
    of its items, as an unbuffered batch does.
    """
    alias = using or DEFAULT_DB_ALIAS
    # Note: in_atomic_block is an undocumented Django internal
    if not transaction.get_connection(alias).in_atomic_block:
        # There is no transaction to defer the updates to the end of
        yield
        return
    stack = _get_buffer_stack(alias)
    # Maps each savepoint scope to its _SavepointDeltas; shared with any nested block
    buffer = stack[0] if stack else {}
    stack.append(buffer)
    try:
        yield
    except BaseException:
        if len(stack) == 1:
            _pop_buffered_deltas(buffer, alias)
        raise
    finally:
        stack.pop()
    if stack:
        return
    deltas = _pop_buffered_deltas(buffer, alias)
    # Note: needs_rollback is a Django internal; transaction.get_rollback() is the public equivalent
    if not transaction.get_connection(alias).needs_rollback:
        _flush_counter_updates(deltas, alias)


def flush_counter_updates(using=None):
    """
    Write the counter updates buffered so far on the given database, so that the queries which follow see them.
    Has no effect outside a buffer_counter_updates() block.
    """
    alias = using or DEFAULT_DB_ALIAS
    # Note: needs_rollback is a Django internal; transaction.get_rollback() is the public equivalent
    if not (stack := _get_buffer_stack(alias)) or transaction.get_connection(alias).needs_rollback:
        return
    buffer = stack[0]
    deltas = _sum_buffered_deltas(buffer, alias)
    deltas = {key: value for key, value in deltas.items() if value}
    if not deltas:
        return
    _flush_counter_updates(deltas, alias)
    # Offset what was written within the current savepoint scope, so that rolling it back restores the deltas
    scoped_deltas = _get_scoped_deltas(buffer, alias)
    for key, value in deltas.items():
        scoped_deltas[key] -= value


def update_counter(model, pk, counter_name, value, using=None):
    """
    Increment or decrement a counter field on an object identified by its model and primary key (PK). Positive values
    will increment; negative values will decrement. Within a buffer_counter_updates() block for the same database,
    the change is recorded and written when that block exits.
    """
    if stack := _get_buffer_stack(alias := using or router.db_for_write(model)):
        _get_scoped_deltas(stack[0], alias)[(model, pk, counter_name)] += value
        return
    model.objects.using(using).filter(pk=pk).update(
        **{counter_name: F(counter_name) + value}
    )


def update_counts(model, field_name, related_query):
    """
    Perform a bulk update for the given model and counter field. For example,

        update_counts(Device, '_interface_count', 'interfaces')

    will effectively set

        Device.objects.update(_interface_count=Count('interfaces'))
    """
    subquery = Subquery(
        model.objects.filter(pk=OuterRef('pk')).annotate(_count=Count(related_query)).values('_count')
    )
    return chunked_update(model.objects.all(), **{
        field_name: subquery
    })


#
# Signal handlers
#

def post_save_receiver(sender, instance, created, using=None, **kwargs):
    """
    Update counter fields on related objects when a TrackingModelMixin subclass is created or modified.
    """
    for field_name, counter_name in get_counters_for_model(sender):
        parent_model = sender._meta.get_field(field_name).related_model
        new_pk = getattr(instance, field_name, None)
        has_old_field = field_name in instance.tracker
        old_pk = instance.tracker.get(field_name) if has_old_field else None

        # Update the counters on the old and/or new parents as needed
        if old_pk is not None:
            update_counter(parent_model, old_pk, counter_name, -1, using=using)
        if new_pk is not None and (has_old_field or created):
            update_counter(parent_model, new_pk, counter_name, 1, using=using)


def _parent_is_being_deleted(origin, parent_model, parent_pk):
    """
    Return True if `origin` (the object or queryset that `delete()` was called on) indicates that
    the parent identified by (parent_model, parent_pk) is itself being deleted as part of the same
    operation. In that case, decrementing its counter is wasted work: the parent row is going away,
    so the UPDATE would be a no-op. Skipping it avoids an N+1 storm of pointless UPDATEs when a
    parent with many tracked children is deleted (e.g. a Device with thousands of Interfaces).

    Note: only the *direct* parent is detected, since `origin` is just the top-level object/queryset
    delete() was called on. In a deeper cascade (DeviceType -> Device -> Interface) `origin` stays
    the DeviceType, so intermediate Devices' interface counters still get the (harmless) no-op
    UPDATE. Suppressing that would require the full deletion set, which the signals don't expose.
    """
    if origin is None:
        return False
    if isinstance(origin, QuerySet):
        # A bulk delete; every collected child belongs to an object in this queryset by construction
        return origin.model is parent_model
    # A single object delete
    return isinstance(origin, parent_model) and origin.pk == parent_pk


def pre_delete_receiver(sender, instance, origin, using=None, **kwargs):
    """
    Before a tracked object is deleted, check whether its row has already been removed (e.g. by an
    earlier cascade) and, if so, flag it so post_delete_receiver skips the now-redundant counter
    update. The existence check is skipped when the tracked parent is itself being deleted, since
    the counter update would be skipped regardless — this avoids a SELECT per cascaded child.
    """
    for field_name, counter_name in get_counters_for_model(sender):
        parent_model = sender._meta.get_field(field_name).related_model
        parent_pk = getattr(instance, field_name, None)
        if parent_pk is None or _parent_is_being_deleted(origin, parent_model, parent_pk):
            continue
        # A tracked parent will survive this operation, so the double-delete guard is needed
        if not sender.objects.using(using).filter(pk=instance.pk).exists():
            instance._previously_removed = True
        return


def post_delete_receiver(sender, instance, origin, using=None, **kwargs):
    """
    Update counter fields on related objects when a TrackingModelMixin subclass is deleted.
    """
    if hasattr(instance, '_previously_removed'):
        return

    for field_name, counter_name in get_counters_for_model(sender):
        parent_model = sender._meta.get_field(field_name).related_model
        parent_pk = getattr(instance, field_name, None)

        # Decrement the parent's counter by one, unless the parent is itself being deleted
        if parent_pk is not None and not _parent_is_being_deleted(origin, parent_model, parent_pk):
            update_counter(parent_model, parent_pk, counter_name, -1, using=using)


#
# Registration
#

def connect_counters(*models):
    """
    Register counter fields and connect signal handlers for their child models.
    Ensures exactly one receiver per child (sender), even when multiple counters
    reference the same sender (e.g., Device).
    """
    connected = set()  # child models we've already connected

    for model in models:
        # Find all CounterCacheFields on the model
        counter_fields = [field for field in model._meta.get_fields() if isinstance(field, CounterCacheField)]

        for field in counter_fields:
            to_model = apps.get_model(field.to_model_name)

            # Register the counter in the registry
            change_tracking_fields = registry['counter_fields'][to_model]
            change_tracking_fields[f'{field.to_field_name}_id'] = field.name

            # Connect signals once per child model
            if to_model in connected:
                continue

            # Ensure dispatch_uid is unique per model (sender), not per field
            uid_base = f'countercache.{to_model._meta.label_lower}'

            # Connect the post_save and post_delete handlers
            post_save.connect(
                post_save_receiver,
                sender=to_model,
                weak=False,
                dispatch_uid=f'{uid_base}.post_save',
            )
            pre_delete.connect(
                pre_delete_receiver,
                sender=to_model,
                weak=False,
                dispatch_uid=f'{uid_base}.pre_delete',
            )
            post_delete.connect(
                post_delete_receiver,
                sender=to_model,
                weak=False,
                dispatch_uid=f'{uid_base}.post_delete',
            )

            connected.add(to_model)
