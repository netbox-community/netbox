import difflib
import re
from collections.abc import Iterator, Mapping
from copy import copy, deepcopy
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from importlib import import_module
from types import SimpleNamespace

from django.apps import apps
from django.contrib.contenttypes.fields import GenericForeignKey, GenericRelation
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import FieldDoesNotExist
from django.db import models
from django.db.models import prefetch_related_objects
from django.db.models.fields.related_descriptors import ManyToManyDescriptor, ReverseManyToOneDescriptor
from django.db.models.query import ModelIterable
from django.utils import timezone
from django.utils.datastructures import MultiValueDict
from jinja2.exceptions import TemplateRuntimeError
from netaddr import IPAddress, IPNetwork
from rest_framework import ISO_8601
from rest_framework.fields import DateTimeField, SkipField
from rest_framework.relations import ManyRelatedField, PKOnlyObject
from rest_framework.serializers import Serializer
from rest_framework.utils.encoders import JSONEncoder

from netbox.api.exceptions import SerializerNotFound
from netbox.api.fields import ChoiceField, RelatedObjectsField
from netbox.api.filters import OrderingFilter
from netbox.api.gfk_fields import GFKSerializerField
from netbox.models.features import model_is_public
from netbox.registry import registry
from utilities.api import (
    _get_base_queryset,
    _get_declared_prefetches,
    _get_nested_serializer,
    get_annotations_for_serializer,
    get_fields_for_serializer,
    get_prefetches_for_serializer,
    get_serializer_for_model,
)

__all__ = (
    'NATIVE_VALUE_TYPES',
    'ChoiceValue',
    'RelatedObjectList',
    'TemplateDataJSONEncoder',
    'TemplateObject',
    'TemplateObjectList',
    'get_missing_field_hint',
    'get_query_function',
    'get_template_context_data',
    'get_template_object',
    'get_template_objects',
    'template_json_default',
    'to_template_data',
)

# Native values which templates receive as they are (e.g. an IPAddress' address), matched by exact type
NATIVE_VALUE_TYPES = (IPAddress, IPNetwork, date, datetime, time, timedelta)

# Values which to_template_data() passes through unchanged, matched by exact type
_PLAIN_VALUE_TYPES = (str, int, float, Decimal, bool, *NATIVE_VALUE_TYPES)

# Renders a datetime with a time zone as REST API serializers do, in the configured time zone
_DATETIME_FIELD = DateTimeField(format=ISO_8601)

# The number of objects a TemplateObjectList loads at a time
TEMPLATE_OBJECTS_CHUNK_SIZE = 1000

# The related objects represented by each model's serializer (see _get_relations()), keyed by model
_relations = {}

# The names of the choice fields of each model's serializer (see _get_choice_fields()), keyed by model
_choice_fields = {}

# Marks a field holding generic object references ({object_type, object_id, object}), e.g. cable terminations
_GENERIC_OBJECTS = object()

# Marks a field for which an object has no value (e.g. an object the rendering user may not view)
_MISSING = object()

# Replacements for names which legacy templates commonly use, but objects don't provide in restricted rendering
_LEGACY_NAME_HINTS = {
    'cf': "Custom field values are under custom_fields (e.g. custom_fields.name).",
    'get_absolute_url': "Use display_url for the object's URL.",
    'get_config_context': "Use config_context.",
}


def get_template_object(instance, state):
    """
    Return a TemplateObject representing the given instance. The caller is responsible for ensuring that the rendering
    user is permitted to view it.
    """
    _check_state(state)
    model = type(instance)
    if _get_serializer_class(model) is None:
        raise ValueError(f"{model._meta.label} has no REST API serializer.")
    batch = _Batch(model, [instance.pk], state, state.cache, instance=instance)
    state.cache[(model, instance.pk)] = batch
    return TemplateObject({'id': instance.pk}, model, state, batch=batch)


def get_template_objects(queryset, state):
    """
    Return a lazy TemplateObjectList representing the objects in the given queryset which the rendering user is
    permitted to view. A sliced queryset is represented by the same slice of those objects.
    """
    _check_state(state)
    if _get_serializer_class(queryset.model) is None or not hasattr(queryset, 'restrict'):
        raise ValueError(f"{queryset.model._meta.label} does not support restricted rendering.")
    if queryset.query.is_sliced:
        # A sliced queryset (e.g. interfaces[:5]) can't be restricted, so take the same slice of the permitted objects
        start, stop = queryset.query.low_mark, queryset.query.high_mark
        queryset = queryset.all()
        queryset.query.clear_limits()
        return TemplateObjectList(queryset, state)[start:stop]
    return TemplateObjectList(queryset, state)


def get_query_function(state):
    """
    Return the query() function for restricted rendering, which returns the objects of a model matching the given REST
    API filters, limited to those the rendering user is permitted to view.
    """
    _check_state(state)

    def query(model, /, ordering=None, limit=None, **filters):
        return _query(state, model, ordering, limit, filters)

    return query


