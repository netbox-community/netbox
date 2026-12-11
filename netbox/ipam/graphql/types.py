from typing import TYPE_CHECKING, Annotated

import strawberry
import strawberry_django
from django.contrib.contenttypes.models import ContentType
from strawberry.types import Info

from circuits.graphql.types import ProviderType
from dcim.graphql.types import SiteType
from dcim.models import Device, Interface, Location, Rack, RackGroup, Region, Site, SiteGroup
from extras.graphql.mixins import ContactsMixin
from ipam import models
from ipam.lookups import Host, Inet
from netbox.graphql.optimization import RestrictedGFKResolver, RestrictedRelationResolver, restricted_display
from netbox.graphql.scalars import BigInt
from netbox.graphql.types import (
    BaseObjectType,
    NetBoxObjectType,
    OrganizationalObjectType,
    PrimaryObjectType,
    register_type,
)
from virtualization.models import Cluster, ClusterGroup, VirtualMachine, VMInterface

from .filters import *
from .mixins import IPAddressesMixin

if TYPE_CHECKING:
    from dcim.graphql.types import (
        DeviceType,
        InterfaceType,
        LocationType,
        RackGroupType,
        RackType,
        RegionType,
        SiteGroupType,
    )
    from tenancy.graphql.types import TenantType
    from virtualization.graphql.types import ClusterGroupType, ClusterType, VirtualMachineType, VMInterfaceType
    from vpn.graphql.types import L2VPNType, TunnelTerminationType
    from wireless.graphql.types import WirelessLANType

__all__ = (
    'ASNRangeType',
    'ASNType',
    'AggregateType',
    'FHRPGroupAssignmentType',
    'FHRPGroupType',
    'IPAddressType',
    'IPRangeType',
    'PrefixType',
    'RIRType',
    'RoleType',
    'RouteTargetType',
    'ServiceTemplateType',
    'ServiceType',
    'VLANGroupType',
    'VLANTranslationPolicyType',
    'VLANTranslationRuleType',
    'VLANType',
    'VRFType',
)


@strawberry.type
class IPAddressFamilyType:
    """
    The address family (4 or 6) of a model's IP address or prefix column. Each type exposing this
    declares its own `family` resolver, hinted with the column backing it so that the query optimizer
    does not defer that column. `value` is non-null because those columns are: the models' `family`
    properties return None only for an unsaved instance with no address assigned.
    """
    value: int
    label: str


@register_type(
    models.ASN,
    fields='__all__',
    filters=ASNFilter,
    pagination=True
)
class ASNType(ContactsMixin, PrimaryObjectType):
    asn: BigInt
    rir: Annotated["RIRType", strawberry.lazy('ipam.graphql.types')] | None
    role: Annotated["RoleType", strawberry.lazy('ipam.graphql.types')] | None
    tenant: Annotated["TenantType", strawberry.lazy('tenancy.graphql.types')] | None

    sites: list[SiteType]
    providers: list[ProviderType]


@register_type(
    models.ASNRange,
    fields='__all__',
    filters=ASNRangeFilter,
    pagination=True
)
class ASNRangeType(OrganizationalObjectType):
    start: BigInt
    end: BigInt
    rir: Annotated["RIRType", strawberry.lazy('ipam.graphql.types')] | None
    tenant: Annotated["TenantType", strawberry.lazy('tenancy.graphql.types')] | None


@register_type(
    models.Aggregate,
    fields='__all__',
    filters=AggregateFilter,
    pagination=True
)
class AggregateType(ContactsMixin, PrimaryObjectType):
    prefix: str
    rir: Annotated["RIRType", strawberry.lazy('ipam.graphql.types')] | None
    tenant: Annotated["TenantType", strawberry.lazy('tenancy.graphql.types')] | None

    # Note that self is the Django model instance, so self.family resolves to the model's family property
    @strawberry_django.field(only=['prefix'])
    def family(self) -> IPAddressFamilyType:
        return IPAddressFamilyType(value=self.family, label=f'IPv{self.family}')


