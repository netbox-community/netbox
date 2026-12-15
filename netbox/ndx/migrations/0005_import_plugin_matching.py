import logging

from django.db import migrations

logger = logging.getLogger('netbox.ndx.migrations')

# Tables created by the netbox_ndx plugin
PLUGIN_IMPORT_RECORD_TABLE = 'netbox_ndx_ndximportrecord'
PLUGIN_MANUFACTURER_MAP_TABLE = 'netbox_ndx_ndxmanufacturermap'

# Columns added to the plugin's import records by its v0.12.0 release
PLUGIN_MATCHING_COLUMNS = {'match_method', 'ndx_values', 'pinned_fields', 'conflicts'}

MATCH_METHODS = ('created', 'exact', 'name', 'part_number', 'model_is_part_number', 'slug', 'manual', 'legacy')


def mark_legacy_records(apps, schema_editor):
    """
    Mark existing import records as having been imported before their catalog values were tracked.
    """
    ImportRecord = apps.get_model('ndx', 'ImportRecord')
    ImportRecord.objects.using(schema_editor.connection.alias).update(match_method='legacy')


def get_columns(connection, cursor, table):
    return {column.name for column in connection.introspection.get_table_description(cursor, table)}


def import_plugin_data(apps, schema_editor):
    """
    Copy the matching data and manufacturer mappings of the netbox_ndx plugin (v0.12.0 or later), if present.
    """
    ImportRecord = apps.get_model('ndx', 'ImportRecord')
    ManufacturerMapping = apps.get_model('ndx', 'ManufacturerMapping')
    Manufacturer = apps.get_model('dcim', 'Manufacturer')
    connection = schema_editor.connection
    tables = connection.introspection.table_names()
    if PLUGIN_IMPORT_RECORD_TABLE not in tables:
        return

    with connection.cursor() as cursor:
        # Retain the catalog's model name (for which a rename may be offered) of any record
        cursor.execute(
            f"""
            UPDATE {ImportRecord._meta.db_table} AS record
            SET catalog_values = jsonb_build_object('model', plugin.ndx_model)
            FROM {PLUGIN_IMPORT_RECORD_TABLE} AS plugin
            WHERE plugin.id = record.id AND plugin.ndx_id = record.ndx_id AND COALESCE(plugin.ndx_model, '') != ''
            """
        )

        if PLUGIN_MATCHING_COLUMNS.issubset(get_columns(connection, cursor, PLUGIN_IMPORT_RECORD_TABLE)):
            cursor.execute(
                f"""
                UPDATE {ImportRecord._meta.db_table} AS record
                SET
                    match_method = CASE
                        WHEN plugin.match_method = ANY(%s) THEN plugin.match_method ELSE 'legacy'
                    END,
                    catalog_values = COALESCE(plugin.ndx_values::jsonb, '{{}}'::jsonb) || record.catalog_values,
                    pinned_fields = ARRAY(
                        SELECT jsonb_array_elements_text(COALESCE(plugin.pinned_fields::jsonb, '[]'))
                    ),
                    conflicts = ARRAY(
                        SELECT jsonb_array_elements_text(COALESCE(plugin.conflicts::jsonb, '[]'))
                    )
                FROM {PLUGIN_IMPORT_RECORD_TABLE} AS plugin
                WHERE plugin.id = record.id AND plugin.ndx_id = record.ndx_id
                """,
                [list(MATCH_METHODS)],
            )

        if PLUGIN_MANUFACTURER_MAP_TABLE in tables:
            # Skip any mapping whose name (ignoring case) is already mapped
            cursor.execute(
                f"""
                INSERT INTO {ManufacturerMapping._meta.db_table} (created, last_updated, name, manufacturer_id)
                SELECT DISTINCT ON (LOWER(plugin.ndx_manufacturer))
                    plugin.created, plugin.last_updated, plugin.ndx_manufacturer, plugin.manufacturer_id
                FROM {PLUGIN_MANUFACTURER_MAP_TABLE} AS plugin
                WHERE plugin.manufacturer_id IN (SELECT id FROM {Manufacturer._meta.db_table})
                    AND NOT EXISTS (
                        SELECT 1 FROM {ManufacturerMapping._meta.db_table} AS mapping
                        WHERE LOWER(mapping.name) = LOWER(plugin.ndx_manufacturer)
                    )
                ORDER BY LOWER(plugin.ndx_manufacturer), plugin.id
                """
            )


def migrate_permissions(apps, schema_editor):
    """
    Extend permissions which apply to the plugin's manufacturer mapping model to ManufacturerMapping. Permissions with
    constraints are skipped, as their constraints may not be valid for the new model.
    """
    ContentType = apps.get_model('contenttypes', 'ContentType')
    ObjectPermission = apps.get_model('users', 'ObjectPermission')
    db_alias = schema_editor.connection.alias

    plugin_ct = ContentType.objects.using(db_alias).filter(app_label='netbox_ndx', model='ndxmanufacturermap').first()
    if plugin_ct is None:
        return
    permissions = ObjectPermission.objects.using(db_alias).filter(object_types=plugin_ct)
    if not permissions.exists():
        return
    # The content type for a new model is not created until migrations have completed
    content_type, _ = ContentType.objects.using(db_alias).get_or_create(app_label='ndx', model='manufacturermapping')
    for permission in permissions:
        if permission.constraints:
            logger.warning(
                f"Permission {permission.name} (ID {permission.pk}) has constraints and has not been extended to "
                f"ndx.manufacturermapping; update it manually."
            )
            continue
        permission.object_types.add(content_type)


class Migration(migrations.Migration):

    dependencies = [
        ('ndx', '0004_matching'),
    ]

    operations = [
        migrations.RunPython(
            code=mark_legacy_records,
            reverse_code=migrations.RunPython.noop,
        ),
        migrations.RunPython(
            code=import_plugin_data,
            reverse_code=migrations.RunPython.noop,
        ),
        migrations.RunPython(
            code=migrate_permissions,
            reverse_code=migrations.RunPython.noop,
        ),
    ]
