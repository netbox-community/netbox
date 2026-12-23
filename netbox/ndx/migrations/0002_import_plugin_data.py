import logging
from collections import defaultdict

from django.core.management.color import no_style
from django.db import migrations
from django.db.migrations.recorder import MigrationRecorder

logger = logging.getLogger('netbox.ndx.migrations')

# Tables created by the netbox_ndx plugin
PLUGIN_IMPORT_RECORD_TABLE = 'netbox_ndx_ndximportrecord'
PLUGIN_ENRICHMENT_TABLE = 'netbox_ndx_ndxenrichment'
PLUGIN_PROVENANCE_TABLE = 'netbox_ndx_ndxprovenance'
PLUGIN_MANUFACTURER_MAP_TABLE = 'netbox_ndx_ndxmanufacturermap'

# The last migration of the earliest plugin release (v0.11.0) whose data can be imported
PLUGIN_MIN_MIGRATION = ('netbox_ndx', '0005_ndxprovenance_source_charfield')

# Catalog entry types for the object types the plugin imported
ENTRY_TYPES = {
    ('dcim', 'devicetype'): 'device-type',
    ('dcim', 'moduletype'): 'module-type',
    ('dcim', 'racktype'): 'rack-type',
}

# The plugin's models, mapped to those which replace them. (Enrichment data is subject to the permissions of its import
# record, so permissions for the plugin's enrichment model are not extended.)
PERMISSION_MODELS = {
    'ndximportrecord': 'importrecord',
    'ndxmanufacturermap': 'manufacturermapping',
}

# Names of the plugin's background jobs
PLUGIN_JOB_NAMES = ('NDX Sync Check', 'NDX Bulk Import')

# Columns added to the plugin's import records by its v0.12.0 release
PLUGIN_MATCHING_COLUMNS = {'match_method', 'ndx_values', 'pinned_fields', 'conflicts'}

MATCH_METHODS = ('created', 'exact', 'name', 'part_number', 'model_is_part_number', 'slug', 'manual', 'legacy')

SOURCES = ('community', 'netbox_labs', 'both')

ENRICHMENT_FIELDS = (
    'tdp_watts', 'airflow_cfm', 'cooling_type', 'ga_date', 'eol_announced', 'eos_date', 'eosw_date', 'eosec_date',
    'last_support_date', 'max_operating_temp_c', 'min_operating_temp_c', 'max_operating_humidity',
    'min_operating_humidity', 'max_operating_altitude_m', 'ingress_protection', 'mtbf_hours',
    'typical_power_draw_watts', 'max_power_draw_watts', 'noise_level_dba', 'power_capacity_watts', 'nos',
    'nos_family', 'api_types', 'snmp_sys_object_id', 'snmp_vendor_oid_prefix', 'has_lifecycle', 'has_thermal',
    'has_environmental', 'has_operational', 'has_platform', 'has_snmp',
)


def get_valid_import_records(apps, cursor):
    """
    Return a mapping of the plugin's import records whose target objects still exist to their entry types. Where
    several records track the same object, only the most recently synchronized (or imported) is included.
    """
    ContentType = apps.get_model('contenttypes', 'ContentType')

    cursor.execute(
        f"""
        SELECT id, ndx_id, content_type_id, object_id FROM {PLUGIN_IMPORT_RECORD_TABLE}
        ORDER BY COALESCE(last_synced, first_imported) DESC NULLS LAST, id DESC
        """
    )
    records_by_type = defaultdict(list)
    seen = set()
    for pk, ndx_id, content_type_id, object_id in cursor.fetchall():
        if (content_type_id, object_id) in seen:
            logger.warning(f"Skipping import record {ndx_id} (ID {pk}): its object is tracked by a more recent record.")
            continue
        seen.add((content_type_id, object_id))
        records_by_type[content_type_id].append((pk, object_id))

    valid = {}
    for content_type in ContentType.objects.filter(pk__in=list(records_by_type)):
        try:
            model = apps.get_model(content_type.app_label, content_type.model)
        except LookupError:
            continue
        records = records_by_type[content_type.pk]
        existing = set(
            model.objects.filter(pk__in=[object_id for _, object_id in records]).values_list('pk', flat=True)
        )
        entry_type = ENTRY_TYPES.get((content_type.app_label, content_type.model), content_type.model)
        valid.update({pk: entry_type for pk, object_id in records if object_id in existing})
    return valid