def get_template_context_data(value):
    """
    Return a copy of a restricted rendering context for display, with each TemplateObject replaced by its full
    representation and each TemplateObjectList by its description.
    """
    if isinstance(value, TemplateObject):
        return deepcopy(value._get_full_data())
    if isinstance(value, TemplateObjectList):
        return repr(value)
    if isinstance(value, dict):
        return {key: get_template_context_data(item) for key, item in value.items()}
    if isinstance(value, list):
        return [get_template_context_data(item) for item in value]
    return value


def get_missing_field_hint(obj, name):
    """
    Return a message explaining why a TemplateObject or list of objects has no attribute with the given name, or None
    for any other object.
    """
    if type(obj) is TemplateObject:
        return obj._describe_missing(name)
    if type(obj) in (TemplateObjectList, RelatedObjectList):
        return (
            f"A list of objects has no attribute {name!r}. Lists provide all(), count() and first(). Filter them with "
            f"selectattr() or rejectattr(), or fetch objects with query()."
        )
    return None


def template_json_default(obj):
    """
    JSON encoder hook for restricted rendering: TemplateObjects serialize to their full representation.
    """
    if isinstance(obj, TemplateObject):
        return obj._get_full_data()
    if isinstance(obj, TemplateObjectList):
        return [item._get_full_data() for item in obj]
    if isinstance(obj, Decimal):
        return float(obj)
    if type(obj) in NATIVE_VALUE_TYPES:
        return _render_native_value(obj)
    raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")


class TemplateDataJSONEncoder(JSONEncoder):
    """
    REST framework's JSON encoder, which also renders IP addresses, dates and times as REST API responses do. Used to
    reduce data supplied for restricted rendering (e.g. by plugins) to plain values.
    """
    def default(self, obj):
        if type(obj) in NATIVE_VALUE_TYPES:
            return _render_native_value(obj)
        return super().default(obj)


class ChoiceValue(dict):
    """
    The {value, label} representation of a choice field, which renders as its value, and compares and hashes as it
    (e.g. so that {{ x.status }} renders "active", x.status == 'active' is true, and choices can be sorted and grouped).
    """
    def __str__(self):
        return str(self.get('value'))

    def __eq__(self, other):
        if isinstance(other, Mapping):
            return super().__eq__(other)
        return self.get('value') == other

    def __ne__(self, other):
        return not self == other

    def __hash__(self):
        return hash(self.get('value'))

    def __lt__(self, other):
        return self.get('value') < _get_choice_value(other)

    def __le__(self, other):
        return self.get('value') <= _get_choice_value(other)

    def __gt__(self, other):
        return self.get('value') > _get_choice_value(other)

    def __ge__(self, other):
        return self.get('value') >= _get_choice_value(other)


def _get_choice_value(other):
    return other.get('value') if isinstance(other, Mapping) else other


class RelatedObjectList(list):
    """
    A list of related objects (e.g. an object's tags), which provides the all(), count() and first() methods of a
    TemplateObjectList.
    """
    def all(self):
        return self

    def count(self, *args):
        # Without arguments, the number of objects, as for a TemplateObjectList (rather than list.count())
        return super().count(*args) if args else len(self)

    def first(self):
        return self[0] if self else None


