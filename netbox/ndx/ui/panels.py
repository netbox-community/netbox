from urllib.parse import urlsplit

from django.contrib.contenttypes.models import ContentType
from django.utils.translation import gettext_lazy as _

from netbox.ui import attrs, panels
from utilities.data import resolve_attr_path

__all__ = (
    'EnrichmentEnvironmentalPanel',
    'EnrichmentExtensionsPanel',
    'EnrichmentLifecyclePanel',
    'EnrichmentPlatformPanel',
    'EnrichmentPowerThermalPanel',
    'ImportRecordAttributesPanel',
    'ImportRecordFieldsPanel',
    'ImportRecordPanel',
    'ManufacturerMappingPanel',
)


class ImportRecordAttributesPanel(panels.ObjectAttributesPanel):
    title = _('Import Record')
    object = attrs.GenericForeignKeyAttr('object', linkify=True)
    ndx_id = attrs.TextAttr('ndx_id', label=_('NDX ID'), style='font-monospace', copy_button=True)
    entry_type = attrs.TextAttr('entry_type', label=_('Entry type'))
    vendor_slug = attrs.TextAttr('vendor_slug', label=_('Vendor slug'))
    source = attrs.ChoiceAttr('source')
    checksum = attrs.TextAttr('checksum', style='font-monospace')
    status = attrs.ChoiceAttr('status')
    match_method = attrs.ChoiceAttr('match_method', label=_('Match method'))
    pinned_fields = attrs.ArrayAttr('pinned_fields', label=_('Pinned fields'))
    last_imported = attrs.DateTimeAttr('last_imported', label=_('Last imported'))


class ImportRecordFieldsPanel(panels.ObjectPanel):
    """
    Compares the fields of the object tracked by an import record with the catalog's values (as of the last import).
    """
    template_name = 'ndx/panels/import_record_fields.html'
    title = _('Catalog Values')

    def get_context(self, context):
        from ndx.field_tracking import get_field_states
        from ndx.ui.fields import get_field_rows
        from ndx.utils import can_change, can_view

        ctx = super().get_context(context)
        user = ctx['request'].user
        record = ctx['object']
        obj = record.object if record is not None else None
        # The fields of an object which the user may not view are not displayed
        if obj is not None and not can_view(user, obj):
            obj = None
        rows = get_field_rows(obj, get_field_states(obj, record)) if obj is not None else []
        can_change_record = record is not None and user.has_perm('ndx.change_importrecord') and can_change(user, record)
        return {
            **ctx,
            'record': record,
            'tracked_object': obj,
            'rows': rows,
            'differs': any(row['state'].differs for row in rows),
            'applicable': any(row['state'].differs and not row['state'].blocked_by for row in rows),
            'can_change': can_change_record,
            # Applying the catalog's values modifies the object as well
            'can_apply': can_change_record and obj is not None and can_change(user, obj),
            'return_url': ctx['request'].get_full_path(),
        }

    def should_render(self, context):
        # An importer need not record the catalog's values
        return context['tracked_object'] is not None and (
            bool(context['rows']) or context['record'].awaiting_comparison
        )


class ManufacturerMappingPanel(panels.ObjectAttributesPanel):
    title = _('Manufacturer Mapping')
    name = attrs.TextAttr('name')
    manufacturer = attrs.RelatedObjectAttr('manufacturer', linkify=True)


class EnrichmentPanel(panels.ObjectAttributesPanel):
    """
    Base class for panels displaying an import record's enrichment data (if any).
    """
    accessor = 'object.enrichment'

    def get_context(self, context):
        if resolve_attr_path(context, self.accessor) is None:
            return {'object': None}
        return super().get_context(context)

    def should_render(self, context):
        return context.get('object') is not None


class EnrichmentLifecyclePanel(EnrichmentPanel):
    title = _('Lifecycle')
    ga_date = attrs.TextAttr('ga_date', label=_('General availability'))
    eol_announced = attrs.TextAttr('eol_announced', label=_('End of life announced'))
    eos_date = attrs.TextAttr('eos_date', label=_('End of sale'))
    eosw_date = attrs.TextAttr('eosw_date', label=_('End of software maintenance'))
    eosec_date = attrs.TextAttr('eosec_date', label=_('End of security updates'))
    last_support_date = attrs.TextAttr('last_support_date', label=_('Last date of support'))


