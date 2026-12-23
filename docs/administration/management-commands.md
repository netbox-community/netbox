# Management Commands

In addition to Django's built-in management commands, NetBox provides several commands of its own. These are run using `manage.py`:

```
cd /opt/netbox
source /opt/netbox/venv/bin/activate
python3 netbox/manage.py <command>
```

Run any command with `--help` to see its full set of arguments.

## calculate_cached_counts

Force a recalculation of all cached counter fields (for example, the device count shown on a site). NetBox keeps these counters current automatically; this command is useful to repair them if they have drifted.

```
python3 netbox/manage.py calculate_cached_counts
```

## nbshell

Start the Django shell with all NetBox models already imported. See [NetBox Shell](./netbox-shell.md) for details.

```
python3 netbox/manage.py nbshell
```

## ndx_sync

Check the [NetBox Data Exchange](../features/ndx.md) catalog for updates to imported types. The check is run as a catalog sync job, so its outcome is shown in the **Sync Status** view. Pass `--vendor` to check only the entries of a single vendor (identified by its catalog slug). Pass `--apply` to re-import any entries which require a check (that is, whose vendor's catalog has changed since they were imported), along with `--user` to name the user to whom the changes are attributed (and whose permissions are enforced). The command exits with an error if the check fails or if any update cannot be applied; updates which were applied successfully are retained.

```
python3 netbox/manage.py ndx_sync [--vendor <slug>] [--apply --user <username>]
```

## ndx_repair_templates

Remove conflicting component templates from types created by importing [NetBox Data Exchange](../features/ndx.md) catalog entries. Templates of the same type conflict when their names resolve to the same name for a device (for example, `GigabitEthernet1/0/1` and `GigabitEthernet{vc_position:1}/0/1`), which prevents devices from being created from the type. Of each set of conflicting templates, the one listed by the type's catalog entry is kept; a set of which the catalog lists none or several is reported and left unchanged, as is a template on which other templates depend. Any port mappings of a template are removed along with it, and are restored when the type is next re-imported. Each conflict is checked again before its template is removed. Conflicting templates are only reported unless `--apply` is passed, along with `--user` to name the user to whom the deletions are attributed. The command exits with an error if any template can't be removed; the others are removed regardless.

```
python3 netbox/manage.py ndx_repair_templates [--apply --user <username>]
```

## ndx_report_renames

List the types created by importing [NetBox Data Exchange](../features/ndx.md) catalog entries whose model names differ from the catalog (for example, because the catalog has since renamed them). (Imported types are never renamed automatically; a type can be renamed from its NDX tab.) Pass `--vendor` to list only the types of a single vendor (identified by its catalog slug), and `--include-matched` to include existing types which were matched to catalog entries.

```
python3 netbox/manage.py ndx_report_renames [--vendor <slug>] [--include-matched]
```

## populate_image_sizes

Populate the cached file size for image attachments that predate the `image_size` field. Running this once after upgrading is recommended for deployments with many existing attachments on a remote storage backend (such as S3). It is safe to run on a live system and may be re-run; any file that cannot be read is skipped and retried on the next run.

```
python3 netbox/manage.py populate_image_sizes
```

## rebuild_config_context_cache

Pre-render and cache the merged config context data for all devices and virtual machines. The [upgrade script](../installation/upgrading.md) runs this automatically, so it is not usually necessary to invoke it by hand. It is useful to complete an interrupted run, or (with `--force`) to repair the cache after a bulk write which bypassed NetBox's change handling (cache invalidation is driven by model signals, which a direct `queryset.update()` does not emit).

By default, only those objects whose cache is empty are rendered, so the command is safe to interrupt and re-run. This also means that a default run will not correct a cache which is populated but stale, as a write which bypassed cache invalidation leaves it: Pass `--force` to re-render every object regardless of its current cache. Either form may be run on a live system, as any object whose cache is empty falls back to rendering its config context on demand. See [Context Data](../features/context-data.md) for details.

```
python3 netbox/manage.py rebuild_config_context_cache [--force]
```

## rebuild_ltree_paths

Recompute the `path` and `sort_path` columns of the hierarchical models (regions, site groups, locations, device roles, platforms, tenant groups, contact groups, wireless LAN groups, module bays, inventory items, and inventory item templates) from their parent relationships. These columns are maintained by PostgreSQL triggers, so this is needed only where a write bypassed them: a bulk `COPY`, a direct `UPDATE`, or a database restored from a NetBox v4.7.0 dump (see [#23130](https://github.com/netbox-community/netbox/issues/23130)).

The command has two modes. Both operate on every hierarchical model by default, or on those named as `app_label.ModelName`.

### Reporting

`--check` compares each object's stored `path` and `sort_path` against its parent's and reports which models disagree. It modifies nothing and takes no locks, so it can be run on a live system or against a replica.

```
python3 netbox/manage.py rebuild_ltree_paths --check
```

```no-highlight
dcim.location: 5 path, 5 sort_path row(s) out of date
dcim.region: 2 sort_path row(s) out of date
...

Needs rebuilding: dcim.location dcim.region
```

The counts answer whether a model needs rebuilding, not how many of its objects are wrong. Where an object has moved, the objects beneath it still agree with their own parent and are not counted, though they are equally stale. Rebuild the whole model rather than acting on the number.

A model can also be damaged in a way `--check` does not report: an object which no root reaches by following `parent_id` is compared against a parent that is itself unreachable, so it may agree and be counted clean. The rebuild detects that case and refuses (see below).

### Rebuilding

With no `--check`, each named model is rebuilt: every row's `path` and `sort_path` are recomputed from the hierarchy.

```
python3 netbox/manage.py rebuild_ltree_paths [app_label.ModelName ...]
```

```no-highlight
dcim.region: rebuilding... done
Finished.
```

A rebuild derives each object's path by walking down from the roots, so it can only repair an object which some root reaches. Where a model contains an object no root reaches — one in a cycle, one parented to itself, or one whose parent no longer exists — the command reports how many and stops without modifying that model, because a rebuild would silently skip exactly those objects:

```no-highlight
CommandError: dcim.region: 5 row(s) cannot be reached from a root by following
parent_id, so a rebuild would skip them: 1, 2, 3, 4, 5. Correct the parent
relationships, then re-run.
```

One of the listed objects is in a cycle, parented to itself, or pointing at an object which no longer exists; the rest are descended from it and are otherwise intact. Correcting the relationship is left to the operator, as only they can say what the hierarchy was meant to be. Each model is checked and rebuilt in its own transaction, so a refusal leaves that model untouched, and models already rebuilt stay rebuilt.

!!! warning
    A rebuild rewrites every row of each named model in a single statement, locking those rows until it commits. On a large table this blocks concurrent writes for minutes, so run it during a maintenance window. Use `--check` first to limit the rebuild to the models which need it.

    A rebuild also assumes nothing else is changing the hierarchy while it runs. An object reparented after the command has checked the model, but before it rewrites it, is not accounted for, and the check which refuses unreachable objects cannot see it either. This is another reason to run the command with writes paused rather than against a live system.

## rebuild_prefixes

Rebuild the IPAM prefix hierarchy, recalculating the depth and child counts for all prefixes.

```
python3 netbox/manage.py rebuild_prefixes
```

## reindex

Reindex objects for the search backend. Pass one or more apps or models to reindex a subset; with no arguments, all models are reindexed. See [Removing a Plugin](../plugins/removal.md) for a related use.

```
python3 netbox/manage.py reindex [app_label[.ModelName] ...]
```

## renaturalize

Recalculate natural ordering values for the affected models. Pass one or more `app_label.ModelName` arguments to limit the scope; with no arguments, all models with natural ordering fields are processed.

```
python3 netbox/manage.py renaturalize [app_label.ModelName ...]
```

## runscript

!!! warning "Deprecation Warning"
    The custom scripts functionality has been deprecated beginning in NetBox v4.7, and is scheduled for removal in NetBox v5.0. This command will be removed along with it.

Run a [custom script](../customization/custom-scripts.md) from the command line, outside the web UI or API.

```
python3 netbox/manage.py runscript <module.ScriptName>
```

## rqworker

Start a background task worker to process queued jobs (provided by django-rq). At least one worker must be running for background tasks such as report and script execution, webhooks, and synchronization to be processed.

```
python3 netbox/manage.py rqworker
```

## syncdatasource

Synchronize a data source from its remote upstream. Pass one or more data source names, or `--all` to synchronize every data source.

```
python3 netbox/manage.py syncdatasource <name> [<name> ...]
python3 netbox/manage.py syncdatasource --all
```

## trace_paths

Generate any missing cable paths among all cable termination objects. This is useful after a bulk import of cabling, or to repair paths that were not generated automatically.

```
python3 netbox/manage.py trace_paths
```

Use `--force` to delete and rebuild all cable paths, and `--no-input` to skip its confirmation prompt.

Endpoints that cannot be traced are reported, and tracing continues for the rest. The command then exits with a nonzero status, which also stops an upgrade. Correct the reported problem, then rerun the command, or the whole upgrade if one was stopped. The command does not repair cable fields cached on endpoints, such as `cable_end`, when they disagree with the cable's terminations.

!!! warning
    With `--force`, all existing paths are deleted before rebuilding begins. Paths that fail to trace remain missing until the problem is corrected and the command is run again.

## webhook_receiver

Start a simple HTTP listener that prints any requests it receives. This is a debugging aid for testing webhooks: point a webhook at the listener and inspect exactly what NetBox sends. It listens on port 9000 by default; pass `--port` to change it and `--no-headers` to suppress the request headers.

```
python3 netbox/manage.py webhook_receiver [--port PORT] [--no-headers]
```