def _fhrp_group_display_targets(groups):
    """
    Return the related objects in each FHRP group's display value: its first IP address.
    """
    content_type = ContentType.objects.get_for_model(models.FHRPGroup)
    # The first IP address of each group, in the order of FHRPGroup.ip_addresses.first()
    first_ip_addresses = dict(
        models.IPAddress.objects.filter(
            assigned_object_type=content_type,
            assigned_object_id__in=[group.pk for group in groups],
        ).order_by(
            'assigned_object_id', Inet(Host('address')), 'pk'
        ).distinct('assigned_object_id').values_list('assigned_object_id', 'pk')
    )
    return [
        [(models.IPAddress, first_ip_addresses[group.pk])] if group.pk in first_ip_addresses else []
        for group in groups
    ]


@register_type(
    models.FHRPGroup,
    fields='__all__',
    filters=FHRPGroupFilter,
    pagination=True
)
class FHRPGroupType(IPAddressesMixin, PrimaryObjectType):
    display = restricted_display(models.FHRPGroup, _fhrp_group_display_targets)
    fhrpgroupassignment_set: list[Annotated["FHRPGroupAssignmentType", strawberry.lazy('ipam.graphql.types')]]


_fhrp_group_interface_resolver = RestrictedGFKResolver(
    'interface',
    [
        Interface,
        VMInterface,
    ],
)


@register_type(
    models.FHRPGroupAssignment,
    exclude=['interface_type', 'interface_id'],
    filters=FHRPGroupAssignmentFilter,
    pagination=True
)
class FHRPGroupAssignmentType(BaseObjectType):
    display = restricted_display(models.FHRPGroupAssignment, 'interface', 'group')
    group: Annotated['FHRPGroupType', strawberry.lazy('ipam.graphql.types')]

    @strawberry_django.field(
        prefetch_related=_fhrp_group_interface_resolver.prefetch,
        only=['interface_type', 'interface_id'],
    )
    def interface(self, info: Info) -> Annotated[
        Annotated['InterfaceType', strawberry.lazy('dcim.graphql.types')]
        | Annotated['VMInterfaceType', strawberry.lazy('virtualization.graphql.types')],
        strawberry.union('FHRPGroupInterfaceType'),
    ] | None:
        return _fhrp_group_interface_resolver.resolve(self, info)


_ip_address_assignment_resolver = RestrictedGFKResolver(
    'assigned_object',
    [
        models.FHRPGroup,
        Interface,
        VMInterface,
    ],
)


@register_type(
    models.IPAddress,
    exclude=['assigned_object_type', 'assigned_object_id', 'address'],
    filters=IPAddressFilter,
    pagination=True
)
class IPAddressType(ContactsMixin, PrimaryObjectType):
    address: str
    vrf: Annotated['VRFType', strawberry.lazy('ipam.graphql.types')] | None
    tenant: Annotated['TenantType', strawberry.lazy('tenancy.graphql.types')] | None
    nat_inside: Annotated['IPAddressType', strawberry.lazy('ipam.graphql.types')] | None
    nat_outside: list[Annotated['IPAddressType', strawberry.lazy('ipam.graphql.types')]]
    tunnel_terminations: list[Annotated['TunnelTerminationType', strawberry.lazy('vpn.graphql.types')]]
    services: list[Annotated['ServiceType', strawberry.lazy('ipam.graphql.types')]]

    # Note that self is the Django model instance, so self.family resolves to the model's family property
    @strawberry_django.field(only=['address'])
    def family(self) -> IPAddressFamilyType:
        return IPAddressFamilyType(value=self.family, label=f'IPv{self.family}')

    @strawberry_django.field(
        prefetch_related=_ip_address_assignment_resolver.prefetch,
        only=['assigned_object_type', 'assigned_object_id'],
    )
    def assigned_object(self, info: Info) -> Annotated[
        Annotated['InterfaceType', strawberry.lazy('dcim.graphql.types')]
        | Annotated['FHRPGroupType', strawberry.lazy('ipam.graphql.types')]
        | Annotated['VMInterfaceType', strawberry.lazy('virtualization.graphql.types')],
        strawberry.union('IPAddressAssignmentType'),
    ] | None:
        return _ip_address_assignment_resolver.resolve(self, info)


