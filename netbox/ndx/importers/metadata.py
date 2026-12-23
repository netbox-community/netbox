import logging

from django.contrib.contenttypes.models import ContentType
from django.db import IntegrityError, router, transaction
from django.utils import timezone
from django.utils.translation import gettext as _

from ndx.choices import FieldChoices, ImportRecordSourceChoices, ImportRecordStatusChoices
from ndx.field_tracking import get_field_states, get_managed_values, resolve_unit_choices
from ndx.utils import can_change
from utilities.exceptions import AbortRequest, PermissionsViolation

from .base import ImportSkipped, get_importer
from .utils import enforce_object_permission, save_form, upsert

__all__ = (
    'acknowledge_retired_entry',
    'apply_catalog_values',
    'get_import_record',
    'get_other_record',
    'get_tracked_object',
    'set_pinned_fields',
    'update_enrichment',
    'update_import_record',
    'update_pinned_fields',
)

logger = logging.getLogger('netbox.ndx.importers')

# Enrichment fields populated from each section of the catalog's enrichment data
ENRICHMENT_FIELDS = {
    'thermal': ('tdp_watts', 'airflow_cfm', 'cooling_type'),
    'lifecycle': ('ga_date', 'eol_announced', 'eos_date', 'eosw_date', 'eosec_date', 'last_support_date'),
    'environmental': (
        'max_operating_temp_c', 'min_operating_temp_c', 'max_operating_humidity', 'min_operating_humidity',
        'max_operating_altitude_m', 'ingress_protection', 'mtbf_hours',
    ),
    'operational': ('typical_power_draw_watts', 'max_power_draw_watts', 'noise_level_dba'),
}
ENRICHMENT_FLAGS = ('lifecycle', 'thermal', 'environmental', 'operational', 'platform', 'snmp')


def get_import_record(ndx_id):
    """
    Return the import record for a catalog entry, if any.
    """
    from ndx.models import ImportRecord

    return ImportRecord.objects.filter(ndx_id=ndx_id).first()


def get_tracked_object(importer, ndx_id):
    """
    Return the existing object tracked by the import record for a catalog entry, if any.
    """
    from ndx.models import ImportRecord

    record = ImportRecord.objects.filter(
        ndx_id=ndx_id,
        object_type=ContentType.objects.get_for_model(importer.model),
    ).first()
    if record is None:
        return None
    return importer.model.objects.filter(pk=record.object_id).first()


def get_other_record(obj, ndx_id):
    """
    Return the import record of a different catalog entry which tracks the given object, if any.
    """
    from ndx.models import ImportRecord

    return ImportRecord.objects.filter(
        object_type=ContentType.objects.get_for_model(obj),
        object_id=obj.pk,
    ).exclude(ndx_id=ndx_id).first()


def update_import_record(obj, ndx_id, entry, checksums, result):
    """
    Create or update the ImportRecord tracking an imported object.
    """
    from ndx.models import ImportRecord

    vendor_slug = ndx_id.partition('/')[0]
    source = entry.get('source', '')
    if source not in ImportRecordSourceChoices.values():
        source = ''
    if result.component_errors:
        # Omitting the checksum keeps a partial import from being marked current by the next sync
        checksum = ''
        status = ImportRecordStatusChoices.STATUS_CHECK_REQUIRED
    else:
        # A record imported without a checksum can't be compared with the catalog until it is next synced
        checksum = checksums.get(vendor_slug, '')
        status = ImportRecordStatusChoices.STATUS_CURRENT if checksum else ImportRecordStatusChoices.STATUS_UNKNOWN
    try:
        with transaction.atomic(using=router.db_for_write(ImportRecord)):
            record, _created = upsert(
                ImportRecord,
                {'ndx_id': ndx_id},
                {
                    'object_type': ContentType.objects.get_for_model(obj),
                    'object_id': obj.pk,
                    'entry_type': result.entry_type,
                    'vendor_slug': vendor_slug,
                    'source': source,
                    'checksum': checksum,
                    'status': status,
                    'last_imported': timezone.now(),
                    'match_method': result.match_method,
                    **result.record_fields,
                },
                warnings=result.warnings,
            )
    except IntegrityError:
        # The object was tracked by another catalog entry (e.g. by a concurrent import) after it was checked
        if (other := get_other_record(obj, ndx_id)) is None:
            raise
        raise ImportSkipped(_("{object} is already tracked by catalog entry {ndx_id}.").format(
            object=obj, ndx_id=other.ndx_id
        ))
    return record


