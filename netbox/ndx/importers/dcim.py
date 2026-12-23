import copy
import json
import logging
from collections import Counter
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import FieldDoesNotExist, ValidationError
from django.core.files.base import ContentFile
from django.db import models, router, transaction
from django.db.models import ProtectedError, RestrictedError
from django.forms import ModelChoiceField, ModelMultipleChoiceField
from django.utils.translation import gettext_lazy as _

from dcim import forms
from dcim.models import (
    DeviceType,
    FrontPortTemplate,
    InterfaceTemplate,
    InventoryItemTemplate,
    ModuleType,
    ModuleTypeProfile,
    PortTemplateMapping,
    RackType,
    RearPortTemplate,
)
from dcim.models.device_component_templates import ModularComponentTemplateModel
from ndx.catalog import COMPONENT_TABLES
from ndx.constants import TRANSCEIVER_PROFILE_NAME
from ndx.field_tracking import (
    FieldState,
    get_field_states,
    get_managed_values,
    get_pinned_fields,
    resolve_unit_choices,
    same_value,
    to_json,
    value_is_empty,
)
from utilities.exceptions import AbortRequest, PermissionsViolation

from .base import Importer, ImportPreview, register_importer
from .matching import get_former_name, resolve_entry
from .utils import (
    enforce_object_permission,
    event_scope,
    find_manufacturer,
    form_changes,
    get_error_message,
    get_or_create_manufacturer,
    parse_strict_date,
    save_form,
)

__all__ = (
    'DeviceTypeImporter',
    'ModuleTypeImporter',
    'RackTypeImporter',
    'TemplateAction',
)

logger = logging.getLogger('netbox.ndx.importers')

TRANSCEIVER_PROFILE_FILE = (
    Path(__file__).resolve().parents[2] / 'dcim' / 'migrations' / 'initial_data' / 'module_type_profiles' /
    'transceiver.json'
)

# Catalog `fiber` values mapped to the Transceiver profile's `media` attribute (other values are used as-is)
FIBER_MEDIA = {
    'SMF': 'SMF',
    'MMF': 'MMF',
    'MMF-OM3': 'MMF',
    'MMF-OM4': 'MMF',
    'MMF-OM5': 'MMF',
    'copper': 'DAC',
    'active-copper': 'DAC',
    'integrated': 'integrated',
    'n/a': None,
}

# Component form fields which reference the parent type or its other components, rather than objects named by the
# catalog
INTERNAL_REFERENCE_FIELDS = (
    'device_type', 'module_type', 'parent', 'power_port', 'cooling_intake', 'front_port', 'rear_port',
)

# Component fields which hold the component's name, or reference another component of the same type by name
COMPONENT_NAME_FIELDS = ('name', 'parent', 'bridge', 'power_port', 'cooling_intake', 'front_port', 'rear_port')

# Parent form fields which are populated from the top level of the catalog entry, or never from the catalog
EXCLUDED_PARENT_FIELDS = (
    'id', 'manufacturer', 'model', 'slug', 'part_number', 'default_platform', 'owner', 'tags', 'profile',
    'attribute_data', 'end_of_life',
)


@dataclass
class TemplateAction:
    """
    The effect of importing a catalog entry on a single component template.
    """
    ADD = 'add'
    UPDATE = 'update'
    RENAME = 'rename'
    REMOVE = 'remove'
    KEEP = 'keep'               # An existing template is kept in place of the catalog's
    UNCHANGED = 'unchanged'

    key: str
    action: str
    name: str
    # The catalog's data for the template
    item: dict = None
    template: object = None
    # The name of the existing template which is renamed, or kept in place of the catalog's
    existing: str = ''


