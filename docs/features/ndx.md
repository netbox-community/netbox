# NetBox Data Exchange

!!! info "This feature was introduced in NetBox v4.8."

The [NetBox Data Exchange](https://netboxlabs.com/ndx/) (NDX) is a curated catalog of device types, module types, and rack types maintained by NetBox Labs. NetBox can browse the catalog and import its entries directly, removing the need to download and import YAML definitions manually. Each entry includes its full set of component templates (interfaces, power ports, console ports, module bays, etc.).

NDX integration requires an API token, which determines the data available. All tokens can browse and import the full catalog; [enrichment data](../models/ndx/enrichment.md) (lifecycle, thermal, environmental, and operational specifications, platform identification, protocol profiles, and data provenance) is included for entitled tokens only. See the [configuration documentation](../configuration/ndx.md) to enable the integration.

## Browsing the Catalog

Navigate to **Data Exchange > Catalog** to search and filter the catalog by vendor and entry type. Each entry's detail page summarizes its specifications, components, and the availability of enrichment data, and indicates whether it has already been imported.

## Importing Entries

Click **Import** on an entry, or select several entries in the catalog and click **Import Selected**. Importing an entry creates the corresponding NetBox object along with its component templates:

| Entry type  | NetBox object                          |
|-------------|----------------------------------------|
| Device type | [Device type](../models/dcim/devicetype.md) |
| Module type | [Module type](../models/dcim/moduletype.md) |
| Rack type   | [Rack type](../models/dcim/racktype.md) |

In the UI, a single entry is imported immediately, whereas multiple entries are imported by a [background job](./background-jobs.md). Entries can also be imported via the REST API (`POST /api/ndx/catalog/import/`), which imports up to five entries immediately and queues a background job for more (or when the `background` query parameter is set). Importing an entry requires permission to create (or, when re-importing, to modify) the object and its component templates. All changes are recorded in the [change log](./change-logging.md).

Data is validated just as for a YAML import. Should the catalog provide a value which this release of NetBox doesn't support (such as a newly introduced interface type), the value is replaced and a warning is reported: An unsupported choice for a required field (e.g. interface type) is replaced with "other," and any other unsupported value is left unchanged (or at its default value for a new object).

A component template which still fails validation is reported as an error without failing the rest of the import. A type imported with component errors is marked **Check required**, so that it is re-imported when updates are next applied. Any other error during an import rolls back the entire entry.

Where the catalog provides it, an imported type's end of life date is populated from the manufacturer's last date of support, and a pluggable transceiver which has no profile is assigned the Transceiver [module type profile](../models/dcim/moduletypeprofile.md) with its attributes populated. The attributes of a module type which has since been assigned a different profile are left unchanged.

### Matching Existing Types

Before importing an entry, NetBox looks for an existing object to update in place of creating a duplicate. It tries the following, in order, among the objects of the entry's manufacturer:

1. The object already tracked by the entry's [import record](../models/ndx/importrecord.md) (even if it has since been renamed)
2. An object with the same model name
3. An object with the same model name, ignoring case and whitespace
4. An object with one of the entry's former model names (as either of the above)
5. An object with the same part number (device and module types)
6. An object with the same slug (device and rack types)

The first rule which matches exactly one object is used. If a rule matches several objects, the entry is skipped and the candidates are listed: Click **Review** on the entry to select one. An object which is tracked by a different catalog entry is never matched, and an entry whose model name or slug is used by such an object is skipped.

The catalog view indicates for each entry whether it has been imported, matches an existing object, or matches several objects, and each entry's detail page describes the effect of importing it.

The manufacturer of a catalog entry is matched by slug or by name (ignoring case). Where a manufacturer is named differently in NetBox (for example, "Cisco Systems" rather than "Cisco"), create a [manufacturer mapping](../models/ndx/manufacturermapping.md) under **Data Exchange > Manufacturer Mappings**, so that its entries match existing objects rather than creating a second manufacturer. Each entry which would create a manufacturer offers to map it to an existing one.

### Re-importing

Importing an entry which has already been imported (or which matches an existing object) updates the object in place. The object's manufacturer, model name, and slug are never changed, and fields which the catalog doesn't provide (such as a device type's default platform) are left unchanged, as are existing front and rear images.

NetBox records the catalog's values for each imported object. A field whose value is unchanged since it was imported is updated to match the catalog, whereas a field which has been changed locally keeps its local value and is reported as a **conflict** for review. On an existing object which is matched to an entry for the first time, empty fields are populated from the catalog, and fields with other values are reported as conflicts. A field for which the catalog has never supplied a value is not compared. A unit (such as a weight unit) and the measurements expressed in it are kept or updated together.

The component templates of an object created by importing an entry are kept in line with the catalog: Missing templates are added and existing templates are updated. If the catalog renames a template such that its new name resolves to its old name (for example, from `GigabitEthernet1/0/1` to `GigabitEthernet{vc_position:1}/0/1`), the template is renamed in place; a leftover template with the old name is removed (along with any port mappings), unless other templates depend on it (including any inventory item template assigned to it). Other templates are never removed. Existing templates of a matched object are left unchanged, and only missing templates are added (except any whose name resolves to that of an existing template). A type which already has templates whose names conflict in this way (and so can't be instantiated as a device) can be repaired using the [`ndx_repair_templates`](../administration/management-commands.md#ndx_repair_templates) management command.

If the catalog retires an entry in favor of another, importing (or updating) the entry imports its replacement (or, if that has been retired as well, the entry which ultimately replaces it), and the import record moves to the replacement. A retired entry can't be reviewed: Its catalog page links to its replacement. An entry which is retired without a single replacement, or whose replacement has already been imported separately, is skipped: Its object is no longer updated, and its import record can be deleted.

### Reviewing Conflicts

The **NDX** tab of each imported device, module, or rack type compares the fields of the object with the catalog's values (as of the last import), and indicates whether each field follows the catalog, has been pinned, or conflicts with the catalog. For a conflicting field, click **Keep Local** to pin the local value (it is then never replaced), or **Use Catalog** to apply the catalog's value (and unpin the field). Where a unit differs from the catalog's, applying the catalog's value for the unit or for any measurement expressed in it applies all of them, so that no value is stored in the wrong unit. (The catalog's unit can't be applied while the object has a measurement in that unit which the catalog doesn't supply, such as the outer height of a rack type. Update or remove the local measurement first.) Imported types with conflicts can be found by filtering the list of imported types.

Click **Review** on a catalog entry to see the effect of importing it before doing so: the object (if any) which it matches, the fields which will be updated, the fields which conflict with the catalog, and the changes to its component templates. The review can also select a different existing object to which to import the entry, and decide which value to keep for each conflicting field. Selecting the local value pins it; if neither value is selected, the local value is kept and the field remains in conflict.

An imported object keeps its name if the catalog renames its entry's model. The NDX tab of an object whose name differs from the catalog's notes the catalog's name, and offers to rename an object which was created by importing the entry. The [`ndx_report_renames`](../administration/management-commands.md#ndx_report_renames) management command lists all such objects.

## Tracking Imported Types

Each imported object is tracked by an [import record](../models/ndx/importrecord.md), listed under **Data Exchange > Imported Types**. A panel on each imported device, module, or rack type links to its import record and summarizes its enrichment data (or, for a type which hasn't been imported, links to a search of the catalog), and the device, module, and rack type lists offer an optional NDX column which marks imported types. Deleting an imported object deletes its import record, and deleting an import record stops tracking the object without affecting the object itself.

## Keeping Imported Types Current

A system job periodically checks the catalog for changes (daily, by default) and updates the [status](../models/ndx/importrecord.md#status) of each imported type: **Current**, **Check required** (its vendor's catalog has changed), or **Unknown** (it can't be compared with the catalog). Updates are never applied automatically. The **Sync Status** view shows the result of the most recent check, and offers to sync immediately or to re-import all types which require a check. A check can also be run (and updates optionally applied) using the [`ndx_sync`](../administration/management-commands.md#ndx_sync) management command.

The NDX API limits the rate of requests from each client. A background job (or the `ndx_sync` command) which reaches the limit waits for it to reset (as indicated by the API) before continuing.

## Network Requirements

NetBox web and worker processes require outbound HTTPS access to the NDX API (`netboxlabs.com` by default). Requests are routed via any configured [HTTP proxies](../configuration/system.md#http_proxies). The integration is disabled when [`ISOLATED_DEPLOYMENT`](../configuration/system.md#isolated_deployment) is enabled.

## Migrating from the NDX Plugin

The NDX plugin (`netbox_ndx`) is superseded by this integration. When upgrading, NetBox copies the plugin's data from its database tables; the plugin itself is not loaded, and its code is not needed.

!!! warning "Do not remove the plugin before upgrading"
    Don't follow the general instructions for [removing a plugin](../plugins/removal.md) until the upgrade has completed. If the plugin's database tables are dropped beforehand, its data is lost: The upgrade completes without error, but nothing is copied.

### Upgrade Checklist

1. **Upgrade the plugin.** On your current NetBox release, upgrade the plugin to v0.11.0 or later and run its database migrations. NetBox can import data only from this release or later, and the upgrade's database migrations will refuse to run otherwise. (The matching data and manufacturer mappings introduced by plugin v0.12.0 are migrated as well, if present.)
2. **Merge or delete open branches.** If [netbox-branching](https://github.com/netboxlabs/netbox-branching) is installed, merge or delete all open branches. A branch may contain changes to the plugin's models, which can't be merged once the plugin has been removed.
3. **Upgrade NetBox.** Install the new release as described in the [upgrade guide](../installation/upgrading.md). Before running the upgrade script (or the `netbox upgrade` command), which applies the database migrations, update the configuration:
    * Remove `netbox_ndx` from [`PLUGINS`](../configuration/plugins.md#plugins) and its settings from `PLUGINS_CONFIG`. (NetBox ignores the plugin if it remains listed.)
    * Remove `netbox-ndx-plugin` from `local_requirements.txt` (if listed), so that it isn't reinstalled.
    * Set [`NDX_API_TOKEN`](../configuration/ndx.md#ndx_api_token) to the token previously configured as the plugin's `api_token`. See [Configuration](#configuration) below for the plugin's other settings.
    * If netbox-branching's `exempt_models` setting lists the plugin's models, replace each with its equivalent. Otherwise, NDX data is no longer exempt from branches. (Avoid exempting `ndx.*`: Manufacturer mappings reference manufacturers, which are branched.)

        | Plugin model                  | Replacement        |
        |-------------------------------|--------------------|
        | `netbox_ndx.ndximportrecord`  | `ndx.importrecord` |
        | `netbox_ndx.ndxenrichment`    | `ndx.enrichment`   |
        | `netbox_ndx.ndxprovenance`    | `ndx.provenance`   |
4. **Apply database migrations and restart.** Complete the upgrade, which applies the database migrations, then restart the NetBox web and worker processes. The migrations:
    * Copy the plugin's import records (including their match methods, catalog values, pinned fields, and conflicts), enrichment data, provenance, and manufacturer mappings. (Tags, custom field data, journal entries, bookmarks, and records whose objects no longer exist are not copied. Where several records track the same object, only the most recently synchronized is copied, and each other record is reported in the migration output. A record imported before plugin v0.12.0 is compared with the catalog when it is next imported.)
    * Extend permissions which apply to the plugin's import record and manufacturer mapping models to import records and manufacturer mappings. Permissions with constraints are skipped (each is reported in the migration output) and must be updated manually. Enrichment data is now subject to the permissions of its import record, so permissions for the plugin's enrichment model are not extended. Synchronizing with the catalog now requires the `sync` action on import records. Users who import entries may need further permissions: See [Permissions](#permissions) below.
    * Delete the plugin's pending and scheduled background jobs.
5. **Verify the integration.** Under **Data Exchange**, confirm that previously imported types are listed under **Imported Types**. The worker runs a catalog sync when it starts: The **Sync Status** view shows its result, which confirms that the API token is valid. Update any saved filters, export templates, event rules, and other objects which reference the plugin's models. When an imported type is next re-imported, fields which the plugin didn't manage (its description and, for a rack type, its outer height) are populated if empty, or else reported as conflicts if they differ from the catalog. The media of an active copper cable, which the plugin recorded as `AOC`, is likewise reported as a conflict (NetBox uses `DAC`).
6. **Remove the plugin.** Once satisfied with the upgrade, uninstall the plugin's Python package (which may be done at any time after step 1):

    ```no-highlight
    pip uninstall netbox-ndx-plugin
    ```

    Then, drop the plugin's database tables and delete its migration records. The tables must be dropped in a single statement, as they reference one another:

    ```no-highlight
    netbox=> DROP TABLE IF EXISTS netbox_ndx_ndxenrichment, netbox_ndx_ndximportrecord, netbox_ndx_ndxprovenance, netbox_ndx_ndxsyncstatus, netbox_ndx_ndxmanufacturermap;
    netbox=> DELETE FROM django_migrations WHERE app = 'netbox_ndx';
    ```

The upgrade copies the plugin's data rather than moving it. Until the plugin's tables are dropped, it remains possible to roll back to the previous NetBox release with the plugin; however, any changes made since the upgrade will not be reflected in the plugin's data.

!!! note
    The [change log](./change-logging.md) retains records of changes to the plugin's objects, although they can no longer be viewed once the plugin has been removed. The plugin's content types can't be removed while these records exist. They are harmless, and may be left in place.

### Configuration

For as long as `netbox_ndx` remains listed in `PLUGINS`, NetBox uses the plugin's settings (under `PLUGINS_CONFIG['netbox_ndx']`) in place of any of the parameters below which are not set, and warns at startup. Set these parameters before removing the plugin from `PLUGINS`. Settings map to configuration parameters as follows:

| Plugin setting          | Replacement                                                                  |
|-------------------------|------------------------------------------------------------------------------|
| `api_token`             | [`NDX_API_TOKEN`](../configuration/ndx.md#ndx_api_token)                     |
| `api_url`               | [`NDX_API_URL`](../configuration/ndx.md#ndx_api_url)                         |
| `import_images`         | [`NDX_IMPORT_IMAGES`](../configuration/ndx.md#ndx_import_images)             |
| `sync_interval_minutes` | [`NDX_SYNC_INTERVAL`](../configuration/ndx.md#ndx_sync_interval)             |
| `auto_sync_enabled`     | Periodic checks are enabled by default; set `NDX_SYNC_INTERVAL` to `0` to disable them |
| `web_url`               | Removed (always `https://netboxlabs.com/ndx`)                                |
| `data_url`              | Removed (images are retrieved from the NDX API)                              |
| `cache_timeout`, `error_cache_timeout` | Removed                                                       |
| `populate_core_end_of_life` | Removed (an end of life date set locally is never overwritten)           |

### Permissions

The plugin required only permission to add a type in order to import it. NetBox additionally requires permission to:

* View manufacturers, and add a manufacturer if the entry's doesn't exist yet
* Add each type of component template which the entry includes (e.g. `dcim.add_interfacetemplate`), and change them when updating an existing type
* Delete component templates, if any are to be removed because the catalog has renamed them
* For a pluggable transceiver, view module type profiles (and add one, if the Transceiver profile doesn't exist yet)
* View import records, when importing via the UI or REST API (e.g. for a user account dedicated to automation)

If an import is denied because the user lacks a permission, its result names each permission which is missing.

Other changes to permissions are as follows:

* Importing an entry which matches an existing type requires permission to change that type. (The plugin also required permission to add a type.)
* The NDX panel of an imported type is shown only to users with permission to view import records.

### Management Commands and Branching

* `ndx_sync --apply` requires `--user`, and the command exits with an error if the check fails or any update can't be applied.
* The `--include-adopted` option of `ndx_report_renames` is now `--include-matched`.
* The `ndx_prune_orphans` command has been removed, as records whose objects no longer exist are not migrated and an import record is always deleted along with its object. The `ndx_remediate_duplicates` command has also been removed: Run it before upgrading, if needed.
* `ndx_repair_templates` no longer accepts `--branch`.
* If [netbox-branching](https://github.com/netboxlabs/netbox-branching) is configured to exempt import records from branches, changes made to an imported type within a branch update its import record when the branch is merged.
* Importing an entry into a branch is no longer skipped if the entry was imported in main since the branch was last synchronized. Synchronize a branch before importing entries into it, as both sets of objects would otherwise conflict when the branch is merged.

### REST API

The plugin's REST API endpoints have moved from `/api/plugins/ndx/` to `/api/ndx/`, and have changed as follows:

* Catalog entries are imported via `POST /api/ndx/catalog/import/` (formerly `/api/plugins/ndx/import/`). Each entry's result is reported with a `status` of `created`, `updated`, `skipped`, or `failed`, along with any errors and warnings. The response is a list of results (formerly an object with a `results` key) or, if the import has been queued, the background job. The `choices` for conflicting fields are `local` or `catalog` (formerly `mine` or `ndx`).
* The effect of importing an entry is described by `GET /api/ndx/catalog/<vendor_slug>/<slug>/match/` (formerly `/api/plugins/ndx/catalog/<vendor_slug>/<slug>/match/`). Its `fields` report each field's `local_value` and `catalog_value` (formerly `current` and `ndx`) and whether it will be written (`write`, formerly `will_write`). `blocked_by` lists any local measurements which prevent the catalog's value from being applied. The `outcome` of an entry which has been retired is `retired`, and `superseded_by` lists its replacements. `owned` indicates whether the object was created from the catalog (the inverse of the former `adopted`), and `match_method_label` has been removed. The `match_method` of an object which is already tracked is the method by which it was first matched (formerly `record`).
* Catalog values are applied to an imported object via `POST /api/ndx/import-records/<id>/apply-catalog-values/` (formerly `apply-ndx-values/`).
* Manufacturer mappings are managed at `/api/ndx/manufacturer-mappings/` (formerly `/api/plugins/ndx/manufacturer-maps/`), and their `ndx_manufacturer` field is now `name`.
* The `/api/plugins/ndx/linkable/` endpoints have been removed.
* `GET /api/ndx/sync/` reports the status of catalog synchronization, and `POST /api/ndx/sync/` now returns the background job.
* `netbox_ndx` is no longer listed among the installed plugins by `/api/status/`.
* Import records and enrichment can no longer be created via the REST API, and only the pinned fields of an import record can be modified. Import records may be deleted.
* Import records, enrichment, and manufacturer mappings no longer support tags, custom fields, journal entries, or bookmarks.

Import record fields have changed as follows:

| Plugin field                    | Replacement                                                                   |
|---------------------------------|-------------------------------------------------------------------------------|
| `ndx_manufacturer`, `ndx_model` | Removed (see the nested `object`)                                             |
| `ndx_vendor_slug`               | `vendor_slug`                                                                 |
| `ndx_version`                   | `checksum`                                                                    |
| `ndx_source`                    | `source` (represented as a value and label)                                   |
| `first_imported`, `last_synced` | `last_imported` (the time of the first import is recorded as `created`)       |
| `ndx_values`                    | `catalog_values` (also includes the model name)                               |
| `update_available`              | `status` (`check-required` where an update may be available)                  |
| —                               | `entry_type` (new)                                                            |
| `enrichment`                    | Now a brief representation; complete data is available at `/api/ndx/enrichments/` |

Enrichment fields have changed as follows:

| Plugin field         | Replacement                                    |
|----------------------|------------------------------------------------|
| `extensions_data`    | `extensions`                                   |
| `provenance_entries` | `provenance` (with `provenance_type` renamed to `type`) |
| —                    | `import_record` (new)                          |

Import records are filtered by `vendor_slug`, `source`, `status`, and `has_conflicts` (formerly `ndx_vendor_slug`, `ndx_source`, `update_available`, and `needs_review`), and the `q` filter searches NDX IDs and vendor slugs (but not manufacturer or model names).
