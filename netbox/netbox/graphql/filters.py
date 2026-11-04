import re
import warnings
from dataclasses import dataclass
from typing import TYPE_CHECKING

import strawberry_django
from django.core.exceptions import FieldDoesNotExist
from django.db.models import Q, QuerySet
from strawberry import ID
from strawberry.directive import DirectiveValue
from strawberry.types import Info
from strawberry_django import ComparisonFilterLookup, StrFilterLookup, process_filters

from core.graphql.filter_mixins import ChangeLoggingMixin
from extras.graphql.filter_mixins import CustomFieldsFilterMixin, JournalEntriesFilterMixin, TagsFilterMixin
from netbox.graphql.utils import register_model_graphql_type

if TYPE_CHECKING:
    from .filters import *

__all__ = (
    'BaseModelFilter',
    'ChangeLoggedModelFilter',
    'NestedGroupModelFilter',
    'NetBoxModelFilter',
    'OrganizationalModelFilter',
    'PrimaryModelFilter',
    'UnrestrictedFilterWarning',
    'register_filter',
    'warn_unrestricted_filters',
)


def register_filter(model, **kwargs):
    """
    Drop-in replacement for `strawberry_django.filter_type()` for model-bound NetBox GraphQL filters. Before
    delegating to `strawberry_django.filter_type()`, any plugin-registered filter mixins for the given model are
    spliced into the decorated class's bases. With no extensions registered this is an exact pass-through, leaving
    schema output unchanged. See `register_model_graphql_type` for the registry-timing contract.
    """
    return register_model_graphql_type(model, strawberry_django.filter_type, 'graphql_filter_extensions', **kwargs)


def _restrict_lookups(q, prefix, related_queryset, single_valued):
    """
    Rewrite each lookup in `q` to match through `prefix` only the objects in `related_queryset`.
    """
    children = []
    for child in q.children:
        if isinstance(child, Q):
            children.append(_restrict_lookups(child, prefix, related_queryset, single_valued))
        elif not isinstance(child, tuple):
            # An expression (for example PortMappingMatch) has no lookup path to prefix, so evaluate it against the
            # restricted queryset
            children.append(Q(**{f'{prefix}in': related_queryset.filter(Q(child))}))
        elif single_valued and child[0].split('__')[0] == 'id':
            # Compares a column on this object
            children.append((f'{prefix}{child[0]}', child[1]))
        elif child[0] == 'id__isnull':
            related_q = Q(**{f'{prefix}in': related_queryset})
            children.append(~related_q if child[1] else related_q)
        else:
            children.append(Q(**{f'{prefix}in': related_queryset.filter(Q(child))}))
    return Q(*children, _connector=q.connector, _negated=q.negated)


@dataclass
class BaseModelFilter:
    id: ComparisonFilterLookup[ID] | None = strawberry_django.filter_field()

    @strawberry_django.filter_field
    def filter(self, info: Info, queryset: QuerySet, prefix: DirectiveValue[str] = '') -> tuple[QuerySet, Q]:
        """
        Apply the filter, matching through a relation only the related objects which the user may view.
        """
        if not prefix:
            return process_filters(self, queryset, info, skip_object_filter_method=True)

        related_queryset = self.__strawberry_django_definition__.model._default_manager.all()
        if hasattr(related_queryset, 'restrict'):
            related_queryset = related_queryset.restrict(info.context.request.user, 'view')
        related_queryset, q = process_filters(self, related_queryset, info, skip_object_filter_method=True)
        try:
            field = queryset.model._meta.get_field(prefix.removesuffix('__'))
            single_valued = field.concrete and (field.many_to_one or field.one_to_one)
        except FieldDoesNotExist:
            single_valued = False

        if getattr(self, 'DISTINCT', None):
            queryset = queryset.distinct()
        return queryset, _restrict_lookups(q, prefix, related_queryset, single_valued)


class UnrestrictedFilterWarning(UserWarning):
    """
    A GraphQL filter which does not inherit BaseModelFilter, so it can match objects which the user may not view
    when nested under a relation.
    """


def warn_unrestricted_filters(schema):
    """
    Warn about each model filter in the assembled schema which does not inherit BaseModelFilter, since filtering
    through a relation to its model is not restricted to objects the user may view. This is a diagnostic: if the
    schema cannot be inspected, warn once rather than prevent NetBox from starting.
    """
    try:
        # Read the input type names from the printed schema: unlike introspect(), it executes no query, so the
        # schema's extensions (such as the query logger) do not run
        input_names = re.findall(r'^input (\w+)', schema.as_str(), re.MULTILINE)
        origins = [getattr(schema.get_type_by_name(name), 'origin', None) for name in input_names]
    except (AttributeError, KeyError, TypeError) as e:
        warnings.warn(
            f'Unable to check GraphQL filters for unrestricted nesting: {e!r}.', UnrestrictedFilterWarning
        )
        return

    for origin in origins:
        django_definition = getattr(origin, '__strawberry_django_definition__', None)
        if not getattr(django_definition, 'is_filter', False) or django_definition.model is None:
            continue
        if not issubclass(origin, BaseModelFilter):
            warnings.warn(
                f'GraphQL filter {origin.__module__}.{origin.__qualname__} for model '
                f'{django_definition.model._meta.label_lower} does not inherit BaseModelFilter. When nested under a '
                f'relation, it can match objects which the user may not view.',
                UnrestrictedFilterWarning,
            )


class ChangeLoggedModelFilter(ChangeLoggingMixin, BaseModelFilter):
    pass


class NetBoxModelFilter(
    CustomFieldsFilterMixin,
    JournalEntriesFilterMixin,
    TagsFilterMixin,
    ChangeLoggingMixin,
    BaseModelFilter
):
    """
    Base GraphQL filter for models which inherit from NetBoxModel. Adds filters for change logging, custom fields,
    journal entries, and tags. Subclasses of PrimaryModel, OrganizationalModel, and NestedGroupModel should use the
    corresponding filter class instead.
    """


@dataclass
class NestedGroupModelFilter(NetBoxModelFilter):
    name: StrFilterLookup | None = strawberry_django.filter_field()
    slug: StrFilterLookup | None = strawberry_django.filter_field()
    description: StrFilterLookup | None = strawberry_django.filter_field()
    parent_id: ID | None = strawberry_django.filter_field()


@dataclass
class OrganizationalModelFilter(NetBoxModelFilter):
    name: StrFilterLookup | None = strawberry_django.filter_field()
    slug: StrFilterLookup | None = strawberry_django.filter_field()
    description: StrFilterLookup | None = strawberry_django.filter_field()
    comments: StrFilterLookup | None = strawberry_django.filter_field()


@dataclass
class PrimaryModelFilter(NetBoxModelFilter):
    description: StrFilterLookup | None = strawberry_django.filter_field()
    comments: StrFilterLookup | None = strawberry_django.filter_field()