class ComponentTemplatesMixin:
    """
    Import the component templates of a device or module type using NetBox's YAML import forms.
    """
    parent_field = None
    component_forms = {}

    def get_required_permissions(self, entry, instance):
        perms = super().get_required_permissions(entry, instance)
        dtl = entry.get('dtl') or {}
        for key, form_class in self.component_forms.items():
            model = form_class._meta.model
            if dtl.get(key) and not getattr(model, '_netbox_private', False):
                perms.add(f'dcim.add_{model._meta.model_name}')
                if instance:
                    perms.add(f'dcim.change_{model._meta.model_name}')
        # Assigning bridges modifies interfaces once they have been created
        if any(isinstance(item, dict) and item.get('bridge') for item in dtl.get('interfaces') or []):
            perms.add('dcim.change_interfacetemplate')
        return perms

    def import_components(self, parent, dtl, user, result, owned=True):
        """
        Create or update the component templates defined in the catalog entry. If the parent is owned by the catalog,
        existing templates are updated, and a template whose name the catalog has changed (to one which resolves to the
        same name) is renamed. Otherwise, only missing templates are added. A component which fails validation is
        recorded without failing the entry.
        """
        # Templates created by this import, as (model, name)
        created = set()
        for key, form_class in self.component_forms.items():
            items = []
            for item in dtl.get(key) or []:
                if not isinstance(item, dict):
                    result.component_errors.append(_("{key}: invalid entry").format(key=key))
                elif key != 'port-mappings' and not item.get('name'):
                    result.component_errors.append(_("{key}: missing name").format(key=key))
                else:
                    items.append(item)
            if key == 'port-mappings':
                self.import_port_mappings(parent, key, form_class, items, user, result, created, owned)
            else:
                self.import_templates(parent, key, form_class, items, user, result, created, owned)

        self.link_bridges(parent, dtl, user, result, created, owned)

    def get_existing_templates(self, parent, form_class, lock=False):
        """
        Return the parent's existing templates of a component type, by name.
        """
        if parent is None:
            return {}
        # Load the objects which templates reference by name, for comparison with the catalog
        templates = form_class._meta.model.objects.filter(**{self.parent_field: parent}).select_related(
            *get_name_references(form_class)
        )
        if lock:
            templates = templates.select_for_update(of=('self',))
        return {template.name: template for template in templates}

    def plan_templates(self, key, items, existing, owned):
        """
        Return the TemplateActions which bring an object's existing templates (by name) in line with the catalog. Used
        both to preview an import and to perform it.
        """
        items = {item['name']: item for item in items}
        catalog_names = {resolve_template_name(name) for name in items}
        resolved = {resolve_template_name(name): name for name in existing}
        remaining = dict(existing)
        actions = []

        for name, item in items.items():
            resolved_name = resolve_template_name(name)
            if name in existing:
                action = TemplateAction.UPDATE if owned else TemplateAction.UNCHANGED
                actions.append(TemplateAction(key, action, name, item, existing[name]))
            elif (clash := resolved.get(resolved_name)) is None:
                actions.append(TemplateAction(key, TemplateAction.ADD, name, item))
            elif not owned or clash in items:
                actions.append(TemplateAction(key, TemplateAction.KEEP, name, item, existing=clash))
                continue
            else:
                # The catalog has renamed the template (to a name which resolves to the same name)
                actions.append(TemplateAction(key, TemplateAction.RENAME, name, item, remaining.pop(clash), clash))
            resolved[resolved_name] = name

        # Remove any template which the catalog has renamed, but which could not be renamed (e.g. because a template
        # with the new name was created by an earlier import)
        if owned:
            actions.extend(
                TemplateAction(key, TemplateAction.REMOVE, name, template=template)
                for name, template in order_for_removal({
                    name: template for name, template in remaining.items()
                    if name not in items and resolve_template_name(name) in catalog_names
                })
            )
        return actions

    def import_templates(self, parent, key, form_class, items, user, result, created, owned):
        model = form_class._meta.model
        existing = self.get_existing_templates(parent, form_class, lock=owned)

        for action in self.plan_templates(key, items, existing, owned):
            name, template = action.name, action.template
            if action.action == TemplateAction.UNCHANGED:
                continue
            if action.action == TemplateAction.KEEP:
                result.notes.append(_("{key} {name}: kept existing {existing}").format(
                    key=key, name=name, existing=action.existing
                ))
                continue
            if action.action == TemplateAction.REMOVE:
                self.remove_template(template, key, user, result)
                continue

            label = f'{key} {name}'
            original = get_field_values(template) if template is not None else None
            try:
                component = self.save_template(parent, form_class, action.item, template, user, result, label)
            except (AbortRequest, ValidationError) as e:
                # Invalid catalog data fails only the component. Any other error fails the entire entry.
                result.component_errors.append(f'{label}: {get_error_message(e)}')
                logger.warning(f"Failed to import {label}: {e}")
                continue

            if action.action == TemplateAction.RENAME:
                result.templates_renamed.append(f'{key} {action.existing} \u2192 {name}')
            elif action.action == TemplateAction.ADD:
                created.add((model, name))
                if not result.created:
                    result.templates_added.append(label)
            elif get_field_values(component) != original:
                result.templates_updated.append(label)

    def save_template(self, parent, form_class, item, instance, user, result, label):
        model = form_class._meta.model
        with event_scope(), transaction.atomic(using=router.db_for_write(model)):
            if model is InventoryItemTemplate and item.get('manufacturer'):
                manufacturer = get_or_create_manufacturer(item['manufacturer'], user)
                item = {**item, 'manufacturer': manufacturer.name}
            # An existing component must be permitted to change both before and after it is updated
            if instance is not None:
                enforce_object_permission(instance, user, 'change')
            component = save_form(
                form_class,
                {**item, self.parent_field: parent},
                instance or model(),
                user=user,
                trusted=INTERNAL_REFERENCE_FIELDS,
                protected=('name', 'front_port', 'front_port_position', self.parent_field),
                warnings=result.warnings,
                label=label,
            )
            enforce_object_permission(component, user, 'change' if instance else 'add')
        return component

    def remove_template(self, template, key, user, result):
        """
        Delete a component template which the catalog has replaced, unless other templates depend on it.
        """
        model = type(template)
        label = f'{key} {template.name}'
        if dependents := get_template_dependents(template):
            result.notes.append(_("{label}: kept, as other templates depend on it ({dependents})").format(
                label=label, dependents=', '.join(dependents)
            ))
            return
        port_mappings = count_port_mappings(template)
        try:
            with event_scope(), transaction.atomic(using=router.db_for_write(model)):
                if not user.has_perm(f'{model._meta.app_label}.delete_{model._meta.model_name}'):
                    raise PermissionsViolation()
                enforce_object_permission(template, user, 'delete')
                template.snapshot()
                template.delete()
        except PermissionsViolation:
            result.component_errors.append(_("{label}: permission denied to remove it").format(label=label))
            return
        except (AbortRequest, ProtectedError, RestrictedError) as e:
            result.component_errors.append(f'{label}: {get_error_message(e)}')
            return
        result.templates_removed.append(label)
        if port_mappings:
            result.notes.append(_("{label}: removed along with {count} port mapping(s)").format(
                label=label, count=port_mappings
            ))

    def import_port_mappings(self, parent, key, form_class, items, user, result, created, owned):
        model = form_class._meta.model
        for item in items:
            # Templates which existed before an object was matched to the catalog are left unchanged
            if not owned and (FrontPortTemplate, item.get('front_port')) not in created:
                continue
            label = f"{key} {item.get('front_port')}:{item.get('front_port_position', 1)}"
            instance = model.objects.filter(**{
                self.parent_field: parent,
                'front_port__name': item.get('front_port'),
                'front_port_position': item.get('front_port_position', 1),
            }).first()
            try:
                self.save_template(parent, form_class, item, instance, user, result, label)
            except (AbortRequest, ValidationError) as e:
                result.component_errors.append(f'{label}: {get_error_message(e)}')
                logger.warning(f"Failed to import {label}: {e}")

    def link_bridges(self, parent, dtl, user, result, created, owned):
        """
        Assign interface bridges, which reference other interfaces by name.
        """
        for item in dtl.get('interfaces') or []:
            if not isinstance(item, dict) or not item.get('name') or not item.get('bridge'):
                continue
            if not owned and (InterfaceTemplate, item['name']) not in created:
                continue
            interfaces = InterfaceTemplate.objects.filter(**{self.parent_field: parent})
            interface = interfaces.filter(name=item['name']).first()
            bridge = interfaces.filter(name=item['bridge']).first()
            if interface is None or bridge is None:
                result.component_errors.append(_("interfaces {name}: bridge {bridge} not found").format(
                    name=item['name'], bridge=item['bridge']
                ))
                continue
            if interface.bridge_id == bridge.pk:
                continue
            try:
                with event_scope(), transaction.atomic(using=router.db_for_write(InterfaceTemplate)):
                    enforce_object_permission(interface, user, 'change')
                    interface.snapshot()
                    interface.bridge = bridge
                    interface.full_clean()
                    interface.save()
                    enforce_object_permission(interface, user, 'change')
            except (AbortRequest, ValidationError) as e:
                result.component_errors.append(f"interfaces {item['name']}: {get_error_message(e)}")
                logger.warning(f"Failed to assign bridge for interfaces {item['name']}: {e}")

    def get_template_actions(self, parent, dtl, owned, user=None):
        """
        Return the TemplateActions of an import to an existing object (or to a new object, if `parent` is None).
        """
        actions = []
        for key, form_class in self.component_forms.items():
            if key == 'port-mappings':
                continue
            items = [item for item in dtl.get(key) or [] if isinstance(item, dict) and item.get('name')]
            existing = self.get_existing_templates(parent, form_class) if items else {}
            for action in self.plan_templates(key, items, existing, owned):
                if action.action == TemplateAction.UPDATE and not would_change(
                    self, form_class, action.item, action.template, parent, user
                ):
                    action.action = TemplateAction.UNCHANGED
                actions.append(action)
        return actions


