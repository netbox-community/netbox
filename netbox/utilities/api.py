import copy
import logging
from contextlib import contextmanager
from functools import cache, lru_cache, reduce
from operator import or_

from django.contrib.contenttypes.fields import GenericForeignKey, GenericRelation
from django.core.exceptions import (
    FieldDoesNotExist,
    FieldError,
    MultipleObjectsReturned,
    ObjectDoesNotExist,
    ValidationError,
)
from django.db.models import BooleanField, ExpressionWrapper, Prefetch, Q
from django.db.models.fields.related import ManyToManyRel, ManyToOneRel, RelatedField
from django.urls import NoReverseMatch, Resolver404, get_script_prefix, resolve, reverse
from django.utils.module_loading import import_string
from django.utils.translation import gettext_lazy as _
from rest_framework.permissions import BasePermission
from rest_framework.relations import ManyRelatedField
from rest_framework.serializers import ALL_FIELDS, ListSerializer, Serializer, SerializerMethodField
from rest_framework.views import get_view_name as drf_get_view_name

from extras.constants import HTTP_CONTENT_TYPE_JSON
from netbox.api.exceptions import GraphQLTypeNotFound, SerializerNotFound
from netbox.api.fields import (
    RelatedObjectCountField,
    RelatedObjectsField,
    SerializedPKRelatedField,
    merge_field_trees,
)
from netbox.context import current_request
from netbox.registry import registry

from .query import count_related, dict_to_filter_params
from .string import title

logger = logging.getLogger('netbox.utilities.api')

# Bounds the columns match_attribute_references() selects in one query (PostgreSQL allows at most 1664)
ATTRIBUTE_REFERENCE_BATCH_SIZE = 500

__all__ = (
    'MAX_FIELD_PATH_DEPTH',
    'IsSuperuser',
    'filter_by_attribute_reference',
    'get_annotations_for_serializer',
    'get_field_path_error',
    'get_fields_for_serializer',
    'get_graphql_type_for_model',
    'get_permitted_leaf_fields',
    'get_positional_errors',
    'get_prefetches_for_serializer',
    'get_related_object_by_attrs',
    'get_requesting_user',
    'get_serializer_for_model',
    'get_view_name',
    'is_api_request',
    'is_graphql_request',
    'match_attribute_references',
    'parse_field_paths',
    'resolve_attribute_reference',
)

# The maximum number of segments in a dotted field path (e.g. "interfaces.ip_addresses.vrf")
MAX_FIELD_PATH_DEPTH = 3


class IsSuperuser(BasePermission):
    """
    Allows access only to superusers.
    """
    def has_permission(self, request, view):
        return bool(request.user and request.user.is_active and request.user.is_superuser)


def get_serializer_for_model(model, prefix=''):
    """
    Return the appropriate REST API serializer for the given model.

    A plugin (or internal app) may register a custom resolver for its own
    app via netbox.plugins.register_serializer_resolver() to handle
    dynamically generated models or to override serializer resolution. If
    a resolver is registered for the model's app and returns a Serializer
    subclass, that result is used. Otherwise, the default import-path
    lookup runs.
    """
    app_label, model_name = model._meta.label.split('.')

    if resolver := registry['serializer_resolvers'].get(app_label):
        try:
            serializer = resolver(model, prefix=prefix)
        except Exception:
            # A buggy resolver must not break serializer lookup for the rest of NetBox.
            logger.exception("Serializer resolver %r raised an exception; falling through to default lookup.", resolver)
            serializer = None
        if serializer is not None:
            if isinstance(serializer, type) and issubclass(serializer, Serializer):
                return serializer
            logger.warning(
                "Serializer resolver %r returned %r, which is not a Serializer subclass; "
                "falling through to default lookup.",
                resolver, serializer,
            )

    serializer_name = f'{app_label}.api.serializers.{prefix}{model_name}Serializer'
    try:
        return import_string(serializer_name)
    except ImportError:
        raise SerializerNotFound(
            f"Could not determine serializer for {app_label}.{model_name} with prefix '{prefix}'"
        )