def acknowledge_retired_entry(ndx_id, checksums, user):
    """
    Mark the import record (if any) of a retired catalog entry which can't be updated as current, so that it isn't
    repeatedly offered for update. Like a catalog sync, this is not change-logged.
    """
    record = get_import_record(ndx_id)
    if record is None or not (checksum := checksums.get(record.vendor_slug)):
        return
    if record.object is not None and not can_change(user, record.object):
        return
    type(record).objects.filter(pk=record.pk).update(
        checksum=checksum, status=ImportRecordStatusChoices.STATUS_CURRENT
    )


def update_enrichment(record, entry, result):
    """
    Create or update the Enrichment (and its Provenance) for an import record from the catalog's enrichment data,
    which is present only for tokens entitled to it.
    """
    from ndx.models import Enrichment

    data = entry.get('enrichment') or {}
    if not data and not result.enrichment_fields:
        return None

    values = {}
    if data:
        for section, fields in ENRICHMENT_FIELDS.items():
            section_data = data.get(section) or {}
            values.update({name: section_data.get(name) for name in fields})
        extensions = data.get('extensions') or {}
        platform = extensions.get('platform') or {}
        snmp = extensions.get('snmp') or {}
        flags = entry.get('enrichment_flags') or {}
        values.update({
            'nos': platform.get('nos'),
            'nos_family': platform.get('nos_family'),
            'api_types': platform.get('api_types') or [],
            'snmp_sys_object_id': snmp.get('sys_object_id'),
            'snmp_vendor_oid_prefix': snmp.get('vendor_oid_prefix'),
            'extensions': extensions,
            **{f'has_{flag}': bool(flags.get(flag)) for flag in ENRICHMENT_FLAGS},
        })
    values.update(result.enrichment_fields)

    enrichment, _created = upsert(Enrichment, {'import_record': record}, values, warnings=result.warnings)
    # An empty list removes any existing provenance, whereas an omitted key leaves it unchanged
    if isinstance(data.get('provenance'), list):
        update_provenance(enrichment, data['provenance'], result)
    return enrichment


def update_provenance(enrichment, provenance, result):
    """
    Reconcile an enrichment's provenance entries with the catalog's. Entries are identified by field path.
    """
    from ndx.models import Provenance

    max_length = Provenance._meta.get_field('field').max_length
    fields = set()
    for item in provenance:
        if not isinstance(item, dict):
            continue
        field = str(item.get('field') or '')
        if not field:
            msg = f"{Provenance._meta.verbose_name}: rejected entry without a field"
        elif len(field) > max_length:
            msg = f"{Provenance._meta.verbose_name}: rejected field {field!r} (exceeds maximum length of {max_length})"
        else:
            msg = None
        if msg:
            logger.warning(msg)
            result.warnings.append(msg)
            continue
        fields.add(field)
        upsert(
            Provenance,
            {'enrichment': enrichment, 'field': field},
            {
                'source': item.get('source'),
                'type': item.get('type'),
                'confidence': item.get('confidence'),
                'retrieved': item.get('retrieved'),
                'note': item.get('note'),
            },
            warnings=result.warnings,
        )

    # Remove provenance for fields the catalog no longer lists
    Provenance.objects.filter(enrichment=enrichment).exclude(field__in=fields).delete()


