import uuid
import weakref
from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from copy import copy

from django.contrib.contenttypes.models import ContentType
from django.contrib.contenttypes.prefetch import GenericPrefetch
from django.db.models import FETCH_PEERS, Model, Prefetch, QuerySet, Value, prefetch_related_objects
from strawberry.types import Info
from strawberry_django.optimizer import OptimizerConfig, optimize

__all__ = (
    'RestrictedGFKResolver',
    'RestrictedRelationResolver',
    'build_gfk_prefetch',
    'get_display',
    'optimize_prefetch_queryset',
    'restrict_related_objects',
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


def _get_live_peers(instance: Model) -> list[Model]:
    """
    Return the objects loaded by the same query as the instance (its peers) which are still in memory, or only the
    instance if it has none.
    """
    peers = instance._state.peers
    objects = [peer for ref in peers if (peer := ref()) is not None] if peers else []
    if not any(obj is instance for obj in objects):
        return [instance]
    return objects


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
        parents = _get_live_peers(instance)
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


def _get_unloaded_copy(instance: Model) -> Model:
    """
    Return a copy of the instance without any loaded relations, which loads them in batches with its peers.
    """
    clone = copy(instance)
    clone._state.fields_cache = {}
    clone.__dict__.pop('_prefetched_objects_cache', None)
    clone._state.fetch_mode = FETCH_PEERS
    return clone


def get_display(instance: Model, info: Info, prefetch: Sequence[str] = ()) -> str:
    """
    Return the object's string representation independently of the fields selected in the GraphQL query.

    Evaluate __str__() on a copy to prevent permission-restricted relations from affecting the display
    value. Group copies as peers to allow Django to batch related object lookups.

    Django can't batch the lookups of many-to-one or many-to-many relations, so pass any that __str__() reads as
    prefetch lookups. They are loaded for all the copies with one query each.
    """
    if not prefetch:
        user = info.context.request.user
        # Nothing is hidden from a superuser (as in RestrictedQuerySet.restrict()), so the loaded relations are complete
        if user and user.is_active and user.is_superuser:
            return str(instance)
        # Without loaded relations, __str__() reads them as stored. The relation resolvers don't trust what it caches.
        if not instance._state.fields_cache and not getattr(instance, '_prefetched_objects_cache', None):
            return str(instance)

    request = info.context.request
    if not hasattr(request, '_graphql_display_copies'):
        request._graphql_display_copies = {}
    batches = request._graphql_display_copies

    peers = instance._state.peers
    batch = batches.get(id(peers)) if peers else None
    if batch is None or id(instance) not in batch[1]:
        originals = _get_live_peers(instance)
        copies = {id(original): _get_unloaded_copy(original) for original in originals}
        refs = tuple(weakref.ref(clone) for clone in copies.values())
        for clone in copies.values():
            clone._state.peers = refs
        if prefetch:
            prefetch_related_objects(list(copies.values()), *prefetch)
        # Keep the originals referenced, so their ids are not reused while the batch is cached
        batch = (originals, copies)
        if peers:
            batches[id(peers)] = batch

    return str(batch[1][id(instance)])