def get_graphql_type_for_model(model):
    """
    Return the GraphQL type class for the given model.
    """
    app_label, model_name = model._meta.label.split('.')
    class_name = f'{app_label}.graphql.types.{model_name}Type'
    try:
        return import_string(class_name)
    except ImportError:
        raise GraphQLTypeNotFound(f"Could not find GraphQL type for {app_label}.{model_name}")


def is_api_request(request):
    """
    Return True of the request is being made via the REST API.
    """
    return request.path_info.startswith(reverse('api-root'))


def is_graphql_request(request):
    """
    Return True of the request is being made via the GraphQL API.
    """
    return request.path_info == reverse('graphql') and request.content_type == HTTP_CONTENT_TYPE_JSON


def get_view_name(view):
    """
    Derive the view name from its associated model, if it has one. Fall back to DRF's built-in `get_view_name()`.
    This function is provided to DRF as its VIEW_NAME_FUNCTION.
    """
    if hasattr(view, 'queryset') and view.queryset is not None:
        # Derive the model name from the queryset.
        name = title(view.queryset.model._meta.verbose_name)
        if suffix := getattr(view, 'suffix', None):
            name = f'{name} {suffix}'
        return name

    # Fall back to DRF's default behavior
    return drf_get_view_name(view)


def get_positional_errors(errors, count):
    """
    Return the errors reported by a serializer bound to a list of `count` entries as a list
    correlated to the positions of those entries, with an empty dict standing in for each entry
    which validated.

    DRF 3.18 reports the errors of a ListSerializer as a mapping of the index of each failed entry
    to that entry's errors, omitting the entries which passed; earlier releases reported a list
    aligned with the request body. Restoring the positional form keeps the response shape stable for
    API consumers which index into it.

    Errors which pertain to the list as a whole rather than to any one entry (e.g. a body which is
    not a list at all) carry no position, and are returned unchanged.

    :param errors: The `errors` of a serializer instantiated with many=True.
    :param count: The number of entries the serializer was bound to.
    """
    if not isinstance(errors, dict) or not any(isinstance(index, int) for index in errors):
        return errors

    return [errors.get(index, {}) for index in range(count)]


def parse_field_paths(paths, prune=False):
    """
    Parse dotted field paths (e.g. "interfaces.mtu") into a tree mapping each field name to the tree beneath it. A
    tree is returned unchanged. With prune, a path ending at a field supersedes any paths beneath it, as omitting a
    field supersedes omitting any of its subfields.
    """
    if isinstance(paths, dict):
        return paths
    tree = {}
    # With shorter paths parsed first, an empty node reached by a longer path marks the end of a shorter one
    for path in sorted(paths, key=lambda path: path.count('.')):
        node = tree
        for name in path.split('.'):
            if prune and node.get(name) == {}:
                break
            node = node.setdefault(name, {})
    return tree


def _freeze_field_tree(tree):
    return tuple(sorted((name, _freeze_field_tree(subtree)) for name, subtree in tree.items()))


@cache
def _resolve_all_fields(serializer_class):
    return tuple(serializer_class().fields)


def _get_default_field_names(serializer_class):
    """
    Return the names of the fields a serializer renders by default (its Meta.fields), resolving '__all__'.
    """
    if (fields := serializer_class.Meta.fields) == ALL_FIELDS:
        return _resolve_all_fields(serializer_class)
    return fields


def _get_nested_serializer(serializer_field, model=None):
    """
    Return the nested serializer instance for a declared serializer field. A RelatedObjectsField needs the model
    of the serializer declaring it.
    """
    if isinstance(serializer_field, ListSerializer):
        serializer_field = serializer_field.child

    # DRF wraps a many-valued related field, keeping the original field on child_relation
    if isinstance(serializer_field, ManyRelatedField):
        serializer_field = serializer_field.child_relation

    if isinstance(serializer_field, SerializedPKRelatedField):
        return serializer_field.serializer(nested=serializer_field.nested)

    if isinstance(serializer_field, RelatedObjectsField) and model is not None:
        return serializer_field.get_serializer_class(model)(nested=True)

    if isinstance(serializer_field, Serializer) and hasattr(serializer_field, 'nested'):
        return serializer_field

    return None