class TemplateObject(Mapping):
    """
    A read-only representation of a NetBox object for restricted template rendering. Behaves as a dict holding the
    object's REST API representation. Fields are loaded on demand, as are related objects not fully represented,
    limited to those the rendering user is permitted to view.
    """
    def __init__(self, data, model, state, batch=None, batches=None):
        # The fields known without loading the object (e.g. its brief representation as a related object)
        self._data = data
        self._model = model
        self._state = state
        self._batch = batch
        self._batches = batches
        self._wrapped = {}

    def __getitem__(self, key):
        if key in self._wrapped:
            return _copy_containers(self._wrapped[key])
        if key in self._data:
            value = self._data[key]
        else:
            value = self._load(key)
            if isinstance(value, TemplateObjectList):
                self._wrapped[key] = value
                return value
        if key not in _get_relations(self._model) and isinstance(value, (dict, list)):
            # Return a copy, so that a template can't alter the retained representation
            if isinstance(value, dict) and key in _get_choice_fields(self._model):
                return ChoiceValue(deepcopy(value))
            return deepcopy(value)
        self._wrapped[key] = self._wrap(key, value)
        return _copy_containers(self._wrapped[key])

    def __iter__(self):
        return iter(self._get_full_data())

    def __len__(self):
        return len(self._get_full_data())

    def __bool__(self):
        # Always represents an object, so avoid loading it (via __len__) just to test truthiness
        return True

    def __eq__(self, other):
        if isinstance(other, TemplateObject):
            return (self._model, self._data.get('id')) == (other._model, other._data.get('id'))
        return NotImplemented

    def __hash__(self):
        return hash((self._model, self._data.get('id')))

    def __str__(self):
        return str(self.get('display', ''))

    def __repr__(self):
        # Avoid loading the object (e.g. while formatting an error message)
        label = self._model._meta.label if self._model is not None else None
        return f'<TemplateObject {label} id={self._data.get("id")!r}>'

    def _describe_missing(self, name):
        """
        Return a message explaining why the object has no field with the given name.
        """
        if self._model is None:
            return None
        label = self._model._meta.label_lower
        pk = self._data.get('id')
        if (batch := self._get_batch()) is not None and pk not in batch.get_instances():
            return (
                f"{label} {pk} has no field {name!r}: the object doesn't exist or the rendering user isn't permitted "
                f"to view it, so only the fields of its brief representation are available ({', '.join(self._data)})."
            )
        message = f"{label} has no field {name!r}."
        if hint := _get_legacy_name_hint(self._model, name):
            return f'{message} {hint}'
        if matches := difflib.get_close_matches(name, _get_field_names(self._model, self._state), n=1):
            return f'{message} Did you mean {matches[0]!r}?'
        return message

    def _get_batch(self):
        if self._batch is None and self._model is not None and (pk := self._data.get('id')) is not None:
            self._batch = _get_batch(self._model, pk, self._state, self._batches)
        return self._batch

    def _get_full_data(self):
        """
        Return the object's full representation, or the fields it was created with if the rendering user isn't
        permitted to view it.
        """
        if (batch := self._get_batch()) is not None and (data := batch.get_row(self._data['id'])) is not None:
            return data
        return self._data

    def _load(self, key):
        """
        Return a field the object wasn't created with (loaded for every object in its batch), or the list of objects
        related through an optional reverse relation (e.g. a device's interfaces).
        """
        if (batch := self._get_batch()) is None:
            raise KeyError(key)
        pk = self._data['id']
        if (value := batch.get(pk, key)) is _MISSING:
            if pk is None or (value := batch.get_related(pk, key)) is None:
                raise KeyError(key)
        return value

    def _wrap(self, key, value):
        relation = _get_relations(self._model).get(key)
        if relation is None or value is None:
            return deepcopy(value)
        if relation is _GENERIC_OBJECTS:
            if isinstance(value, list):
                return [self._wrap_generic_object(item) for item in value]
            return deepcopy(value)
        if isinstance(relation, str):
            # A generic foreign key: the related model is given by its content type field
            model = _get_model(self.get(relation))
        else:
            model = relation
        if model is not None and isinstance(value, list):
            return RelatedObjectList(self._wrap_object(item, model) for item in value)
        if model is not None and isinstance(value, dict):
            return self._wrap_object(value, model)
        return deepcopy(value)

    def _wrap_generic_object(self, item):
        if not isinstance(item, dict) or not isinstance(item.get('object'), dict):
            return deepcopy(item)
        if (model := _get_model(item.get('object_type'))) is None:
            return deepcopy(item)
        return {**deepcopy(item), 'object': self._wrap_object(item['object'], model)}

    def _wrap_object(self, data, model):
        # A related object is retained for as long as this one
        batches = self._batches if self._batch is None else self._batch.batches
        return TemplateObject(data, model, self._state, batches=batches)