def summarize_actions(actions):
    """
    Count the given TemplateActions by component type.
    """
    counts = {}
    for action in actions:
        counts.setdefault(action.key, Counter())[action.action] += 1
    return [
        {
            'key': key,
            'title': COMPONENT_TABLES[key][0] if key in COMPONENT_TABLES else key,
            'catalog': count.total() - count[TemplateAction.REMOVE],
            'existing': count[TemplateAction.UPDATE] + count[TemplateAction.UNCHANGED],
            'add': count[TemplateAction.ADD],
            'update': count[TemplateAction.UPDATE],
            'rename': count[TemplateAction.RENAME],
            'remove': count[TemplateAction.REMOVE],
            'kept': count[TemplateAction.KEEP],
        }
        for key, count in counts.items()
    ]


def stringify_names(item):
    """
    Return a copy of the catalog's data for a component with its name, and the names of any components it references,
    converted to strings (as YAML definitions may include numeric names).
    """
    if not isinstance(item, dict):
        return item
    return {
        key: str(value) if key in COMPONENT_NAME_FIELDS and type(value) in (int, float) else value
        for key, value in item.items()
    }


def normalize_dtl(dtl):
    """
    Return a copy of the catalog's device type definition prepared for import, along with the rated capacity (in
    watts) of a power distribution unit (or None).
    """
    dtl = {
        key: [stringify_names(item) for item in value] if isinstance(value, list) else value
        for key, value in (dtl or {}).items()
    }

    # Convert legacy front port mappings (embedded on each front port) to port-mappings
    if 'port-mappings' not in dtl:
        mappings = [
            {
                'front_port': port['name'],
                'front_port_position': port.get('front_port_position', 1),
                'rear_port': port['rear_port'],
                'rear_port_position': port.get('rear_port_position', 1),
            }
            for port in dtl.get('front-ports') or []
            if isinstance(port, dict) and port.get('name') and port.get('rear_port')
        ]
        if mappings:
            dtl['port-mappings'] = mappings

    # A type whose outlets draw from its own power ports is a PDU. Its power ports carry the unit's rated capacity
    # as their maximum draw, which would prevent NetBox from summing the draw of the outlets' loads. Move the
    # capacity to the enrichment record instead.
    capacity = None
    outlets = dtl.get('power-outlets') or []
    power_ports = dtl.get('power-ports') or []
    if power_ports and any(isinstance(o, dict) and o.get('power_port') for o in outlets):
        draws = [p['maximum_draw'] for p in power_ports if isinstance(p, dict) and p.get('maximum_draw') is not None]
        capacity = max(draws, default=None)
        dtl['power-ports'] = [
            {**p, 'maximum_draw': '', 'allocated_draw': ''} if isinstance(p, dict) else p for p in power_ports
        ]

    return dtl, capacity


