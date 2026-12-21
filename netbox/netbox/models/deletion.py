import copy
import logging

from django.contrib.contenttypes.fields import GenericRelation
from django.core.exceptions import FieldDoesNotExist
from django.db import router, transaction
from django.db.models.deletion import CASCADE, Collector
from django.utils.translation import gettext as _

logger = logging.getLogger("netbox.models.deletion")


def model_is_managed(model, using):
    """
    Return whether the database router considers the model managed in the given database.
    """
    return router.allow_migrate_model(using, model)


def run_protection_rules(instance):
    """
    Run any deletion protection rules for an object ahead of releasing the references to it, so that the rules see
    it while it is still referenced. (They run again, as for any object, when its deletion is recorded.)
    """
    # TODO: Fix circular imports
    from django.core.exceptions import ValidationError

    from extras.utils import run_validators
    from netbox.config import get_config
    from utilities.data import get_config_value_ci
    from utilities.exceptions import AbortRequest

    validators = get_config_value_ci(get_config().PROTECTION_RULES, instance._meta.label_lower, default=[])
    try:
        run_validators(instance, validators)
    except ValidationError as e:
        raise AbortRequest(
            _("Deletion is prevented by a protection rule: {message}").format(message=e)
        )


def release_update_fields(instance, field_names):
    """
    Return the update_fields for saving an object whose references were released. custom_field_data is included
    when save() will populate a default, which the change log records.
    """
    from extras.models import CustomField

    update_fields = [*field_names, 'last_updated']
    if CustomField.objects.get_defaults_for_model(instance).keys() - instance.custom_field_data.keys():
        update_fields.append('custom_field_data')
    return update_fields


class CountOnly:
    """
    A stand-in for a list of dependent instances that reports a count without holding any
    instances. Used on the delete-confirmation page for high-cardinality relations (e.g. a
    JobsMixin object's jobs) which we deliberately do not materialize (see #22812). It is a
    lenient, empty iterable: `len()` returns the true row count, but iterating yields nothing,
    so it slots into the same `{model: <iterable>}` mapping as real instance lists and renders
    as a non-expandable row.
    """
    # Template flag: distinguishes a count-only entry (no instances to list) from a real list,
    # so the confirmation page can render it without an expand/collapse affordance.
    count_only = True

    def __init__(self, count):
        self.count = count

    def __len__(self):
        return self.count

    def __iter__(self):
        return iter(())


class ScopedCollector(Collector):
    """
    Skip cascades and field updates for related models outside the deletion's database scope.
    """

    @staticmethod
    def get_model(objs):
        """
        Return the model of the objects passed to collect(), without evaluating a QuerySet.
        """
        return getattr(objs, 'model', None) or (type(objs[0]) if objs else None)

    def collect(self, objs, source=None, *args, **kwargs):
        # A cascade (from a ForeignKey or GenericRelation) passes the model being deleted as the source
        if source is not None:
            model = self.get_model(objs)
            if model is not None and not model_is_managed(model, self.using):
                return None
        return super().collect(objs, source, *args, **kwargs)

    def add_field_update(self, field, value, objs):
        # SET_NULL, SET_DEFAULT, and SET()
        if not model_is_managed(field.model, self.using):
            return
        super().add_field_update(field, value, objs)


class ConfirmCollector(ScopedCollector):
    """
    A display-only Collector used to enumerate the objects that would be deleted along with a
    given object, for rendering the delete confirmation page. It behaves like Django's stock
    Collector (preserving the full FK cascade graph and its ProtectedError/RestrictedError
    behavior) except that it does not descend into the `jobs` GenericRelation. A JobsMixin
    object can accumulate thousands of Jobs, each carrying large data/log_entries payloads;
    materializing them all just to render a confirmation page can exhaust memory (see #22812).
    Instead, the related Jobs are counted and recorded in `generic_relation_counts`.

    This is intentionally specific to Job, the only high-cardinality GenericRelation in the
    data model; it is not a general count-out over every GenericRelation. If another relation
    ever needs the same treatment, extend the check in collect() (and the matching write-path
    batching in JobsMixin/ScriptModule.delete) rather than assuming this already handles it.
    """
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.generic_relation_counts = {}

    def collect(self, objs, source=None, *args, **kwargs):
        """
        Override collect() to count the `jobs` GenericRelation rather than descend into it.

        Django's Collector offers no per-relation skip hook, so we intercept the one call it
        makes when cascading into a GenericRelation: collect(sub_objs, source=model, ...), where
        `sub_objs` is a queryset of the related model. When that model is Job, we count the rows
        instead of collecting (and thus instantiating) them, and forward every other call to the
        stock implementation untouched. A directly-deleted Job (top-level call, source=None)
        still collects normally.
        """
        from core.models import Job

        # Jobs outside the deletion's database scope are left for ScopedCollector to skip, so are not counted
        if source is not None and getattr(objs, 'model', None) is Job and model_is_managed(Job, self.using):
            # Django calls this branch for the jobs relation even when there are none; only record
            # a count when there are actually jobs, so jobless objects don't get a spurious
            # "0 jobs" row on the delete-confirmation page.
            count = objs.count()
            if count:
                self.generic_relation_counts[Job] = self.generic_relation_counts.get(Job, 0) + count
            return None
        return super().collect(objs, source=source, *args, **kwargs)