class TemplateObjectList:
    """
    A lazy, read-only list of TemplateObjects, limited to the objects the rendering user is permitted to view. Objects
    are loaded in chunks as the list is iterated, so a long list is never held in memory as a whole.
    """
    def __init__(self, queryset, state, limit=None, max_results=None, pks=None, batches=None):
        # Given the keys of its objects, the list never evaluates the queryset
        if pks is None:
            queryset = _restrict(queryset, state.user)
            # Order an unordered queryset, so that the objects returned are deterministic
            queryset = queryset if queryset.ordered else queryset.order_by('pk')
        self._queryset = queryset
        self._state = state
        self._limit = limit
        self._max_results = max_results
        self._pks = pks
        self._batches = batches
        # The loaded objects, retained only for a list which fits in one chunk
        self._items = None
        self._first = None

    def __iter__(self):
        if self._items is not None:
            return iter(self._items)
        return self._iter_objects()

    def __reversed__(self):
        if self._items is not None:
            return reversed(self._items)
        return self._iter_objects(reverse=True)

    def __len__(self):
        if self._items is not None:
            return len(self._items)
        if self._pks is not None:
            return len(self._pks)
        count = self._queryset.count()
        return min(count, self._limit) if self._limit is not None else count

    def __bool__(self):
        if self._items is not None:
            return bool(self._items)
        if self._pks is not None:
            return bool(self._pks)
        return self._queryset.exists()

    def __getitem__(self, index):
        if self._items is not None:
            if isinstance(index, slice):
                items = self._items[index]
                sliced = self._slice([item['id'] for item in items])
                sliced._items = items
                return sliced
            return self._items[index]
        if not isinstance(index, (int, slice)):
            raise TypeError(f'list indices must be integers or slices, not {type(index).__name__}')
        # Read only the keys an index or slice needs (e.g. interfaces[:5]), where it can be determined
        if isinstance(index, int):
            stop = index + 1 if index >= 0 else None
        elif index.step in (None, 1) and (index.start or 0) >= 0 and index.stop is not None and index.stop >= 0:
            stop = index.stop
        else:
            stop = None
        if self._max_results is not None and (stop is None or stop > self._max_results):
            self._check_max_results()
        pks = self._get_pks(stop)
        if isinstance(index, slice):
            return self._slice(pks[index])
        return self._load([pks[index]], cache=True)[0]

    def __repr__(self):
        return f'<TemplateObjectList {self._queryset.model._meta.label}>'

    def all(self):
        return self

    def count(self):
        if self._pks is not None:
            return len(self._pks)
        if self._items is not None and self._limit is None:
            return len(self._items)
        return self._queryset.count()

    def first(self):
        if self._items is not None:
            return self._items[0] if self._items else None
        if self._first is None:
            self._first = self._load(self._get_pks(1), cache=True)
        return self._first[0] if self._first else None

    def _iter_objects(self, reverse=False):
        self._check_max_results()
        pks = self._get_pks()
        if len(pks) <= TEMPLATE_OBJECTS_CHUNK_SIZE:
            self._items = self._load(pks, cache=True)
            yield from reversed(self._items) if reverse else self._items
            return
        # Load a longer list one chunk at a time, without retaining or caching its objects
        starts = range(0, len(pks), TEMPLATE_OBJECTS_CHUNK_SIZE)
        for start in reversed(starts) if reverse else starts:
            items = self._load(pks[start:start + TEMPLATE_OBJECTS_CHUNK_SIZE])
            yield from reversed(items) if reverse else items

    def _check_max_results(self):
        if self._max_results is None or self._limit is not None or self._pks is not None:
            return
        # Count objects rather than rows, which may repeat an object (e.g. ordered by a many-to-many field)
        if len(self._get_pks(self._max_results + 1)) > self._max_results:
            raise TemplateRuntimeError(
                f"query() matched more than {self._max_results} objects. Narrow the filters, or pass a limit."
            )

    def _get_pks(self, stop=None):
        """
        Return the primary keys of the objects in the list, in order, up to the given position and the list's limit.
        """
        if self._pks is not None:
            return self._pks[:stop]
        if self._limit is not None:
            stop = self._limit if stop is None else min(stop, self._limit)
        queryset = self._queryset.values_list('pk', flat=True)
        if stop is not None:
            pks = list(queryset[:stop])
            # Remove any duplicates (e.g. from a distinct queryset ordered by a related field). If there were some, the
            # keys read may stop short of the position, so read them all.
            if len(pks) < stop or len(set(pks)) == len(pks):
                return list(dict.fromkeys(pks))
        return list(dict.fromkeys(queryset))[:stop]

    def _load(self, pks, cache=False):
        return _load_objects(self._queryset.model, pks, self._state, cache=cache, batches=self._batches)

    def _slice(self, pks):
        return TemplateObjectList(self._queryset, self._state, pks=pks, batches=self._batches)


