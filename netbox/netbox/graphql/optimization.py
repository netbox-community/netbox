import uuid
from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence

from django.contrib.contenttypes.prefetch import GenericPrefetch
from django.db.models import FETCH_PEERS, Model, QuerySet, Value, prefetch_related_objects
from strawberry.types import Info
from strawberry_django.optimizer import OptimizerConfig, optimize

__all__ = (
    'RestrictedGFKResolver',
    'build_gfk_prefetch',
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

    def resolve(self, instance: Model, info: Info) -> Model | None:
        field = instance._meta.get_field(self.lookup)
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


def restrict_related_objects(objects: Iterable[Model], info: Info) -> list[Model]:
    """
    Return the given objects which the user may view, reloaded for the GraphQL selection, in their original order.
    """
    # Reload rather than filter, so the relations of each object are restricted and optimized as well
    objects = [obj for obj in objects if obj is not None]
    pks = defaultdict(set)
    for obj in objects:
        pks[type(obj), obj._state.db].add(obj.pk)

    visible = {}
    for (model, using), model_pks in pks.items():
        queryset = _get_restricted_queryset(model, info, using).filter(pk__in=model_pks)
        # Batch deferred field and relation loads across the reloaded objects, as BaseObjectType.get_queryset() does
        for obj in queryset.fetch_mode(FETCH_PEERS):
            visible[model, using, obj.pk] = obj

    return [
        visible[key] for obj in objects
        if (key := (type(obj), obj._state.db, obj.pk)) in visible
    ]