def _get_serializer_fields(serializer: Serializer):
    """
    Return the effective field names for a serializer instance, honoring any
    field-level fields=/omit= overrides.
    """
    fields = getattr(serializer, '_include_fields', None) or _get_default_field_names(type(serializer))
    omit = getattr(serializer, '_omit_fields', []) or []

    return [field_name for field_name in fields if field_name not in omit]


def _is_annotated_field(field, name, model):
    """
    Return True if a declared serializer field reads a value which the model's viewset annotates only on its own
    responses (e.g. a related object count), and which included objects therefore lack.
    """
    if isinstance(field, RelatedObjectCountField):
        return not field.fallback_source
    if not field.read_only or isinstance(field, (SerializerMethodField, RelatedObjectsField)):
        return False
    source = (field.source or name).split('.')[0]
    if source == '*' or hasattr(model, source):
        return False
    # Included objects are loaded from the viewset's queryset, with its annotations
    return source not in _get_base_queryset(model).query.annotations


def get_field_path_error(serializer_class, path, omit=False):
    """
    Return the reason a dotted field path (e.g. "interfaces.ip_addresses") can't be included in a serializer (or with
    omit, omitted from it), or None if it can.
    """
    segments = path.split('.')
    if len(segments) > MAX_FIELD_PATH_DEPTH:
        return _("Field paths may not exceed {count} segments.").format(count=MAX_FIELD_PATH_DEPTH)

    nested = False
    for i, name in enumerate(segments):
        meta = serializer_class.Meta
        field = serializer_class._declared_fields.get(name)
        if (
            name not in (*_get_default_field_names(serializer_class), *getattr(meta, 'optional_fields', ())) or
            getattr(field, 'write_only', False) or
            getattr(meta, 'extra_kwargs', {}).get(name, {}).get('write_only') or
            (nested and field is not None and _is_annotated_field(field, name, meta.model))
        ):
            return _("Unknown field: {name}").format(name=name or '""')
        if i < len(segments) - 1:
            # Only the objects of a RelatedObjectsField are restricted to those the user may view
            if not omit and not isinstance(field, RelatedObjectsField):
                return _("Cannot include fields beneath {name}.").format(name=name)
            if (nested_serializer := _get_nested_serializer(field, meta.model)) is None:
                return _("Cannot select fields beneath {name}.").format(name=name)
            serializer_class = type(nested_serializer)
            nested = True

    return None


def get_fields_for_serializer(serializer_class, fields=None, omit=None, include=None):
    """
    Return the names of the fields a serializer renders for the given selection: the listed fields (by default,
    Meta.fields) and any included fields, less any omitted. Included and omitted fields may be dotted paths.
    """
    include = parse_field_paths(include or ())
    omit = parse_field_paths(omit or (), prune=True)

    # An omitted field maps to an empty tree; a non-empty tree only omits fields beneath it
    names = [*(fields or _get_default_field_names(serializer_class)), *include]
    return tuple(dict.fromkeys(name for name in names if omit.get(name) != {}))


def _prefix_lookup(prefix, lookup):
    if isinstance(lookup, Prefetch):
        lookup = copy.copy(lookup)
        lookup.add_prefix(prefix)
        return lookup
    return f'{prefix}__{lookup}'


@cache
def _get_viewset_for_model(model):
    # Imported here to avoid a circular import
    from utilities.views import get_viewname

    try:
        # resolve() expects a path without the script prefix (e.g. a WSGI SCRIPT_NAME) which reverse() adds
        path = reverse(get_viewname(model, 'list', rest_api=True)).removeprefix(get_script_prefix())
        return resolve(f'/{path}').func.cls
    except (NoReverseMatch, Resolver404, AttributeError):
        return None


