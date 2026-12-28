from functools import cache

from django.conf import settings
from django.utils.translation import gettext_lazy as _

from ndx.utils import is_enabled as ndx_enabled
from netbox.registry import registry

from . import *

#
# Nav menus
#

ORGANIZATION_MENU = Menu(
    label=_('Organization'),
    icon_class='mdi mdi-domain',
    groups=(
        MenuGroup(
            label=_('Sites'),
            items=(
                get_model_item('dcim', 'region', _('Regions')),
                get_model_item('dcim', 'sitegroup', _('Site Groups')),
                get_model_item('dcim', 'site', _('Sites')),
                get_model_item('dcim', 'location', _('Locations')),
            ),
        ),
        MenuGroup(
            label=_('Tenancy'),
            items=(
                get_model_item('tenancy', 'tenant', _('Tenants')),
                get_model_item('tenancy', 'tenantgroup', _('Tenant Groups')),
            ),
        ),
        MenuGroup(
            label=_('Contacts'),
            items=(
                get_model_item('tenancy', 'contact', _('Contacts')),
                get_model_item('tenancy', 'contactgroup', _('Contact Groups')),
                get_model_item('tenancy', 'contactrole', _('Contact Roles')),
                get_model_item('tenancy', 'contactassignment', _('Contact Assignments'), actions=['bulk_import']),
            ),
        ),
    ),
)

RACKS_MENU = Menu(
    label=_('Racks'),
    icon_class='mdi mdi-door-sliding',
    groups=(
        MenuGroup(
            label=_('Racks'),
            items=(
                get_model_item('dcim', 'rack', _('Racks')),
                get_model_item('dcim', 'rackreservation', _('Reservations')),
                MenuItem(
                    link='dcim:rack_elevation_list',
                    link_text=_('Elevations'),
                    permissions=['dcim.view_rack']
                ),
            ),
        ),
        MenuGroup(
            label=_('Rack Organization'),
            items=(
                get_model_item('dcim', 'rackgroup', _('Rack Groups')),
                get_model_item('dcim', 'rackrole', _('Rack Roles')),
            ),
        ),
        MenuGroup(
            label=_('Rack Types'),
            items=(
                get_model_item('dcim', 'racktype', _('Rack Types')),
            ),
        ),
    ),
)


def get_ndx_menu_items():
    items = [
        get_model_item('ndx', 'importrecord', _('Imported Types'), actions=()),
        get_model_item('ndx', 'manufacturermapping', _('Manufacturer Mappings')),
    ]
    # Catalog views are available only when the NDX integration is enabled
    if ndx_enabled():
        items.insert(0, MenuItem(
            link='ndx:catalog',
            link_text=_('Catalog'),
            permissions=['ndx.view_importrecord'],
        ))
        items.append(MenuItem(
            link='ndx:sync_status',
            link_text=_('Sync Status'),
            permissions=['ndx.view_importrecord'],
        ))
    return tuple(items)


DEVICES_MENU = Menu(
    label=_('Devices'),
    icon_class='mdi mdi-server',
    groups=(
        MenuGroup(
            label=_('Devices'),
            items=(
                get_model_item('dcim', 'device', _('Devices')),
                get_model_item('dcim', 'module', _('Modules')),
                get_model_item('dcim', 'devicerole', _('Device Roles')),
                get_model_item('dcim', 'platform', _('Platforms')),
                get_model_item('dcim', 'virtualchassis', _('Virtual Chassis')),
                get_model_item('dcim', 'virtualdevicecontext', _('Virtual Device Contexts')),
            ),
        ),
        MenuGroup(
            label=_('Device Types'),
            items=(
                get_model_item('dcim', 'devicetype', _('Device Types')),
                get_model_item('dcim', 'moduletype', _('Module Types')),
                get_model_item('dcim', 'moduletypeprofile', _('Module Type Profiles')),
                get_model_item('dcim', 'modulebaytype', _('Module Bay Types')),
                get_model_item('dcim', 'manufacturer', _('Manufacturers')),
            ),
        ),
        MenuGroup(
            label=_('Device Components'),
            items=(
                get_model_item('dcim', 'interface', _('Interfaces')),
                get_model_item('dcim', 'frontport', _('Front Ports')),
                get_model_item('dcim', 'rearport', _('Rear Ports')),
                get_model_item('dcim', 'consoleport', _('Console Ports')),
                get_model_item('dcim', 'consoleserverport', _('Console Server Ports')),
                get_model_item('dcim', 'powerport', _('Power Ports')),
                get_model_item('dcim', 'poweroutlet', _('Power Outlets')),
                get_model_item('dcim', 'coolingintake', _('Cooling Intakes')),
                get_model_item('dcim', 'coolingoutflow', _('Cooling Outflows')),
                get_model_item('dcim', 'modulebay', _('Module Bays')),
                get_model_item('dcim', 'devicebay', _('Device Bays')),
                get_model_item('dcim', 'inventoryitem', _('Inventory Items')),
                get_model_item('dcim', 'inventoryitemrole', _('Inventory Item Roles')),
            ),
        ),
        MenuGroup(
            label=_('Addressing'),
            items=(
                get_model_item('dcim', 'macaddress', _('MAC Addresses')),
                get_model_item('dcim', 'macblock', _('MAC Address Blocks')),
            ),
        ),
    ),
)

