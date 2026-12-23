"""
Determine which fields of an object tracked by an import record the catalog may update.

The model name and slug of an object are set only when it is created. Any other field follows the catalog for as long
as its local value equals the value last imported; a field which has been changed locally is left unchanged, and is
reported for review. A pinned field is never updated, and a field the catalog hasn't populated before is updated only
if empty.
"""
import json
from dataclasses import dataclass

from django.core.exceptions import FieldDoesNotExist, ValidationError
from django.core.serializers.json import DjangoJSONEncoder
from django.db import models

from .choices import FieldChoices
from .constants import TRANSCEIVER_PROFILE_NAME
from .utils import normalize

__all__ = (
    'IDENTITY_FIELDS',
    'KEEP_NAME_PIN',
    'FieldState',
    'get_catalog_name',
    'get_field_states',
    'get_managed_values',
    'get_pinned_fields',
    'has_model_name',
    'resolve_unit_choices',
    'same_value',
    'to_json',
    'value_is_empty',
)

# Fields which are set only when an object is created
IDENTITY_FIELDS = ('model', 'slug')

# Pinning the model name keeps an object's local name when the catalog renames it
KEEP_NAME_PIN = 'model'

# Units and the measurements expressed in them, which are updated together
UNIT_GROUPS = (
    ('weight_unit', ('weight', 'max_weight')),
    ('outer_unit', ('outer_width', 'outer_height', 'outer_depth')),
)


@dataclass
class FieldState:
    """
    The local and catalog values of a field of a matched object.
    """
    MANAGED = 'managed'     # Follows the catalog
    SAME = 'same'           # Equals the catalog value
    CHANGED = 'changed'     # Changed locally; awaiting review
    PINNED = 'pinned'       # Changed locally; kept
    EMPTY = 'empty'         # Empty locally; populated from the catalog

    name: str
    current: object
    catalog: object
    status: str
    # Whether the catalog value is to be written
    write: bool = False
    # Whether the local value equals the catalog value
    equal: bool = False
    # Local measurements which prevent the catalog value from being applied (see resolve_unit_choices())
    blocked_by: tuple = ()

    @property
    def differs(self):
        return self.status == self.CHANGED or (self.status == self.PINNED and not self.equal)


def to_json(values):
    """
    Return the given values as they are stored in an import record's catalog values.
    """
    return json.loads(json.dumps(values, cls=DjangoJSONEncoder))


def get_managed_values(values):
    """
    Return the values of the fields which the catalog may update after an object is created.
    """
    return {name: value for name, value in (values or {}).items() if name not in IDENTITY_FIELDS}


def value_is_empty(value):
    return value is None or value == ''


def _comparable(model_field, value):
    if value_is_empty(value):
        return None
    try:
        value = model_field.to_python(value)
    except (ValidationError, TypeError, ValueError):
        return value
    # Import forms strip surrounding whitespace from text
    if isinstance(model_field, (models.CharField, models.TextField)):
        return value.strip() or None
    return value


def same_value(model_field, a, b):
    return _comparable(model_field, a) == _comparable(model_field, b)


def attributes_apply(obj, importing):
    """
    Return True if the catalog's attributes apply to an object. They describe a transceiver, so they don't apply to a
    module type with another profile, nor to one without a profile (unless it is assigned one by an import).
    """
    if not hasattr(obj, 'profile'):
        return True
    return importing if obj.profile is None else obj.profile.name == TRANSCEIVER_PROFILE_NAME


def resolve_unit_choices(obj, record, values, choices):
    """
    Reconcile the given choices for units and the measurements expressed in them where the object's unit differs from
    the catalog's, so that no value is stored in the wrong unit. Returns a tuple of:

      * The choices, with that of a catalog value extended to the unit and all measurements supplied by the catalog
      * A mapping of the names of any fields to which the catalog's values can't be applied to the names of the local
        measurements which prevent it, as they use the same unit but aren't supplied by the catalog
    """
    choices, blocked = dict(choices or {}), {}
    tracked = get_managed_values(record.catalog_values) if record is not None else {}
    pinned = set(record.pinned_fields) if record is not None else set()

    def value_is_retained(name):
        # Return True if the object has a local value which is neither replaced nor cleared by the catalog
        if value_is_empty(getattr(obj, name, None)) or not value_is_empty(values.get(name)):
            return False
        if name not in values or choices.get(name) == FieldChoices.CHOICE_LOCAL:
            return True
        return choices.get(name) != FieldChoices.CHOICE_CATALOG and (
            name in pinned or not same_value(obj._meta.get_field(name), getattr(obj, name), tracked.get(name))
        )

    for unit_name, measurement_names in UNIT_GROUPS:
        if unit_name not in values or same_value(
            obj._meta.get_field(unit_name), getattr(obj, unit_name), values[unit_name]
        ):
            continue
        names = [unit_name, *(name for name in measurement_names if not value_is_empty(values.get(name)))]
        if retained := [name for name in measurement_names if value_is_retained(name)]:
            blocked.update(dict.fromkeys(names, retained))
            choices = {
                name: choice for name, choice in choices.items()
                if name not in names or choice != FieldChoices.CHOICE_CATALOG
            }
        elif any(choices.get(name) == FieldChoices.CHOICE_CATALOG for name in names):
            choices.update(dict.fromkeys(names, FieldChoices.CHOICE_CATALOG))
    return choices, blocked