def _get_base_queryset(model):
    """
    Return the queryset of the model's REST API viewset, or the model's default queryset if it has none.
    """
    queryset = getattr(_get_viewset_for_model(model), 'queryset', None)
    return queryset if queryset is not None else model._default_manager.all()


def _get_declared_prefetches(model, fields):
    """
    Return the lookups declared by the model's REST API viewset for any of the given fields (see
    BaseViewSet.field_prefetches).
    """
    field_prefetches = getattr(_get_viewset_for_model(model), 'field_prefetches', {})
    return [
        lookup
        for field_names, lookups in field_prefetches.items()
        if not fields.isdisjoint(field_names)
        for lookup in lookups
    ]


def _get_included_queryset(model, user, fields):
    """
    Return the objects of a model which the user may view, for a RelatedObjectsField rendering the given fields. These
    start from the model's viewset queryset, keeping its lookups, annotations and fetch mode.
    """
    # Clone the viewset's queryset, which restrict() returns as is for a superuser
    queryset = _get_base_queryset(model).all().restrict(user, 'view')
    # Load the config context of config context models only where rendered, as their viewsets do
    if hasattr(queryset, 'annotate_config_context_data'):
        if 'config_context' in fields:
            return queryset.annotate_config_context_data(only_invalidated=True)
        return queryset.defer('_config_context_data')
    return queryset


def get_prefetches_for_serializer(
    serializer_class, fields=None, omit=None, include=None, user=None, _serializer_states=None
):
    """
    Compile and return a list of fields which should be prefetched on the queryset for a serializer. The objects of
    an included RelatedObjectsField are prefetched to its own attribute, restricted to those the user may view.
    Without a user, the field loads them itself.
    """
    include = parse_field_paths(include or ())
    omit = parse_field_paths(omit or (), prune=True)
    effective_fields = get_fields_for_serializer(serializer_class, fields, omit, include)
    model = serializer_class.Meta.model

    # Break reference cycles on the current path. The field set is in the key because re-entry at a
    # narrower depth is finite, and the states are copied per frame to keep sibling fields independent.
    serializer_states = set(_serializer_states or ())
    serializer_state = (serializer_class, effective_fields, _freeze_field_tree(include), _freeze_field_tree(omit))
    if serializer_state in serializer_states:
        return []
    serializer_states.add(serializer_state)

    prefetch_fields = []
    for field_name in effective_fields:
        serializer_field = serializer_class._declared_fields.get(field_name)

        if isinstance(serializer_field, RelatedObjectsField):
            # The field trusts its prefetched objects, so leave them to the field without a user to restrict them to
            if user is None:
                continue
            nested_serializer = _get_nested_serializer(serializer_field, model)
            prefix = serializer_field.to_attr

        else:
            # Determine the name of the model field referenced by the serializer field
            model_field_name = field_name
            if serializer_field and getattr(serializer_field, 'source', None):
                model_field_name = serializer_field.source

            # If the serializer field does not map to a discrete model field, skip it.
            try:
                field = model._meta.get_field(model_field_name)
                if isinstance(field, (RelatedField, ManyToOneRel, ManyToManyRel, GenericForeignKey)):
                    prefetch_fields.append(field.name)
            except FieldDoesNotExist:
                continue
            nested_serializer = _get_nested_serializer(serializer_field)
            prefix = field.name

        # If this field is represented by a nested serializer, recurse to resolve prefetches for the related
        # object, honoring any fields=/omit= constraints set on that serializer field instance and any paths
        # included or omitted beneath it.
        if nested_serializer:
            nested_class = type(nested_serializer)
            nested_fields = _get_serializer_fields(nested_serializer)
            nested_omit = merge_field_trees(getattr(nested_serializer, '_omit_tree', None), omit.get(field_name))
            nested_include = merge_field_trees(
                getattr(nested_serializer, '_include_tree', None), include.get(field_name)
            )
            lookups = get_prefetches_for_serializer(
                nested_class,
                fields=nested_fields,
                omit=nested_omit,
                include=nested_include,
                user=user,
                _serializer_states=serializer_states,
            )
            # Included objects can render fields which read lookups declared by their own viewset. Load these ahead
            # of the dynamic lookups, as the viewset would.
            if nested_include or isinstance(serializer_field, RelatedObjectsField):
                rendered = set(get_fields_for_serializer(nested_class, nested_fields, nested_omit, nested_include))
                lookups = [*_get_declared_prefetches(nested_class.Meta.model, rendered), *lookups]
            if isinstance(serializer_field, RelatedObjectsField):
                queryset = _get_included_queryset(nested_class.Meta.model, user, rendered)
                prefetch_fields.append(
                    Prefetch(serializer_field.relation, queryset=queryset, to_attr=serializer_field.to_attr)
                )
            prefetch_fields.extend(_prefix_lookup(prefix, lookup) for lookup in lookups)

    return prefetch_fields