class DCIMTypeImporter(Importer):
    """
    Common functionality for importing device, module, and rack types.
    """
    form_class = None
    component_forms = {}
    # The counter of objects which use a type
    usage_field = None
    # Fields which keep their value when the catalog no longer supplies one
    retained_fields = ('end_of_life', 'attribute_data')

    def resolve(self, entry, target=None):
        return resolve_entry(self.model, entry, target=target)

    def get_required_permissions(self, entry, instance):
        perms = super().get_required_permissions(entry, instance)
        perms.add('dcim.view_manufacturer')
        # An existing object keeps its manufacturer
        names = {entry.get('manufacturer') if instance is None else None} | {
            item.get('manufacturer') for item in (entry.get('dtl') or {}).get('inventory-items') or []
            if isinstance(item, dict) and item.get('manufacturer')
        }
        if any(name and not find_manufacturer(name) for name in names):
            perms.add('dcim.add_manufacturer')
        return perms

    def get_values(self, entry, dtl):
        """
        Return the catalog's values for the object's fields (other than its manufacturer), as supplied to its import
        form.
        """
        # An empty value is treated as one which the catalog doesn't supply
        values = {
            name: dtl[name] for name in self.form_class.base_fields
            if name not in EXCLUDED_PARENT_FIELDS and not value_is_empty(dtl.get(name)) and
            not isinstance(dtl[name], (list, dict))
        }
        values['model'] = entry.get('model')
        if 'slug' in self.form_class.base_fields:
            values['slug'] = entry.get('slug')
        # A whitespace-only part number would be mistaken for a real one
        part_number = str(entry.get('part_number') or '').strip()
        if part_number and 'part_number' in self.form_class.base_fields:
            values['part_number'] = part_number
        return values

    def field_is_clearable(self, name):
        """
        Return True if the catalog may clear the given field, by no longer supplying a value for it.
        """
        if name in self.retained_fields:
            return False
        try:
            field = self.model._meta.get_field(name)
        except FieldDoesNotExist:
            return False
        return not isinstance(field, models.BooleanField) and (field.null or field.blank)

    def get_catalog_values(self, entry, dtl, match):
        """
        Return the catalog's values for the matched object's fields (as supplied to its import form), and the import
        record whose catalog values apply to the object.
        """
        values = self.get_values(entry, dtl)
        record = self.get_tracking_record(match, to_python_values(self.model, values))
        # A field for which the catalog no longer supplies a value is treated as if its value were null. (One for which
        # it has never supplied a value isn't compared.)
        if record is not None:
            for name, previous in get_managed_values(record.catalog_values).items():
                if name not in values and not value_is_empty(previous) and self.field_is_clearable(name):
                    values[name] = None
        return values, record

    def get_extra_values(self, entry, match, user):
        """
        Return any additional values to supply to the import form, which are not subject to review.
        """
        return {}

    def get_managed_fields(self, entry):
        return set(get_managed_values(self.get_values(entry, normalize_dtl(entry.get('dtl'))[0])))

    def get_field_states(self, entry, dtl, match, choices=None):
        """
        Return the FieldStates of the matched object, and the catalog's values (converted to Python types).
        """
        raw_values, record = self.get_catalog_values(entry, dtl, match)
        values = to_python_values(self.model, raw_values)
        return get_field_states(match.obj, record, values, choices), values

    def get_tracking_record(self, match, values):
        """
        Return the import record whose catalog values apply to the matched object.
        """
        return match.tracking

    def save_object(self, entry, dtl, match, user, result, choices=None):
        if not entry.get('manufacturer') or not entry.get('model'):
            raise ValidationError(_("The catalog entry does not specify a manufacturer and model."))

        instance = match.obj
        if instance is None:
            values = self.get_values(entry, dtl)
            states = []
            manufacturer = get_or_create_manufacturer(entry['manufacturer'], user)
            record = {**values, 'manufacturer': manufacturer.name}
            values = to_python_values(self.model, values)
        else:
            # An existing object keeps its manufacturer, model, and slug, as well as any field changed locally
            states, values = self.get_field_states(entry, dtl, match, choices)
            raw_values, tracking = self.get_catalog_values(entry, dtl, match)
            choices, _blocked = resolve_unit_choices(instance, tracking, values, choices)
            # A null value clears the field (the form ignores a null value)
            record = {
                state.name: '' if raw_values.get(state.name) is None else raw_values[state.name]
                for state in states if state.write
            }
        record.update(self.get_extra_values(entry, match, user))

        obj = save_form(
            self.form_class,
            record,
            instance or self.model(),
            user=user,
            protected=('manufacturer', 'model', 'slug'),
            warnings=result.warnings,
            label=self.model._meta.verbose_name,
        )

        # Record the value saved in place of any catalog value which the form rejected
        for name in record:
            if name in values and not same_value(self.model._meta.get_field(name), getattr(obj, name), values[name]):
                values[name] = getattr(obj, name)

        result.conflicts = [state.name for state in states if state.status == FieldState.CHANGED]
        result.record_fields = {
            'catalog_values': to_json(values),
            'pinned_fields': get_pinned_fields(match.tracking, choices),
            'conflicts': result.conflicts,
        }
        return obj

    def preview(self, entry, target=None, choices=None):
        match = self.resolve(entry, target=target)
        preview = ImportPreview(
            match=match,
            manufacturer_exists=find_manufacturer(entry.get('manufacturer')) is not None,
        )
        dtl = normalize_dtl(entry.get('dtl'))[0]
        preview.templates = self.get_template_actions(match.obj, dtl, match.owned)
        if match.obj is None:
            preview.values = to_python_values(self.model, self.get_values(entry, dtl))
        else:
            preview.states = self.get_field_states(entry, dtl, match, choices)[0]
            preview.components = summarize_actions(preview.templates)
            preview.former_name = get_former_name(match.obj, entry)
            preview.usage = getattr(match.obj, self.usage_field, 0) or 0
        preview.hash = preview.get_hash({key: dtl.get(key) for key in self.component_forms})
        return preview

    def get_template_actions(self, parent, dtl, owned, user=None):
        return []