CONNECTIONS_MENU = Menu(
    label=_('Connections'),
    icon_class='mdi mdi-connection',
    groups=(
        MenuGroup(
            label=_('Connections'),
            items=(
                get_model_item('dcim', 'cable', _('Cables')),
                get_model_item('dcim', 'cablebundle', _('Cable Bundles')),
                get_model_item('wireless', 'wirelesslink', _('Wireless Links')),
                MenuItem(
                    link='dcim:interface_connections_list',
                    link_text=_('Interface Connections'),
                    permissions=['dcim.view_interface']
                ),
                MenuItem(
                    link='dcim:console_connections_list',
                    link_text=_('Console Connections'),
                    permissions=['dcim.view_consoleport']
                ),
                MenuItem(
                    link='dcim:power_connections_list',
                    link_text=_('Power Connections'),
                    permissions=['dcim.view_powerport']
                ),
            ),
        ),
    ),
)

WIRELESS_MENU = Menu(
    label=_('Wireless'),
    icon_class='mdi mdi-wifi',
    groups=(
        MenuGroup(
            label=_('Wireless'),
            items=(
                get_model_item('wireless', 'wirelesslan', _('Wireless LANs')),
                get_model_item('wireless', 'wirelesslangroup', _('Wireless LAN Groups')),
            ),
        ),
    ),
)

IPAM_MENU = Menu(
    label=_('IPAM'),
    icon_class='mdi mdi-counter',
    groups=(
        MenuGroup(
            label=_('IP Addresses'),
            items=(
                get_model_item('ipam', 'ipaddress', _('IP Addresses')),
                get_model_item('ipam', 'iprange', _('IP Ranges')),
            ),
        ),
        MenuGroup(
            label=_('Prefixes'),
            items=(
                get_model_item('ipam', 'prefix', _('Prefixes')),
                get_model_item('ipam', 'role', _('Prefix & VLAN Roles')),
            ),
        ),
        MenuGroup(
            label=_('ASNs'),
            items=(
                get_model_item('ipam', 'asnrange', _('ASN Ranges')),
                get_model_item('ipam', 'asn', _('ASNs')),
            ),
        ),
        MenuGroup(
            label=_('Aggregates'),
            items=(
                get_model_item('ipam', 'aggregate', _('Aggregates')),
                get_model_item('ipam', 'rir', _('RIRs')),
            ),
        ),
        MenuGroup(
            label=_('VRFs'),
            items=(
                get_model_item('ipam', 'vrf', _('VRFs')),
                get_model_item('ipam', 'routetarget', _('Route Targets')),
            ),
        ),
        MenuGroup(
            label=_('VLANs'),
            items=(
                get_model_item('ipam', 'vlan', _('VLANs')),
                get_model_item('ipam', 'vlangroup', _('VLAN Groups')),
                get_model_item('ipam', 'vlantranslationpolicy', _('VLAN Translation Policies')),
                get_model_item('ipam', 'vlantranslationrule', _('VLAN Translation Rules')),
            ),
        ),
        MenuGroup(
            label=_('Other'),
            items=(
                get_model_item('ipam', 'fhrpgroup', _('FHRP Groups')),
                get_model_item('ipam', 'servicetemplate', _('Application Service Templates')),
                get_model_item('ipam', 'service', _('Application Services')),
            ),
        ),
    ),
)

VPN_MENU = Menu(
    label=_('VPN'),
    icon_class='mdi mdi-graph-outline',
    groups=(
        MenuGroup(
            label=_('Tunnels'),
            items=(
                get_model_item('vpn', 'tunnel', _('Tunnels')),
                get_model_item('vpn', 'tunnelgroup', _('Tunnel Groups')),
                get_model_item('vpn', 'tunneltermination', _('Tunnel Terminations')),
            ),
        ),
        MenuGroup(
            label=_('L2VPNs'),
            items=(
                get_model_item('vpn', 'l2vpn', _('L2VPNs')),
                get_model_item('vpn', 'l2vpntermination', _('L2VPN Terminations')),
            ),
        ),
        MenuGroup(
            label=_('Security'),
            items=(
                get_model_item('vpn', 'ikeproposal', _('IKE Proposals')),
                get_model_item('vpn', 'ikepolicy', _('IKE Policies')),
                get_model_item('vpn', 'ipsecproposal', _('IPSec Proposals')),
                get_model_item('vpn', 'ipsecpolicy', _('IPSec Policies')),
                get_model_item('vpn', 'ipsecprofile', _('IPSec Profiles')),
            ),
        ),
    ),
)