def get_annotations_for_serializer(serializer_class, fields=None, omit=None, exclude=(), include=None):
    """
    Return a mapping of attribute names to annotations to be applied to the queryset for a serializer.
    """
    effective_fields = get_fields_for_serializer(serializer_class, fields, omit, include)
    model = serializer_class.Meta.model

    annotations = {}
    for field_name, field in serializer_class._declared_fields.items():
        if field_name in effective_fields and field_name not in exclude and isinstance(field, RelatedObjectCountField):
            related_field = getattr(model, field.relation).field
            if isinstance(related_field, GenericRelation):
                count = count_related(
                    related_field.related_model,
                    related_field.object_id_field_name,
                    **{related_field.content_type_field_name: related_field.get_content_type()}
                )
            else:
                count = count_related(related_field.model, related_field.name)
            annotations[field.source or field_name] = count

    return annotations


def get_requesting_user(user=None):
    """
    Return the given user or, if None, the user of the current request. Raise RuntimeError if neither is available, so
    that a lookup can never fall back to ignoring view permissions.
    """
    if user is not None:
        return user
    if request := current_request.get():
        return request.user
    raise RuntimeError("No user available to enforce view permissions. Outside a request, pass the user explicitly.")


def get_related_object_by_attrs(queryset, attrs, user=None):
    """
    Return an object identified by either a dictionary of attributes or its numeric primary key (ID). This is used
    for referencing related objects when creating/updating objects via the REST API.

    When a dictionary of attributes is provided, it is resolved by resolve_attribute_reference(), which considers only
    objects and fields the given user could read through the REST API. This prevents an unprivileged user from
    enumerating objects by their attributes. If no user is given, the user of the current request is used. Outside a
    request, callers such as scripts must pass the user, or a ValidationError is raised.
    Referencing an object directly by its numeric ID is always permitted, regardless of the user's view permissions.

    :param queryset: The base queryset from which to retrieve the related object
    :param attrs: A dictionary of attributes or a numeric primary key identifying the related object
    :param user: The user making the request (used to enforce view permissions on attribute-based lookups)
    """
    if attrs is None:
        return None

    # Dictionary of related object attributes
    if isinstance(attrs, dict):
        # Only a plain ID ({"id": 123} or {"pk": 123}) is treated as a numeric ID. A lookup on the ID, such as
        # {"id": {"in": [123]}}, can match objects the user cannot view.
        params = dict_to_filter_params(attrs)
        if list(params) not in (['id'], ['pk']):
            try:
                user = get_requesting_user(user)
            except RuntimeError:
                raise ValidationError(
                    _("No user available to enforce view permissions. Pass a request in the serializer context.")
                )
            return resolve_attribute_reference(queryset, attrs, user)
        [pk] = params.values()
        with _attribute_reference_errors(params):
            # A value which is not a numeric ID identifies no object. A boolean or a decimal would otherwise be
            # coerced to an ID and skip the view restriction.
            is_digits = isinstance(pk, str) and pk.isascii() and pk.isdigit()
            if isinstance(pk, bool) or not (isinstance(pk, int) or is_digits):
                raise queryset.model.DoesNotExist
            return queryset.get(pk=int(pk))

    # Integer PK of related object
    try:
        # Cast as integer in case a PK was mistakenly sent as a string
        pk = int(attrs)
    except (TypeError, ValueError):
        raise ValidationError(
            _(
                "Related objects must be referenced by numeric ID or by dictionary of attributes. Received an "
                "unrecognized value: {value}"
            ).format(value=attrs)
        )

    # Look up object by PK
    try:
        return queryset.get(pk=pk)
    except ObjectDoesNotExist:
        raise ValidationError(_("Related object not found using the provided numeric ID: {id}").format(id=pk))


