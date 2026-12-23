from collections.abc import Mapping

from django.utils.translation import gettext as _
from rest_framework import serializers

from core.api.serializers import JobSerializer
from dcim.api.serializers import ManufacturerSerializer
from ndx.choices import FieldChoices, ImportRecordMatchChoices, ImportRecordSourceChoices, ImportRecordStatusChoices
from ndx.field_tracking import KEEP_NAME_PIN, get_managed_values
from ndx.importers.metadata import set_pinned_fields
from ndx.models import Enrichment, ImportRecord, ManufacturerMapping, Provenance
from netbox.api.fields import ChoiceField, ContentTypeField
from netbox.api.gfk_fields import GFKSerializerField
from netbox.api.serializers import BaseModelSerializer, ChangeLogMessageSerializer, ValidatedModelSerializer

__all__ = (
    'ApplyCatalogValuesSerializer',
    'CatalogImportRequestSerializer',
    'CatalogImportResultSerializer',
    'EnrichmentSerializer',
    'ImportRecordSerializer',
    'ManufacturerMappingSerializer',
    'ProvenanceSerializer',
    'SyncStatusSerializer',
)


class ProvenanceSerializer(BaseModelSerializer):

    class Meta:
        model = Provenance
        fields = [
            'id', 'display', 'field', 'source', 'type', 'confidence', 'retrieved', 'note', 'created', 'last_updated',
        ]
        read_only_fields = fields
        brief_fields = ('id', 'display', 'field', 'source', 'confidence')


class EnrichmentSerializer(BaseModelSerializer):
    import_record = serializers.PrimaryKeyRelatedField(
        read_only=True
    )
    provenance = ProvenanceSerializer(
        many=True,
        read_only=True,
        nested=True,
        fields=('id', 'field', 'source', 'type', 'confidence', 'retrieved', 'note')
    )

    class Meta:
        model = Enrichment
        fields = [
            'id', 'url', 'display', 'import_record', 'tdp_watts', 'airflow_cfm', 'cooling_type',
            'ga_date', 'eol_announced', 'eos_date', 'eosw_date', 'eosec_date', 'last_support_date',
            'max_operating_temp_c', 'min_operating_temp_c', 'max_operating_humidity', 'min_operating_humidity',
            'max_operating_altitude_m', 'ingress_protection', 'mtbf_hours', 'typical_power_draw_watts',
            'max_power_draw_watts', 'noise_level_dba', 'power_capacity_watts', 'nos', 'nos_family', 'api_types',
            'snmp_sys_object_id', 'snmp_vendor_oid_prefix', 'has_lifecycle', 'has_thermal', 'has_environmental',
            'has_operational', 'has_platform', 'has_snmp', 'extensions', 'provenance', 'created', 'last_updated',
        ]
        read_only_fields = fields
        brief_fields = ('id', 'url', 'display', 'import_record')


class ImportRecordSerializer(BaseModelSerializer):
    object_type = ContentTypeField(
        read_only=True
    )
    object = GFKSerializerField(
        read_only=True,
        allow_missing_serializer=True
    )
    source = ChoiceField(
        choices=ImportRecordSourceChoices,
        read_only=True
    )
    status = ChoiceField(
        choices=ImportRecordStatusChoices,
        read_only=True
    )
    enrichment = EnrichmentSerializer(
        nested=True,
        read_only=True,
        allow_null=True
    )
    match_method = ChoiceField(
        choices=ImportRecordMatchChoices,
        read_only=True
    )
    pinned_fields = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text=_(
            'Fields whose local values are kept when they differ from the catalog. Each must be a field for which a '
            'catalog value has been imported, or "model" (to keep the local name if the catalog renames the object).'
        )
    )

    class Meta:
        model = ImportRecord
        fields = [
            'id', 'url', 'display_url', 'display', 'object_type', 'object_id', 'object', 'ndx_id', 'entry_type',
            'vendor_slug', 'source', 'checksum', 'status', 'match_method', 'catalog_values', 'pinned_fields',
            'conflicts', 'last_imported', 'enrichment', 'created', 'last_updated',
        ]
        read_only_fields = [field for field in fields if field != 'pinned_fields']
        brief_fields = ('id', 'url', 'display', 'ndx_id', 'object_type', 'object_id', 'status')

    def validate_pinned_fields(self, value):
        valid_fields = {KEEP_NAME_PIN}
        if self.instance:
            # A field remains pinned if the catalog no longer supplies its value
            valid_fields.update(get_managed_values(self.instance.catalog_values), self.instance.pinned_fields)
        if invalid := sorted(set(value) - valid_fields):
            raise serializers.ValidationError(
                _("No catalog values have been imported for these fields: {fields}").format(fields=', '.join(invalid))
            )
        return sorted(set(value))

    def update(self, instance, validated_data):
        # Only the pinned fields (and the conflicts they affect) may be modified
        if 'pinned_fields' in validated_data:
            return set_pinned_fields(instance, validated_data['pinned_fields'])
        return instance


