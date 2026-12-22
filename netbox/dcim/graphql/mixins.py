from typing import TYPE_CHECKING, Annotated

import strawberry
import strawberry_django
from strawberry.types import Info

from netbox.graphql.optimization import restrict_related_objects

if TYPE_CHECKING:
    from circuits.graphql.types import CircuitTerminationType, ProviderNetworkType, VirtualCircuitTerminationType
    from dcim.graphql.types import (
        CableType,
        ConsolePortType,
        ConsoleServerPortType,
        FrontPortType,
        InterfaceType,
        PowerFeedType,
        PowerOutletType,
        PowerPortType,
        RearPortType,
    )

__all__ = (
    'CabledObjectMixin',
    'PathEndpointMixin',
    'WebMercatorMixin',
)


@strawberry.type
class CabledObjectMixin:
    cable: Annotated["CableType", strawberry.lazy('dcim.graphql.types')] | None

    @strawberry_django.field
    def link_peers(self, info: Info) -> list[
        Annotated[
            Annotated["CircuitTerminationType", strawberry.lazy('circuits.graphql.types')]
            | Annotated["ConsolePortType", strawberry.lazy('dcim.graphql.types')]
            | Annotated["ConsoleServerPortType", strawberry.lazy('dcim.graphql.types')]
            | Annotated["FrontPortType", strawberry.lazy('dcim.graphql.types')]
            | Annotated["InterfaceType", strawberry.lazy('dcim.graphql.types')]
            | Annotated["PowerFeedType", strawberry.lazy('dcim.graphql.types')]
            | Annotated["PowerOutletType", strawberry.lazy('dcim.graphql.types')]
            | Annotated["PowerPortType", strawberry.lazy('dcim.graphql.types')]
            | Annotated["RearPortType", strawberry.lazy('dcim.graphql.types')],
            strawberry.union("LinkPeerType"),
        ]
    ]:
        return restrict_related_objects(self, 'link_peers', info)


@strawberry.type
class PathEndpointMixin:

    @strawberry_django.field
    def connected_endpoints(self, info: Info) -> list[
        Annotated[
            Annotated["CircuitTerminationType", strawberry.lazy('circuits.graphql.types')]
            | Annotated["VirtualCircuitTerminationType", strawberry.lazy('circuits.graphql.types')]
            | Annotated["ConsolePortType", strawberry.lazy('dcim.graphql.types')]
            | Annotated["ConsoleServerPortType", strawberry.lazy('dcim.graphql.types')]
            | Annotated["FrontPortType", strawberry.lazy('dcim.graphql.types')]
            | Annotated["InterfaceType", strawberry.lazy('dcim.graphql.types')]
            | Annotated["PowerFeedType", strawberry.lazy('dcim.graphql.types')]
            | Annotated["PowerOutletType", strawberry.lazy('dcim.graphql.types')]
            | Annotated["PowerPortType", strawberry.lazy('dcim.graphql.types')]
            | Annotated["ProviderNetworkType", strawberry.lazy('circuits.graphql.types')]
            | Annotated["RearPortType", strawberry.lazy('dcim.graphql.types')],
            strawberry.union("ConnectedEndpointType"),
        ]
    ]:
        return restrict_related_objects(self, 'connected_endpoints', info)


@strawberry.type
class WebMercatorMixin:

    @strawberry_django.field(only=['latitude', 'longitude'])
    def mercator_x(self) -> float | None:
        return self.mercator_x

    @strawberry_django.field(only=['latitude', 'longitude'])
    def mercator_y(self) -> float | None:
        return self.mercator_y