def _get_field(model, name):
    """
    Return the field on `model` named by a single attribute reference segment, or None. `pk` is an alias for the
    primary key.
    """
    if name == 'pk':
        return model._meta.pk
    try:
        return model._meta.get_field(name)
    except FieldDoesNotExist:
        return None


def _is_single_valued(field):
    """
    Return True if the relation is a forward foreign key or one-to-one field (i.e. a column on the current model).
    """
    return field.concrete and (field.many_to_one or field.one_to_one)


def get_permitted_leaf_fields(model):
    """
    Return the names of the non-relational fields on `model` which an attribute reference may compare: those with a
    readable field on the model's REST API serializer whose source is a concrete, non-relational model field.
    """
    try:
        serializer_class = get_serializer_for_model(model)
    except SerializerNotFound:
        return frozenset()
    return _get_serializer_leaf_fields(serializer_class, model)


@lru_cache(maxsize=256)
def _get_serializer_leaf_fields(serializer_class, model):
    """
    Return the names of the concrete, non-relational fields on `model` which `serializer_class` returns. The result
    is cached, as a serializer constructed without arguments or context has the same fields for every request. The
    cache is bounded because a registered serializer resolver may build a new serializer class on every call.
    """
    permitted = set()
    for serializer_field in serializer_class().fields.values():
        if serializer_field.write_only:
            continue
        model_field = _get_field(model, serializer_field.source)
        if model_field is not None and model_field.concrete and not model_field.is_relation:
            permitted.add(model_field.name)
    return frozenset(permitted)


def _get_restricted_queryset(field, user, can_hop, prefix):
    """
    Return the queryset of objects related through `field` which the user may view. Raise a ValidationError if the
    relation may not be traversed.
    """
    queryset = field.related_model._default_manager.all()
    if not can_hop or not hasattr(queryset, 'restrict'):
        raise ValidationError(
            _("{field} cannot be traversed by attribute lookup").format(field=f'{prefix}{field.name}')
        )
    return queryset.restrict(user, 'view')


def _get_lookup_filter(model, key, value, user, can_hop=True, prefix=''):
    """
    Return a Q object for one flattened attribute reference key on `model`, restricting each related object reached
    to those the user may view. Only forward relations (foreign keys and one-to-one fields) may be traversed.

    :param can_hop: False if `model` itself cannot be restricted, in which case no relation may be traversed
    :param prefix: The path to `model` from the root of the attribute reference (used in error messages)
    """
    name, _sep, remainder = key.partition('__')
    field = _get_field(model, name)
    if field is not None and field.is_relation and field.related_model is not None:
        if not _is_single_valued(field):
            raise ValidationError(
                _("{field} cannot be traversed by attribute lookup").format(field=f'{prefix}{name}')
            )
        next_field = _get_field(field.related_model, remainder.partition('__')[0])
        if next_field is None or (getattr(next_field, 'primary_key', False) and not next_field.is_relation):
            # Compares the foreign key column on this object
            return Q(**{key: value})
        related_queryset = _get_restricted_queryset(field, user, can_hop, prefix)
        related_q = _get_lookup_filter(field.related_model, remainder, value, user, prefix=f'{prefix}{name}__')
        return Q(**{f'{name}__in': related_queryset.filter(related_q)})
    if field is None or field.name not in get_permitted_leaf_fields(model):
        raise ValidationError(_("{field} is not a permitted lookup field").format(field=f'{prefix}{name}'))
    return Q(**{key: value})