class ManufacturerMappingSerializer(ChangeLogMessageSerializer, ValidatedModelSerializer):
    manufacturer = ManufacturerSerializer(
        nested=True
    )

    class Meta:
        model = ManufacturerMapping
        fields = [
            'id', 'url', 'display_url', 'display', 'name', 'manufacturer', 'created', 'last_updated',
        ]
        brief_fields = ('id', 'url', 'display', 'name')


class StrictSerializer(serializers.Serializer):
    """
    A serializer which rejects unknown keys, for requests whose omitted parameters have significant defaults.
    """
    def to_internal_value(self, data):
        if isinstance(data, Mapping) and (unknown := set(data) - set(self.fields)):
            raise serializers.ValidationError({key: [_("Unknown parameter.")] for key in sorted(unknown, key=str)})
        return super().to_internal_value(data)


class ApplyCatalogValuesSerializer(StrictSerializer):
    fields = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text=_('The fields to which catalog values are applied (by default, all fields which differ)')
    )


#
# Catalog operations
#

class CatalogImportRequestSerializer(StrictSerializer):
    ndx_ids = serializers.ListField(
        child=serializers.CharField(),
        allow_empty=False,
        help_text='Catalog entries to import, identified as "<vendor_slug>/<slug>"'
    )
    target_id = serializers.IntegerField(
        required=False,
        help_text='The ID of an existing object to which a single entry is imported (in place of any automatic match)'
    )
    choices = serializers.DictField(
        child=serializers.ChoiceField(choices=FieldChoices.values()),
        required=False,
        help_text=(
            'For a single entry, a mapping of fields whose local values differ from the catalog to "local" (to keep '
            'and pin the local value) or "catalog" (to use the catalog value)'
        )
    )

    def validate(self, data):
        if ('target_id' in data or data.get('choices')) and len(data['ndx_ids']) != 1:
            raise serializers.ValidationError(_("A target and choices may be specified only for a single entry."))
        return data


class CatalogImportResultSerializer(serializers.Serializer):
    ndx_id = serializers.CharField()
    entry_type = serializers.CharField()
    name = serializers.CharField()
    status = serializers.ChoiceField(choices=('created', 'updated', 'skipped', 'failed'))
    object_type = serializers.CharField(allow_null=True)
    object_id = serializers.IntegerField(allow_null=True)
    message = serializers.CharField()
    match_method = serializers.CharField(allow_null=True)
    candidates = serializers.ListField(child=serializers.DictField())
    conflicts = serializers.ListField(child=serializers.CharField())
    errors = serializers.ListField(child=serializers.CharField())
    warnings = serializers.ListField(child=serializers.CharField())
    component_errors = serializers.ListField(child=serializers.CharField())
    image_errors = serializers.ListField(child=serializers.CharField())
    notes = serializers.ListField(child=serializers.CharField())
    templates_added = serializers.ListField(child=serializers.CharField())
    templates_updated = serializers.ListField(child=serializers.CharField())
    templates_renamed = serializers.ListField(child=serializers.CharField())
    templates_removed = serializers.ListField(child=serializers.CharField())


class SyncStatusSerializer(serializers.Serializer):
    enabled = serializers.BooleanField()
    imported_count = serializers.IntegerField()
    check_required = serializers.IntegerField()
    unknown = serializers.IntegerField()
    last_sync = JobSerializer(nested=True, allow_null=True, fields=(
        'id', 'url', 'display', 'status', 'created', 'completed', 'data', 'error',
    ))