def import_plugin_data(apps, schema_editor):
    """
    Copy the import records, enrichment, provenance, and manufacturer mappings created by the netbox_ndx plugin (if
    present).
    """
    connection = schema_editor.connection
    tables = connection.introspection.table_names()
    if not {PLUGIN_IMPORT_RECORD_TABLE, PLUGIN_ENRICHMENT_TABLE, PLUGIN_PROVENANCE_TABLE}.issubset(tables):
        return

    # The ndx.checks system check reports this before any migrations are applied; this guards against --skip-checks
    if PLUGIN_MIN_MIGRATION not in MigrationRecorder(connection).applied_migrations():
        raise RuntimeError(
            "The netbox_ndx plugin must be upgraded to v0.11.0 or later (and its migrations applied) before "
            "upgrading NetBox."
        )

    with connection.cursor() as cursor:
        copy_import_records(apps, connection, cursor)
        if PLUGIN_MANUFACTURER_MAP_TABLE in tables:
            copy_manufacturer_mappings(apps, cursor)


def copy_import_records(apps, connection, cursor):
    """
    Copy the plugin's import records, enrichment, and provenance, retaining their primary keys.
    """
    ImportRecord = apps.get_model('ndx', 'ImportRecord')
    Enrichment = apps.get_model('ndx', 'Enrichment')
    Provenance = apps.get_model('ndx', 'Provenance')

    # Skip records whose objects have been deleted
    if not (records := get_valid_import_records(apps, cursor)):
        return

    # A record which predates the plugin's matching data is marked as having been imported before its catalog values
    # were tracked
    description = connection.introspection.get_table_description(cursor, PLUGIN_IMPORT_RECORD_TABLE)
    if PLUGIN_MATCHING_COLUMNS.issubset(column.name for column in description):
        match_method = "CASE WHEN match_method = ANY(%(match_methods)s) THEN match_method ELSE 'legacy' END"
        # The plugin also recorded an empty value for each field which the catalog doesn't supply
        catalog_values = (
            "COALESCE((SELECT jsonb_object_agg(key, value) FROM jsonb_each(ndx_values) "
            "WHERE value NOT IN ('null'::jsonb, '\"\"'::jsonb)), '{}'::jsonb)"
        )
        pinned_fields = "ARRAY(SELECT jsonb_array_elements_text(COALESCE(pinned_fields, '[]'::jsonb)))"
        conflicts = (
            "ARRAY(SELECT name FROM jsonb_array_elements_text(COALESCE(conflicts, '[]'::jsonb)) AS name "
            "WHERE COALESCE(ndx_values ->> name, '') != '')"
        )
    else:
        match_method = "'legacy'"
        catalog_values = "'{}'::jsonb"
        pinned_fields = conflicts = "ARRAY[]::varchar[]"

    # The catalog's model name (for which a rename may be offered) is retained for any record which has one
    cursor.execute(
        f"""
        INSERT INTO {ImportRecord._meta.db_table} (
            id, created, last_updated, object_type_id, object_id, ndx_id, entry_type, vendor_slug, source,
            checksum, status, last_imported, match_method, catalog_values, pinned_fields, conflicts
        )
        SELECT
            id, COALESCE(created, first_imported), last_updated, content_type_id, object_id, ndx_id, '',
            ndx_vendor_slug, CASE WHEN ndx_source = ANY(%(sources)s) THEN ndx_source ELSE '' END, ndx_version,
            CASE
                WHEN update_available THEN 'check-required'
                WHEN COALESCE(ndx_version, '') = '' THEN 'unknown'
                ELSE 'current'
            END,
            COALESCE(last_synced, NOW()),
            {match_method},
            {catalog_values} || CASE
                WHEN COALESCE(ndx_model, '') = '' THEN '{{}}'::jsonb
                ELSE jsonb_build_object('model', ndx_model)
            END,
            {pinned_fields},
            {conflicts}
        FROM {PLUGIN_IMPORT_RECORD_TABLE}
        WHERE id = ANY(%(records)s)
        """,
        {'sources': list(SOURCES), 'match_methods': list(MATCH_METHODS), 'records': list(records)},
    )
    for entry_type in set(records.values()):
        ImportRecord.objects.filter(
            pk__in=[pk for pk, value in records.items() if value == entry_type]
        ).update(entry_type=entry_type)

    fields = ', '.join(ENRICHMENT_FIELDS)
    cursor.execute(
        f"""
        INSERT INTO {Enrichment._meta.db_table} (
            id, created, last_updated, import_record_id, {fields}, extensions
        )
        SELECT id, created, last_updated, import_record_id, {fields}, extensions_data
        FROM {PLUGIN_ENRICHMENT_TABLE}
        WHERE import_record_id IN (SELECT id FROM {ImportRecord._meta.db_table})
        """
    )

    cursor.execute(
        f"""
        INSERT INTO {Provenance._meta.db_table} (
            id, created, last_updated, enrichment_id, field, source, type, confidence, retrieved, note
        )
        SELECT id, created, last_updated, enrichment_id, field, source, provenance_type, confidence, retrieved, note
        FROM {PLUGIN_PROVENANCE_TABLE}
        WHERE enrichment_id IN (SELECT id FROM {Enrichment._meta.db_table})
        """
    )

    # Advance the primary key sequences past the copied rows
    for sql in connection.ops.sequence_reset_sql(no_style(), [ImportRecord, Enrichment, Provenance]):
        cursor.execute(sql)