def filter_by_attribute_reference(queryset, attrs, user):
    """
    Return the objects in the queryset matching a dictionary of attributes (an attribute reference), considering
    only objects and fields the given user could read through the REST API. Raise a ValidationError if the reference
    is not permitted or not valid.

    :param queryset: The base queryset to filter
    :param attrs: A dictionary of attributes identifying the related object(s)
    :param user: The user making the request
    """
    params = dict_to_filter_params(attrs)
    can_hop = hasattr(queryset, 'restrict')
    if can_hop:
        queryset = queryset.restrict(user, 'view')
    try:
        return queryset.filter(*(
            _get_lookup_filter(queryset.model, key, value, user, can_hop=can_hop) for key, value in params.items()
        ))
    except (FieldError, TypeError, ValueError) as e:
        # Raised while building the query (e.g. a value which does not match the field type), before any data is read
        raise ValidationError(e)


def match_attribute_references(queryset, references, user):
    """
    Return a list holding, for each attribute reference, the set of primary keys of the objects in the queryset
    which it matches, considering only objects and fields the given user could read through the REST API. The
    references are resolved in one query per ATTRIBUTE_REFERENCE_BATCH_SIZE references. Raise a ValidationError if
    a reference is not permitted or not valid.

    :param queryset: The base queryset to filter
    :param references: A list of dictionaries of attributes, each identifying the related object(s)
    :param user: The user making the request
    """
    can_hop = hasattr(queryset, 'restrict')
    if can_hop:
        queryset = queryset.restrict(user, 'view')
    matches = []
    for start in range(0, len(references), ATTRIBUTE_REFERENCE_BATCH_SIZE):
        batch = references[start:start + ATTRIBUTE_REFERENCE_BATCH_SIZE]
        try:
            filters = [
                Q(*(
                    _get_lookup_filter(queryset.model, key, value, user, can_hop=can_hop)
                    for key, value in dict_to_filter_params(attrs).items()
                ))
                for attrs in batch
            ]
            # Each reference's filter is also selected as a boolean column, to tell which references an object
            # matched
            rows = queryset.filter(reduce(or_, filters)).order_by().values_list('pk', *(
                ExpressionWrapper(q, output_field=BooleanField()) for q in filters
            ))
        except (FieldError, TypeError, ValueError) as e:
            # Raised while building the query (e.g. a value which does not match the field type), before any data is
            # read
            raise ValidationError(e)
        batch_matches = [set() for _ in batch]
        for pk, *matched in rows:
            for pks, is_match in zip(batch_matches, matched):
                if is_match:
                    pks.add(pk)
        matches.extend(batch_matches)
    return matches


def resolve_attribute_reference(queryset, attrs, user):
    """
    Return the single object in the queryset identified by a dictionary of attributes (an attribute reference),
    considering only objects and fields the given user could read through the REST API.

    :param queryset: The base queryset from which to retrieve the related object
    :param attrs: A dictionary of attributes identifying the related object
    :param user: The user making the request
    """
    params = dict_to_filter_params(attrs)
    with _attribute_reference_errors(params):
        return filter_by_attribute_reference(queryset, attrs, user).get()


@contextmanager
def _attribute_reference_errors(params):
    """
    Report a failure to retrieve the single object identified by the attribute reference `params` as a
    ValidationError.
    """
    try:
        yield
    except ObjectDoesNotExist:
        raise ValidationError(
            _("Related object not found using the provided attributes: {params}").format(params=params))
    except MultipleObjectsReturned:
        raise ValidationError(
            _("Multiple objects match the provided attributes: {params}").format(params=params)
        )
    except (FieldError, TypeError, ValueError) as e:
        # Raised while building the query (e.g. a value which does not match the field type), before any data is read
        raise ValidationError(e)