class EnrichmentPowerThermalPanel(EnrichmentPanel):
    title = _('Power & Thermal')
    typical_power_draw_watts = attrs.NumericAttr('typical_power_draw_watts', label=_('Typical power draw (W)'))
    max_power_draw_watts = attrs.NumericAttr('max_power_draw_watts', label=_('Maximum power draw (W)'))
    power_capacity_watts = attrs.NumericAttr('power_capacity_watts', label=_('Power capacity (W)'))
    tdp_watts = attrs.NumericAttr('tdp_watts', label=_('Thermal design power (W)'))
    airflow_cfm = attrs.NumericAttr('airflow_cfm', label=_('Airflow (cubic feet per minute)'))
    cooling_type = attrs.TextAttr('cooling_type', label=_('Cooling type'))
    noise_level_dba = attrs.NumericAttr('noise_level_dba', label=_('Noise level (dBA)'))


class EnrichmentEnvironmentalPanel(EnrichmentPanel):
    title = _('Environmental')
    min_operating_temp_c = attrs.NumericAttr('min_operating_temp_c', label=_('Minimum temperature (°C)'))
    max_operating_temp_c = attrs.NumericAttr('max_operating_temp_c', label=_('Maximum temperature (°C)'))
    min_operating_humidity = attrs.NumericAttr('min_operating_humidity', label=_('Minimum humidity (%)'))
    max_operating_humidity = attrs.NumericAttr('max_operating_humidity', label=_('Maximum humidity (%)'))
    max_operating_altitude_m = attrs.NumericAttr('max_operating_altitude_m', label=_('Maximum altitude (m)'))
    ingress_protection = attrs.TextAttr('ingress_protection', label=_('Ingress protection'))
    mtbf_hours = attrs.NumericAttr('mtbf_hours', label=_('Mean time between failures (hours)'))


class EnrichmentPlatformPanel(EnrichmentPanel):
    title = _('Platform')
    nos = attrs.TextAttr('nos', label=_('Network OS'))
    nos_family = attrs.TextAttr('nos_family', label=_('Network OS family'))
    api_types = attrs.ArrayAttr('api_types', label=_('API types'))
    snmp_sys_object_id = attrs.TextAttr(
        'snmp_sys_object_id', label=_('SNMP sysObjectID'), style='font-monospace', copy_button=True
    )
    snmp_vendor_oid_prefix = attrs.TextAttr(
        'snmp_vendor_oid_prefix', label=_('SNMP vendor OID prefix'), style='font-monospace'
    )


class EnrichmentExtensionsPanel(panels.JSONPanel):
    """
    Displays the protocol extension data (if any) of an import record's enrichment.
    """
    def __init__(self, **kwargs):
        super().__init__('extensions', accessor='object.enrichment', title=_('Extensions'), **kwargs)

    def should_render(self, context):
        return bool(context.get('data'))


def get_datasheet_url(enrichment):
    """
    Return the URL of the vendor data sheet cited by an enrichment's provenance, if any.
    """
    sources = enrichment.provenance.filter(type='vendor_datasheet').values_list('source', flat=True)
    return next((source for source in sources if is_web_url(source)), None)


def is_web_url(value):
    """
    Return True if the given value is a valid HTTP(S) URL.
    """
    try:
        return urlsplit(value).scheme in ('http', 'https')
    except ValueError:
        return False


class ImportRecordPanel(panels.ObjectPanel):
    """
    Summarizes the NDX import record (if any) for an object such as a device type.
    """
    template_name = 'ndx/panels/import_record.html'
    title = _('NetBox Data Exchange')

    def get_context(self, context):
        from ndx.constants import UPGRADE_URL, WEB_URL
        from ndx.jobs import get_last_sync_job
        from ndx.models import ImportRecord
        from ndx.utils import is_enabled

        ctx = super().get_context(context)
        obj = ctx['object']
        user = ctx['request'].user
        record = ImportRecord.objects.restrict(user, 'view').filter(
            object_type=ContentType.objects.get_for_model(obj),
            object_id=obj.pk,
        ).select_related('enrichment').first() if obj is not None else None
        enrichment = getattr(record, 'enrichment', None) if record else None
        # The token's tier is determined by the most recent catalog sync
        tier = None
        if record is not None and is_enabled() and (job := get_last_sync_job()) and isinstance(job.data, dict):
            tier = job.data.get('tier')
        # An object which has not been imported may be found in the catalog by its part number or model name
        catalog_search = None
        if record is None and obj is not None and is_enabled() and user.has_perm('ndx.view_importrecord'):
            catalog_search = getattr(obj, 'part_number', None) or obj.model
        return {
            **ctx,
            'record': record,
            'enrichment': enrichment,
            'datasheet_url': get_datasheet_url(enrichment) if enrichment else None,
            'ndx_web_url': WEB_URL,
            'free_tier': tier == 'free',
            'upgrade_url': UPGRADE_URL,
            'catalog_search': catalog_search,
        }

    def should_render(self, context):
        return context.get('record') is not None or bool(context.get('catalog_search'))
