from collections.abc import Mapping
from copy import deepcopy
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from importlib import import_module
from types import SimpleNamespace

from django.apps import apps
from django.contrib.contenttypes.fields import GenericForeignKey, GenericRelation
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import FieldDoesNotExist
from django.db import models
from django.utils.datastructures import MultiValueDict
from jinja2.exceptions import TemplateRuntimeError
from netaddr import IPAddress, IPNetwork

from netbox.api.exceptions import SerializerNotFound
from netbox.api.fields import RelatedObjectsField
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
from utilities.json import render_native_values

__all__ = (
    'NATIVE_VALUE_TYPES',
    'TemplateObject',
    'TemplateObjectList',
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

# The number of objects a TemplateObjectList loads at a time
TEMPLATE_OBJECTS_CHUNK_SIZE = 1000

# The related objects represented by each model's serializer (see _get_relations()), keyed by model
_relations = {}

# Marks a field holding generic object references ({object_type, object_id, object}), e.g. cable terminations
_GENERIC_OBJECTS = object()


def get_template_object(instance, state):
    """
    Return a TemplateObject representing the given instance. The caller is responsible for ensuring that the rendering
    user is permitted to view it.
    """
    _check_state(state)
    model = type(instance)
    if (serializer_class := _get_serializer_class(model)) is None:
        raise ValueError(f"{model._meta.label} has no REST API serializer.")
    # Reload the object from the REST API viewset's queryset, which may annotate fields the serializer renders
    queryset = _prepare_queryset(_get_base_queryset(model).filter(pk=instance.pk), serializer_class)
    data = _serialize(serializer_class, queryset.first() or instance)
    state.cache[(model, instance.pk)] = data
    return TemplateObject(data, model, state, full=True)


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
    Return a copy of a restricted rendering context for display, with each TemplateObject replaced by the
    representation it holds (fetching nothing) and each TemplateObjectList by its description.
    """
    if isinstance(value, TemplateObject):
        return deepcopy(value._data)
    if isinstance(value, TemplateObjectList):
        return repr(value)
    if isinstance(value, dict):
        return {key: get_template_context_data(item) for key, item in value.items()}
    if isinstance(value, list):
        return [get_template_context_data(item) for item in value]
    return value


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
    if type(obj) is timedelta:
        # As REST framework's JSON encoder renders it
        return str(obj.total_seconds())
    if type(obj) in NATIVE_VALUE_TYPES:
        # Rendered as in REST API responses
        return render_native_values(obj)
    raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")


class TemplateObject(Mapping):
    """
    A read-only representation of a NetBox object for restricted template rendering. Behaves as a dict holding the
    object's REST API representation. Related objects not fully represented are fetched on demand, limited to those
    the rendering user is permitted to view.
    """
    def __init__(self, data, model, state, full=False):
        self._data = data
        self._model = model
        self._state = state
        self._full = full
        self._wrapped = {}

    def __getitem__(self, key):
        if key in self._wrapped:
            return self._wrapped[key]
        if key not in self._data:
            if (relation := self._get_reverse_relation(key)) is not None:
                self._wrapped[key] = TemplateObjectList(relation, self._state)
                return self._wrapped[key]
            self._resolve()
        value = self._data[key]
        if key not in _get_relations(self._model) and isinstance(value, (dict, list)):
            # Return a copy, so that a template can't alter the cached representation
            return deepcopy(value)
        self._wrapped[key] = self._wrap(key, value)
        return self._wrapped[key]

    def __iter__(self):
        self._resolve()
        return iter(self._data)

    def __len__(self):
        self._resolve()
        return len(self._data)

    def __bool__(self):
        # Always represents an object, so avoid resolving it (via __len__) just to test truthiness
        return True

    def __eq__(self, other):
        if isinstance(other, TemplateObject):
            return (self._model, self._data.get('id')) == (other._model, other._data.get('id'))
        return NotImplemented

    def __hash__(self):
        return hash((self._model, self._data.get('id')))

    def __str__(self):
        return str(self._data.get('display', ''))

    def __repr__(self):
        return f'<TemplateObject {self._data.get("display", "")!r}>'

    def _get_full_data(self):
        self._resolve()
        return self._data

    def _resolve(self):
        """
        Replace a brief representation with the full one, if the rendering user is permitted to view the object.
        """
        if self._full or self._model is None or self._data.get('id') is None:
            return
        self._full = True
        key = (self._model, self._data['id'])
        cache = self._state.cache
        if key not in cache:
            cache[key] = _fetch_full_data(self._model, self._data['id'], self._state.user)
        if cache[key] is not None:
            self._data = cache[key]
            self._wrapped = {}

    def _get_reverse_relation(self, key):
        """
        Return a queryset of the related objects for an optional reverse relation (e.g. a device's interfaces).
        """
        if self._model is None or self._data.get('id') is None:
            return None
        serializer_class = _get_serializer_class(self._model)
        if serializer_class is None or key not in getattr(serializer_class.Meta, 'optional_fields', ()):
            return None
        field = serializer_class._declared_fields.get(key)
        if not isinstance(field, RelatedObjectsField):
            return None
        queryset = _get_related_objects(self._model, self._data['id'], field.relation)
        if _get_serializer_class(queryset.model) is None or not hasattr(queryset, 'restrict'):
            return None
        return queryset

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
            model = _get_model(self._data.get(relation))
        else:
            model = relation
        if model is not None and isinstance(value, list):
            return [TemplateObject(item, model, self._state) for item in value]
        if model is not None and isinstance(value, dict):
            return TemplateObject(value, model, self._state)
        return deepcopy(value)

    def _wrap_generic_object(self, item):
        if not isinstance(item, dict) or not isinstance(item.get('object'), dict):
            return deepcopy(item)
        if (model := _get_model(item.get('object_type'))) is None:
            return deepcopy(item)
        return {**deepcopy(item), 'object': TemplateObject(item['object'], model, self._state)}


class TemplateObjectList:
    """
    A lazy, read-only list of TemplateObjects, limited to the objects the rendering user is permitted to view. Objects
    are loaded in chunks as the list is iterated, so a long list is never held in memory as a whole.
    """
    def __init__(self, queryset, state, limit=None, max_results=None, pks=None):
        queryset = queryset.restrict(state.user, 'view')
        # Order an unordered queryset, so that the objects returned are deterministic
        self._queryset = queryset if queryset.ordered else queryset.order_by('pk')
        self._state = state
        self._limit = limit
        self._max_results = max_results
        self._pks = pks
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
                sliced = TemplateObjectList(self._queryset, self._state, pks=[item['id'] for item in items])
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
            return TemplateObjectList(self._queryset, self._state, pks=pks[index])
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
        if self._queryset[:self._max_results + 1].count() > self._max_results:
            raise TemplateRuntimeError(
                f"query() matched more than {self._max_results} objects. Narrow the filters, or pass a limit."
            )

    def _get_pks(self, stop=None):
        """
        Return the primary keys of the objects in the list, in order, up to the given position.
        """
        if self._pks is not None:
            return self._pks[:stop]
        stops = [value for value in (stop, self._limit) if value is not None]
        queryset = self._queryset.values_list('pk', flat=True)
        if stops:
            queryset = queryset[:min(stops)]
        # Remove any duplicates (e.g. from a distinct queryset ordered by a related field)
        return list(dict.fromkeys(queryset))

    def _load(self, pks, cache=False):
        return _load_objects(self._queryset.model, pks, self._state, cache=cache)


#
# Helpers
#

def _check_state(state):
    if state.user is None:
        raise ValueError("Restricted rendering of NetBox objects requires a user.")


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


def _query(state, label, ordering, limit, filters):
    model = _get_model(label.lower()) if isinstance(label, str) else None
    if model is None or not model_is_public(model):
        raise TemplateRuntimeError(f"query(): {label!r} is not a model which can be queried.")
    # FilterSets are registered when their module is imported, which may not have happened yet (e.g. in a worker)
    module_name = f'{model._meta.app_config.name}.filtersets'
    try:
        import_module(module_name)
    except ModuleNotFoundError as e:
        if e.name != module_name:
            raise
    filterset_class = registry['filtersets'].get(model._meta.label_lower)
    serializer_class = _get_serializer_class(model)
    queryset = _get_base_queryset(model).all()
    if filterset_class is None or serializer_class is None or not hasattr(queryset, 'restrict'):
        raise TemplateRuntimeError(f"query(): {label!r} is not a model which can be queried.")

    # Apply the filters
    data = MultiValueDict()
    no_results = False
    for name, value in filters.items():
        values = value if isinstance(value, (list, tuple)) else [value]
        # An empty list matches nothing (rather than being ignored, which would match everything)
        no_results = no_results or not values
        data.setlist(name, [_get_filter_value(name, item) for item in values])
    # Some filters (e.g. SavedFilter's "usable") depend on the requesting user
    filterset = filterset_class(data, queryset, request=SimpleNamespace(user=state.user))
    if unknown := [name for name in data if name not in filterset.filters]:
        raise TemplateRuntimeError(f"query(): unknown filters for {model._meta.label_lower}: {', '.join(unknown)}")
    if not filterset.is_valid():
        errors = '; '.join(f'{name}: {" ".join(messages)}' for name, messages in filterset.errors.items())
        raise TemplateRuntimeError(f"query(): invalid filters for {model._meta.label_lower}: {errors}")
    queryset = filterset.queryset.none() if no_results else filterset.qs

    # Apply the ordering, as the REST API does
    if ordering is not None:
        terms = ordering.split(',') if isinstance(ordering, str) else ordering
        terms = [str(term).strip() for term in terms]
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
    if isinstance(value, str) and not value:
        raise TemplateRuntimeError(f"query(): the {name} filter was given an empty string.")
    if isinstance(value, (str, int, float, Decimal)):
        return str(value)
    if type(value) in NATIVE_VALUE_TYPES and type(value) is not timedelta:
        # Rendered as in REST API responses (e.g. a prefix as 192.0.2.0/24)
        return render_native_values(value)
    raise TemplateRuntimeError(
        f"query(): the {name} filter takes strings, numbers, IP addresses, dates and times (found "
        f"{type(value).__name__}). For a related object, pass its ID or slug."
    )


def _get_related_objects(model, pk, relation):
    """
    Return a queryset of the objects related to an object through a reverse relation, a many-to-many field, or a
    GenericRelation.
    """
    field = getattr(model, relation).field
    if isinstance(field, GenericRelation):
        return _get_base_queryset(field.related_model).filter(**{
            field.content_type_field_name: ContentType.objects.get_for_model(model),
            field.object_id_field_name: pk,
        })
    if field.model is model and field.many_to_many:
        # A many-to-many field declared on this model
        return _get_base_queryset(field.related_model).filter(**{field.related_query_name(): pk})
    return _get_base_queryset(field.model).filter(**{field.name: pk})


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


def _prepare_queryset(queryset, serializer_class):
    """
    Apply the prefetches and annotations which the REST API uses to serialize the given objects.
    """
    model = queryset.model
    fields = set(get_fields_for_serializer(serializer_class))
    annotations = get_annotations_for_serializer(serializer_class)
    if 'config_context' in fields and hasattr(queryset, 'get_config_context_data_expression'):
        annotations['config_context_data'] = queryset.get_config_context_data_expression(only_invalidated=True)
    # Skip any annotations the queryset already carries (e.g. counts applied by a list view)
    if annotations := {
        name: annotation for name, annotation in annotations.items() if name not in queryset.query.annotations
    }:
        queryset = queryset.annotate(**annotations)
    if prefetches := [*_get_declared_prefetches(model, fields), *get_prefetches_for_serializer(serializer_class)]:
        queryset = queryset.prefetch_related(*prefetches)
    return queryset


def _fetch_full_data(model, pk, user):
    """
    Return the full representation of an object, or None if the user may not view it.
    """
    serializer_class = _get_serializer_class(model)
    # Start from the REST API viewset's queryset, which may annotate fields the serializer renders
    queryset = _get_base_queryset(model).all()
    if serializer_class is None or not hasattr(queryset, 'restrict'):
        return None
    queryset = _prepare_queryset(queryset.restrict(user, 'view').filter(pk=pk), serializer_class)
    if (instance := queryset.first()) is None:
        return None
    return _serialize(serializer_class, instance)


def _load_objects(model, pks, state, cache=False):
    """
    Serialize the objects with the given primary keys in one batch, returning a list of full TemplateObjects in the
    order of the keys, limited to those the rendering user is permitted to view. If cache is True, add their
    representations to the render's cache.
    """
    queryset = _get_base_queryset(model)
    if not pks or (serializer_class := _get_serializer_class(model)) is None or not hasattr(queryset, 'restrict'):
        return []
    # Load the objects from the REST API viewset's queryset, which may annotate fields the serializer renders
    queryset = queryset.restrict(state.user, 'view').filter(pk__in=pks)
    instances = _prepare_queryset(queryset, serializer_class)
    data = {item['id']: item for item in _serialize(serializer_class, list(instances), many=True)}
    if cache:
        for pk, item in data.items():
            if state.cache.get((model, pk)) is None:
                state.cache[(model, pk)] = item
    return [TemplateObject(data[pk], model, state, full=True) for pk in pks if pk in data]


def _serialize(serializer_class, instance, many=False):
    return to_template_data(serializer_class(instance, many=many, context={'request': None}).data)


def to_template_data(value, state=None):
    """
    Convert a value for restricted rendering to plain dicts, lists, strings, numbers, booleans, and None, keeping IP
    addresses, dates and times as they are. Given a render state, model instances are represented by TemplateObjects,
    and querysets and related managers by TemplateObjectLists.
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