@register_type(
    models.IPRange,
    fields='__all__',
    filters=IPRangeFilter,
    pagination=True
)
class IPRangeType(ContactsMixin, PrimaryObjectType):
    start_address: str
    end_address: str
    vrf: Annotated["VRFType", strawberry.lazy('ipam.graphql.types')] | None
    tenant: Annotated["TenantType", strawberry.lazy('tenancy.graphql.types')] | None
    role: Annotated["RoleType", strawberry.lazy('ipam.graphql.types')] | None


_prefix_scope_resolver = RestrictedGFKResolver(
    'scope',
    [
        Region,
        SiteGroup,
        Site,
        Location,
    ],
)


@register_type(
    models.Prefix,
    exclude=['scope_type', 'scope_id', '_location', '_region', '_site', '_site_group'],
    filters=PrefixFilter,
    pagination=True
)
class PrefixType(ContactsMixin, PrimaryObjectType):
    prefix: str
    vrf: Annotated['VRFType', strawberry.lazy('ipam.graphql.types')] | None
    tenant: Annotated['TenantType', strawberry.lazy('tenancy.graphql.types')] | None
    vlan: Annotated['VLANType', strawberry.lazy('ipam.graphql.types')] | None
    role: Annotated['RoleType', strawberry.lazy('ipam.graphql.types')] | None

    # Note that self is the Django model instance, so self.family resolves to the model's family property
    @strawberry_django.field(only=['prefix'])
    def family(self) -> IPAddressFamilyType:
        return IPAddressFamilyType(value=self.family, label=f'IPv{self.family}')

    @strawberry_django.field(
        prefetch_related=_prefix_scope_resolver.prefetch,
        only=['scope_type', 'scope_id'],
    )
    def scope(self, info: Info) -> Annotated[
        Annotated['LocationType', strawberry.lazy('dcim.graphql.types')]
        | Annotated['RegionType', strawberry.lazy('dcim.graphql.types')]
        | Annotated['SiteGroupType', strawberry.lazy('dcim.graphql.types')]
        | Annotated['SiteType', strawberry.lazy('dcim.graphql.types')],
        strawberry.union('PrefixScopeType'),
    ] | None:
        return _prefix_scope_resolver.resolve(self, info)


@register_type(
    models.RIR,
    fields='__all__',
    filters=RIRFilter,
    pagination=True
)
class RIRType(OrganizationalObjectType):

    asn_ranges: list[Annotated["ASNRangeType", strawberry.lazy('ipam.graphql.types')]]
    asns: list[Annotated["ASNType", strawberry.lazy('ipam.graphql.types')]]
    aggregates: list[Annotated["AggregateType", strawberry.lazy('ipam.graphql.types')]]


@register_type(
    models.Role,
    fields='__all__',
    filters=RoleFilter,
    pagination=True
)
class RoleType(OrganizationalObjectType):

    prefixes: list[Annotated["PrefixType", strawberry.lazy('ipam.graphql.types')]]
    ip_ranges: list[Annotated["IPRangeType", strawberry.lazy('ipam.graphql.types')]]
    vlans: list[Annotated["VLANType", strawberry.lazy('ipam.graphql.types')]]


@register_type(
    models.RouteTarget,
    fields='__all__',
    filters=RouteTargetFilter,
    pagination=True
)
class RouteTargetType(PrimaryObjectType):
    tenant: Annotated["TenantType", strawberry.lazy('tenancy.graphql.types')] | None

    importing_l2vpns: list[Annotated["L2VPNType", strawberry.lazy('vpn.graphql.types')]]
    exporting_l2vpns: list[Annotated["L2VPNType", strawberry.lazy('vpn.graphql.types')]]
    importing_vrfs: list[Annotated["VRFType", strawberry.lazy('ipam.graphql.types')]]
    exporting_vrfs: list[Annotated["VRFType", strawberry.lazy('ipam.graphql.types')]]