VIRTUALIZATION_MENU = Menu(
    label=_('Virtualization'),
    icon_class='mdi mdi-monitor',
    groups=(
        MenuGroup(
            label=_('Virtual Machines'),
            items=(
                get_model_item('virtualization', 'virtualmachine', _('Virtual Machines')),
                get_model_item('virtualization', 'vminterface', _('Interfaces')),
                get_model_item('virtualization', 'virtualdisk', _('Virtual Disks')),
                get_model_item('virtualization', 'virtualmachinetype', _('Virtual Machine Types')),
            ),
        ),
        MenuGroup(
            label=_('Clusters'),
            items=(
                get_model_item('virtualization', 'cluster', _('Clusters')),
                get_model_item('virtualization', 'clustertype', _('Cluster Types')),
                get_model_item('virtualization', 'clustergroup', _('Cluster Groups')),
            ),
        ),
    ),
)

CIRCUITS_MENU = Menu(
    label=_('Circuits'),
    icon_class='mdi mdi-transit-connection-variant',
    groups=(
        MenuGroup(
            label=_('Circuits'),
            items=(
                get_model_item('circuits', 'circuit', _('Circuits')),
                get_model_item('circuits', 'circuittype', _('Circuit Types')),
                get_model_item('circuits', 'circuittermination', _('Circuit Terminations')),
            ),
        ),
        MenuGroup(
            label=_('Virtual Circuits'),
            items=(
                get_model_item('circuits', 'virtualcircuit', _('Virtual Circuits')),
                get_model_item('circuits', 'virtualcircuittype', _('Virtual Circuit Types')),
                get_model_item('circuits', 'virtualcircuittermination', _('Virtual Circuit Terminations')),
            ),
        ),
        MenuGroup(
            label=_('Groups'),
            items=(
                get_model_item('circuits', 'circuitgroup', _('Circuit Groups')),
                get_model_item('circuits', 'circuitgroupassignment', _('Group Assignments')),
            ),
        ),
        MenuGroup(
            label=_('Providers'),
            items=(
                get_model_item('circuits', 'provider', _('Providers')),
                get_model_item('circuits', 'provideraccount', _('Provider Accounts')),
                get_model_item('circuits', 'providernetwork', _('Provider Networks')),
            ),
        ),
    ),
)

POWER_MENU = Menu(
    label=_('Power'),
    icon_class='mdi mdi-flash',
    groups=(
        MenuGroup(
            label=_('Power'),
            items=(
                get_model_item('dcim', 'powerfeed', _('Power Feeds')),
                get_model_item('dcim', 'powerpanel', _('Power Panels')),
            ),
        ),
    ),
)

COOLING_MENU = Menu(
    label=_('Cooling'),
    icon_class='mdi mdi-snowflake',
    groups=(
        MenuGroup(
            label=_('Cooling'),
            items=(
                get_model_item('dcim', 'coolingsource', _('Cooling Sources')),
                get_model_item('dcim', 'coolingfeed', _('Cooling Feeds')),
            ),
        ),
    ),
)

PROVISIONING_MENU = Menu(
    label=_('Provisioning'),
    icon_class='mdi mdi-file-document-multiple-outline',
    groups=(
        MenuGroup(
            label=_('Configurations'),
            items=(
                get_model_item('extras', 'configcontext', _('Config Contexts'), actions=['add']),
                get_model_item('extras', 'configcontextprofile', _('Config Context Profiles')),
                get_model_item('extras', 'configtemplate', _('Config Templates'), actions=['add']),
            ),
        ),
    ),
)

NDX_MENU = Menu(
    label=_('Data Exchange'),
    icon_class='mdi mdi-database-import',
    groups=(
        MenuGroup(
            label=_('Data Exchange'),
            items=get_ndx_menu_items(),
        ),
    ),
)