class CustomCollector(ScopedCollector):
    """
    Override Django's stock Collector to handle GenericRelations and ensure proper ordering of cascading deletions.
    """

    def collect(
        self,
        objs,
        source=None,
        nullable=False,
        collect_related=True,
        source_attr=None,
        reverse_dependency=False,
        keep_parents=False,
        fail_on_restricted=True,
    ):
        # By default, Django will force the deletion of dependent objects before the parent only if the ForeignKey field
        # is not nullable. We want to ensure proper ordering regardless, so if the ForeignKey has `on_delete=CASCADE`
        # applied, we set `nullable` to False when calling `collect()`.
        # Find the model without evaluating objs, which would load every related object, even those to be skipped
        if source and source_attr and (model := self.get_model(objs)) is not None:
            field = model._meta.get_field(source_attr)
            if field.remote_field.on_delete == CASCADE:
                nullable = False

        super().collect(
            objs,
            source=source,
            nullable=nullable,
            collect_related=collect_related,
            source_attr=source_attr,
            reverse_dependency=reverse_dependency,
            keep_parents=keep_parents,
            fail_on_restricted=fail_on_restricted,
        )

        # Add GenericRelations to the dependency graph
        processed_relations = set()
        for _model, instances in list(self.data.items()):
            for instance in instances:
                # Get all GenericRelations for this model
                for field in instance._meta.private_fields:
                    if isinstance(field, GenericRelation):
                        # Create a unique key for this relation
                        relation_key = f"{instance._meta.model_name}.{field.name}"
                        if relation_key in processed_relations:
                            continue
                        processed_relations.add(relation_key)

                        # Add the model that the generic relation points to as a dependency
                        self.add_dependency(field.related_model, instance, reverse_dependency=True)

    def update_collected(self, obj, field_names):
        """
        Copy the given fields from a saved copy of an object onto the instance collected for deletion (if any), so
        that the change recorded for its deletion reflects them.
        """
        if (collected := self._collected_by_pk.get(type(obj))) is None:
            collected = self._collected_by_pk[type(obj)] = {
                instance.pk: instance for instance in self.data.get(type(obj), ())
            }
        if (instance := collected.get(obj.pk)) is None:
            return
        # Deletion protection rules must see the object as it was before its references were released
        if not hasattr(instance, '_pre_release_state'):
            instance._pre_release_state = copy.copy(instance)
        # The save which released the fields may also have set these
        for field_name in (*field_names, 'last_updated', 'custom_field_data'):
            try:
                attname = obj._meta.get_field(field_name).attname
            except FieldDoesNotExist:
                continue
            setattr(instance, attname, getattr(obj, attname))
        if hasattr(instance, '_prechange_snapshot'):
            instance.snapshot()

    def delete(self):
        # Clear any cached references to the objects being deleted first, so that each clear is
        # recorded and precedes the DELETE. Django nulls a SET_NULL column with a bulk UPDATE,
        # which emits no post_save and so is never change-logged. Models opt in by defining
        # clear_cached_references(); it covers cascaded objects as well as directly deleted ones,
        # but only on this collector -- a queryset delete uses Django's and bypasses it.
        self._collected_by_pk = {}
        with transaction.atomic(using=self.using, savepoint=False):
            try:
                for model, instances in self.data.items():
                    if clear_references := getattr(model, 'clear_cached_references', None):
                        for instance in instances:
                            run_protection_rules(instance)
                        clear_references(instances, self)

                result = super().delete()
            except Exception:
                # The releases were rolled back, so the collected instances hold their references again
                for collected in self._collected_by_pk.values():
                    for instance in collected.values():
                        if (state := instance.__dict__.pop('_pre_release_state', None)) is not None:
                            instance.__dict__.update({k: v for k, v in state.__dict__.items() if k != '_state'})
                raise

        # The copies described the deleted objects, and must not outlive them on instances which are reused
        for collected in self._collected_by_pk.values():
            for instance in collected.values():
                instance.__dict__.pop('_pre_release_state', None)
        return result


class DeleteMixin:
    """
    Mixin to override the model delete function to use our custom collector.
    """

    def delete(self, using=None, keep_parents=False):
        """
        Override delete to use our custom collector.
        """
        using = using or router.db_for_write(self.__class__, instance=self)
        if self._get_pk_val() is None:
            raise ValueError(
                _("{object_name} object can't be deleted because its {pk_attname} attribute is set to None.").format(
                    object_name=self._meta.object_name,
                    pk_attname=self._meta.pk.attname,
                )
            )

        # Pass origin=self (matching Django's Model.delete) so signal receivers can tell that
        # cascaded child objects are being deleted as part of deleting this object.
        collector = CustomCollector(using=using, origin=self)
        collector.collect([self], keep_parents=keep_parents)

        return collector.delete()

    delete.alters_data = True

    @classmethod
    def verify_mro(cls, instance):
        """
        Verify that this mixin is first in the MRO.
        """
        mro = instance.__class__.__mro__
        if mro.index(cls) != 0:
            raise RuntimeError(f"{cls.__name__} must be first in the MRO. Current MRO: {mro}")