# Shared deprecation reason for the legacy port-mapping GraphQL fields. The fields themselves are
# declared on each type (rather than via a mixin) so they reliably override the auto-generated model
# field of the same name; each delegates to the model's protocol/ports properties (the single source of
# truth for the legacy view, derived from port_mappings on each access).
_LEGACY_DEPRECATION = "Deprecated; use port_mappings. Populated only for single-protocol services."


_service_parent_resolver = RestrictedGFKResolver(
    'parent',
    [
        Device,
        VirtualMachine,
        models.FHRPGroup,
    ],
)


@register_type(
    models.Service,
    exclude=['parent_object_type', 'parent_object_id'],
    filters=ServiceFilter,
    pagination=True
)
class ServiceType(ContactsMixin, PrimaryObjectType):
    port_mappings: list[str]
    ipaddresses: list[Annotated['IPAddressType', strawberry.lazy('ipam.graphql.types')]]

    @strawberry_django.field(deprecation_reason=_LEGACY_DEPRECATION)
    def protocol(self) -> str | None:
        return self.protocol

    @strawberry_django.field(deprecation_reason=_LEGACY_DEPRECATION)
    def ports(self) -> list[int] | None:
        return self.ports

    @strawberry_django.field(
        prefetch_related=_service_parent_resolver.prefetch,
        only=['parent_object_type', 'parent_object_id'],
    )
    def parent(self, info: Info) -> Annotated[
        Annotated['DeviceType', strawberry.lazy('dcim.graphql.types')]
        | Annotated['VirtualMachineType', strawberry.lazy('virtualization.graphql.types')]
        | Annotated['FHRPGroupType', strawberry.lazy('ipam.graphql.types')],
        strawberry.union('ServiceParentType'),
    ] | None:
        return _service_parent_resolver.resolve(self, info)


@register_type(
    models.ServiceTemplate,
    fields='__all__',
    filters=ServiceTemplateFilter,
    pagination=True
)
class ServiceTemplateType(PrimaryObjectType):
    port_mappings: list[str]

    @strawberry_django.field(deprecation_reason=_LEGACY_DEPRECATION)
    def protocol(self) -> str | None:
        return self.protocol

    @strawberry_django.field(deprecation_reason=_LEGACY_DEPRECATION)
    def ports(self) -> list[int] | None:
        return self.ports


_vlan_qinq_svlan_resolver = RestrictedRelationResolver('qinq_svlan', models.VLAN)


@register_type(
    models.VLAN,
    exclude=['qinq_svlan'],
    filters=VLANFilter,
    pagination=True
)
class VLANType(PrimaryObjectType):
    site: Annotated["SiteType", strawberry.lazy('ipam.graphql.types')] | None
    group: Annotated["VLANGroupType", strawberry.lazy('ipam.graphql.types')] | None
    tenant: Annotated["TenantType", strawberry.lazy('tenancy.graphql.types')] | None
    role: Annotated["RoleType", strawberry.lazy('ipam.graphql.types')] | None

    interfaces_as_untagged: list[Annotated["InterfaceType", strawberry.lazy('dcim.graphql.types')]]
    vminterfaces_as_untagged: list[Annotated["VMInterfaceType", strawberry.lazy('virtualization.graphql.types')]]
    wirelesslan_set: list[Annotated["WirelessLANType", strawberry.lazy('wireless.graphql.types')]]
    prefixes: list[Annotated["PrefixType", strawberry.lazy('ipam.graphql.types')]]
    interfaces_as_tagged: list[Annotated["InterfaceType", strawberry.lazy('dcim.graphql.types')]]
    vminterfaces_as_tagged: list[Annotated["VMInterfaceType", strawberry.lazy('virtualization.graphql.types')]]

    @strawberry_django.field(prefetch_related=_vlan_qinq_svlan_resolver.prefetch, only=['qinq_svlan_id'])
    def qinq_svlan(self, info: Info) -> Annotated["VLANType", strawberry.lazy('ipam.graphql.types')] | None:
        return _vlan_qinq_svlan_resolver.resolve(self, info)