class _Batch:
    """
    A group of objects of one model which are loaded together. Each field of their REST API representations is
    serialized for all of the objects at once, when a template first reads it from any of them.
    """
    def __init__(self, model, pks, state, batches, instance=None):
        self.model = model
        self.pks = pks
        self.state = state
        # Maps (model, pk) to the batch of each object retained for as long as these
        self.batches = batches
        # An object which the caller has ensured the user may view, used as is if the viewset's queryset omits it
        self.instance = instance
        self._instances = None
        self._columns = {}
        self._rows = None
        self._related = {}

    def get(self, pk, name):
        """
        Return the value of a field for the object with the given primary key, or _MISSING if it has none.
        """
        fields = _get_serializer(self.model, self.state)[1]
        if self._rows is None and fields is None:
            self._load_rows()
        if self._rows is not None:
            return self._rows[pk].get(name, _MISSING) if pk in self._rows else _MISSING
        if name not in fields:
            return _MISSING
        if name not in self._columns:
            self._load_column(name, fields[name])
        return self._columns[name].get(pk, _MISSING)

    def get_row(self, pk):
        """
        Return the full representation of the object with the given primary key, or None if the user may not view it.
        """
        if self._rows is None:
            self._load_rows()
        return self._rows.get(pk)

    def get_related(self, pk, name):
        """
        Return the list of objects related to an object through an optional reverse relation, or None if the name
        isn't one.
        """
        if name not in self._related:
            self._related[name] = self._load_related(name)
        if self._related[name] is None:
            return None
        queryset, pks, pending = self._related[name]
        if pk in pending:
            # Group the objects of this list with those of the lists which follow, so that they are loaded together
            parent_pks, count = [pk], len(pks[pk])
            for parent_pk in pending:
                if parent_pk != pk:
                    if (count := count + len(pks[parent_pk])) > TEMPLATE_OBJECTS_CHUNK_SIZE:
                        break
                    parent_pks.append(parent_pk)
            for parent_pk in parent_pks:
                del pending[parent_pk]
            related = [related_pk for parent_pk in parent_pks for related_pk in pks[parent_pk]]
            _register(queryset.model, related, self.state, self.batches)
        return TemplateObjectList(queryset, self.state, pks=pks.get(pk, []), batches=self.batches)

    def get_instances(self):
        """
        Return the objects which the rendering user is permitted to view, by primary key.
        """
        if self._instances is None:
            queryset = self._get_queryset()
            if hasattr(queryset, 'annotate_config_context_data'):
                # Config context data is loaded only where it's rendered, as by the model's viewset
                queryset = queryset.defer('_config_context_data')
            self._instances = self._fetch(queryset)
        return self._instances

    def _get_queryset(self):
        # Start from the REST API viewset's queryset, which may annotate fields the serializer renders
        queryset = _get_base_queryset(self.model).filter(pk__in=self.pks)
        if self.instance is not None:
            return queryset
        return _restrict(queryset, self.state.user) if hasattr(queryset, 'restrict') else queryset.none()

    def _fetch(self, queryset):
        instances = {instance.pk: instance for instance in queryset}
        if self.instance is not None and not instances:
            instance = self.instance
            if instance.pk is None:
                # Deleting an object clears its primary key, which reading its relations (now empty) requires
                instance = copy(instance)
                instance.pk = self.pks[0]
            instances[self.pks[0]] = instance
        return instances

    def _prepare(self, fields=None):
        """
        Return the objects by primary key, with the annotations and prefetches which the REST API uses to serialize
        the given fields (by default, all of them).
        """
        serializer_class = _get_serializer_class(self.model)
        names = set(get_fields_for_serializer(serializer_class, fields))
        base_queryset = _get_base_queryset(self.model)
        annotations = get_annotations_for_serializer(serializer_class, fields)
        if 'config_context' in names and hasattr(base_queryset, 'get_config_context_data_expression'):
            annotations['config_context_data'] = base_queryset.get_config_context_data_expression(
                only_invalidated=True
            )
        prefetches = [
            *_get_declared_prefetches(self.model, names),
            *get_prefetches_for_serializer(serializer_class, fields),
        ]
        # Skip any annotations the viewset's queryset already carries
        if annotations := {
            name: annotation for name, annotation in annotations.items()
            if name not in base_queryset.query.annotations
        }:
            # Annotated fields are serialized from objects of their own
            return self._fetch(self._get_queryset().annotate(**annotations).prefetch_related(*prefetches))
        instances = self.get_instances()
        if prefetches and instances:
            prefetch_related_objects(list(instances.values()), *prefetches)
        return instances

    def _load_column(self, name, field):
        column = {}
        instances = self._prepare((name,))
        _preload_custom_field_objects(field, instances.values())
        for pk, instance in instances.items():
            if (value := _serialize_field(field, instance)) is not _MISSING:
                column[pk] = to_template_data(value)
        self._columns[name] = column

        # Group the related objects which this field represents, so that they too are loaded together
        if (relation := _get_relations(self.model).get(name)) is not None:
            found = {}
            for pk, value in column.items():
                data = {name: value}
                if isinstance(relation, str):
                    data[relation] = self.get(pk, relation)
                _find_related_objects(self.model, data, found)
            self._register_related(found)

    def _load_rows(self):
        serializer = _get_serializer(self.model, self.state)[0]
        instances = self._prepare()
        _preload_custom_field_objects(serializer.fields.get('custom_fields'), instances.values())
        self._rows = {
            pk: to_template_data(serializer.to_representation(instance))
            for pk, instance in instances.items()
        }
        found = {}
        for row in self._rows.values():
            _find_related_objects(self.model, row, found)
        self._register_related(found)

    def _register_related(self, found):
        for model, pks in found.items():
            _register(model, pks, self.state, self.batches)

    def _load_related(self, name):
        """
        Return the queryset of an optional relation (e.g. a device's interfaces), the primary keys of the related
        objects the user may view for each object in the batch, and the objects whose lists are short enough to be
        retained but have yet to be read. Return None if the name isn't one.
        """
        if (relation := _get_optional_relation(self.model, name)) is None:
            return None
        queryset, parent = _get_related_objects(self.model, self.pks, relation)
        if _get_serializer_class(queryset.model) is None or not hasattr(queryset, 'restrict'):
            return None
        queryset = _restrict(queryset, self.state.user)
        # Order an unordered queryset, so that the objects returned are deterministic
        queryset = queryset if queryset.ordered else queryset.order_by('pk')
        pks = {}
        for parent_pk, pk in queryset.values_list(parent, 'pk'):
            # A dict removes any duplicates (e.g. from a distinct queryset ordered by a related field)
            pks.setdefault(parent_pk, {})[pk] = None
        pks = {parent_pk: list(related) for parent_pk, related in pks.items()}
        pending = dict.fromkeys(
            parent_pk for parent_pk in self.pks
            if parent_pk in pks and len(pks[parent_pk]) <= TEMPLATE_OBJECTS_CHUNK_SIZE
        )
        return queryset, pks, pending


#
# Helpers
#

def _check_state(state):
    if state.user is None:
        raise ValueError("Restricted rendering of NetBox objects requires a user.")


def _restrict(queryset, user):
    """
    Return the objects in a queryset which the user is permitted to view, limited to those shared with or owned by the
    user where the model has owners (e.g. saved filters), as in the UI and REST API.
    """
    queryset = queryset.restrict(user, 'view')
    if hasattr(queryset, 'restrict_to_shared'):
        queryset = queryset.restrict_to_shared(user)
    return queryset