class EndOfLifeMixin:
    """
    Populate a type's end_of_life date from the catalog's last support date.
    """
    def get_values(self, entry, dtl):
        values = super().get_values(entry, dtl)
        lifecycle = (entry.get('enrichment') or {}).get('lifecycle') or {}
        # A partial date is not imported
        if end_of_life := parse_strict_date(lifecycle.get('last_support_date')):
            values['end_of_life'] = end_of_life
        return values

    def get_tracking_record(self, match, values):
        """
        An import record which predates tracking of catalog values is assumed to have last imported the end of life
        date recorded by its enrichment.
        """
        record = super().get_tracking_record(match, values)
        if record is None or 'end_of_life' not in values or 'end_of_life' in record.catalog_values:
            return record
        from ndx.models import Enrichment

        previous = Enrichment.objects.filter(import_record=record).values_list('last_support_date', flat=True).first()
        if (previous := parse_strict_date(previous)) is None:
            return record
        record = copy.copy(record)
        record.catalog_values = {**record.catalog_values, 'end_of_life': previous.isoformat()}
        return record


@register_importer
class DeviceTypeImporter(EndOfLifeMixin, ComponentTemplatesMixin, DCIMTypeImporter):
    entry_type = 'device-type'
    model = DeviceType
    label = _('Device type')
    form_class = forms.DeviceTypeImportForm
    parent_field = 'device_type'
    component_forms = forms.DEVICE_TYPE_COMPONENT_IMPORT_FORMS
    usage_field = 'device_count'

    def get_values(self, entry, dtl):
        values = super().get_values(entry, dtl)
        # Device bays require a parent device type
        if not values.get('subdevice_role') and dtl.get('device-bays'):
            values['subdevice_role'] = 'parent'
        return values

    def import_entry(self, entry, match, user, result, choices=None):
        dtl, capacity = normalize_dtl(entry.get('dtl'))
        device_type = self.save_object(entry, dtl, match, user, result, choices)
        self.import_components(device_type, dtl, user, result, owned=match.owned)
        if capacity is not None:
            result.enrichment_fields['power_capacity_watts'] = capacity
        return device_type

    def post_import(self, obj, entry, user, client, result):
        from django.conf import settings

        if settings.NDX_IMPORT_IMAGES:
            import_images(obj, entry, user, client, result)