_vlan_group_scope_resolver = RestrictedGFKResolver(
    'scope',
    [
        Cluster,
        ClusterGroup,
        Location,
        Rack,
        RackGroup,
        Region,
        Site,
        SiteGroup,
    ],
)


@register_type(
    models.VLANGroup,
    exclude=['scope_type', 'scope_id'],
    filters=VLANGroupFilter,
    pagination=True
)
class VLANGroupType(OrganizationalObjectType):

    vlans: list[VLANType]
    vid_ranges: list[str]
    total_vlan_ids: BigInt
    tenant: Annotated['TenantType', strawberry.lazy('tenancy.graphql.types')] | None

    @strawberry_django.field(
        prefetch_related=_vlan_group_scope_resolver.prefetch,
        only=['scope_type', 'scope_id'],
    )
    def scope(self, info: Info) -> Annotated[
        Annotated['ClusterType', strawberry.lazy('virtualization.graphql.types')]
        | Annotated['ClusterGroupType', strawberry.lazy('virtualization.graphql.types')]
        | Annotated['LocationType', strawberry.lazy('dcim.graphql.types')]
        | Annotated['RackGroupType', strawberry.lazy('dcim.graphql.types')]
        | Annotated['RackType', strawberry.lazy('dcim.graphql.types')]
        | Annotated['RegionType', strawberry.lazy('dcim.graphql.types')]
        | Annotated['SiteType', strawberry.lazy('dcim.graphql.types')]
        | Annotated['SiteGroupType', strawberry.lazy('dcim.graphql.types')],
        strawberry.union('VLANGroupScopeType'),
    ] | None:
        return _vlan_group_scope_resolver.resolve(self, info)


@register_type(
    models.VLANTranslationPolicy,
    fields='__all__',
    filters=VLANTranslationPolicyFilter,
    pagination=True
)
class VLANTranslationPolicyType(PrimaryObjectType):
    rules: list[Annotated["VLANTranslationRuleType", strawberry.lazy('ipam.graphql.types')]]


@register_type(
    models.VLANTranslationRule,
    fields='__all__',
    filters=VLANTranslationRuleFilter,
    pagination=True
)
class VLANTranslationRuleType(NetBoxObjectType):
    display = restricted_display(models.VLANTranslationRule, 'policy')
    policy: Annotated[
        "VLANTranslationPolicyType",
        strawberry.lazy('ipam.graphql.types')
    ] = strawberry_django.field(select_related=["policy"])


@register_type(
    models.VRF,
    fields='__all__',
    filters=VRFFilter,
    pagination=True
)
class VRFType(PrimaryObjectType):
    tenant: Annotated["TenantType", strawberry.lazy('tenancy.graphql.types')] | None

    interfaces: list[Annotated["InterfaceType", strawberry.lazy('dcim.graphql.types')]]
    ip_addresses: list[Annotated["IPAddressType", strawberry.lazy('ipam.graphql.types')]]
    vminterfaces: list[Annotated["VMInterfaceType", strawberry.lazy('virtualization.graphql.types')]]
    ip_ranges: list[Annotated["IPRangeType", strawberry.lazy('ipam.graphql.types')]]
    export_targets: list[Annotated["RouteTargetType", strawberry.lazy('ipam.graphql.types')]]
    import_targets: list[Annotated["RouteTargetType", strawberry.lazy('ipam.graphql.types')]]
    prefixes: list[Annotated["PrefixType", strawberry.lazy('ipam.graphql.types')]]
