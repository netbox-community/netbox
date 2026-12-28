import math

from django.core.exceptions import FieldDoesNotExist
from django.utils.text import capfirst
from django.utils.translation import gettext_lazy as _

from .client import error_of

__all__ = (
    'COMPONENT_TABLES',
    'COVERAGE_CATEGORIES',
    'annotate_entries',
    'annotate_matches',
    'get_component_tables',
    'get_coverage',
    'get_rename',
    'redact_preview',
    'search_catalog',
)

# Enrichment categories reported by the catalog, in display order
COVERAGE_CATEGORIES = (
    ('lifecycle', _('Lifecycle')),
    ('thermal', _('Thermal')),
    ('environmental', _('Environmental')),
    ('operational', _('Operational')),
    ('platform', _('Platform')),
    ('snmp', _('SNMP')),
    ('gnmi', _('gNMI')),
    ('netconf', _('NETCONF')),
    ('redfish', _('Redfish')),
    ('modbus', _('Modbus')),
    ('imagery', _('Imagery')),
)


# Component templates displayed for a catalog entry, mapped to their titles and columns
COMPONENT_TABLES = {
    'interfaces': (_('Interfaces'), ('name', 'label', 'type', 'mgmt_only', 'poe_mode', 'poe_type')),
    'console-ports': (_('Console Ports'), ('name', 'label', 'type')),
    'console-server-ports': (_('Console Server Ports'), ('name', 'label', 'type')),
    'power-ports': (_('Power Ports'), ('name', 'label', 'type', 'maximum_draw', 'allocated_draw')),
    'power-outlets': (_('Power Outlets'), ('name', 'label', 'type', 'power_port', 'feed_leg')),
    'cooling-intakes': (
        _('Cooling Intakes'), ('name', 'label', 'type', 'diameter', 'diameter_unit', 'max_flow', 'max_flow_unit')
    ),
    'cooling-outflows': (
        _('Cooling Outflows'), ('name', 'label', 'type', 'diameter', 'diameter_unit', 'cooling_intake')
    ),
    'front-ports': (_('Front Ports'), ('name', 'label', 'type', 'positions')),
    'rear-ports': (_('Rear Ports'), ('name', 'label', 'type', 'positions')),
    'port-mappings': (
        _('Port Mappings'), ('front_port', 'front_port_position', 'rear_port', 'rear_port_position')
    ),
    'module-bays': (_('Module Bays'), ('name', 'label', 'position')),
    'device-bays': (_('Device Bays'), ('name', 'label')),
    'inventory-items': (_('Inventory Items'), ('name', 'label', 'manufacturer', 'part_id', 'role')),
}


def get_component_tables(importer, dtl):
    """
    Return the component templates defined by a catalog entry, as they would be imported, for display. Each is a
    dictionary with the component type's title, columns (as (field, label) tuples), and rows.
    """
    from .importers.dcim import normalize_dtl

    component_forms = getattr(importer, 'component_forms', None) or {}
    dtl = normalize_dtl(dtl)[0]
    components = []
    for key, form_class in component_forms.items():
        if key not in COMPONENT_TABLES or not (rows := [row for row in dtl.get(key) or [] if isinstance(row, dict)]):
            continue
        title, fields = COMPONENT_TABLES[key]
        model = form_class._meta.model
        columns = []
        for name in fields:
            try:
                label = capfirst(model._meta.get_field(name).verbose_name)
            except FieldDoesNotExist:
                label = name
            columns.append((name, label))
        components.append({'key': key, 'title': title, 'columns': columns, 'rows': rows})
    return components


def annotate_entries(entries, user):
    """
    Attach each catalog entry's NDX ID and local import record (if any) using a single query.
    """
    from .models import ImportRecord

    for entry in entries:
        entry['ndx_id'] = f"{entry.get('vendor_slug')}/{entry.get('slug')}"
    records = ImportRecord.objects.restrict(user, 'view').filter(ndx_id__in=[e['ndx_id'] for e in entries])
    records = {record.ndx_id: record for record in records}
    for entry in entries:
        entry['import_record'] = records.get(entry['ndx_id'])
    return entries


def annotate_matches(entries, user):
    """
    Attach the existing object (if any) to which each catalog entry without a (visible) import record would be
    matched, using a fixed number of queries per type of entry. An object which the user may not view is omitted.
    """
    from .importers import get_importer
    from .importers.dcim import DCIMTypeImporter
    from .importers.matching import redact_match, resolve_entries

    groups = {}
    for entry in entries:
        entry['match'] = None
        importer = get_importer(entry.get('type') or 'device-type')
        if entry.get('import_record') is None and isinstance(importer, DCIMTypeImporter):
            groups.setdefault(importer.model, []).append(entry)

    for model, group in groups.items():
        matches = resolve_entries(model, group)
        pks = [match.obj.pk for match in matches if match.obj is not None]
        visible = set(model.objects.restrict(user, 'view').filter(pk__in=pks).values_list('pk', flat=True))
        for entry, match in zip(group, matches):
            redact_match(match, user)
            if match.obj is not None and match.obj.pk not in visible:
                match.obj = None
                match.hidden = True
            entry['match'] = match
    return entries


def redact_preview(preview, user):
    """
    Remove the details of a matched object which the user may not view from an ImportPreview (along with any such
    object named by the reason the match is blocked). Returns True if the matched object is hidden (in which case the
    caller must not display it).
    """
    from .importers.matching import redact_match
    from .utils import can_view

    redact_match(preview.match, user)
    obj = preview.match.obj
    if obj is None or can_view(user, obj):
        return False
    preview.states = []
    preview.values = {}
    preview.templates = []
    preview.components = []
    preview.former_name = ''
    preview.usage = 0
    preview.hash = ''
    return True


def get_rename(preview, entry):
    """
    Return the catalog's model name for the object matched by an ImportPreview, if the object has a different name.
    The name is omitted if the object's local name has been pinned.
    """
    from .field_tracking import KEEP_NAME_PIN, has_model_name
    from .utils import normalize

    if (obj := preview.match.obj) is None or not has_model_name(obj):
        return ''
    record = preview.match.tracking
    if record is not None and KEEP_NAME_PIN in record.pinned_fields:
        return ''
    name = (entry.get('model') or '').strip()
    if preview.former_name or (record is not None and normalize(obj.model) != normalize(name)):
        return name
    return ''


def get_coverage(entry):
    """
    Return the catalog's enrichment coverage for an entry as a list of (label, percentage) tuples.
    """
    coverage = entry.get('enrichment_coverage') or {}
    flags = entry.get('enrichment_flags') or {}
    rows = []
    for key, label in COVERAGE_CATEGORIES:
        if key in coverage:
            ratio = coverage.get(key) or 0
        else:
            ratio = 1 if flags.get(key) else 0
        rows.append((label, round(ratio * 100)))
    return rows


def search_catalog(client, user, page, per_page, **params):
    """
    Retrieve a single page of catalog search results. Returns a tuple of the (annotated) entries, the total number
    of results, the page number, and the NDXError if the search failed. A page beyond the last page of results is
    replaced by the last page.
    """
    response = client.search(offset=(page - 1) * per_page, limit=per_page, **params)
    if error := error_of(response):
        return [], 0, 1, error
    total = response.get('total') or 0
    if page > (last_page := max(math.ceil(total / per_page), 1)):
        return search_catalog(client, user, last_page, per_page, **params)
    return annotate_entries(response.get('results') or [], user), total, page, None