@register_importer
class ModuleTypeImporter(EndOfLifeMixin, ComponentTemplatesMixin, DCIMTypeImporter):
    entry_type = 'module-type'
    model = ModuleType
    label = _('Module type')
    form_class = forms.ModuleTypeImportForm
    parent_field = 'module_type'
    component_forms = forms.MODULE_TYPE_COMPONENT_IMPORT_FORMS
    usage_field = 'module_count'

    def get_required_permissions(self, entry, instance):
        perms = super().get_required_permissions(entry, instance)
        if get_pluggable(entry):
            perms.add('dcim.view_moduletypeprofile')
            if not ModuleTypeProfile.objects.filter(name=TRANSCEIVER_PROFILE_NAME).exists():
                perms.add('dcim.add_moduletypeprofile')
        return perms

    def get_values(self, entry, dtl):
        values = super().get_values(entry, dtl)
        # Map pluggable optic attributes to those of the core Transceiver profile
        if pluggable := get_pluggable(entry):
            values['attribute_data'] = get_transceiver_attributes(pluggable)
        return values

    def get_field_states(self, entry, dtl, match, choices=None):
        states, values = super().get_field_states(entry, dtl, match, choices)
        if 'attribute_data' not in values:
            return states, values
        if match.obj.profile_id is None:
            # The attributes are assigned along with the profile
            for state in states:
                if state.name == 'attribute_data' and not state.equal and state.status != FieldState.PINNED:
                    state.status, state.write = FieldState.EMPTY, True
        elif match.obj.profile.name != TRANSCEIVER_PROFILE_NAME:
            # The catalog's attributes don't apply to another profile
            del values['attribute_data']
        return states, values

    def get_extra_values(self, entry, match, user):
        values = super().get_extra_values(entry, match, user)
        # Assign the core Transceiver profile to a pluggable optic which has no profile
        if get_pluggable(entry) and (match.obj is None or match.obj.profile_id is None):
            values['profile'] = get_transceiver_profile(user).name
        return values

    def import_entry(self, entry, match, user, result, choices=None):
        dtl = normalize_dtl(entry.get('dtl'))[0]
        module_type = self.save_object(entry, dtl, match, user, result, choices)
        self.import_components(module_type, dtl, user, result, owned=match.owned)
        return module_type