def _get_serializer_class(model):
    if model is None:
        return None
    try:
        return get_serializer_for_model(model)
    except SerializerNotFound:
        return None


def _get_model(label):
    if not isinstance(label, str):
        return None
    try:
        return apps.get_model(label)
    except (LookupError, ValueError):
        return None


def _get_filterset_class(model):
    """
    Return the FilterSet for a model which query() can fetch, or None if it can't.
    """
    if model is None or not model_is_public(model) or _get_serializer_class(model) is None:
        return None
    if not hasattr(_get_base_queryset(model), 'restrict'):
        return None
    # FilterSets are registered when their module is imported, which may not have happened yet (e.g. in a worker)
    module_name = f'{model._meta.app_config.name}.filtersets'
    try:
        import_module(module_name)
    except ModuleNotFoundError as e:
        if e.name != module_name:
            raise
    return registry['filtersets'].get(model._meta.label_lower)


def _query(state, label, ordering, limit, filters):
    model = _get_model(label.lower()) if isinstance(label, str) else None
    if (filterset_class := _get_filterset_class(model)) is None:
        raise TemplateRuntimeError(f"query(): {label!r} is not a model which can be queried.")
    serializer_class = _get_serializer_class(model)
    queryset = _get_base_queryset(model).all()
    if hasattr(queryset, 'valid_models'):
        # Omit change records for models which are no longer installed, as the REST API does
        queryset = queryset.valid_models()

    # Apply the filters
    data = MultiValueDict()
    no_results = False
    for name, value in filters.items():
        # Multiple values may be given as a list, or as the result of a filter such as map()
        values = list(value) if isinstance(value, (list, tuple, set, frozenset, Iterator)) else [value]
        # An empty list matches nothing (rather than being ignored, which would match everything)
        no_results = no_results or not values
        data.setlist(name, [_get_filter_value(name, item) for item in values])
    # Some filters (e.g. SavedFilter's "usable") depend on the requesting user
    filterset = filterset_class(data, queryset, request=SimpleNamespace(user=state.user))
    # The filterset applies saved filters (filter and filter_id) itself
    if unknown := [name for name in data if name not in filterset.filters and name not in ('filter', 'filter_id')]:
        raise TemplateRuntimeError(f"query(): unknown filters for {model._meta.label_lower}: {', '.join(unknown)}")
    if not filterset.is_valid():
        errors = '; '.join(f'{name}: {" ".join(messages)}' for name, messages in filterset.errors.items())
        raise TemplateRuntimeError(f"query(): invalid filters for {model._meta.label_lower}: {errors}")
    queryset = filterset.queryset.none() if no_results else filterset.qs

    # Apply the ordering, as the REST API does
    if ordering is not None:
        terms = ordering.split(',') if isinstance(ordering, str) else ordering
        if not isinstance(terms, (list, tuple)) or not all(isinstance(term, str) for term in terms):
            raise TemplateRuntimeError("query(): ordering must be a string or a list of strings.")
        terms = [term.strip() for term in terms]
        view = SimpleNamespace(serializer_class=serializer_class)
        ordering_filter = OrderingFilter()
        valid_terms = ordering_filter.remove_invalid_fields(queryset, terms, view, None)
        if invalid := [term for term in terms if term not in valid_terms]:
            raise TemplateRuntimeError(f"query(): invalid ordering for {model._meta.label_lower}: {', '.join(invalid)}")
        request = SimpleNamespace(query_params={ordering_filter.ordering_param: ','.join(terms)})
        queryset = ordering_filter.filter_queryset(request, queryset, view)

    max_results = state.max_results
    if limit is None:
        return TemplateObjectList(queryset, state, max_results=max_results)
    if type(limit) is not int or limit < 1 or (max_results is not None and limit > max_results):
        maximum = f' no greater than {max_results}' if max_results is not None else ''
        raise TemplateRuntimeError(f"query(): limit must be a positive integer{maximum}.")
    return TemplateObjectList(queryset, state, limit=limit)


def _get_filter_value(name, value):
    """
    Return a filter value as it would appear in a REST API query string.
    """
    if value is None:
        return 'null'
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if type(value) is ChoiceValue:
        # A choice field's value (e.g. another object's status)
        value = value.get('value')
    if isinstance(value, str) and not value:
        raise TemplateRuntimeError(f"query(): the {name} filter was given an empty string.")
    if isinstance(value, (str, int, float, Decimal)):
        return str(value)
    if type(value) in NATIVE_VALUE_TYPES and type(value) is not timedelta:
        # Rendered as in REST API responses (e.g. a prefix as 192.0.2.0/24)
        return _render_native_value(value)
    raise TemplateRuntimeError(
        f"query(): the {name} filter takes strings, numbers, IP addresses, dates and times, or a list of them "
        f"(found {type(value).__name__}). For a related object, pass its ID or slug."
    )


def _get_optional_relation(model, name):
    """
    Return the model relation listed by an optional serializer field (e.g. a device's interfaces, or a site's ASNs), or
    None if the name isn't one.
    """
    serializer_class = _get_serializer_class(model)
    if name not in getattr(serializer_class.Meta, 'optional_fields', ()):
        return None
    field = serializer_class._declared_fields.get(name)
    if isinstance(field, RelatedObjectsField):
        return field.relation
    if isinstance(field, ManyRelatedField):
        # A writable field rendered only on request (e.g. a site's ASNs)
        return field.source or name
    return None


