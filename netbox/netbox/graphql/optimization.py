import uuid
from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from typing import Any

import strawberry_django
from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.contrib.contenttypes.prefetch import GenericPrefetch
from django.db.models import FETCH_PEERS, Model, Prefetch, QuerySet, Value, prefetch_related_objects
from django.utils.text import capfirst
from strawberry.types import Info
from strawberry_django.optimizer import OptimizerConfig, optimize

__all__ = (
    'RestrictedGFKResolver',
    'RestrictedRelationResolver',
    'build_gfk_prefetch',
    'optimize_prefetch_queryset',
    'restrict_related_objects',
    'restricted_display',
)

# Annotation carrying the request token on objects loaded by a restricted GenericPrefetch
_RESTRICTED_MARKER = '_graphql_restricted_request'


def optimize_prefetch_queryset(queryset: QuerySet, info: Info) -> QuerySet:
    """
    Apply strawberry-django's query optimizer to a queryset loaded for a GraphQL field.
    """
    # NetBox's own optimizer settings, so nested relations load restricted even if an extension skips prefetching
    return optimize(queryset, info, config=OptimizerConfig(prefetch_custom_queryset=True))


def _get_request_token(info: Info) -> str:
    """
    Return a token unique to the current request.
    """
    request = info.context.request
    if not hasattr(request, '_graphql_request_token'):
        request._graphql_request_token = uuid.uuid4().hex
    return request._graphql_request_token


def _get_restricted_queryset(model: type[Model], info: Info, using: str | None = None) -> QuerySet:
    """
    Return the model's objects with its view restrictions applied, optimized for the GraphQL selection.
    """
    queryset = model._default_manager.using(using)
    # As in BaseObjectType.get_queryset(), models without a restricted manager stay unrestricted
    if hasattr(queryset, 'restrict'):
        queryset = queryset.restrict(info.context.request.user, 'view')
    return optimize_prefetch_queryset(queryset, info)


def build_gfk_prefetch(
    lookup: str,
    models: Sequence[type[Model]],
) -> Callable[[Info], GenericPrefetch]:
    """
    Return a selection-aware GenericPrefetch for a GenericForeignKey field, limited to objects the user may view.

    Each model gets its own queryset, optimized according to the client's GraphQL selection set. The objects carry the
    current request's token, so RestrictedGFKResolver can tell them apart from objects loaded elsewhere.
    """

    def prefetch(info: Info) -> GenericPrefetch:
        marker = {_RESTRICTED_MARKER: Value(_get_request_token(info))}
        querysets = [
            _get_restricted_queryset(model, info).annotate(**marker)
            for model in models
        ]

        return GenericPrefetch(lookup, querysets)

    return prefetch


class RestrictedGFKResolver:
    """
    Prefetch and resolve a GenericForeignKey for a GraphQL field, returning only an object the user may view.
    """

    def __init__(self, lookup: str, models: Sequence[type[Model]]):
        self.lookup = lookup
        self.models = models
        self.prefetch = build_gfk_prefetch(lookup, models)

    def _get_content_type_ids(self, using: str | None) -> set[int]:
        # ContentType lookups are cached by the manager
        content_types = ContentType.objects.db_manager(using).get_for_models(*self.models)
        return {content_type.pk for content_type in content_types.values()}

    def resolve(self, instance: Model, info: Info) -> Model | None:
        field = instance._meta.get_field(self.lookup)
        # Only the listed models are loaded with restrictions, and only they belong to the field's GraphQL union
        content_type_id = getattr(instance, instance._meta.get_field(field.ct_field).attname)
        if content_type_id not in self._get_content_type_ids(instance._state.db):
            return None
        if field.is_cached(instance):
            cached = field.get_cached_value(instance)
            # Trust only this request's restricted prefetch, other code (e.g. __str__) may load without restriction
            if cached is None or getattr(cached, _RESTRICTED_MARKER, None) == _get_request_token(info):
                return cached
            field.delete_cached_value(instance)
        # Left unmarked, so a later selection of this relation reloads it with its own nested restrictions
        querysets = [_get_restricted_queryset(model, info) for model in self.models]
        prefetch_related_objects([instance], GenericPrefetch(self.lookup, querysets))
        return getattr(instance, self.lookup)