@register_importer
class RackTypeImporter(DCIMTypeImporter):
    entry_type = 'rack-type'
    model = RackType
    label = _('Rack type')
    form_class = forms.RackTypeImportForm
    usage_field = 'rack_count'

    def import_entry(self, entry, match, user, result, choices=None):
        return self.save_object(entry, entry.get('dtl') or {}, match, user, result, choices)


#
# Helpers
#

def import_images(device_type, entry, user, client, result):
    """
    Download and attach the front and rear images for a device type. An image which is already present (whether
    imported previously or uploaded locally) is left unchanged.
    """
    vendor_slug, slug = entry.get('vendor_slug'), entry.get('slug')
    images = {}
    for face in ('front', 'rear'):
        # Fetch only the images the catalog publishes
        if not entry.get(f'{face}_image') or getattr(device_type, f'{face}_image'):
            continue
        if not (image := client.get_image(vendor_slug, slug, face)):
            result.image_errors.append(_('Failed to retrieve {face} image').format(face=face))
            continue
        images[f'{face}_image'] = (f'{slug}.{face}{image.extension}', image.content)
    if not images:
        return

    # Attach the images to the current row, which may have been modified during the download, saving only the image
    # fields. The write is subject to the same object-level permission as the import.
    written = []
    try:
        with event_scope(), transaction.atomic(using=router.db_for_write(DeviceType)):
            current = DeviceType.objects.select_for_update().filter(pk=device_type.pk).first()
            if current is None:
                return
            fields = [name for name in images if not getattr(current, name)]
            if not fields:
                return
            current.snapshot()
            for name in fields:
                filename, content = images[name]
                field_file = getattr(current, name)
                field_file.save(filename, ContentFile(content), save=False)
                written.append((field_file.storage, field_file.name))
            current.full_clean()
            current.save(update_fields=[*fields, 'last_updated'])
            enforce_object_permission(current, user, 'add' if result.created else 'change')
    except Exception as e:
        # Files are written to storage immediately, so remove any which are no longer referenced
        for storage, name in written:
            storage.delete(name)
        if not isinstance(e, PermissionsViolation):
            raise
        result.image_errors.append(_('Permission denied'))


def get_pluggable(entry):
    return ((entry.get('enrichment') or {}).get('extensions') or {}).get('pluggable')


def get_transceiver_profile(user=None):
    """
    Return the core Transceiver module type profile, creating it if needed (it is absent on installations upgraded
    from a release before v4.7.1). Raises PermissionsViolation if the user may not create it.
    """
    profile = ModuleTypeProfile.objects.filter(name=TRANSCEIVER_PROFILE_NAME).first()
    if profile is None:
        with TRANSCEIVER_PROFILE_FILE.open() as f:
            profile = ModuleTypeProfile(**json.load(f))
        profile.full_clean()
        profile.save()
        if user is not None:
            enforce_object_permission(profile, user, 'add')
    return profile


def get_transceiver_attributes(pluggable):
    """
    Map a catalog pluggable definition to the attributes of the Transceiver module type profile.
    """
    if not isinstance(pluggable, dict):
        return {}
    attrs = {}
    if form_factor := pluggable.get('form_factor'):
        attrs['form_factor'] = form_factor
    if line_rate := pluggable.get('line_rate'):
        attrs['data_rate'] = line_rate
    if connector := pluggable.get('connector'):
        attrs['connector_type'] = connector
    # A fixed-length assembly (e.g. DAC) reports its length as its reach
    reach = pluggable.get('reach_m')
    if reach is None:
        reach = pluggable.get('length_m')
    if reach is not None:
        attrs['reach'] = reach
    if media := FIBER_MEDIA.get(pluggable.get('fiber'), pluggable.get('fiber')):
        attrs['media'] = media
    # Compose an Ethernet PHY name (e.g. 100GBASE-LR4) from the line rate and PMD
    if pmd := pluggable.get('media'):
        if line_rate and pluggable.get('protocol') in (None, 'ethernet'):
            attrs['phy'] = f'{line_rate}BASE-{pmd}'
        else:
            attrs['phy'] = pmd
    return attrs


def resolve_template_name(name):
    """
    Return a component template name as it resolves for a device which is not a member of a virtual chassis.
    """
    return ModularComponentTemplateModel._resolve_vc_position(name, None) if isinstance(name, str) else name