def _get_related_objects(model, pks, relation):
    """
    Return a queryset of the objects related to any of the given objects through a reverse relation, a many-to-many
    field, or a GenericRelation, and the name of the field which holds the primary key of the object each relates to.
    """
    field = getattr(model, relation).field
    if isinstance(field, GenericRelation):
        return _get_base_queryset(field.related_model).filter(**{
            field.content_type_field_name: ContentType.objects.get_for_model(model),
            f'{field.object_id_field_name}__in': pks,
        }), field.object_id_field_name
    if field.model is model and field.many_to_many:
        # A many-to-many field declared on this model
        name = field.related_query_name()
        return _get_base_queryset(field.related_model).filter(**{f'{name}__in': pks}), name
    return _get_base_queryset(field.model).filter(**{f'{field.name}__in': pks}), field.attname


def _get_relations(model):
    """
    Return the related models of the serializer fields which represent related objects, keyed by field name. A generic
    foreign key maps to the name of its content type field.
    """
    if model in _relations:
        return _relations[model]
    # Imported here to avoid a circular import (netbox.api.serializers imports extras.models)
    from netbox.api.serializers.generic import GenericObjectSerializer

    relations = {}
    if serializer_class := _get_serializer_class(model):
        for name, field in serializer_class._declared_fields.items():
            if isinstance(field, GFKSerializerField):
                try:
                    model_field = model._meta.get_field(field.source or name)
                except FieldDoesNotExist:
                    continue
                if isinstance(model_field, GenericForeignKey):
                    relations[name] = model_field.ct_field
            elif isinstance(getattr(field, 'child', field), GenericObjectSerializer):
                relations[name] = _GENERIC_OBJECTS
            elif nested_serializer := _get_nested_serializer(field):
                relations[name] = type(nested_serializer).Meta.model
    _relations[model] = relations
    return relations


def _get_field_names(model, state):
    """
    Return the names of the fields a model's objects provide, including optional reverse relations.
    """
    if (serializer_class := _get_serializer_class(model)) is None:
        return []
    serializer, fields = _get_serializer(model, state)
    names = set(fields if fields is not None else serializer.fields)
    names.update(getattr(serializer_class.Meta, 'optional_fields', ()))
    return sorted(names)


def _get_legacy_name_hint(model, name):
    """
    Return a hint for a name which a legacy template might use (e.g. a model method), or None.
    """
    if name in _LEGACY_NAME_HINTS:
        return _LEGACY_NAME_HINTS[name]
    if match := re.fullmatch(r'get_(\w+)_display', name):
        return f"Use {match[1]}.label for a choice's label."
    attribute = getattr(model, name, None)
    if isinstance(attribute, ReverseManyToOneDescriptor):
        field = attribute.field
        related_model = field.related_model if isinstance(field, GenericRelation) else field.model
        if _get_filterset_class(related_model) is not None:
            return f"Fetch the related {related_model._meta.label_lower} objects with query()."
    if isinstance(attribute, ManyToManyDescriptor):
        related_model = attribute.rel.related_model if attribute.reverse else attribute.rel.model
        if _get_filterset_class(related_model) is not None:
            return f"Fetch the related {related_model._meta.label_lower} objects with query()."
    if callable(attribute) or isinstance(attribute, property):
        return "Model methods and properties aren't available in restricted rendering."
    return None


def _get_choice_fields(model):
    """
    Return the names of the serializer fields which represent choices (as {value, label}).
    """
    if model not in _choice_fields:
        serializer_class = _get_serializer_class(model)
        _choice_fields[model] = frozenset(
            name for name, field in getattr(serializer_class, '_declared_fields', {}).items()
            if isinstance(field, ChoiceField)
        )
    return _choice_fields[model]


def _find_related_objects(model, data, found):
    """
    Add the primary keys of the related objects represented within an object's (possibly partial) representation to
    found, by model.
    """
    for key, relation in _get_relations(model).items():
        if (value := data.get(key)) is None:
            continue
        values = value if isinstance(value, list) else [value]
        if relation is _GENERIC_OBJECTS:
            items = [
                (_get_model(item.get('object_type')), item.get('object')) for item in values if isinstance(item, dict)
            ]
        else:
            # A generic foreign key gives the related model by its content type field
            related_model = _get_model(data.get(relation)) if isinstance(relation, str) else relation
            items = [(related_model, item) for item in values]
        for related_model, item in items:
            if related_model is not None and isinstance(item, dict) and item.get('id') is not None:
                found.setdefault(related_model, {})[item['id']] = None
                _find_related_objects(related_model, item, found)


def _find_batch(model, pk, state, batches):
    batch = batches.get((model, pk))
    if batch is None and batches is not state.cache:
        batch = state.cache.get((model, pk))
    return batch


