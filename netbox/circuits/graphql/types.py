from typing import TYPE_CHECKING, Annotated

import strawberry
import strawberry_django
from strawberry.types import Info

from circuits import models
from dcim.graphql.mixins import CabledObjectMixin
from dcim.models import Location, Region, Site, SiteGroup
from extras.graphql.mixins import ContactsMixin, CustomFieldsMixin, TagsMixin
from netbox.graphql.optimization import RestrictedGFKResolver, restricted_display
from netbox.graphql.types import BaseObjectType, ObjectType, OrganizationalObjectType, PrimaryObjectType, register_type
from tenancy.graphql.types import TenantType

from .filters import *

if TYPE_CHECKING:
    from dcim.graphql.types import InterfaceType, LocationType, RegionType, SiteGroupType, SiteType
    from ipam.graphql.types import ASNType

__all__ = (
    'CircuitGroupAssignmentType',
    'CircuitGroupType',
    'CircuitTerminationType',
    'CircuitType',
    'CircuitTypeType',
    'ProviderAccountType',
    'ProviderNetworkType',
    'ProviderType',
    'VirtualCircuitTerminationType',
    'VirtualCircuitType',
    'VirtualCircuitTypeType',
)


@register_type(
    models.Provider,
    fields='__all__',
    filters=ProviderFilter,
    pagination=True
)
class ProviderType(ContactsMixin, PrimaryObjectType):
    networks: list[Annotated["ProviderNetworkType", strawberry.lazy('circuits.graphql.types')]]
    circuits: list[Annotated["CircuitType", strawberry.lazy('circuits.graphql.types')]]
    asns: list[Annotated["ASNType", strawberry.lazy('ipam.graphql.types')]]
    accounts: list[Annotated["ProviderAccountType", strawberry.lazy('circuits.graphql.types')]]


@register_type(
    models.ProviderAccount,
    fields='__all__',
    filters=ProviderAccountFilter,
    pagination=True
)
class ProviderAccountType(ContactsMixin, PrimaryObjectType):
    provider: Annotated["ProviderType", strawberry.lazy('circuits.graphql.types')]
    circuits: list[Annotated["CircuitType", strawberry.lazy('circuits.graphql.types')]]


@register_type(
    models.ProviderNetwork,
    fields='__all__',
    filters=ProviderNetworkFilter,
    pagination=True
)
class ProviderNetworkType(PrimaryObjectType):
    provider: Annotated["ProviderType", strawberry.lazy('circuits.graphql.types')]
    circuit_terminations: list[Annotated["CircuitTerminationType", strawberry.lazy('circuits.graphql.types')]]


_circuit_termination_resolver = RestrictedGFKResolver(
    'termination',
    [
        Location,
        Region,
        SiteGroup,
        Site,
        models.ProviderNetwork,
    ],
)


@register_type(
    models.CircuitTermination,
    exclude=['termination_type', 'termination_id', '_location', '_region', '_site', '_site_group', '_provider_network'],
    filters=CircuitTerminationFilter,
    pagination=True
)
class CircuitTerminationType(CustomFieldsMixin, TagsMixin, CabledObjectMixin, ObjectType):
    display = restricted_display(models.CircuitTermination, 'circuit')
    circuit: Annotated['CircuitType', strawberry.lazy('circuits.graphql.types')]

    @strawberry_django.field(
        prefetch_related=_circuit_termination_resolver.prefetch,
        only=['termination_type', 'termination_id'],
    )
    def termination(self, info: Info) -> Annotated[
        Annotated['LocationType', strawberry.lazy('dcim.graphql.types')]
        | Annotated['RegionType', strawberry.lazy('dcim.graphql.types')]
        | Annotated['SiteGroupType', strawberry.lazy('dcim.graphql.types')]
        | Annotated['SiteType', strawberry.lazy('dcim.graphql.types')]
        | Annotated['ProviderNetworkType', strawberry.lazy('circuits.graphql.types')],
        strawberry.union('CircuitTerminationTerminationType'),
    ] | None:
        return _circuit_termination_resolver.resolve(self, info)