class RestrictedRelationResolver:
    """
    Prefetch and resolve a single related object (a foreign key or a reverse one-to-one relation) for a GraphQL field,
    returning it only if the user may view it.
    """

    def __init__(self, lookup: str, model: type[Model]):
        self.lookup = lookup
        self.model = model

    def prefetch(self, info: Info) -> Prefetch:
        marker = {_RESTRICTED_MARKER: Value(_get_request_token(info))}
        return Prefetch(self.lookup, queryset=_get_restricted_queryset(self.model, info).annotate(**marker))

    def resolve(self, instance: Model, info: Info) -> Model | None:
        field = instance._meta.get_field(self.lookup)
        if field.is_cached(instance):
            cached = field.get_cached_value(instance)
            # Trust only this request's restricted prefetch, other code (e.g. __str__) may load without restriction
            if cached is None or getattr(cached, _RESTRICTED_MARKER, None) == _get_request_token(info):
                return cached
            field.delete_cached_value(instance)
        if field.concrete:
            if (pk := getattr(instance, field.attname)) is None:
                return None
            lookup = {'pk': pk}
        else:
            # A reverse one-to-one relation
            lookup = {field.field.name: instance.pk}
        # Not cached on the instance, so a later selection of this relation reloads it with its own nested restrictions
        return _get_restricted_queryset(self.model, info, instance._state.db).filter(**lookup).first()


def _load_visible_objects(objects: Iterable[Model], info: Info) -> dict:
    """
    Reload the given objects which the user may view for the GraphQL selection, with one query per model and database.
    Return them keyed by (model, database, pk).
    """
    pks = defaultdict(set)
    for obj in objects:
        pks[type(obj), obj._state.db].add(obj.pk)

    visible = {}
    for (model, using), model_pks in pks.items():
        queryset = _get_restricted_queryset(model, info, using).filter(pk__in=model_pks)
        # Batch deferred field and relation loads across the reloaded objects, as BaseObjectType.get_queryset() does
        for obj in queryset.fetch_mode(FETCH_PEERS):
            visible[model, using, obj.pk] = obj
    return visible


def restrict_related_objects(instance: Model, attr: str, info: Info) -> list[Model]:
    """
    Return the objects in the given attribute of the instance (e.g. link_peers) which the user may view, reloaded for
    the GraphQL selection, in their original order.

    The attribute is read for the instance's peers (the objects loaded by the same query) as well, and all their
    objects are reloaded together, so resolving the field for each object in a list costs one query per related model
    rather than one per object.
    """
    # Reload rather than filter, so the relations of each object are restricted and optimized as well
    request = info.context.request
    if not hasattr(request, '_graphql_related_object_batches'):
        request._graphql_related_object_batches = {}
    batches = request._graphql_related_object_batches

    # The response path without list indices is the same for every object in a list, and identifies the selection
    path = tuple(key for key in info.path.as_list() if not isinstance(key, int))
    peers = instance._state.peers
    key = (attr, path, id(peers))
    batch = batches.get(key) if peers else None
    if batch is None or id(instance) not in batch[1]:
        parents = [parent for ref in peers if (parent := ref()) is not None] if peers else []
        if not any(parent is instance for parent in parents):
            parents = [instance]
        related = {
            id(parent): [obj for obj in getattr(parent, attr) if obj is not None]
            for parent in parents
        }
        visible = _load_visible_objects([obj for objects in related.values() for obj in objects], info)
        results = {
            parent_id: [
                visible[obj_key] for obj in objects
                if (obj_key := (type(obj), obj._state.db, obj.pk)) in visible
            ]
            for parent_id, objects in related.items()
        }
        # Keep the parents referenced, so their ids are not reused while the batch is cached
        batch = (parents, results)
        if peers:
            batches[key] = batch

    return batch[1][id(instance)]


# A relation read by a model's __str__ (e.g. "group"), or a function which takes a list of objects and returns, for
# each object, the (model, pk) of the related objects which its __str__ includes. A function must not load objects
# one at a time.
DisplayDependency = str | Callable[[Sequence[Model]], Sequence[Iterable[tuple[type[Model], Any]]]]


def _get_display_targets(
    instances: Sequence[Model],
    dependencies: Sequence[DisplayDependency],
) -> list[set[tuple[type[Model], Any]]]:
    """
    Return, for each instance, the (model, pk) of the related objects which its __str__ includes. Only their keys are
    read, so no related objects are loaded.
    """
    targets = [set() for _ in instances]
    for dependency in dependencies:
        if callable(dependency):
            for instance_targets, found in zip(targets, dependency(instances), strict=True):
                instance_targets.update((model, pk) for model, pk in found if pk is not None)
            continue
        for instance_targets, instance in zip(targets, instances, strict=True):
            field = instance._meta.get_field(dependency)
            if isinstance(field, GenericForeignKey):
                content_type_id = getattr(instance, instance._meta.get_field(field.ct_field).attname)
                pk = getattr(instance, field.fk_field)
                if content_type_id is None or pk is None:
                    continue
                content_types = ContentType.objects.db_manager(instance._state.db)
                model = content_types.get_for_id(content_type_id).model_class()
            else:
                model = field.related_model
                pk = getattr(instance, field.attname)
            if model is not None and pk is not None:
                instance_targets.add((model, pk))
    return targets