def _register(model, pks, state, batches):
    """
    Group any of the given objects not yet in a batch into batches, to be loaded together.
    """
    if _get_serializer_class(model) is None:
        return
    pks = [pk for pk in pks if _find_batch(model, pk, state, batches) is None]
    for start in range(0, len(pks), TEMPLATE_OBJECTS_CHUNK_SIZE):
        batch = _Batch(model, pks[start:start + TEMPLATE_OBJECTS_CHUNK_SIZE], state, batches)
        for pk in batch.pks:
            batches[(model, pk)] = batch


def _get_batch(model, pk, state, batches=None):
    """
    Return the batch of the given object, or None if its model has no REST API serializer.
    """
    if batches is None:
        batches = state.cache
    if (batch := _find_batch(model, pk, state, batches)) is None:
        _register(model, [pk], state, batches)
        batch = batches.get((model, pk))
    return batch


def _get_serializer(model, state):
    """
    Return the serializer used for the model's objects throughout a render, and its readable fields by name. The
    fields are None for a serializer which customizes its representation, which can only be rendered as a whole.
    """
    if model not in state.serializers:
        # Request native values (e.g. IP addresses and dates), which templates can use as they are
        serializer = _get_serializer_class(model)(context={'request': None, 'native_values': True})
        fields = None
        if type(serializer).to_representation is Serializer.to_representation:
            fields = {name: field for name, field in serializer.fields.items() if not field.write_only}
        state.serializers[model] = (serializer, fields)
    return state.serializers[model]


def _preload_custom_field_objects(field, instances):
    """
    Load the targets of the given objects' object and multi-object custom fields together, as the REST API does when
    serializing a list. The serializer is shared by every batch of its model, so the targets are added to its cache.
    """
    from extras.api.customfields import CustomFieldsDataField

    if isinstance(field, CustomFieldsDataField):
        field.parent.context.setdefault('cf_object_cache', {}).update(field.get_object_cache(instances))


def _serialize_field(field, instance):
    """
    Return a serializer field's representation of an object, as Serializer.to_representation() derives it.
    """
    try:
        attribute = field.get_attribute(instance)
    except SkipField:
        return _MISSING
    if (attribute.pk if isinstance(attribute, PKOnlyObject) else attribute) is None:
        return None
    return field.to_representation(attribute)


def _copy_containers(value):
    """
    Return a copy of the lists and dicts holding a retained related object (e.g. an object's tags), so that a template
    can't alter them for later reads. The objects themselves are read-only, and aren't copied.
    """
    if isinstance(value, list):
        return type(value)(_copy_containers(item) for item in value)
    if type(value) is dict:
        return {key: _copy_containers(item) for key, item in value.items()}
    return value


def _render_native_value(value):
    """
    Render a native value (e.g. an IP address or a date) as REST API responses do. A datetime with a time zone (e.g.
    created) is in the configured time zone, as its serializer field renders it. One without (e.g. a custom field
    value) is rendered as is, as by REST framework's JSON encoder.
    """
    if type(value) in (IPAddress, IPNetwork):
        return str(value)
    if type(value) is datetime and timezone.is_aware(value):
        return _DATETIME_FIELD.to_representation(value)
    return JSONEncoder().default(value)


def _load_objects(model, pks, state, cache=False, batches=None):
    """
    Return TemplateObjects for the objects with the given primary keys which the rendering user is permitted to view,
    in the order of the keys. The objects are loaded together. If cache is True, they are retained in the given
    batches (by default, for the rest of the render); otherwise, only for as long as they are referenced.
    """
    if not pks or _get_serializer_class(model) is None:
        return []
    if not cache:
        batches = {}
    elif batches is None:
        batches = state.cache
    _register(model, pks, state, batches)
    objects = []
    for pk in pks:
        batch = _find_batch(model, pk, state, batches)
        if pk in batch.get_instances():
            objects.append(TemplateObject({'id': pk}, model, state, batch=batch))
    return objects


def to_template_data(value, state=None):
    """
    Convert a value for restricted rendering to plain dicts, lists, strings, numbers, booleans, and None, keeping IP
    addresses, dates and times as they are. Given a render state, model instances are represented by TemplateObjects,
    and querysets and related managers by TemplateObjectLists. A values queryset (e.g. values_list()) is represented by
    its values.
    """
    if isinstance(value, (TemplateObject, TemplateObjectList)):
        return value
    if state is not None:
        if isinstance(value, models.Model):
            return get_template_object(value, state)
        if isinstance(value, models.Manager):
            # A related manager (e.g. device.interfaces) is represented by its objects
            value = value.all()
        if isinstance(value, models.QuerySet):
            if not issubclass(value._iterable_class, ModelIterable):
                return to_template_data(list(value), state)
            return get_template_objects(value, state)
    if isinstance(value, dict):
        return {key: to_template_data(item, state) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [to_template_data(item, state) for item in value]
    if value is None or type(value) in _PLAIN_VALUE_TYPES:
        return value
    if isinstance(value, str):
        # A str subclass (e.g. a SafeString) may return itself from str()
        return str.__str__(value)
    # Anything else (e.g. a lazy translation string) is represented by its string value
    return str(value)