@register_type(
    models.CircuitType,
    fields='__all__',
    filters=CircuitTypeFilter,
    pagination=True
)
class CircuitTypeType(OrganizationalObjectType):
    color: str

    circuits: list[Annotated["CircuitType", strawberry.lazy('circuits.graphql.types')]]


@register_type(
    models.Circuit,
    fields='__all__',
    filters=CircuitFilter,
    pagination=True
)
class CircuitType(PrimaryObjectType, ContactsMixin):
    provider: ProviderType
    provider_account: ProviderAccountType | None
    termination_a: CircuitTerminationType | None
    termination_z: CircuitTerminationType | None
    type: CircuitTypeType
    tenant: TenantType | None
    terminations: list[CircuitTerminationType]


@register_type(
    models.CircuitGroup,
    fields='__all__',
    filters=CircuitGroupFilter,
    pagination=True
)
class CircuitGroupType(OrganizationalObjectType):
    tenant: TenantType | None


_circuit_group_member_resolver = RestrictedGFKResolver(
    'member',
    [
        models.Circuit,
        models.VirtualCircuit,
    ],
)


@register_type(
    models.CircuitGroupAssignment,
    exclude=['member_type', 'member_id'],
    filters=CircuitGroupAssignmentFilter,
    pagination=True
)
class CircuitGroupAssignmentType(CustomFieldsMixin, TagsMixin, BaseObjectType):
    display = restricted_display(models.CircuitGroupAssignment, 'group')
    group: Annotated['CircuitGroupType', strawberry.lazy('circuits.graphql.types')]

    @strawberry_django.field(
        prefetch_related=_circuit_group_member_resolver.prefetch,
        only=['member_type', 'member_id'],
    )
    def member(self, info: Info) -> Annotated[
        Annotated['CircuitType', strawberry.lazy('circuits.graphql.types')]
        | Annotated['VirtualCircuitType', strawberry.lazy('circuits.graphql.types')],
        strawberry.union('CircuitGroupAssignmentMemberType'),
    ] | None:
        return _circuit_group_member_resolver.resolve(self, info)


@register_type(
    models.VirtualCircuitType,
    fields='__all__',
    filters=VirtualCircuitTypeFilter,
    pagination=True
)
class VirtualCircuitTypeType(OrganizationalObjectType):
    color: str

    virtual_circuits: list[Annotated["VirtualCircuitType", strawberry.lazy('circuits.graphql.types')]]


@register_type(
    models.VirtualCircuitTermination,
    fields='__all__',
    filters=VirtualCircuitTerminationFilter,
    pagination=True
)
class VirtualCircuitTerminationType(CustomFieldsMixin, TagsMixin, ObjectType):
    display = restricted_display(models.VirtualCircuitTermination, 'virtual_circuit')
    virtual_circuit: Annotated[
        "VirtualCircuitType",
        strawberry.lazy('circuits.graphql.types')
    ] = strawberry_django.field(select_related=["virtual_circuit"])
    interface: Annotated[
        "InterfaceType",
        strawberry.lazy('dcim.graphql.types')
    ] = strawberry_django.field(select_related=["interface"])


@register_type(
    models.VirtualCircuit,
    fields='__all__',
    filters=VirtualCircuitFilter,
    pagination=True
)
class VirtualCircuitType(ContactsMixin, PrimaryObjectType):
    provider_network: ProviderNetworkType = strawberry_django.field(select_related=["provider_network"])
    provider_account: ProviderAccountType | None
    type: Annotated["VirtualCircuitTypeType", strawberry.lazy('circuits.graphql.types')] = strawberry_django.field(
        select_related=["type"]
    )
    tenant: TenantType | None
    terminations: list[VirtualCircuitTerminationType]