def get_field_states(obj, record, values=None, choices=None):
    """
    Compare an object's fields with the catalog, returning a list of FieldStates. `values` are the catalog values to
    import (by default, those last imported per the import record), and `choices` maps field names to FieldChoices.
    """
    importing = values is not None
    tracked = get_managed_values(record.catalog_values) if record is not None else {}
    pinned = set(record.pinned_fields) if record is not None else set()
    if values is None:
        values = tracked
    choices, blocked = resolve_unit_choices(obj, record, values, choices)

    states = {}
    for name, catalog in get_managed_values(values).items():
        try:
            model_field = obj._meta.get_field(name)
        except FieldDoesNotExist:
            continue
        if name == 'attribute_data' and not attributes_apply(obj, importing):
            continue
        current = getattr(obj, model_field.attname)
        state = FieldState(name=name, current=current, catalog=catalog, status=FieldState.MANAGED)
        state.equal = same_value(model_field, current, catalog)
        choice = choices.get(name)
        if choice == FieldChoices.CHOICE_CATALOG:
            state.write = not state.equal
        elif choice == FieldChoices.CHOICE_LOCAL or name in pinned:
            state.status = FieldState.PINNED
        elif state.equal:
            state.status = FieldState.SAME
        elif name in tracked:
            # A field which still holds the value last imported follows the catalog
            if same_value(model_field, current, tracked[name]):
                state.write = True
            else:
                state.status = FieldState.CHANGED
        elif value_is_empty(current):
            state.status, state.write = FieldState.EMPTY, True
        else:
            state.status = FieldState.CHANGED
        states[name] = state

    _hold_unit_groups(states, choices, blocked)
    for name, retained in blocked.items():
        if name in states and not states[name].equal:
            states[name].blocked_by = tuple(retained)
    return list(states.values())


def _value_is_kept(state):
    return state.status in (FieldState.CHANGED, FieldState.PINNED) and not state.equal


def _hold(state):
    state.write = False
    if state.status != FieldState.PINNED:
        state.status = FieldState.CHANGED


def _hold_unit_groups(states, choices, blocked):
    """
    Avoid changing a unit while a measurement expressed in it is kept, or writing a measurement in the catalog's
    unit while the local unit is kept. Explicit choices (as reconciled by resolve_unit_choices()) are not
    overridden.
    """
    for unit_name, measurement_names in UNIT_GROUPS:
        unit = states.get(unit_name)
        measurements = [states[name] for name in measurement_names if name in states]
        if unit is not None and unit_name in blocked:
            _hold(unit)
        if unit is None or not measurements:
            continue
        if unit.write and unit_name not in choices and any(_value_is_kept(m) for m in measurements):
            _hold(unit)
        if unit.write or unit.equal:
            continue
        for measurement in measurements:
            if measurement.write and measurement.name not in choices and not value_is_empty(measurement.catalog):
                _hold(measurement)


def get_pinned_fields(record, choices):
    """
    Return the pinned fields of an import record, updated per the given choices.
    """
    pinned = set(record.pinned_fields) if record is not None else set()
    for name, choice in (choices or {}).items():
        if choice == FieldChoices.CHOICE_LOCAL:
            pinned.add(name)
        elif choice == FieldChoices.CHOICE_CATALOG:
            pinned.discard(name)
    return sorted(pinned)


def has_model_name(obj):
    """
    Return True if the object is named by a model field (as are device, module, and rack types), such that it can be
    renamed to the catalog's model name.
    """
    try:
        type(obj)._meta.get_field(KEEP_NAME_PIN)
    except FieldDoesNotExist:
        return False
    return True


def get_catalog_name(record, obj):
    """
    Return the catalog's current model name for an object tracked by an import record, if it differs from the object's
    name (and the local name has not been pinned).
    """
    if record is None or obj is None or KEEP_NAME_PIN in record.pinned_fields or not has_model_name(obj):
        return ''
    name = str(record.catalog_values.get('model') or '').strip()
    if not name or normalize(obj.model) == normalize(name):
        return ''
    return name
