# NetBox v4.8

## v4.8.0-beta1 (2026-12-14)

!!! danger "Not for Production Use"
    This is a beta release of NetBox intended for testing and evaluation. **Do not use this software in production.** Also be aware that no upgrade path is provided to future releases.

!!! warning "Gunicorn No Longer Installed"
    Gunicorn is no longer installed with NetBox, and uWSGI (installed as the `pyuwsgi` package) is now the only officially supported application server. An existing Gunicorn deployment will fail to start after upgrading unless it is migrated to uWSGI, or `gunicorn` is added to `local_requirements.txt`. See [Migrate from Gunicorn to uWSGI](../installation/upgrading.md#migrate-from-gunicorn-to-uwsgi) for details.

!!! warning "Single Sign-On Changes"
    `social-auth-core` and `social-auth-app-django` have been upgraded to v7.4 and v8.3 respectively, each a major release. Leave any `ID_KEY`, `USE_UNIQUE_USER_ID`, and `IDENTIFIED_BY_PERMANENT_ID` settings unchanged until `migrate` has run, as the upgrade reads them to match existing SSO logins to their accounts. Deployments which employ single sign-on should also review the changes listed under Breaking Changes below, and test authentication against a non-production instance before upgrading.

!!! warning "Extended Upgrade Duration"
    The migrations which convert normalized dimension values to database-generated columns rewrite the cable, rack, rack type, device type, module type, circuit, and wireless link tables, holding an exclusive lock on each for the duration. The migration which adds address space classification to prefixes builds a new index on the prefix table, blocking writes to it until complete. Deployments with a large number of cables or prefixes should plan a maintenance window accordingly.

### Breaking Changes

#### Administrators

* Gunicorn has been removed from NetBox's dependencies in favor of uWSGI. The provided `contrib/netbox.service` file now starts uWSGI, and `contrib/uwsgi.ini` now listens using HTTP (`http-socket`) rather than the native uwsgi protocol. Deployments already running uWSGI should remove `pyuwsgi` from `local_requirements.txt`, as an older pin there would override NetBox's own.
* Single sign-on behavior has changed following the upgrade of `social-auth-core` to v7.4 to address several vulnerabilities in that package:
    * A custom `SOCIAL_AUTH_PIPELINE` should add `social_core.pipeline.social_auth.social_names` directly after `social_details`. Custom pipeline functions no longer receive a `request` argument, and specialized exceptions such as `AuthFailed` have been removed. Forms for custom `@partial` pipeline steps must now include a CSRF token.
    * SAML IdP-initiated login is now disabled by default. Set `SOCIAL_AUTH_SAML_ALLOW_IDP_INITIATED = True` to restore it.
    * Microsoft Entra ID now employs PKCE by default. Set `SOCIAL_AUTH_AZUREAD_OAUTH2_USE_PKCE = False` to disable it.
    * Google rejects accounts which do not have a verified email address.
    * Email and domain allowlists are stricter: The email address must be confirmed by the provider, and multi-tenant Azure backends require trusted tenant IDs (`EMAIL_TENANT_IDS`). The OpenShift backend no longer uses the login name as the email address, so an email-shaped login name no longer satisfies an allowlist.
    * The `docker`, `live`, `evernote-sandbox`, `pixelpin`, `behance`, `actionid`, `elixir`, and `life_science_eosc` backends have been removed upstream. A `REMOTE_AUTH_BACKEND` which names any of these must be changed before upgrading.
    * Any logins in progress during the upgrade must be restarted.
* The functionality of `netbox-ndx-plugin` is now included in NetBox, and the plugin is obsolete. Deployments using the plugin must upgrade it to v0.11.0 or later (and run its migrations) before upgrading NetBox, so that its data can be migrated, then remove it from `PLUGINS` and `local_requirements.txt`. See [Migrating from the NDX Plugin](../features/ndx.md#migrating-from-the-ndx-plugin) for details.
* Static configuration parameters are now validated by type and range at startup, and an invalid value raises an `ImproperlyConfigured` exception. (The legacy forms listed under Deprecations below are still accepted, with a warning.)
* HTML responses now include a `Permissions-Policy` header which denies access to the camera, microphone, geolocation, payment, USB, HID, serial, and Bluetooth browser features. A plugin which uses any of these must have it permitted via the [`PERMISSIONS_POLICY`](../configuration/security.md#permissions_policy) configuration parameter.

#### Users & API Clients

* The nested `asns` field is no longer included in the default REST API representation of sites and providers, nor in the data sent by event rules and webhooks for these objects. REST API clients must request it explicitly with `?include=asns`. (The field continues to be accepted on write.)
* Visibility of background jobs is now determined by each job's access class. Jobs created by background REST API requests are visible only to the requesting user, and script and data source synchronization jobs only to users who may view the associated script or data source. As a result, a user executing a custom script via the REST API now requires the `extras.view_script` permission in addition to `extras.run_script` to retrieve its result.
* The results of background REST API requests (`?background=true`) are now deleted 24 hours after the job completes. Clients must retrieve the result within this window.
* The user interface now supports Chrome and Edge 123, Firefox 128, Safari 17.5, or later, in line with the requirements of Tabler v1.8.

#### Plugin Authors & Developers

* NetBox now requires rq v3.0. Plugins which interact with the `rq` worker API directly may need to be updated to accommodate its breaking changes.
* `Job.enqueue()` and `JobRunner.enqueue()` now consume the `access`, `lifetime`, `parent`, `source`, `is_system`, and `job_data` keyword arguments, which are no longer passed to a job's `run()` method. Plugin job runners whose `run()` method accepts an argument with any of these names must rename it. (A warning is emitted for any `run()` method which accepts a reserved argument.) Additionally, a `JobRunner` subclass which declares its own `Meta` class must inherit from its parent's `Meta` (e.g. `class Meta(Parent.Meta)`) to retain the parent's `access`, `lifetime`, and `source` attributes.
* When `LOGIN_REQUIRED` is enabled, authentication is now enforced for all UI views by Django's `LoginRequiredMiddleware`, including plugin views which do not employ `ConditionalLoginRequiredMixin`. Plugin views intended for anonymous access must be decorated with Django's `login_not_required`. (REST API views are not affected.)
* The normalized `_abs_weight`, `_abs_max_weight`, `_abs_distance`, `_abs_length`, `_abs_diameter`, and `_abs_max_flow` fields are now computed by the database as generated columns. Any value assigned to these fields directly is ignored. Converted values may differ slightly from those previously stored, and a weight of zero now normalizes to zero rather than null.
* The deprecated `export_button` template tag has been removed. The export menu on object list views is now built from registered exporters.
* Building the user interface from source now requires Node.js 24 or later and npm, which replaces Yarn. The `yarn bundle` command has been replaced by `npm run build`.

### New Features

#### Restricted Template Rendering ([#23874](https://github.com/netbox-community/netbox/issues/23874))

A new [`TEMPLATE_RENDERING`](../configuration/system.md#template_rendering) configuration parameter selects how config templates, custom links, export templates, and webhooks are rendered, either globally or per feature. In `restricted` mode, templates no longer have access to live model instances or model classes. Instead, each object is represented by its REST API representation, limited to the objects the user may view, and additional objects can be fetched using a new `query()` function, which accepts the same filters as the REST API. Each of these four models also gains a `restricted` field, so that individual templates can opt into restricted rendering one at a time while the feature as a whole remains in `legacy` mode. The default mode remains `legacy` in this release.

#### Include Related Objects in REST API Responses ([#17971](https://github.com/netbox-community/netbox/issues/17971))

The REST API now supports an `include` query parameter which adds optional fields to a response. These are mostly lists of related child objects, such as a device's interfaces, a site's racks, or an interface's IP addresses. Each related object appears in its brief representation, limited to the objects the user may view. Both `include` and `omit` accept dotted paths to adjust the fields of nested objects: For example, `?include=interfaces.ip_addresses&omit=interfaces.device` returns each interface's IP addresses without repeating its parent device. Plugin serializers can declare their own optional fields using `Meta.optional_fields` and the new `RelatedObjectsField`.

#### MAC Address Blocks ([#18040](https://github.com/netbox-community/netbox/issues/18040))

A new MAC address block model tracks contiguous ranges of MAC addresses, such as IEEE-assigned OUIs or ranges set aside within them for a particular purpose. Each block is defined by its first address and a prefix length, and reports its utilization as the share of its addresses which exist in NetBox. MAC addresses belong to any block whose range contains them, with no explicit assignment required. New MAC addresses can be allocated from the first available address in a block via the UI or REST API, and a block can optionally enforce the uniqueness of the MAC addresses within it.

#### Prefix Address Space Classification ([#21609](https://github.com/netbox-community/netbox/issues/21609))

Prefixes now carry a read-only `classification` identifying the type of address space they occupy: public, private, shared, loopback, link-local, documentation, multicast, benchmarking, or special-purpose. It is derived automatically from the IANA special-purpose address registries, and is recalculated by the database whenever a prefix changes. Prefixes can be filtered by classification in the UI and in both the REST and GraphQL APIs.

#### L2VPN Terminations to IP Addresses ([#22462](https://github.com/netbox-community/netbox/issues/22462))

An L2VPN can now terminate to an IP address, in addition to an interface, VM interface, or VLAN. This enables the far end of a pseudowire to be modeled natively, with the pseudowire ID conveyed by the L2VPN's identifier. An IP address may terminate any number of L2VPNs, and its terminations are listed on the IP address view.

### Enhancements

* [#8323](https://github.com/netbox-community/netbox/issues/8323) - Display a drawing of the connector beside the selected type for power, console, front, and rear ports
* [#16392](https://github.com/netbox-community/netbox/issues/16392) - Allow the navigation sidebar to be collapsed to icons, expanding temporarily on hover or keyboard focus
* [#19515](https://github.com/netbox-community/netbox/issues/19515) - Enable the bulk assignment and removal of contacts via the bulk edit form
* [#20188](https://github.com/netbox-community/netbox/issues/20188) - Add a `replicate_components` option to skip the automatic creation of device type components when creating a device
* [#21098](https://github.com/netbox-community/netbox/issues/21098) - Add `lag_mode` and `lag_hash_policy` fields to LAG interfaces
* [#22260](https://github.com/netbox-community/netbox/issues/22260) - Add `front_image` and `rear_image` fields to module types
* [#22620](https://github.com/netbox-community/netbox/issues/22620) - Add read-only Web Mercator (EPSG:3857) `mercator_x` and `mercator_y` coordinates to sites and devices
* [#23156](https://github.com/netbox-community/netbox/issues/23156) - Add the current user to the export template rendering context as `user`
* [#23502](https://github.com/netbox-community/netbox/issues/23502) - Support sending `Content-Security-Policy` and `Permissions-Policy` response headers via the new [`SECURE_CSP`](../configuration/security.md#secure_csp), `SECURE_CSP_REPORT_ONLY`, and `PERMISSIONS_POLICY` configuration parameters
* [#23724](https://github.com/netbox-community/netbox/issues/23724) - Record the hash, message, author, and time of the commit last synchronized from a Git data source
* [#23725](https://github.com/netbox-community/netbox/issues/23725) - Record the parent job of jobs enqueued by another job
* [#23736](https://github.com/netbox-community/netbox/issues/23736) - Introduce job access classes (`requester`, `object`, and `shared`) to restrict who may view each background job
* [#23737](https://github.com/netbox-community/netbox/issues/23737) - Support per-job retention periods, with an hourly cleanup of expired jobs
* [#23739](https://github.com/netbox-community/netbox/issues/23739) - Add a restricted rendering mode for custom links
* [#23741](https://github.com/netbox-community/netbox/issues/23741) - Add a restricted rendering mode for export templates
* [#23798](https://github.com/netbox-community/netbox/issues/23798) - Record the source application and system classification of each job, and enable filtering jobs by both
* [#23829](https://github.com/netbox-community/netbox/issues/23829) - Introduce the [`DATA_SOURCE_FOLLOW_SYMLINKS`](../configuration/security.md#data_source_follow_symlinks) configuration parameter to control whether data source synchronization follows symbolic links to files
* [#23861](https://github.com/netbox-community/netbox/issues/23861) - Introduce the [`ALLOWED_DATA_BACKENDS`](../configuration/security.md#allowed_data_backends) configuration parameter to restrict which data source backends may be used
* [#23875](https://github.com/netbox-community/netbox/issues/23875) - Represent objects in restricted templates by their REST API representations, limited to those the user may view
* [#23876](https://github.com/netbox-community/netbox/issues/23876) - Add a `query()` function for fetching objects in restricted templates using REST API filters
* [#23877](https://github.com/netbox-community/netbox/issues/23877) - Add a restricted rendering mode for webhooks
* [#23878](https://github.com/netbox-community/netbox/issues/23878) - Add a restricted rendering mode for config templates
* [#23971](https://github.com/netbox-community/netbox/issues/23971) - Introduce the [`SCRIPTS_ENABLED`](../configuration/security.md#scripts_enabled) configuration parameter to disable custom scripts
* [#23973](https://github.com/netbox-community/netbox/issues/23973) - Introduce the [`DATA_SOURCE_LOCAL_PATHS`](../configuration/security.md#data_source_local_paths) configuration parameter to limit the local directories from which data sources may be synchronized

### Performance Improvements

* [#23572](https://github.com/netbox-community/netbox/issues/23572) - Evaluate only the filter parameters present in a request, rather than every filter defined on the filter set
* [#23872](https://github.com/netbox-community/netbox/issues/23872) - Omit the nested `asns` list from the default REST API representation of sites and providers

### Plugins

* [#22772](https://github.com/netbox-community/netbox/issues/22772) - Enable plugins to register custom result URLs for background jobs via `register_job_result_url()`
* [#23426](https://github.com/netbox-community/netbox/issues/23426) - Introduce `register_pk_allocator()` to enable plugins to supply the primary keys of new objects
* [#23472](https://github.com/netbox-community/netbox/issues/23472) - Enable plugins to register custom export formats for object list views via `register_exporter()`
* [#23723](https://github.com/netbox-community/netbox/issues/23723) - Add public `get_render_context()` and `render_config()` methods for rendering device and virtual machine configurations outside of a request
* [#23856](https://github.com/netbox-community/netbox/issues/23856) - Fall back to the generic object template when an object view has no model-specific template
* [#23907](https://github.com/netbox-community/netbox/issues/23907) - Introduce a `native_values` serializer context option to return IP values, dates, and times as native Python objects
* [#23957](https://github.com/netbox-community/netbox/issues/23957) - Enable passing initial job data to `enqueue()` via the `job_data` argument

### Deprecations

* [#23498](https://github.com/netbox-community/netbox/issues/23498) - The `finalize` Jinja environment parameter on export and config templates has been deprecated, and will be removed in NetBox v5.0.
* [#23539](https://github.com/netbox-community/netbox/issues/23539) - The `export_table()` and `export_yaml()` methods of `ObjectListView` have been deprecated in favor of registered exporters, and will be removed in NetBox v5.0.
* [#23547](https://github.com/netbox-community/netbox/issues/23547) - `register_data_backend()` and `get_data_backend_choices()` have moved from `netbox.utils` to `netbox.data_backends`, and `register_request_processor()` to `utilities.request`. Importing them from `netbox.utils` has been deprecated, and will be removed in NetBox v5.0.
* [#23566](https://github.com/netbox-community/netbox/issues/23566) - The `tablib` dependency has been deprecated, and will be removed in NetBox v5.0. Plugins which rely on it must declare it as a dependency of their own.
* [#23732](https://github.com/netbox-community/netbox/issues/23732) - Support for Python 3.12 and 3.13 has been deprecated, and will be removed in NetBox v5.0.
* [#23740](https://github.com/netbox-community/netbox/issues/23740) - Direct access to live objects in custom link templates has been deprecated in favor of restricted rendering.
* [#23742](https://github.com/netbox-community/netbox/issues/23742) - The `queryset` variable and model classes in export templates have been deprecated in favor of restricted rendering.
* [#23879](https://github.com/netbox-community/netbox/issues/23879) - Direct access to live objects and model classes in config templates has been deprecated in favor of restricted rendering.
* [#24000](https://github.com/netbox-community/netbox/issues/24000) - Support for PostgreSQL 15 has been deprecated, and will be removed in NetBox v5.0, which will require PostgreSQL 16 or later.
* [#24011](https://github.com/netbox-community/netbox/issues/24011) - Support for Redis versions older than 7.2 has been deprecated, and will be removed in NetBox v5.0, which will require Redis 7.2 or later.
* [#24013](https://github.com/netbox-community/netbox/issues/24013) - The `django-mptt` dependency has been deprecated, and will be removed in NetBox v5.0 along with the MPTT-backed `NestedGroupModel` and `NestedGroupObjectType` base classes and the `MPTTColumn` table column. Plugins should employ `NestedLtreeGroupModel`, `NestedLtreeGroupObjectType`, and `TreeColumn` instead. See the [plugin model documentation](../plugins/development/models.md#nestedgroupmodel) for steps to convert an existing model.
* The default value of the `TEMPLATE_RENDERING` configuration parameter will change from `legacy` to `restricted` in NetBox v5.0.
* The `ConditionalLoginRequiredMixin` and `TokenConditionalLoginRequiredMixin` view mixins have been deprecated, and will be removed in NetBox v5.0.
* The `utilities.export` module has been deprecated in favor of registered exporters, and will be removed in NetBox v5.0.
* Static configuration parameters set to `None` (where not permitted), an integer in place of a boolean, or a set in place of a list are now accepted with a warning, and will raise an error in NetBox v5.0.

### Other Changes

* [#23308](https://github.com/netbox-community/netbox/issues/23308) - Validate the type and range of static configuration parameters at startup
* [#23335](https://github.com/netbox-community/netbox/issues/23335) - Adopt Django's `LoginRequiredMiddleware` to enforce authentication for all UI views
* [#23337](https://github.com/netbox-community/netbox/issues/23337) - Compute normalized dimension values (weight, length, distance, diameter, and flow) as database-generated columns
* [#23434](https://github.com/netbox-community/netbox/issues/23434) - Migrate frontend tooling from Yarn to npm
* [#23438](https://github.com/netbox-community/netbox/issues/23438) - Upgrade to Inter 4, and serve the icon font in WOFF2 format only
* [#23439](https://github.com/netbox-community/netbox/issues/23439) - Upgrade GraphiQL to v5 and React to v19
* [#23442](https://github.com/netbox-community/netbox/issues/23442) - Replace `clipboard.js` and `query-string` with native browser APIs
* [#23613](https://github.com/netbox-community/netbox/issues/23613) - Adopt the Python package as the primary installation method
* [#23658](https://github.com/netbox-community/netbox/issues/23658) - Upgrade `rq` to v3.0
* [#23661](https://github.com/netbox-community/netbox/issues/23661) - Upgrade `social-auth-core` to v7.4 and `social-auth-app-django` to v8.3
* [#23680](https://github.com/netbox-community/netbox/issues/23680) - Incorporate the functionality of `netbox-ndx-plugin` into NetBox, migrating any existing plugin data automatically
* [#23955](https://github.com/netbox-community/netbox/issues/23955) - Upgrade Tabler to v1.8
* [#23958](https://github.com/netbox-community/netbox/issues/23958) - Remove official support for Gunicorn in favor of uWSGI

### REST API Changes

* New features:
    * The `include` query parameter adds optional fields, such as lists of related objects, to the representation of an object; both `include` and `omit` now accept dotted paths to modify nested objects
* New endpoints:
    * `GET/POST /api/dcim/mac-blocks/`
    * `GET/PUT/PATCH/DELETE /api/dcim/mac-blocks/<id>/`
    * `GET/POST /api/dcim/mac-blocks/<id>/available-mac-addresses/`
* `circuits.Circuit`
    * Added the optional `terminations` field
* `circuits.Provider`
    * The `asns` field is now optional, and must be requested with `?include=asns`
    * Added the optional `circuits` field
* `core.DataSource`
    * Added the read-only `revision`, `revision_message`, `revision_author`, and `revision_time` fields
* `core.Job`
    * Added the read-only `access`, `child_count`, `expires`, `is_system`, `lifetime`, `parent`, and `source` fields
    * The brief representation now includes the `id`, `display`, and `name` fields
* `dcim.Device`
    * Added the write-only `replicate_components` field
    * Added the read-only `mercator_x` and `mercator_y` fields
    * Added the optional `interfaces`, `console_ports`, `console_server_ports`, `power_ports`, `power_outlets`, `cooling_intakes`, `cooling_outflows`, `front_ports`, `rear_ports`, `device_bays`, `module_bays`, `modules`, `inventory_items`, `services`, and `virtual_device_contexts` fields
* `dcim.DeviceType` & `dcim.ModuleType`
    * Added optional fields for each type of component template
* `dcim.Interface`
    * Added the `lag_mode` and `lag_hash_policy` fields
    * Added the optional `ip_addresses`, `child_interfaces`, and `member_interfaces` fields
* `dcim.ModuleType`
    * Added the `front_image` and `rear_image` fields
* `dcim.Rack`
    * Added the optional `devices` and `reservations` fields
* `dcim.Site`
    * The `asns` field is now optional, and must be requested with `?include=asns`
    * Added the read-only `mercator_x` and `mercator_y` fields
    * Added the optional `locations`, `racks`, and `devices` fields
* `extras.ConfigTemplate`, `extras.CustomLink`, `extras.ExportTemplate`, & `extras.Webhook`
    * Added the `restricted` field
* `ipam.Prefix`
    * Added the read-only `classification` field
* `virtualization.Cluster`
    * Added the optional `devices` and `virtual_machines` fields
* `virtualization.VirtualMachine`
    * Added the optional `interfaces`, `virtual_disks`, and `services` fields
* `virtualization.VMInterface`
    * Added the optional `ip_addresses` field
* `vpn.L2VPNTermination`
    * IP addresses (`ipam.ipaddress`) are now supported as an assigned object type
* `vpn.Tunnel`
    * Added the optional `terminations` field

### GraphQL API Changes

* New query fields:
    * `mac_block` / `mac_block_list`
* The data source type and filter now expose the `revision`, `revision_message`, `revision_author`, and `revision_time` fields
* The interface type and filter now expose the `lag_mode` and `lag_hash_policy` fields, with corresponding `InterfaceLAGModeEnum` and `InterfaceLAGHashPolicyEnum` enums
* The IP address type and filter now expose `l2vpn_terminations`, and `L2VPNAssignmentType` now includes `IPAddressType`
* The module type type and filter now expose the `front_image` and `rear_image` fields
* The prefix type and filter now expose the `classification` field, with a corresponding `PrefixClassificationEnum`
* The site and device types now expose the `mercator_x` and `mercator_y` fields
* The config template, custom link, export template, and webhook filters now expose the `restricted` field