def get_field_values(instance):
    return {
        field.attname: getattr(instance, field.attname)
        for field in instance._meta.concrete_fields if field.name != 'last_updated'
    }


def order_for_removal(templates):
    """
    Return the items of a mapping of names to component templates, ordered such that children precede their parents.
    """
    by_pk = {template.pk: template for template in templates.values()}

    def get_depth(template):
        depth = 0
        while (template := by_pk.get(getattr(template, 'parent_id', None))) is not None:
            depth += 1
        return depth

    return sorted(templates.items(), key=lambda item: get_depth(item[1]), reverse=True)


def get_template_dependents(template, ignore=()):
    """
    Return descriptions of the other templates (such as child interfaces or inventory items) which prevent the given
    template from being deleted, which would be deleted along with it, or which are assigned to it. Children whose
    primary keys are listed in `ignore` are disregarded, as are port mappings (which are recreated from the catalog).
    """
    dependents = []
    for relation in template._meta.related_objects:
        model = relation.related_model
        if (
            relation.on_delete not in (models.CASCADE, models.PROTECT, models.RESTRICT) or
            model is PortTemplateMapping
        ):
            continue
        dependents.extend(
            f'{model._meta.verbose_name} {obj}'
            for obj in model._base_manager.filter(**{relation.field.name: template})
            if model is not type(template) or obj.pk not in ignore
        )
    # Inventory items reference their assigned component by a generic foreign key, which isn't a related object
    dependents.extend(
        f'{InventoryItemTemplate._meta.verbose_name} {obj}'
        for obj in InventoryItemTemplate._base_manager.filter(
            component_type=ContentType.objects.get_for_model(template), component_id=template.pk
        )
        if type(template) is not InventoryItemTemplate or obj.pk not in ignore
    )
    return dependents


def count_port_mappings(template):
    """
    Return the number of port mappings which would be deleted along with the given template.
    """
    return template.mappings.count() if isinstance(template, (FrontPortTemplate, RearPortTemplate)) else 0


def would_change(importer, form_class, item, instance, parent, user=None):
    """
    Return True if importing the catalog's data for a component template would change the existing template.
    """
    if item.get('manufacturer') and form_class._meta.model is InventoryItemTemplate:
        if (manufacturer := find_manufacturer(item['manufacturer'])) is None:
            return True
        item = {**item, 'manufacturer': manufacturer.name}
    # Avoid validating the import form for a template which already holds the catalog's values
    if matches_template(form_class, item, instance):
        return False
    return form_changes(
        form_class,
        {**item, importer.parent_field: parent},
        instance,
        user=user,
        trusted=INTERNAL_REFERENCE_FIELDS,
    )


def get_name_references(form_class):
    """
    Return the import form's fields which reference a single object by a field other than its primary key, mapped to
    that field.
    """
    return {
        name: field.to_field_name for name, field in form_class.base_fields.items()
        if isinstance(field, ModelChoiceField) and not isinstance(field, ModelMultipleChoiceField) and
        field.to_field_name
    }


def matches_template(form_class, item, instance):
    """
    Return True if each of the catalog's values for a component template equals the template's current value. Returns
    False if any value differs or cannot be compared directly.
    """
    references = get_name_references(form_class)
    for name, value in item.items():
        # The import form ignores fields it does not define, and leaves fields with a null value unchanged
        if value is None or name not in form_class.base_fields:
            continue
        try:
            model_field = instance._meta.get_field(name)
        except FieldDoesNotExist:
            return False
        if name in references:
            if not model_field.many_to_one:
                return False
            related = getattr(instance, name)
            current = getattr(related, references[name]) if related is not None else None
            if current != value:
                return False
        elif model_field.is_relation or not model_field.concrete:
            return False
        elif not same_value(model_field, getattr(instance, model_field.attname), value):
            return False
    return True


def to_python_values(model, values):
    """
    Convert catalog values to the Python types of the model's fields. A decimal value is rounded to the field's
    precision, as it would be saved. A value which cannot be converted is retained.
    """
    converted = {}
    for name, value in values.items():
        try:
            field = model._meta.get_field(name)
            converted[name] = field.to_python(value)
        except (FieldDoesNotExist, ValidationError, TypeError, ValueError):
            converted[name] = value
            continue
        if isinstance(field, models.DecimalField) and isinstance(converted[name], Decimal):
            converted[name] = converted[name].quantize(Decimal(1).scaleb(-field.decimal_places))
    return converted
