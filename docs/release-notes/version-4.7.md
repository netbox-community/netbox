# NetBox v4.7

## v4.7.8 (2026-12-22)

### Enhancements

* [#23959](https://github.com/netbox-community/netbox/issues/23959) - Restyle the browsable REST API to match the NetBox UI and remove its dependency on the outdated Bootstrap and jQuery libraries bundled with Django REST Framework

### Performance Improvements

* [#23788](https://github.com/netbox-community/netbox/issues/23788) - Avoid lock contention among concurrent REST API writes and bulk imports by updating cached counters (e.g. a device's interface count) once at the end of each transaction

### Bug Fixes

* [#23406](https://github.com/netbox-community/netbox/issues/23406) - Restrict the counts displayed on the Images, Journal, Jobs, and Contacts tabs to objects the user has permission to view
* [#23491](https://github.com/netbox-community/netbox/issues/23491) - Display the cable path of each channel subinterface in the connection panel and cable trace of a channelized parent interface
* [#23636](https://github.com/netbox-community/netbox/issues/23636) - Restore a data source's overdue recurring synchronization when the data source is saved, if its scheduled background task has been lost (e.g. after a Redis reset)
* [#23831](https://github.com/netbox-community/netbox/issues/23831) - Enforce object permissions consistently for related objects in the GraphQL API, including generic relations, link peers, and connected endpoints
* [#23896](https://github.com/netbox-community/netbox/issues/23896) - Reject an inventory item template whose parent belongs to another device type
* [#23897](https://github.com/netbox-community/netbox/issues/23897) - Fix cursor-based pagination of ASN ranges in the REST API, where the `start` parameter was also applied as a filter
* [#23947](https://github.com/netbox-community/netbox/issues/23947) - Enable translation of the placeholder and accessible label of the search field in the top navigation bar
* [#23981](https://github.com/netbox-community/netbox/issues/23981) - Prevent background jobs from remaining in the running status indefinitely when their associated user has been deleted
* [#23997](https://github.com/netbox-community/netbox/issues/23997) - Preserve an existing background job when `enqueue_once()` fails to replace it (e.g. due to an invalid interval)
* [#24022](https://github.com/netbox-community/netbox/issues/24022) - Fix GraphQL query failure when requesting the manufacturer of an inventory item template which has none assigned
* [#24025](https://github.com/netbox-community/netbox/issues/24025) - Reject a new inventory item whose parent belongs to another device
* [#24037](https://github.com/netbox-community/netbox/issues/24037) - Replace a pending system job whose background task has failed or was dequeued without ever being started
* [#24043](https://github.com/netbox-community/netbox/issues/24043) - Prevent the deletion of an object within a branch from deleting its bookmarks and subscriptions in the main database

---

## v4.7.7 (2026-12-08)

!!! warning "Resolving Related Objects by Attribute Outside a Request"
    Related objects referenced by attributes (e.g. `{"site": {"slug": "dc1"}}` in a REST API serializer, or a `site.slug` column in a CSV import form) are now resolved with the view permissions of the requesting user. Custom scripts, plugins, and other code (e.g. management commands or `nbshell` sessions) which validate REST API serializers or CSV import forms outside a web request, including scripts run with commit disabled, must now supply the user: include a request in the serializer context, or pass `user=` to the import form. Otherwise, these references fail with a validation error. References by numeric ID are unaffected. See [#23943](https://github.com/netbox-community/netbox/issues/23943) and [#23944](https://github.com/netbox-community/netbox/issues/23944) for details.

### Enhancements

* [#23754](https://github.com/netbox-community/netbox/issues/23754) - Allow a request processor to abort a background job's request by raising `AbortRequest`, which fails the job with the exception's message

### Performance Improvements

* [#23289](https://github.com/netbox-community/netbox/issues/23289) - Avoid a query per installed child device when listing devices with the `parent_device` field in the REST API
* [#23293](https://github.com/netbox-community/netbox/issues/23293) - Reduce database queries when listing console ports, console server ports, power ports, power outlets, and power feeds in the REST API by prefetching their connected endpoints and link peers
* [#23573](https://github.com/netbox-community/netbox/issues/23573) - Load only the current page of child prefixes in an aggregate's prefixes tab and a prefix's child prefixes tab, rather than every child prefix on each request
* [#23681](https://github.com/netbox-community/netbox/issues/23681) - Avoid per-row device and cable queries when listing MAC addresses assigned to cabled interfaces in the REST API
* [#23870](https://github.com/netbox-community/netbox/issues/23870) - Reuse Redis connections for search cache updates, webhook dispatch, and job enqueueing, reducing the overhead of REST API writes

### Bug Fixes

* [#23237](https://github.com/netbox-community/netbox/issues/23237) - Link each object type in a custom field's related objects panel to its list view, filtered to the objects which have a value for the field
* [#23598](https://github.com/netbox-community/netbox/issues/23598) - Fix `KeyError` exception when a notification event rule is triggered by a job event (e.g. a completed script)
* [#23611](https://github.com/netbox-community/netbox/issues/23611) - Fix permission denied error when importing device types, module types, circuits, or virtual circuits without permission to add component templates or terminations which the import doesn't include
* [#23653](https://github.com/netbox-community/netbox/issues/23653) - Fix "Select a valid choice" error when updating tokens or journal entries via bulk import with a `user` or `created_by` column, without permission to view users
* [#23669](https://github.com/netbox-community/netbox/issues/23669) - Enforce device and virtual chassis permissions when creating or editing a virtual chassis or removing a member, and reject devices already assigned to another virtual chassis
* [#23738](https://github.com/netbox-community/netbox/issues/23738) - Fix exception when listing plugins in the REST API (`/api/plugins/`) for plugins installed by a dotted module path
* [#23743](https://github.com/netbox-community/netbox/issues/23743) - Fix `InventoryItem.DoesNotExist` exception when creating a device whose device type has nested inventory item templates
* [#23744](https://github.com/netbox-community/netbox/issues/23744) - Fix `FrontPort.DoesNotExist` exception when deleting a module or module bay for a module which has port mappings and its own module bay
* [#23748](https://github.com/netbox-community/netbox/issues/23748) - Reject an inventory item template whose component template belongs to another device type
* [#23765](https://github.com/netbox-community/netbox/issues/23765) - Stop reporting an `ObjectDoesNotExist` exception raised while saving an object via the REST API as a permission error (HTTP 403)
* [#23766](https://github.com/netbox-community/netbox/issues/23766) - Prevent a concurrently deleted object from being recreated when deleting an object clears foreign keys on related objects
* [#23778](https://github.com/netbox-community/netbox/issues/23778) - Enable translation of panel attribute labels generated from attribute names (e.g. "Total weight", "Parent device")
* [#23790](https://github.com/netbox-community/netbox/issues/23790) - Fix translation of core event type labels and of dashboard widget descriptions and default titles, which always rendered in English
* [#23791](https://github.com/netbox-community/netbox/issues/23791) - Record changes to objects which reference a deleted object (e.g. clearing a device's primary IP) in the change log before the deletion, so that the changes can be reverted in order
* [#23803](https://github.com/netbox-community/netbox/issues/23803) - Fix `UnicodeEncodeError` exception when a JSON form field contains unsupported Unicode characters, and report a validation error instead
* [#23807](https://github.com/netbox-community/netbox/issues/23807) - Prevent concurrently deleted devices and virtual machines from being recreated when updating a related object (e.g. clearing a primary IP address)
* [#23809](https://github.com/netbox-community/netbox/issues/23809) - Correct the pluralization of weight units in the total weight of racks and devices by displaying unit symbols (`kg`, `lb`)
* [#23817](https://github.com/netbox-community/netbox/issues/23817) - Prevent concurrent REST API requests from creating duplicate prefixes in a VRF which enforces unique space
* [#23818](https://github.com/netbox-community/netbox/issues/23818) - Fix REST API pagination returning duplicate objects or omitting objects when the default ordering is not unique (e.g. tenants, clusters, contacts)
* [#23827](https://github.com/netbox-community/netbox/issues/23827) - Strip Unicode line breaks in the `header_safe` filter, so that they can't split rendered webhook headers
* [#23828](https://github.com/netbox-community/netbox/issues/23828) - Require both the script module and managed file permissions to upload, edit, or delete a script module, in both the UI and the REST API
* [#23840](https://github.com/netbox-community/netbox/issues/23840) - Recover a pending system job (e.g. system housekeeping) whose RQ entry was lost, rather than leaving it pending indefinitely
* [#23844](https://github.com/netbox-community/netbox/issues/23844) - Prevent a background job deleted while running from being recreated when it completes
* [#23919](https://github.com/netbox-community/netbox/issues/23919) - Fix exception when saving an inventory item, inventory item template, MAC address, IP address, service, or notification group form whose selected object was deleted, and report a validation error instead
* [#23942](https://github.com/netbox-community/netbox/issues/23942) - Restrict the related objects matched by nested GraphQL filters to those the user is permitted to view
* [#23943](https://github.com/netbox-community/netbox/issues/23943) - Restrict every object reached when resolving a related object referenced by attributes in a REST API write to those the user is permitted to view
* [#23944](https://github.com/netbox-community/netbox/issues/23944) - Restrict the related objects referenced by attribute in bulk import column headers (e.g. `site.slug`) to those the user is permitted to view

---

## v4.7.6 (2026-11-24)

!!! note "Retracing Split Cable Paths"
    The fixes for [#21960](https://github.com/netbox-community/netbox/issues/21960) and [#23490](https://github.com/netbox-community/netbox/issues/23490) don't update cable paths which have already been recorded: these remain marked as split until one of their cables is saved again. To retrace them, run `manage.py trace_paths --force` after upgrading. On large installations, you can instead delete only the split paths in `nbshell` (`CablePath.objects.filter(is_split=True).delete()`), then run `manage.py trace_paths`.

### Enhancements

* [#23531](https://github.com/netbox-community/netbox/issues/23531) - Preserve the `color`, `length`, and `length_unit` values when cloning a cable or using "Create & Add Another"
* [#23656](https://github.com/netbox-community/netbox/issues/23656) - Add the `netbox.graphql.query` logger, which logs each GraphQL API operation (including the user, client IP, operation name, query, duration, and error count) at the INFO level
* [#23757](https://github.com/netbox-community/netbox/issues/23757) - Add an object ID field to the change log filter form, to find the changes recorded for a specific object (including deleted objects)

### Performance Improvements

* [#23349](https://github.com/netbox-community/netbox/issues/23349) - Batch the loading of related objects for the contact assignment, circuit group assignment, and port mapping table columns, rather than querying them for each row
* [#23721](https://github.com/netbox-community/netbox/issues/23721) - Avoid a slow query when filtering devices by whether they have interfaces (`interfaces`), which could time out on installations with many devices that have none

### Bug Fixes

* [#21960](https://github.com/netbox-community/netbox/issues/21960) - Fix cable tracing from a multi-position front port whose rear ports converge on the same remote endpoint, which was reported as a split path with no `connected_endpoints`
* [#23199](https://github.com/netbox-community/netbox/issues/23199) - Require permission to change a device (in addition to the virtual chassis) when adding it as a member of a virtual chassis
* [#23398](https://github.com/netbox-community/netbox/issues/23398) - Restrict the dependent objects listed when an object can't be deleted (in the UI and in REST API 409 responses) to those the user is permitted to view
* [#23471](https://github.com/netbox-community/netbox/issues/23471) - Avoid reporting a 404 error to Sentry for requests redirected to add a missing trailing slash
* [#23490](https://github.com/netbox-community/netbox/issues/23490) - Fix cable tracing through a partially connected profiled cable (e.g. a `1C4P:4C1P` breakout with fewer than four legs connected), which was reported as a split path with no endpoints
* [#23493](https://github.com/netbox-community/netbox/issues/23493) - Fix exception when creating a device whose device type has an inventory item template assigned to a component template named with `{vc_position}`
* [#23552](https://github.com/netbox-community/netbox/issues/23552) - Prevent database writes while `MAINTENANCE_MODE` is enabled, which previously permitted them on most paths
* [#23583](https://github.com/netbox-community/netbox/issues/23583) - Prevent the object delete view from redirecting to an external site via a protocol-relative `return_url` (e.g. `//example.com`)
* [#23603](https://github.com/netbox-community/netbox/issues/23603) - Prevent cleared multiple-selection fields (e.g. tags) from being restored when an edit form refreshes
* [#23608](https://github.com/netbox-community/netbox/issues/23608) - Fix the editing of tags and other objects whose color is a custom value rather than one of the predefined colors
* [#23617](https://github.com/netbox-community/netbox/issues/23617) - Record pre-change data in the change log for objects updated as a side effect of other changes, such as cables, wireless link interfaces, primary MAC addresses, synced templates, and child devices
* [#23632](https://github.com/netbox-community/netbox/issues/23632) - Fix `ValueError` exception when passing `null` to a substring or regex lookup filter (e.g. `name__ic=null`)
* [#23635](https://github.com/netbox-community/netbox/issues/23635) - Reject a custom field `related_object_filter` with nested values, which could be saved but raised an exception on list and edit views
* [#23637](https://github.com/netbox-community/netbox/issues/23637) - Support the `module_bay_types` field when importing module types
* [#23652](https://github.com/netbox-community/netbox/issues/23652) - Include event types registered by plugins in the event rule add, edit, bulk edit, and import forms
* [#23665](https://github.com/netbox-community/netbox/issues/23665) - Fix `AttributeError` exception when the login form is submitted without a `username` field
* [#23691](https://github.com/netbox-community/netbox/issues/23691) - Fix negated (`__n`) object type filters (e.g. `changed_object_type__n`) returning matching objects instead of excluding them, and remove the text lookups (e.g. `object_type__ic`), which had no effect, from many-to-many object type filters
* [#23696](https://github.com/netbox-community/netbox/issues/23696) - Rebuild the config context cache when running `netbox upgrade`
* [#23702](https://github.com/netbox-community/netbox/issues/23702) - Translate the "Owner" and "Owner group" form field labels, and other labels which always rendered in English
* [#23711](https://github.com/netbox-community/netbox/issues/23711) - Restore the action to add an IP address on the IP addresses panel of the interface view
* [#23746](https://github.com/netbox-community/netbox/issues/23746) - Prevent closed toast messages from reappearing when a table is paginated or otherwise refreshed
* [#23747](https://github.com/netbox-community/netbox/issues/23747) - Fix exception when creating a device whose device type has a child interface template named with `{vc_position}`
* [#23751](https://github.com/netbox-community/netbox/issues/23751) - Translate the Markdown hint shown under comments fields
* [#23752](https://github.com/netbox-community/netbox/issues/23752) - Translate the "Changelog message" field label on object edit forms
* [#23753](https://github.com/netbox-community/netbox/issues/23753) - Translate the "Created by" column header in journal entry tables
* [#23758](https://github.com/netbox-community/netbox/issues/23758) - Fix filtering device types by `front_image` and `rear_image` via GraphQL

---

## v4.7.5 (2026-11-10)

### Enhancements

* [#23470](https://github.com/netbox-community/netbox/issues/23470) - Add 3C8P, 3C12P, and 4C12P trunk cable profiles

### Performance Improvements

* [#23505](https://github.com/netbox-community/netbox/issues/23505) - Avoid redundant query conditions when filtering by a non-unique name or slug, such as MAC addresses by `interface` or device components by `device`
* [#23562](https://github.com/netbox-community/netbox/issues/23562) - Batch the loading of related objects read by export templates, rather than querying them for each object
* [#23563](https://github.com/netbox-community/netbox/issues/23563) - Batch the loading of related objects when rendering global search results
* [#23564](https://github.com/netbox-community/netbox/issues/23564) - Batch the loading of cable terminations and their parent objects when listing cables, cable terminations, ports, and power feeds via the REST API
* [#23565](https://github.com/netbox-community/netbox/issues/23565) - Batch the loading of deferred fields and related objects which the GraphQL query optimizer can't anticipate, such as those read when resolving `link_peers` and `connected_endpoints`

### Bug Fixes

* [#23185](https://github.com/netbox-community/netbox/issues/23185) - Prevent the deletion of a region or site group from also deleting the circuit terminations attached to its sites and locations
* [#23260](https://github.com/netbox-community/netbox/issues/23260) - Fix exception when applying migration `dcim.0245_consolidate_unique_constraints` on installations whose location, region, or site group unique constraints have auto-generated names
* [#23407](https://github.com/netbox-community/netbox/issues/23407) - Restrict the image attachments listed under an object's Images tab to those the user is permitted to view
* [#23446](https://github.com/netbox-community/netbox/issues/23446) - Prevent duplicate submissions of object add and edit forms (such as duplicate image attachments) by disabling the submit button after the first click
* [#23447](https://github.com/netbox-community/netbox/issues/23447) - Fix exception when ordering REST API results by an object count field (e.g. `count_ipaddresses`) which is omitted from the response by `brief` or `fields`
* [#23477](https://github.com/netbox-community/netbox/issues/23477) - Include the `asn_count` field in the REST API representation of ASN ranges
* [#23478](https://github.com/netbox-community/netbox/issues/23478) - Validate `{module}` placeholders in component labels and module bay templates when installing a module, rather than raising an exception or resolving them to an empty string
* [#23486](https://github.com/netbox-community/netbox/issues/23486) - Record pre-change data in the change log for virtual chassis members when creating, editing, or deleting a virtual chassis
* [#23510](https://github.com/netbox-community/netbox/issues/23510) - Prevent a queued background job from running after it has been deleted or marked as failed
* [#23511](https://github.com/netbox-community/netbox/issues/23511) - Display the correct file path on a script's Source tab, and identify the script file (rather than `<string>`) in error tracebacks
* [#23534](https://github.com/netbox-community/netbox/issues/23534) - Fix `IntegrityError` exception when completing a job whose owner already has a notification for it
* [#23535](https://github.com/netbox-community/netbox/issues/23535) - Prevent a duplicate recurring sync job from being created when a data source is saved as its scheduled sync finishes
* [#23542](https://github.com/netbox-community/netbox/issues/23542) - Fix `FileNotFoundError` exception when synchronizing a local data source whose subdirectory paths repeat the root path (e.g. `/scripts/scripts_old/`)
* [#23558](https://github.com/netbox-community/netbox/issues/23558) - Fix errors when editing an API token without permission to view users, or from the user's own API tokens view
* [#23559](https://github.com/netbox-community/netbox/issues/23559) - Fix the prefetching of related objects shown as display attributes in global search results
* [#23574](https://github.com/netbox-community/netbox/issues/23574) - Fix exception when passing `null` to several filters (e.g. `present_in_vrf_id`, `available_at_site`, and `interface_id`), and support filtering data sources by `sync_interval=null`
* [#23584](https://github.com/netbox-community/netbox/issues/23584) - Enforce SSO allowlist settings (e.g. `WHITELISTED_DOMAINS` and `WHITELISTED_EMAILS`) by adding `auth_allowed` to the default `SOCIAL_AUTH_PIPELINE`
* [#23585](https://github.com/netbox-community/netbox/issues/23585) - Enforce view permissions on parent and related objects when adding individual components or component templates, and when bulk adding prefixes, IP addresses, and VLANs
* [#23595](https://github.com/netbox-community/netbox/issues/23595) - Implement `update_dependent_objects()` for wireless links, circuit terminations, and channel subinterfaces, to rebuild cable paths after writes which bypass `save()`
* [#23596](https://github.com/netbox-community/netbox/issues/23596) - Record pre-change data in the change log for components adopted when installing a module
* [#23597](https://github.com/netbox-community/netbox/issues/23597) - Record change log entries and trigger event rules for port mappings created from device type and module type templates, or moved with a module to another device

---

## v4.7.4 (2026-10-27)

!!! warning "Image Thumbnails on Remote Storage"
    This release upgrades the sorl-thumbnail dependency to v13.4.0, which fixes how cached image thumbnails resolve their storage backend. If your `STORAGES` configuration defines `OPTIONS` for a `BACKEND` path which re-exports a class defined elsewhere (for example, `storages.backends.s3boto3.S3Boto3Storage`, which is an alias of `storages.backends.s3.S3Storage`), run `manage.py thumbnail clear` once after upgrading. This purges sorl-thumbnail's record of previously generated thumbnails, which may reference the storage backend without its configured options. No image files are deleted.

!!! warning "GraphQL Circuit Status Values"
    The GraphQL enum for circuit and virtual circuit status is now exposed correctly as `CircuitStatusEnum`, and its values carry the `STATUS_` prefix used by other status enums. Queries which filter on unprefixed values (e.g. `{exact: ACTIVE}`) must be updated to use the prefixed form (e.g. `{exact: STATUS_ACTIVE}`). See [#23469](https://github.com/netbox-community/netbox/issues/23469) for details.

### Enhancements

* [#23031](https://github.com/netbox-community/netbox/issues/23031) - Add 8C1P, 12C1P, and 24C1P trunk cable profiles
* [#23238](https://github.com/netbox-community/netbox/issues/23238) - Support the `__empty` lookup for boolean custom field filters
* [#23365](https://github.com/netbox-community/netbox/issues/23365) - Add a copy-to-clipboard button for site addresses
* [#23463](https://github.com/netbox-community/netbox/issues/23463) - Include the IDs of the associated change log records (`object_change_ids`) in event data and webhook payloads

### Performance Improvements

* [#23076](https://github.com/netbox-community/netbox/issues/23076) - Avoid reloading deferred columns for each object when resolving the `display` field via GraphQL
* [#23259](https://github.com/netbox-community/netbox/issues/23259) - Coalesce search cache updates rather than enqueuing a background job for each change
* [#23286](https://github.com/netbox-community/netbox/issues/23286) - Count the IP addresses and FHRP group assignments of device and VM interfaces in REST API responses without loading the related objects
* [#23355](https://github.com/netbox-community/netbox/issues/23355) - Prefetch the objects referenced by object custom fields when rendering REST API lists
* [#23371](https://github.com/netbox-community/netbox/issues/23371) - Avoid deep-copying cached config context data when serializing REST and GraphQL API responses

### Bug Fixes

* [#22359](https://github.com/netbox-community/netbox/issues/22359) - Apply the `query_params` of a custom script `ObjectVar` to its object selector
* [#22714](https://github.com/netbox-community/netbox/issues/22714) - Recover the schedules of system jobs (e.g. housekeeping) lost from the task queue, such as after restoring a database backup
* [#22883](https://github.com/netbox-community/netbox/issues/22883) - Retain existing terminations when editing a cable with multiple devices on one end, and identify the device of each termination
* [#23212](https://github.com/netbox-community/netbox/issues/23212) - Prevent the removal of a virtual chassis member whose interfaces form a LAG with another member
* [#23235](https://github.com/netbox-community/netbox/issues/23235) - Restrict the jobs listed under an object's or script's jobs tab to those the user is permitted to view
* [#23329](https://github.com/netbox-community/netbox/issues/23329) - Prevent a search within the object selector from reloading the parent form
* [#23364](https://github.com/netbox-community/netbox/issues/23364) - Restrict the most recent job reported by the scripts REST API endpoint to jobs the user is permitted to view
* [#23372](https://github.com/netbox-community/netbox/issues/23372) - Fix exception when listing bookmarks, journal entries, and other objects assigned to objects which have no REST API serializer
* [#23375](https://github.com/netbox-community/netbox/issues/23375) - Resolve the deprecated `finalize` environment parameter for export and config templates only from the template's saved record
* [#23422](https://github.com/netbox-community/netbox/issues/23422) - Fix exception when assigning a service or service template to an object custom field via the REST API
* [#23423](https://github.com/netbox-community/netbox/issues/23423) - Represent 64-bit integer fields (such as object IDs) as `BigInt` in the GraphQL API
* [#23424](https://github.com/netbox-community/netbox/issues/23424) - Declare object IDs as 64-bit integers in the OpenAPI schema
* [#23425](https://github.com/netbox-community/netbox/issues/23425) - Fix "integer out of range" error when tagging an object with an ID greater than 2,147,483,647
* [#23445](https://github.com/netbox-community/netbox/issues/23445) - Prevent concurrent REST API updates to an object from overwriting each other's changes
* [#23448](https://github.com/netbox-community/netbox/issues/23448) - Fix the GraphQL `config_context` field when selected within an inline or named fragment
* [#23464](https://github.com/netbox-community/netbox/issues/23464) - Apply data source synchronizations atomically, so that a failed sync leaves the previously synchronized files unchanged
* [#23467](https://github.com/netbox-community/netbox/issues/23467) - Enforce view permissions on parent devices and virtual machines when creating components in bulk
* [#23469](https://github.com/netbox-community/netbox/issues/23469) - Expose the GraphQL circuit status enum as `CircuitStatusEnum`, with values prefixed by `STATUS_` (consistent with other status enums)
* [#23473](https://github.com/netbox-community/netbox/issues/23473) - Enable filtering circuits, circuit terminations, virtual circuits, and virtual circuit terminations by provider network name
* [#23484](https://github.com/netbox-community/netbox/issues/23484) - Pre-populate the location when adding a non-racked device from a location's view

---

## v4.7.3 (2026-10-13)

### Enhancements

* [#23230](https://github.com/netbox-community/netbox/issues/23230) - Add a location filter to the power feeds list view

### Performance Improvements

* [#23288](https://github.com/netbox-community/netbox/issues/23288) - Skip the loading of config context data when the field is excluded from a REST API response
* [#23290](https://github.com/netbox-community/netbox/issues/23290) - Reuse nested serializer instances when rendering REST API list responses
* [#23291](https://github.com/netbox-community/netbox/issues/23291) - Avoid loading unused virtual machines when serializing clusters via the REST API
* [#23292](https://github.com/netbox-community/netbox/issues/23292) - Skip static prefetches for fields which have been excluded from a REST API response
* [#23311](https://github.com/netbox-community/netbox/issues/23311) - Defer building the GraphQL schema until it is needed, rather than during the initialization of every management command
* [#23350](https://github.com/netbox-community/netbox/issues/23350) - Extend automatic table prefetching to reverse many-to-many relations

### Bug Fixes

* [#22802](https://github.com/netbox-community/netbox/issues/22802) - Correct the OpenAPI request body schema for the available prefixes REST API endpoint
* [#23094](https://github.com/netbox-community/netbox/issues/23094) - Fix the detection of changes to a cable's terminations
* [#23099](https://github.com/netbox-community/netbox/issues/23099) - Persist the status change of cable paths deactivated during a partial cable save
* [#23121](https://github.com/netbox-community/netbox/issues/23121) - Remove stale cable paths when a cable's terminations are changed
* [#23134](https://github.com/netbox-community/netbox/issues/23134) - Record a change log entry when a circuit's termination pointer is updated
* [#23172](https://github.com/netbox-community/netbox/issues/23172) - Permit the selection of a numeric enum value for a module type profile attribute via the UI
* [#23198](https://github.com/netbox-community/netbox/issues/23198) - Restrict the rack elevation `highlight` parameter to prevent the disclosure of data the user is not permitted to view
* [#23227](https://github.com/netbox-community/netbox/issues/23227) - Display date & time custom field values in the user's local time zone within object tables
* [#23233](https://github.com/netbox-community/netbox/issues/23233) - Synchronizing a data source should not require the `add` permission
* [#23240](https://github.com/netbox-community/netbox/issues/23240) - Hide the bulk actions container on list views which have no bulk actions available
* [#23247](https://github.com/netbox-community/netbox/issues/23247) - Preserve request headers and query parameters for REST API bulk writes processed in the background
* [#23274](https://github.com/netbox-community/netbox/issues/23274) - Prevent the assignment of a primary or OOB IP address belonging to another device when creating a device
* [#23275](https://github.com/netbox-community/netbox/issues/23275) - Fix exception when setting a primary IP on a virtual device context with no assigned device
* [#23278](https://github.com/netbox-community/netbox/issues/23278) - Fix exception when creating a virtual machine with a primary IP address
* [#23280](https://github.com/netbox-community/netbox/issues/23280) - Fix exception when retrieving change log entries for port mappings via the REST API
* [#23281](https://github.com/netbox-community/netbox/issues/23281) - Ensure that modifying a new user's preferences does not alter the default preferences for other users
* [#23283](https://github.com/netbox-community/netbox/issues/23283) - Fix exception when logging in as a user with no preferences record
* [#23307](https://github.com/netbox-community/netbox/issues/23307) - Ensure that changing a cable's profile does not remove its connection from cable traces
* [#23310](https://github.com/netbox-community/netbox/issues/23310) - Fix exception when listing jobs or tagged objects assigned to objects which have no REST API serializer
* [#23321](https://github.com/netbox-community/netbox/issues/23321) - Fix `TypeError` exception when creating a device type with a front or rear image via the REST API
* [#23322](https://github.com/netbox-community/netbox/issues/23322) - Fix the `q` search filter for tunnel terminations
* [#23323](https://github.com/netbox-community/netbox/issues/23323) - Fix exception when specifying `installed_module` while creating a module bay via the REST API
* [#23324](https://github.com/netbox-community/netbox/issues/23324) - Include a circuit's group assignments in its REST API representation, and fix exception when specifying them on creation
* [#23325](https://github.com/netbox-community/netbox/issues/23325) - Fix `FieldError` exception when filtering circuits and virtual circuits by provider account
* [#23326](https://github.com/netbox-community/netbox/issues/23326) - Fix `FieldError` exception when filtering front & rear ports (and their templates) by `rear_port_id` or `front_port_id`
* [#23327](https://github.com/netbox-community/netbox/issues/23327) - Fix `FieldError` exception when searching circuit group assignments
* [#23328](https://github.com/netbox-community/netbox/issues/23328) - Return empty results or a 400 response, rather than raising an exception, when passing malformed values to certain filters
* [#23332](https://github.com/netbox-community/netbox/issues/23332) - Fix `AttributeError` exception when executing a bulk edit as a background job
* [#23340](https://github.com/netbox-community/netbox/issues/23340) - Fix exception when applying the `__empty` lookup to numeric and date/time filters
* [#23342](https://github.com/netbox-community/netbox/issues/23342) - Fix the display of circuit group assignments in the circuits list
* [#23345](https://github.com/netbox-community/netbox/issues/23345) - Validate the IDs passed to the installed module and data file filters against the correct models
* [#23367](https://github.com/netbox-community/netbox/issues/23367) - Fix the rollback of failed REST API bulk operations when writes are routed to a non-default database
* [#23369](https://github.com/netbox-community/netbox/issues/23369) - Add custom fields support to the circuit group assignment REST API serializer

---

## v4.7.2 (2026-09-29)

!!! warning "API Tokens Created by Background Bulk Requests"
    NetBox v4.7.0 and v4.7.1 recorded the plaintext of API tokens created via background bulk requests in the job results, where they were readable by any user permitted to view jobs. This release rejects such requests; any tokens created this way should be considered exposed and replaced. See [#23196](https://github.com/netbox-community/netbox/issues/23196) for details.

### Enhancements

* [#21879](https://github.com/netbox-community/netbox/issues/21879) - Introduce the `Cable.update_dependent_objects()` hook to rebuild cable paths and related attributes after writes which bypass `save()`
* [#22886](https://github.com/netbox-community/netbox/issues/22886) - Include VLANs assigned via VLAN groups scoped to a site (or its site group) among the site's related objects
* [#22949](https://github.com/netbox-community/netbox/issues/22949) - Focus and scroll to the first field with a validation error when a form fails validation
* [#23095](https://github.com/netbox-community/netbox/issues/23095) - Display the compatible module types for a module bay type in a dedicated, sortable, and paginated table

### Bug Fixes

* [#23122](https://github.com/netbox-community/netbox/issues/23122) - Prevent the failure to automatically sync one object from skipping the sync of subsequent objects
* [#23150](https://github.com/netbox-community/netbox/issues/23150) - Preserve the parent device type assignment when using "Create & Add Another" to add component templates
* [#23160](https://github.com/netbox-community/netbox/issues/23160) - Record a change log entry for each terminating object when a cable is deleted
* [#23181](https://github.com/netbox-community/netbox/issues/23181) - Restore the display of the cluster group in the virtual machine detail view
* [#23187](https://github.com/netbox-community/netbox/issues/23187) - Permit the assignment of a data file when creating an export template via the REST API
* [#23195](https://github.com/netbox-community/netbox/issues/23195) - Validate the `return_url` parameter used for the cancel button on the IP address assignment view
* [#23196](https://github.com/netbox-community/netbox/issues/23196) - Ensure plaintext API tokens are never recorded in background job results (see the warning above)
* [#23197](https://github.com/netbox-community/netbox/issues/23197) - Enforce object permission constraints on the REST API `sync` action for synced data models
* [#23203](https://github.com/netbox-community/netbox/issues/23203) - Fix the population of the related objects panel for owners

---

## v4.7.1 (2026-09-15)

!!! warning "Databases Restored From a v4.7.0 Dump"
    The triggers which cascade a hierarchical object's path to its descendants could not be recreated when restoring a `pg_dump` of a v4.7.0 database, so such a restore reported success while leaving the database without those triggers. Renaming or moving a region, site group, location, device role, platform, tenant group, contact group, wireless LAN group, module bay, inventory item, or inventory item template then did not update its descendants. Upgrading reinstalls the triggers so that all subsequent changes cascade correctly, but does **not** repair values which have already gone stale. See [Repairing Hierarchical Paths](../administration/repairing-hierarchical-paths.md) for how to detect and correct them, and for the steps plugins maintaining their own `ltree` models must take.

### Enhancements

* [#22999](https://github.com/netbox-community/netbox/issues/22999) - Add a default module type profile for transceivers
* [#23041](https://github.com/netbox-community/netbox/issues/23041) - Add InfiniBand 2X interface types for HDR and later generations (HDR100, NDR200, and XDR400)

### Bug Fixes

* [#22750](https://github.com/netbox-community/netbox/issues/22750) - Resolve object IDs to model instances and validate the submitted data when executing a custom script via the REST API
* [#23012](https://github.com/netbox-community/netbox/issues/23012) - Apply a field's collation to both sides of a case-insensitive comparison, so that names containing characters such as `ß` can be matched
* [#23096](https://github.com/netbox-community/netbox/issues/23096) - Persist a cable's normalized length when saving only its `length` or `length_unit` field
* [#23112](https://github.com/netbox-community/netbox/issues/23112) - Initiate SSO logins via script-driven navigation, so that they are not blocked by a restrictive `form-action` content security policy
* [#23117](https://github.com/netbox-community/netbox/issues/23117) - Fix the negation (`__n`) filter lookup for multiple selection custom fields
* [#23120](https://github.com/netbox-community/netbox/issues/23120) - Include tags in the REST API representation of a data source, and honor them on write
* [#23125](https://github.com/netbox-community/netbox/issues/23125) - Add the missing standard fields to the VLAN translation policy & rule REST API serializers
* [#23130](https://github.com/netbox-community/netbox/issues/23130) - Ensure that the cascade triggers for hierarchical models can be restored from a `pg_dump` (see the warning above)
* [#23154](https://github.com/netbox-community/netbox/issues/23154) - Correct the optional/required mismatch on the L2VPN `type` and rack type `form_factor` fields
* [#23166](https://github.com/netbox-community/netbox/issues/23166) - Apply a zero-valued minimum or maximum bound from a module type profile attribute to its form field
* [#23167](https://github.com/netbox-community/netbox/issues/23167) - Sanitize the JSON schema property descriptions used as form help text for module type profile attributes

---

## v4.7.0 (2026-09-02)

!!! warning "PostgreSQL 15 or Later Required"
    This release of NetBox drops support for PostgreSQL 14.

!!! warning "PostgreSQL ltree Extension Required"
    The PostgreSQL database must support the [ltree extension](https://www.postgresql.org/docs/current/ltree.html). This trusted module ships with PostgreSQL and does not require superuser permission to activate. NetBox will install it automatically during the upgrade if it is not already present. This requires the NetBox database user to hold the `CREATE` privilege on the database. Installations created using NetBox's standard PostgreSQL setup instructions already satisfy this requirement because the NetBox user owns the database. See [Verify Database Permissions](../installation/upgrading.md#verify-database-permissions) for details.

!!! warning "Redis 6.0 or Later Required"
    This release of NetBox drops support for Redis 5.x.

!!! warning "Extended Upgrade Duration"
    Two steps in this upgrade scale with the size of the database, and may take considerably longer than a typical NetBox upgrade.

    The migration which replaces `django-mptt` with `ltree` adds and alters columns on each hierarchical table before backfilling it in a single statement. The schema changes hold an `ACCESS EXCLUSIVE` lock, which blocks reads as well as writes for their duration; the backfill which follows locks every row it updates, blocking concurrent writes to those rows until it commits. On a large deployment this can last several minutes.

    The upgrade script then runs the `rebuild_config_context_cache` management command, which issues one `UPDATE` per device and virtual machine.

    Plan a maintenance window accordingly, and note that these migrations are not reversible in practice: Reversing them restores the MPTT columns but does not repopulate them.

### Breaking Changes

* PostgreSQL 14 is no longer supported. NetBox now requires PostgreSQL 15 or later: The upgrade script will abort when connected to an earlier release. (NetBox v4.6 reported this as a warning.)
* Redis 5.x is no longer supported. NetBox now requires Redis 6.0 or later.
* Selection and multiple selection custom field values are now returned as objects specifying both the raw value and its human-friendly label (e.g. `{"value": "datacenter", "label": "Data Center"}`) in both the REST and GraphQL APIs. These fields continue to accept the raw value on write.
* The `protocol` and `ports` fields on the `ipam.Service` and `ipam.ServiceTemplate` models have been replaced by a unified `port_mappings` field, which supports multiple protocols per service. The legacy fields are retained (as deprecated) in the REST and GraphQL APIs, but at the ORM level they are now read-only properties derived from `port_mappings`: Passing `protocol` or `ports` to the model raises a `TypeError`, and assigning to `service.ports` raises an `AttributeError`. This restriction applies only at the ORM level: The REST API continues to accept the legacy pair on write, translating it into `port_mappings`.
* Because `protocol` is now filtered against the `port_mappings` array rather than a dedicated model field, the character-based REST filter lookups previously generated for it (`protocol__ic`, `protocol__isw`, `protocol__empty`, etc.) are no longer available. The `port__empty` lookup has been removed as well.
* The GraphQL filters for `ipam.Service` and `ipam.ServiceTemplate` have changed shape: The nested `ports` integer lookup has been replaced by the flat `port`, `port__gt`, `port__gte`, `port__lt`, and `port__lte` parameters (each accepting a list of values), alongside the new `port_mappings` parameter. Additionally, the members of `ServiceProtocolEnum` have been renamed to drop a spurious `ROLE_` prefix (e.g. `ROLE_TCP` is now `TCP`).
* Config context data is now pre-rendered and cached for each device and virtual machine, and is always included in their REST API representations. The `DeviceWithConfigContextSerializer` and `VirtualMachineWithConfigContextSerializer` classes have been removed (merged into the base serializers), and the `?exclude=config_context` query parameter is now silently ignored.
* Failed bulk create and update operations via the REST API now return a structured response of the form `{"detail": ..., "errors": [{"index": N, "errors": {...}}]}`, correlating each error with the index of the offending object in the submitted list. (Bulk operations remain all-or-none.)
* API token plaintexts can no longer be specified by the client when creating a token via the REST API. The `token` field is now read-only, and any value supplied is ignored. (This restriction was already in effect in the web UI.)
* Executing a custom script via the REST API now requires that the calling token have its write ability enabled.
* The `username` argument has been removed from `extras.webhooks.send_webhook()` (the value remains available to webhook templates as `request.user`). Any webhook jobs still enqueued when the workers are restarted will fail with a `TypeError`, so the background queues should be allowed to drain before upgrading.
* Updates to the global search cache are now deferred to a background task. As a result, a newly created or modified object may not appear in search results for a brief period. (When no background worker is running, the index is updated synchronously as before.)
* Hierarchical models are now backed by a PostgreSQL `ltree` column rather than django-mptt. This covers the nested group models (Region, SiteGroup, Location, DeviceRole, Platform, TenantGroup, ContactGroup, WirelessLANGroup, etc.) as well as ModuleBay, InventoryItem, and InventoryItemTemplate. The `lft`, `rght`, `tree_id`, and `level` columns have been dropped from every migrated model: `level` remains available as a Python property, but can no longer be used in a queryset filter or `order_by()` clause. NetBox's `ltree` implementation deliberately covers only the subset of MPTT's API which NetBox itself uses (`get_ancestors()`, `get_descendants()`, `get_children()`, and `add_related_count()`); methods such as `get_root()`, `get_family()`, `is_leaf_node()`, `move_to()`, and `insert_at()` are no longer available. The MPTT-backed `NestedGroupModel` base class is retained for backward compatibility with plugins, but is deprecated: New code should use `NestedLtreeGroupModel` instead.
* django-tables2 has been upgraded to v3.0, which renames its `querystring` template tag to `querystring_replace` and removes the `RelatedLinkColumn` class.
* `social-auth-app-django` and `social-auth-core` have been upgraded to v6.0 and v5.1 respectively, each a major release. Deployments which employ single sign-on should test authentication against a non-production instance before upgrading. The login endpoint (`/oauth/login/<backend>/`) is now POST-only, so IdP-initiated login requests (which arrive as `GET`) return HTTP 405 Method Not Allowed. IdP-initiated login is supported via the upstream launch bridge, which requires NetBox v4.7.3 or later. See the [authentication documentation](../administration/authentication/overview.md#idp-initiated-login) for details.
* The `request` object passed to custom link templates is now a sanitized subset of the current request. Only the `id`, `path`, `path_info`, `method`, `GET`, and `user` attributes are available; cookies, headers, and session state are no longer accessible.
* URL custom field values are now validated against the [`ALLOWED_URL_SCHEMES`](../configuration/security.md#allowed_url_schemes) configuration parameter. A value entered without a scheme is assumed to use `https` and stored as an absolute URL.
* Webhooks now support a configurable timeout. If you have lowered `RQ_DEFAULT_TIMEOUT` to 60 seconds or less, you must also set [`WEBHOOK_DEFAULT_TIMEOUT`](../configuration/miscellaneous.md#webhook_default_timeout) to a lower value; NetBox will refuse to start otherwise.
* Specifying an email server under the [`EMAIL`](../configuration/system.md#email) configuration parameter is now mandatory in order to send mail: A deployment which does not define `EMAIL['SERVER']` will raise an `InvalidMailer` exception when attempting to send, rather than failing at the SMTP connection.
* NetBox now populates Django's `MAILERS` setting rather than the individual `EMAIL_*` settings which it supersedes. `EMAIL_HOST`, `EMAIL_PORT`, `EMAIL_HOST_USER`, `EMAIL_HOST_PASSWORD`, `EMAIL_USE_SSL`, `EMAIL_USE_TLS`, `EMAIL_TIMEOUT`, `EMAIL_SSL_CERTFILE`, and `EMAIL_SSL_KEYFILE` are no longer defined, and `EMAIL_BACKEND` is no longer consulted. Plugin code which reads any of these, or which calls `django.core.mail.get_connection()` with an explicit backend (now raising a `RuntimeError`), must be updated. The `EMAIL` configuration parameter itself is unchanged.
* The upgrade script now runs the `rebuild_config_context_cache` management command to populate the new config context cache. This issues one `UPDATE` per device and virtual machine, and may extend the duration of the upgrade considerably for deployments with a large number of either. The command skips objects whose cache is already populated, so it is safe to interrupt and re-run; it may also be deferred until after NetBox is back online, as any object whose cache is empty falls back to rendering its config context on demand.
* Creating a custom field which has a default value, and deleting a custom field, are now deferred to a background job where the field's assigned object types hold more than [`BULK_UPDATE_CHUNK_SIZE`](../configuration/system.md#bulk_update_chunk_size) objects in total.
* The obsolete `populate_custom_field_defaults()` method has been removed from `CustomFieldsMixin`.
* `CustomField.objects.get_for_model()` and the `custom_fields` property of `CustomFieldsMixin` now return a list rather than a queryset, and `get_for_model()` returns only those fields which are active: Any whose stored data is being updated by a background job is omitted (see [field status](../customization/custom-fields.md#field-status)) unless selected via its `statuses` argument.
* Removal of deprecated behavior
    * The `housekeeping` management command has been removed. (Its constituent tasks are performed by the individual management commands introduced in NetBox v4.6.)
    * NetBox's custom `querystring` template tag has been removed in favor of Django's built-in tag of the same name. The two are not interchangeable: Django's tag reads the current request from the template context, so the `request` argument must be dropped (`{% querystring request page=1 %}` becomes `{% querystring page=1 %}`; passing `request` raises a `TemplateSyntaxError`). It also returns a bare `?` where NetBox's tag returned an empty string.
    * The legacy Sentry configuration parameters `SENTRY_DSN`, `SENTRY_SAMPLE_RATE`, `SENTRY_SEND_DEFAULT_PII`, and `SENTRY_TRACES_SAMPLE_RATE` have been removed. Use `SENTRY_CONFIG` instead.
    * The obsolete `DEFAULT_ACTION_PERMISSIONS` constant has been removed.
    * Support for legacy view action mappings has been dropped, and the `LEGACY_ACTIONS` constant has been removed.
    * Registered models are no longer populated under `registry['models']`. (Use `ObjectType.objects.public()` instead.) The `registry['denormalized_fields']` store has been removed as well.
    * The backward compatibility shims for `OptionalLimitOffsetPagination` (now `NetBoxPagination`), `ExpandableIPAddressField` (now `ExpandableIPNetworkField`), and `expand_ipaddress_pattern()` (now `expand_ipnetwork_pattern()`) have been removed.
    * The `request_id` and `username` keys have been removed from the context available to outgoing webhooks. Use `request.id` and `request.user` instead.
    * The automatic reverse relationship created by `OwnerMixin` (e.g. `site_set`) has been removed.

### New Features

#### Cooling Infrastructure Modeling ([#22447](https://github.com/netbox-community/netbox/issues/22447))

NetBox has long modeled power distribution end to end, but had no equivalent for cooling. This release introduces a cooling data model which deliberately mirrors the power model, so that the concepts and workflows feel familiar.

Two new top-level models parallel PowerPanel and PowerFeed: **CoolingSource** represents facility-level cooling plant (a chiller, cooling tower, dry cooler, or facility water system) scoped to a site or location, and **CoolingFeed** represents a coolant loop delivered from a source to a rack. Two new device components parallel PowerPort and PowerOutlet: **CoolingIntake** represents a coolant intake on a device (e.g. a server cold-plate connection or a CDU's facility water inlet), and **CoolingOutflow** represents a coolant outlet on a CDU or manifold which supplies downstream equipment. Each intake may reference the upstream outflow which serves it, and both components have corresponding device type templates. CDUs and manifolds are modeled as ordinary devices carrying these components.

Lightweight descriptive attributes have also been added for users who want to record cooling characteristics without modeling the full plumbing: a `cooling_method` field (air, liquid, hybrid, or immersion) on the Device, DeviceType, and ModuleType models, and `cooling_capability` (air-only, hybrid, or liquid-only) and `cooling_capacity` fields on the Rack and RackType models.

#### Channelized Subinterfaces ([#20972](https://github.com/netbox-community/netbox/issues/20972))

Channelized (breakout) interfaces can now be modeled natively. A new `channels` field on the Interface model indicates the number of physical channels into which an interface is divided, and each channel is represented by a subinterface of the new generic `channel` type, bound to its parent via the new `channel_id` field. A single cable terminates to the channelized parent interface, and NetBox traces a distinct cable path for each channel subinterface. Both fields are available on interface templates as well.

#### Multi-Protocol Application Services ([#20285](https://github.com/netbox-community/netbox/issues/20285))

Application services and service templates can now expose the same port on multiple protocols — for example, DNS listening on both `tcp/53` and `udp/53`. The single-protocol `protocol` and `ports` fields have been replaced by a unified `port_mappings` field, represented in the APIs as a flat list of `protocol/port` strings (e.g. `["tcp/80", "udp/53"]`). New `port_mappings`, `protocol`, and `port` filters are available in the UI and in both APIs, with the latter two correlated so that they must be satisfied by a single mapping.

#### Module Bay Types ([#19731](https://github.com/netbox-community/netbox/issues/19731))

A new ModuleBayType model has been introduced to convey which kinds of modules a module bay is able to accommodate (e.g. an SFP28 cage or a PCIe x16 slot). Bay types can be assigned to module bays, module bay templates, and module types; where both a bay and a module type declare bay types, NetBox validates that the two sets share at least one type in common before permitting installation. Bay types assigned to a module bay template propagate automatically to each instantiated module bay.

#### Relocating Installed Modules ([#15289](https://github.com/netbox-community/netbox/issues/15289))

An installed module can now be moved to a different module bay, including a bay on a different device, rather than having to be deleted and recreated. A move relocates the module's entire subtree — its components, its own module bays, and any child modules installed within them — and re-resolves any component names, labels, and positions derived from the module type's templates for the destination bay. Cross-device moves are permitted only where the moved components carry no active topology or device-scoped configuration.

#### Background Processing for REST API Requests ([#21992](https://github.com/netbox-community/netbox/issues/21992))

Bulk write operations via the REST API can now be processed as a background job rather than synchronously, avoiding proxy and gateway timeouts on large batches. Appending `?background=true` to a bulk write request enqueues a job and immediately returns an `HTTP 202 Accepted` response containing the job's ID and URL; the job's `data` field records the response the synchronous request would have returned. Note that validation is deferred to the worker, so a `202` response indicates only that the request was accepted, and the job's final status must be inspected to confirm the outcome.

#### Per-Object Errors for Bulk Operations ([#20054](https://github.com/netbox-community/netbox/issues/20054))

When a bulk create or update via the REST API fails validation, the response now identifies each offending object by its index within the submitted list, along with its specific field errors, rather than reporting only the first failure. This enables clients to correct and resubmit only the objects which actually failed.

#### Pre-Rendered Config Context Data ([#21025](https://github.com/netbox-community/netbox/issues/21025))

Rather than compiling config context data on demand from the full set of applicable ConfigContext instances, NetBox now pre-renders each device's and virtual machine's merged context data and caches it on the object itself. The cache is invalidated automatically whenever an upstream change is detected — a config context being created, modified, or deleted, or a change to an attribute which determines which contexts apply — and repopulated by a non-blocking background job. During the brief window between invalidation and re-render, reads fall back to the original on-demand rendering path, so the data returned is always correct rather than stale.

#### Snapshot-Aware Event Rule Conditions ([#18159](https://github.com/netbox-community/netbox/issues/18159))

Event rule conditions can now inspect the pre-change and post-change snapshots captured at the time of an event, rather than only the object's current data. New `changed` and `unchanged` operators compare an attribute's value across the two snapshots, and the `snapshots.prechange.<attr>` and `snapshots.postchange.<attr>` dot-path syntax exposes either snapshot to any standard operator. This makes it possible to express the long-requested "fire only when status changes _to_ active" rule, avoiding webhooks and scripts triggered by unrelated updates. A new `regex` operator has been added as well, and conditions which reference an attribute that cannot be resolved now fail closed and log an error rather than silently disabling the rule.

### Enhancements

* [#15165](https://github.com/netbox-community/netbox/issues/15165) - Re-render only the affected fieldset, rather than the entire form, when an HTMX-driven selection changes
* [#18645](https://github.com/netbox-community/netbox/issues/18645) - Support the bulk import of cables having multiple terminations per side
* [#18821](https://github.com/netbox-community/netbox/issues/18821) - Set or update an interface's primary MAC address in a single operation via the `mac_address` field
* [#20897](https://github.com/netbox-community/netbox/issues/20897) - Include the label alongside the value for selection custom fields in the REST & GraphQL APIs
* [#21367](https://github.com/netbox-community/netbox/issues/21367) - Add a read-only `is_primary` field to the MAC address REST API representation
* [#21712](https://github.com/netbox-community/netbox/issues/21712) - Support description annotations for static choice fields, and permit choices to be declared as dictionaries in `FIELD_CHOICES`
* [#22205](https://github.com/netbox-community/netbox/issues/22205) - Add an `end_of_life` date field to device types and module types to aid in hardware lifecycle planning
* [#22231](https://github.com/netbox-community/netbox/issues/22231) - Introduce a `nulls_first` parameter to control the placement of empty values when ordering by a custom field
* [#22409](https://github.com/netbox-community/netbox/issues/22409) - Disallow client-specified API token plaintexts via the REST API
* [#22411](https://github.com/netbox-community/netbox/issues/22411) - Enforce token write ability when executing a custom script via the REST API
* [#22441](https://github.com/netbox-community/netbox/issues/22441) - Record and display the execution time of each background job
* [#22446](https://github.com/netbox-community/netbox/issues/22446) - Introduce breadcrumbs support for declarative layouts
* [#22486](https://github.com/netbox-community/netbox/issues/22486) - Support a configurable timeout for webhooks, with a new `WEBHOOK_DEFAULT_TIMEOUT` configuration parameter
* [#22563](https://github.com/netbox-community/netbox/issues/22563) - Preserve the scroll position of the sidebar navigation when moving between pages
* [#22595](https://github.com/netbox-community/netbox/issues/22595) - Introduce the [`BULK_UPDATE_CHUNK_SIZE`](../configuration/system.md#bulk_update_chunk_size) configuration parameter to bound the number of rows affected by a single bulk `UPDATE` statement
* [#22604](https://github.com/netbox-community/netbox/issues/22604) - Document the experimental Python package installation and upgrade workflow
* [#22607](https://github.com/netbox-community/netbox/issues/22607) - Sanitize the HTTP request passed to the template context when rendering custom links
* [#22640](https://github.com/netbox-community/netbox/issues/22640) - Enforce `ALLOWED_URL_SCHEMES` when validating URL custom field values
* [#22757](https://github.com/netbox-community/netbox/issues/22757) - Support arbitrary help text on inline form fields
* [#22786](https://github.com/netbox-community/netbox/issues/22786) - Publish NetBox releases to the production Python Package Index (PyPI)
* [#22851](https://github.com/netbox-community/netbox/issues/22851) - Unpin `social-auth-core` to permit the installation of newer PyJWT versions
* [#23010](https://github.com/netbox-community/netbox/issues/23010) - Defer the provisioning of default and purging of stale custom field data to a background job

### Performance Improvements

* [#21326](https://github.com/netbox-community/netbox/issues/21326) - Defer updates to the global search cache to a background job, so that they no longer delay the response
* [#21355](https://github.com/netbox-community/netbox/issues/21355) - Maintain denormalized field data using PostgreSQL triggers rather than Python signal handlers
* [#21418](https://github.com/netbox-community/netbox/issues/21418) - Replace django-mptt with a PostgreSQL `ltree` implementation for hierarchical models

### Plugins

* [#19821](https://github.com/netbox-community/netbox/issues/19821) - Introduce `GenericObjectChoiceField` and `GenericObjectFormMixin` to represent a generic foreign key relation as a single form field
* [#22351](https://github.com/netbox-community/netbox/issues/22351) - Enable plugins to register custom Jinja filters and to inject context variables for config template rendering
* [#22592](https://github.com/netbox-community/netbox/issues/22592) - Enable plugins to add fields and filters to NetBox's existing core GraphQL types
* [#22770](https://github.com/netbox-community/netbox/issues/22770) - Enable plugins to register custom Event Rule action types by subclassing `EventRuleAction`

### Deprecations

* [#22288](https://github.com/netbox-community/netbox/issues/22288) - The `JINJA2_FILTERS` configuration parameter has been renamed to `JINJA_FILTERS`. The old name remains supported, but will be removed in NetBox v5.0.
* [#22593](https://github.com/netbox-community/netbox/issues/22593) - The `form_factor`, `width`, `outer_width`, `outer_height`, `outer_depth`, and `outer_unit` fields on the Rack model have been deprecated, and will be removed in NetBox v5.0. These values will instead be inferred from the rack's assigned rack type, which will become a mandatory assignment.
* [#22935](https://github.com/netbox-community/netbox/issues/22935) - The custom scripts functionality in core NetBox has been deprecated in favor of a dedicated plugin, and will be removed in NetBox v5.0.
* The `protocol` and `ports` fields on application services and service templates have been deprecated in favor of `port_mappings`, and will be removed from the REST & GraphQL APIs in NetBox v5.0.
* The MPTT-backed `NestedGroupModel` base class has been deprecated in favor of `NestedLtreeGroupModel`, and will be removed in a future release.

### Other Changes

* [#19091](https://github.com/netbox-community/netbox/issues/19091) - Remove NetBox's custom `querystring` template tag in favor of Django's built-in tag
* [#20546](https://github.com/netbox-community/netbox/issues/20546) - Raise the minimum required PostgreSQL version from 14 to 15
* [#20547](https://github.com/netbox-community/netbox/issues/20547) - Consolidate paired uniqueness constraints on nullable fields into single constraints using PostgreSQL's `NULLS NOT DISTINCT`
* [#21565](https://github.com/netbox-community/netbox/issues/21565) - Remove the obsolete `housekeeping` management command
* [#21883](https://github.com/netbox-community/netbox/issues/21883) - Drop support for the deprecated Sentry configuration parameters
* [#21886](https://github.com/netbox-community/netbox/issues/21886) - Remove the obsolete `DEFAULT_ACTION_PERMISSIONS` constant
* [#21888](https://github.com/netbox-community/netbox/issues/21888) - Remove support for legacy view actions
* [#21891](https://github.com/netbox-community/netbox/issues/21891) - Remove the `models` key from the application registry
* [#21902](https://github.com/netbox-community/netbox/issues/21902) - Upgrade django-tables2 to v3.0
* [#22052](https://github.com/netbox-community/netbox/issues/22052) - Remove the backward compatibility shim for `OptionalLimitOffsetPagination`
* [#22053](https://github.com/netbox-community/netbox/issues/22053) - Remove the backward compatibility shim for `ExpandableIPAddressField`
* [#22054](https://github.com/netbox-community/netbox/issues/22054) - Remove the backward compatibility shim for `expand_ipaddress_pattern()`
* [#22161](https://github.com/netbox-community/netbox/issues/22161) - Rename the filterset test mixin base classes to use a `*TestMixin` suffix
* [#22300](https://github.com/netbox-community/netbox/issues/22300) - Drop the automatic reverse relationship defined by `OwnerMixin`
* [#22393](https://github.com/netbox-community/netbox/issues/22393) - Drop support for Redis 5.x
* [#22438](https://github.com/netbox-community/netbox/issues/22438) - Omit the "2" suffix from the new Jinja plugin resources (`jinja_filters`, `get_jinja_context()`, `register_jinja_filters()`) for consistency with `JINJA_FILTERS`
* [#22485](https://github.com/netbox-community/netbox/issues/22485) - Move the search subsystem's signal wiring into `AppConfig.ready()` and break its import cycle
* [#22571](https://github.com/netbox-community/netbox/issues/22571) - Migrate from django-pglocks to django-pgware
* [#22615](https://github.com/netbox-community/netbox/issues/22615) - Remove the legacy `request_id` and `username` keys from the webhook context
* [#22942](https://github.com/netbox-community/netbox/issues/22942) - Upgrade to Django 6.1

### REST API Changes

* New features:
    * The `background=true` query parameter requests background processing of a bulk write operation, returning `HTTP 202 Accepted` with the enqueued job's ID and URL
    * Failed bulk create & update operations now return per-object errors correlated by index
    * Selection & multiple selection custom field values are now returned as `{value, label}` objects
    * Config context data is now always included for devices & virtual machines; the `exclude=config_context` query parameter is ignored
* New endpoints:
    * `GET/POST /api/dcim/cooling-feeds/`
    * `GET/PUT/PATCH/DELETE /api/dcim/cooling-feeds/<id>/`
    * `GET/POST /api/dcim/cooling-intakes/`
    * `GET/PUT/PATCH/DELETE /api/dcim/cooling-intakes/<id>/`
    * `GET/POST /api/dcim/cooling-intake-templates/`
    * `GET/PUT/PATCH/DELETE /api/dcim/cooling-intake-templates/<id>/`
    * `GET/POST /api/dcim/cooling-outflows/`
    * `GET/PUT/PATCH/DELETE /api/dcim/cooling-outflows/<id>/`
    * `GET/POST /api/dcim/cooling-outflow-templates/`
    * `GET/PUT/PATCH/DELETE /api/dcim/cooling-outflow-templates/<id>/`
    * `GET/POST /api/dcim/cooling-sources/`
    * `GET/PUT/PATCH/DELETE /api/dcim/cooling-sources/<id>/`
    * `GET/POST /api/dcim/module-bay-types/`
    * `GET/PUT/PATCH/DELETE /api/dcim/module-bay-types/<id>/`
* `core.Job`
    * Add read-only duration field `execution_time`
* `dcim.Device`
    * Add optional choice field `cooling_method`
    * Add read-only JSON field `config_context` (previously available only via `DeviceWithConfigContextSerializer`)
    * Annotate counts of assigned cooling intakes (`cooling_intake_count`) and outflows (`cooling_outflow_count`)
* `dcim.DeviceType`
    * Add optional choice field `cooling_method`
    * Add optional date field `end_of_life`
    * Annotate counts of cooling intake & outflow templates (`cooling_intake_template_count`, `cooling_outflow_template_count`)
* `dcim.Interface`
    * Add optional integer fields `channels` and `channel_id`
    * The `mac_address` field is now writable, and creates or updates the interface's primary MAC address
* `dcim.InterfaceTemplate`
    * Add optional integer fields `channels` and `channel_id`
    * Add optional foreign key field `parent`
* `dcim.MACAddress`
    * Add read-only boolean field `is_primary`
* `dcim.Module`
    * Add read-only boolean field `is_bay_compatible`
    * A module may now be relocated by patching its `module_bay` (the device is derived from the target bay)
* `dcim.ModuleBay`
    * Add many-to-many field `module_bay_types`
    * Add read-only boolean field `is_module_compatible`
* `dcim.ModuleBayTemplate`
    * Add many-to-many field `module_bay_types`
* `dcim.ModuleType`
    * Add optional choice field `cooling_method`
    * Add optional date field `end_of_life`
    * Add many-to-many field `module_bay_types`
    * Annotate counts of cooling intake & outflow templates (`cooling_intake_template_count`, `cooling_outflow_template_count`)
* `dcim.Rack`
    * Add optional choice field `cooling_capability`
    * Add optional decimal field `cooling_capacity`
* `dcim.RackType`
    * Add optional choice field `cooling_capability`
    * Add optional decimal field `cooling_capacity`
* `extras.CustomField`
    * Add boolean field `nulls_first`
    * Add read-only choice field `status`
* `extras.EventRule`
    * Add read-only boolean field `action_is_available`
    * The `action_object_type` field is now optional, and is no longer restricted to object types which support event rules
    * The choices available for `action_type` now include any action types registered by plugins
* `extras.Webhook`
    * Add optional integer field `timeout`
* `ipam.Service`
    * Add the `port_mappings` list field
    * The `protocol` and `ports` fields are deprecated; they are populated only for single-protocol services and return null otherwise. They remain writable: A request may specify either `port_mappings` or the legacy pair, but not both in conflict
    * The brief representation now includes `port_mappings` in place of `protocol` and `ports`
* `ipam.ServiceTemplate`
    * Add the `port_mappings` list field
    * The `protocol` and `ports` fields are deprecated; they are populated only for single-protocol services and return null otherwise. They remain writable: A request may specify either `port_mappings` or the legacy pair, but not both in conflict
    * The brief representation now includes `port_mappings` in place of `protocol` and `ports`
* `users.Token`
    * The `token` field is now read-only; a plaintext value can no longer be specified on creation
* `virtualization.VirtualMachine`
    * Add read-only JSON field `config_context` (previously available only via `VirtualMachineWithConfigContextSerializer`)
* `virtualization.VMInterface`
    * The `mac_address` field is now writable, and creates or updates the interface's primary MAC address

### GraphQL API Changes

* New query fields:
    * `cooling_feed` / `cooling_feed_list`
    * `cooling_intake` / `cooling_intake_list`
    * `cooling_intake_template` / `cooling_intake_template_list`
    * `cooling_outflow` / `cooling_outflow_list`
    * `cooling_outflow_template` / `cooling_outflow_template_list`
    * `cooling_source` / `cooling_source_list`
    * `module_bay_type` / `module_bay_type_list`
* Selection & multiple selection custom field values resolved via `custom_fields` are now returned as `{value, label}` objects
* The `ServiceFilter` and `ServiceTemplateFilter` types now expose the flat `port_mappings`, `protocol`, `port`, `port__gt`, `port__gte`, `port__lt`, and `port__lte` parameters in place of the previous `protocol` and nested `ports` lookups
* The members of `ServiceProtocolEnum` have been renamed from `ROLE_TCP`, `ROLE_UDP`, and `ROLE_SCTP` to `TCP`, `UDP`, and `SCTP`
* Interface & interface template types now expose the `channels` and `channel_id` fields
* Device, device type, module type, rack, and rack type types now expose their new cooling fields, and new enums have been introduced for the cooling choice sets
* The custom field type and filter now expose the new `status` field, with a corresponding `CustomFieldStatusEnum`
* Plugins may now extend core output types and filters (see the [plugin GraphQL API documentation](../plugins/development/graphql-api.md))