def lock_import_record(record):
    """
    Return the current copy of an import record, locked for update. Raises AbortRequest if the record has since been
    deleted or linked to a different object. Must be called within a transaction.
    """
    current = type(record).objects.select_for_update().filter(pk=record.pk).first()
    if current is None or (current.object_type_id, current.object_id) != (record.object_type_id, record.object_id):
        raise AbortRequest(_(
            "Import record {ndx_id} has been deleted or linked to a different object since it was loaded. Reload it "
            "and try again."
        ).format(ndx_id=record.ndx_id))
    return current


def set_pinned_fields(record, fields):
    """
    Replace the pinned fields of an import record, and update its conflicts. Returns the current copy of the record.
    """
    return _save_pinned_fields(record, lambda pinned: set(fields))


def update_pinned_fields(record, pin=(), unpin=()):
    """
    Pin and/or unpin fields of an import record, and update its conflicts. Returns the current copy of the record.
    """
    return _save_pinned_fields(record, lambda pinned: (pinned | set(pin)) - set(unpin))


def _save_pinned_fields(record, get_fields):
    with transaction.atomic(using=router.db_for_write(type(record))):
        record = lock_import_record(record)
        record.snapshot()
        record.pinned_fields = sorted(get_fields(set(record.pinned_fields)))
        record.refresh_conflicts()
        record.full_clean()
        record.save(update_fields=['pinned_fields', 'conflicts', 'last_updated'])
    return record


def apply_catalog_values(record, names, user):
    """
    Replace the local values of the given fields of an import record's object with the catalog's values (as of the last
    import), and unpin the fields. If `names` is None, values are applied to all fields which differ, except any which
    can't be applied. A measurement and its unit are applied together if the units differ. Returns the names of the
    fields to which values were applied.

    Raises AbortRequest if the record's object or the catalog's values have since changed such that the fields can't be
    applied, PermissionsViolation if the user may not modify the object, or ValidationError if a value is invalid.
    """
    from ndx.signals import importing

    from .dcim import to_python_values

    model = record.object_type.model_class()
    with (
        transaction.atomic(using=router.db_for_write(model)),
        transaction.atomic(using=router.db_for_write(type(record))),
    ):
        # Lock the object before its record, as when importing an entry
        obj = model.objects.select_for_update(of=('self',)).filter(pk=record.object_id).first()
        record = lock_import_record(record)
        if obj is None:
            raise AbortRequest(_("The object tracked by this import record no longer exists."))
        states = {state.name: state for state in get_field_states(obj, record)}
        if unknown := sorted(set(names or ()) - set(states)):
            raise AbortRequest(_("Unknown fields: {fields}").format(fields=', '.join(unknown)))
        requested = [name for name, state in states.items() if state.differs] if names is None else names
        choices, blocked = resolve_unit_choices(
            obj, record, get_managed_values(record.catalog_values),
            dict.fromkeys(requested, FieldChoices.CHOICE_CATALOG)
        )
        if names is not None and (held := [name for name in names if name in blocked and not states[name].equal]):
            raise AbortRequest(_(
                "The catalog's unit can't be applied to {fields}, as the catalog doesn't supply a value for "
                "{retained}, which uses the same unit."
            ).format(
                fields=', '.join(str(model._meta.get_field(name).verbose_name) for name in held),
                retained=', '.join(str(model._meta.get_field(name).verbose_name) for name in blocked[held[0]]),
            ))
        names = list(choices)

        if fields := [name for name in names if not states[name].equal]:
            if not user.has_perm(f'{model._meta.app_label}.change_{model._meta.model_name}'):
                raise PermissionsViolation()
            enforce_object_permission(obj, user, 'change')
            values = to_python_values(model, {name: record.catalog_values[name] for name in fields})
            # The record's conflicts are updated (once) below
            with importing():
                save_form(
                    get_importer(record.entry_type).form_class,
                    # A null value clears the field (the form ignores a null value)
                    {name: '' if value is None else value for name, value in values.items()},
                    obj,
                    user=user,
                    protected=fields,
                    label=model._meta.verbose_name,
                )
            enforce_object_permission(obj, user, 'change')
        update_pinned_fields(record, unpin=names)
    return names
