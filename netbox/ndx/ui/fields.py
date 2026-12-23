import copy

from django.core.exceptions import ValidationError
from django.db import models
from django.utils.text import capfirst
from django.utils.translation import gettext_lazy as _

from netbox.ui import attrs

__all__ = (
    'get_field_label',
    'get_field_rows',
)

# Attributes for fields which are rendered other than by type
FIELD_ATTRS = {
    'u_height': attrs.TextAttr('u_height', format_string='{}U', label=_('Height')),
    'is_full_depth': attrs.BooleanAttr('is_full_depth', label=_('Full depth')),
    'subdevice_role': attrs.ChoiceAttr('subdevice_role', label=_('Parent/child')),
    'weight': attrs.NumericAttr('weight', unit_accessor='get_weight_unit_display'),
    'max_weight': attrs.NumericAttr('max_weight', unit_accessor='get_weight_unit_display'),
    'outer_width': attrs.NumericAttr('outer_width', unit_accessor='get_outer_unit_display'),
    'outer_height': attrs.NumericAttr('outer_height', unit_accessor='get_outer_unit_display'),
    'outer_depth': attrs.NumericAttr('outer_depth', unit_accessor='get_outer_unit_display'),
    'desc_units': attrs.BooleanAttr('desc_units', label=_('Descending units')),
    'end_of_life': attrs.DateTimeAttr('end_of_life', spec='date'),
}


def get_attr(model_field):
    if attr := FIELD_ATTRS.get(model_field.name):
        return attr
    if isinstance(model_field, models.BooleanField):
        return attrs.BooleanAttr(model_field.name)
    if model_field.choices:
        return attrs.ChoiceAttr(model_field.name)
    if isinstance(model_field, (models.DecimalField, models.IntegerField, models.FloatField)):
        return attrs.NumericAttr(model_field.name)
    return attrs.TextAttr(model_field.name)


def get_field_label(model, name):
    """
    Return the label of a model field as displayed on its object's page.
    """
    model_field = model._meta.get_field(name)
    return get_attr(model_field).label or capfirst(model_field.verbose_name)


def get_field_rows(obj, states):
    """
    Return the local and catalog values of the given FieldStates of an object, each rendered as on the object's page.
    """
    if obj is None:
        return []
    # Render the catalog's values on a copy of the object
    catalog_obj = copy.copy(obj)
    for state in states:
        model_field = obj._meta.get_field(state.name)
        try:
            value = model_field.to_python(state.catalog)
        except (ValidationError, TypeError, ValueError):
            value = state.catalog
        setattr(catalog_obj, model_field.attname, value)

    rows = []
    for state in states:
        attr = get_attr(obj._meta.get_field(state.name))
        context = {'name': state.name}
        rows.append({
            'state': state,
            'label': get_field_label(type(obj), state.name),
            'current': attr.render(obj, context),
            'catalog': attr.render(catalog_obj, context),
            'blocked_by': ', '.join(str(get_field_label(type(obj), name)) for name in state.blocked_by),
        })
    return rows