def get_customization_menu_groups():
    groups = [
        MenuGroup(
            label=_('Customization'),
            items=(
                get_model_item('extras', 'customfield', _('Custom Fields')),
                get_model_item('extras', 'customfieldchoiceset', _('Custom Field Choices')),
                get_model_item('extras', 'customlink', _('Custom Links')),
                get_model_item('extras', 'exporttemplate', _('Export Templates')),
                get_model_item('extras', 'savedfilter', _('Saved Filters')),
                get_model_item('extras', 'tableconfig', _('Table Configs'), actions=()),
                get_model_item('extras', 'tag', 'Tags'),
                get_model_item('extras', 'imageattachment', _('Image Attachments'), actions=()),
            ),
        ),
    ]
    if settings.SCRIPTS_ENABLED:
        groups.append(MenuGroup(
            label=_('Scripts'),
            items=(
                MenuItem(
                    link='extras:script_list',
                    link_text=_('Scripts'),
                    permissions=['extras.view_script'],
                    buttons=(
                        MenuItemButton(
                            link='extras:scriptmodule_add',
                            title='Add',
                            icon_class='mdi mdi-plus-thick',
                            permissions=['extras.add_scriptmodule', 'core.add_managedfile'],
                        ),
                    ),
                ),
            ),
        ))
    return tuple(groups)


CUSTOMIZATION_MENU = Menu(
    label=_('Customization'),
    icon_class='mdi mdi-toolbox-outline',
    groups=get_customization_menu_groups(),
)

OPERATIONS_MENU = Menu(
    label=_('Operations'),
    icon_class='mdi mdi-cogs',
    groups=(
        MenuGroup(
            label=_('Integrations'),
            items=(
                get_model_item('core', 'datasource', _('Data Sources')),
                get_model_item('extras', 'eventrule', _('Event Rules')),
                get_model_item('extras', 'webhook', _('Webhooks')),
            ),
        ),
        MenuGroup(
            label=_('Jobs'),
            items=(
                MenuItem(
                    link='core:job_list',
                    link_text=_('Jobs'),
                    permissions=['core.view_job'],
                ),
            ),
        ),
        MenuGroup(
            label=_('Logging'),
            items=(
                get_model_item('extras', 'notificationgroup', _('Notification Groups')),
                get_model_item('extras', 'journalentry', _('Journal Entries'), actions=['bulk_import']),
                get_model_item('core', 'objectchange', _('Change Log'), actions=[]),
            ),
        ),
    ),
)

ADMIN_MENU = Menu(
    label=_('Admin'),
    icon_class='mdi mdi-account-multiple',
    groups=(
        MenuGroup(
            label=_('Authentication'),
            items=(
                get_model_item('users', 'user', _('Users')),
                get_model_item('users', 'group', _('Groups')),
                get_model_item('users', 'token', _('API Tokens')),
                get_model_item('users', 'objectpermission', _('Permissions'), actions=['add']),
            ),
        ),
        MenuGroup(
            label=_('Ownership'),
            items=(
                get_model_item('users', 'ownergroup', _('Owner Groups')),
                get_model_item('users', 'owner', _('Owners')),
            ),
        ),
        MenuGroup(
            label=_('System'),
            items=(
                MenuItem(
                    link='core:system',
                    link_text=_('System'),
                    staff_only=True,
                ),
                MenuItem(
                    link='core:plugin_list',
                    link_text=_('Plugins'),
                    staff_only=True,
                ),
                MenuItem(
                    link='core:configrevision_list',
                    link_text=_('Configuration History'),
                    staff_only=True,
                    permissions=['core.view_configrevision'],
                ),
                MenuItem(
                    link='core:background_queue_list',
                    link_text=_('Background Tasks'),
                    staff_only=True,
                ),
            ),
        ),
    ),
)


@cache
def get_menus():
    """
    Dynamically build and return the list of navigation menus.
    This ensures plugin menus registered during app initialization are included.
    The result is cached since menus don't change without a Django restart.
    """
    menus = [
        ORGANIZATION_MENU,
        RACKS_MENU,
        DEVICES_MENU,
        CONNECTIONS_MENU,
        WIRELESS_MENU,
        IPAM_MENU,
        VPN_MENU,
        VIRTUALIZATION_MENU,
        CIRCUITS_MENU,
        POWER_MENU,
        COOLING_MENU,
        PROVISIONING_MENU,
        NDX_MENU,
        CUSTOMIZATION_MENU,
        OPERATIONS_MENU,
    ]

    # Add top-level plugin menus
    for menu in registry['plugins']['menus']:
        menus.append(menu)

    # Add the default "plugins" menu
    if registry['plugins']['menu_items']:
        # Build the default plugins menu
        groups = [
            MenuGroup(label=label, items=items)
            for label, items in registry['plugins']['menu_items'].items()
        ]
        plugins_menu = Menu(
            label=_("Plugins"),
            icon_class="mdi mdi-puzzle",
            groups=groups
        )
        menus.append(plugins_menu)

    # Add the admin menu last
    menus.append(ADMIN_MENU)

    return menus