# The display dependencies of each model registered with restricted_display()
_display_dependencies: dict[type[Model], Sequence[DisplayDependency]] = {}


def _get_hidden_display_objects(instance: Model, info: Info, dependencies: Sequence[DisplayDependency]) -> set[int]:
    """
    Return the ids of the instance and its peers (the objects loaded by the same query) whose __str__ includes a
    related object the user may not view, checking all of them at once. Related objects whose own __str__ includes
    further related objects (e.g. an FHRP group's first IP address) are followed as well, as deep as they go.
    """
    request = info.context.request
    # As in RestrictedQuerySet.restrict(), nothing is hidden from a superuser, so skip loading the related objects
    if request.user and request.user.is_active and request.user.is_superuser:
        return set()
    if not hasattr(request, '_graphql_hidden_display_batches'):
        request._graphql_hidden_display_batches = {}
    batches = request._graphql_hidden_display_batches

    peers = instance._state.peers
    key = (type(instance), id(peers))
    batch = batches.get(key) if peers else None
    if batch is None or id(instance) not in batch[1]:
        parents = [parent for ref in peers if (parent := ref()) is not None] if peers else []
        if not any(parent is instance for parent in parents):
            parents = [instance]
        using = instance._state.db
        targets = dict(zip(
            (id(parent) for parent in parents), _get_display_targets(parents, dependencies), strict=True
        ))

        # Follow the related objects whose own __str__ includes further related objects, until no new ones are found
        nested_targets = {}
        frontier = {target for parent_targets in targets.values() for target in parent_targets}
        while frontier:
            pending = defaultdict(set)
            for model, pk in frontier:
                if model in _display_dependencies and (model, pk) not in nested_targets:
                    pending[model].add(pk)
            frontier = set()
            for model, model_pks in pending.items():
                # Loaded only to read the keys of their related objects, and never returned
                objects = list(model._default_manager.using(using).filter(pk__in=model_pks))
                for obj, obj_targets in zip(
                    objects, _get_display_targets(objects, _display_dependencies[model]), strict=True
                ):
                    nested_targets[model, obj.pk] = obj_targets
                    frontier |= obj_targets
                # Objects which no longer exist have nothing to follow
                for pk in model_pks:
                    nested_targets.setdefault((model, pk), set())

        def expand(parent_targets):
            found, stack = set(), list(parent_targets)
            while stack:
                if (target := stack.pop()) not in found:
                    found.add(target)
                    stack.extend(nested_targets.get(target, ()))
            return found

        targets = {parent_id: expand(parent_targets) for parent_id, parent_targets in targets.items()}

        pks = defaultdict(set)
        for parent_targets in targets.values():
            for model, pk in parent_targets:
                pks[model].add(pk)
        hidden_targets = set()
        for model, model_pks in pks.items():
            queryset = model._default_manager.using(using)
            # restrict() returns the queryset unchanged when no constraint applies
            if not hasattr(queryset, 'restrict') or (restricted := queryset.restrict(request.user, 'view')) is queryset:
                continue
            visible = set(restricted.filter(pk__in=model_pks).values_list('pk', flat=True))
            hidden_targets.update((model, pk) for pk in model_pks - visible)

        hidden = {
            parent_id for parent_id, parent_targets in targets.items()
            if not parent_targets.isdisjoint(hidden_targets)
        }
        # Keep the parents referenced, so their ids are not reused while the batch is cached
        batch = (parents, {id(parent) for parent in parents}, hidden)
        if peers:
            batches[key] = batch

    return batch[2]


def restricted_display(model: type[Model], *dependencies: DisplayDependency):
    """
    Return a display field for a type whose model's __str__ includes related objects. If the user may not view one of
    them, the field returns the model's name and the object's ID instead.

    The dependencies are registered for the model, so that the display values of other models which include it are
    checked through it. A model which is not registered is assumed to include no related objects in its __str__.
    """
    _display_dependencies[model] = dependencies

    @strawberry_django.field
    def display(self, info: Info) -> str:
        if id(self) in _get_hidden_display_objects(self, info, dependencies):
            return f'{capfirst(self._meta.verbose_name)} {self.pk}'
        return str(self)

    return display