def copy_manufacturer_mappings(apps, cursor):
    """
    Copy the plugin's manufacturer mappings. Of any whose names differ only by case, the first is copied.
    """
    ManufacturerMapping = apps.get_model('ndx', 'ManufacturerMapping')
    Manufacturer = apps.get_model('dcim', 'Manufacturer')

    cursor.execute(
        f"""
        INSERT INTO {ManufacturerMapping._meta.db_table} (created, last_updated, name, manufacturer_id)
        SELECT DISTINCT ON (LOWER(ndx_manufacturer)) created, last_updated, ndx_manufacturer, manufacturer_id
        FROM {PLUGIN_MANUFACTURER_MAP_TABLE}
        WHERE manufacturer_id IN (SELECT id FROM {Manufacturer._meta.db_table})
        ORDER BY LOWER(ndx_manufacturer), id
        """
    )


def migrate_permissions(apps, schema_editor):
    """
    Extend permissions which apply to the plugin's models to those which replace them. Permissions with constraints are
    skipped, as their constraints may not be valid for the new model.
    """
    ContentType = apps.get_model('contenttypes', 'ContentType')
    ObjectPermission = apps.get_model('users', 'ObjectPermission')
    db_alias = schema_editor.connection.alias

    for plugin_model, model in PERMISSION_MODELS.items():
        plugin_ct = ContentType.objects.using(db_alias).filter(app_label='netbox_ndx', model=plugin_model).first()
        if plugin_ct is None:
            continue
        permissions = ObjectPermission.objects.using(db_alias).filter(object_types=plugin_ct)
        if not permissions.exists():
            continue
        # The content type for a new model is not created until migrations have completed
        content_type, _ = ContentType.objects.using(db_alias).get_or_create(app_label='ndx', model=model)
        for permission in permissions:
            if permission.constraints:
                logger.warning(
                    f"Permission {permission.name} (ID {permission.pk}) has constraints and has not been extended to "
                    f"ndx.{model}; update it manually."
                )
                continue
            permission.object_types.add(content_type)


def delete_plugin_jobs(apps, schema_editor):
    """
    Delete the plugin's pending and scheduled jobs, which can no longer run.
    """
    Job = apps.get_model('core', 'Job')
    db_alias = schema_editor.connection.alias

    jobs = Job.objects.using(db_alias).filter(name__in=PLUGIN_JOB_NAMES, status__in=('pending', 'scheduled'))
    for job in jobs:
        # Cancel the queued RQ job (if reachable)
        try:
            import django_rq

            if rq_job := django_rq.get_queue(job.queue_name or 'default').fetch_job(str(job.job_id)):
                rq_job.delete()
        except Exception as e:
            logger.warning(f"Unable to remove RQ job {job.job_id}: {e}")
        job.delete()


class Migration(migrations.Migration):

    dependencies = [
        ('contenttypes', '0002_remove_content_type_name'),
        ('core', '0026_populate_job_execution_time'),
        ('ndx', '0001_initial'),
        ('users', '0016_default_ordering_indexes'),
    ]

    operations = [
        migrations.RunPython(
            code=import_plugin_data,
            reverse_code=migrations.RunPython.noop,
        ),
        migrations.RunPython(
            code=migrate_permissions,
            reverse_code=migrations.RunPython.noop,
        ),
        migrations.RunPython(
            code=delete_plugin_jobs,
            reverse_code=migrations.RunPython.noop,
        ),
    ]
