import copy
import logging
from collections.abc import MutableMapping
from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal

from django.core.exceptions import NON_FIELD_ERRORS, FieldDoesNotExist, ValidationError
from django.db import models
from django.utils.text import slugify
from django.utils.translation import gettext_lazy as _

from netbox.context import events_queue
from utilities.exceptions import PermissionsViolation
from utilities.querysets import RestrictedQuerySet

__all__ = (
    'UNEXPECTED_ERROR',
    'coerce_values',
    'enforce_object_permission',
    'event_scope',
    'find_manufacturer',
    'form_changes',
    'get_error_message',
    'get_or_create_manufacturer',
    'parse_strict_date',
    'save_form',
    'upsert',
)

logger = logging.getLogger('netbox.ndx.importers')

# Reported in place of the details of an unexpected error, which are logged instead
UNEXPECTED_ERROR = _("An unexpected error occurred; see the NetBox log for details.")


def _get_form_value(field, instance, name):
    value = getattr(instance, name, None)
    if hasattr(value, 'all'):
        value = list(value.all())
    return field.prepare_value(value)


def _bind_form(form_class, data, instance, user, trusted=()):
    supplied = set(data) - set(trusted)

    # When updating an object, leave fields which were not supplied unchanged. Model fields are populated from the
    # instance (rather than removed) because form validation may reference them.
    if instance.pk:
        model_fields = set(form_class._meta.fields or ())
        unbound_fields = form_class(instance=instance).fields
        data = {
            **{
                name: _get_form_value(field, instance, name)
                for name, field in unbound_fields.items() if name not in data and name in model_fields
            },
            **data,
        }
    form = form_class(data=data, instance=instance)
    if instance.pk:
        for name in [name for name in form.fields if name not in data]:
            del form.fields[name]
    # Limit the objects which may be referenced by supplied values to those the user can view
    if user is not None:
        for name, field in form.fields.items():
            if name in supplied and isinstance(getattr(field, 'queryset', None), RestrictedQuerySet):
                field.queryset = field.queryset.restrict(user, 'view')
    return form


def _fill_initial_values(form_class, data):
    # Mirror BulkImportView: omitted fields take their initial values (e.g. model and custom field defaults)
    for name, field in form_class().fields.items():
        if name not in data and field.initial is not None and not callable(field.initial):
            data[name] = field.initial


def _format_errors(form):
    return '; '.join(
        f'{name}: {" ".join(messages)}' if name != NON_FIELD_ERRORS else ' '.join(messages)
        for name, messages in form.errors.items()
    )


def _quantize_decimals(instance):
    # Match the precision with which decimal values are stored, so that an unchanged value (e.g. 1 for a stored 1.0)
    # isn't recorded as a change
    for field in instance._meta.concrete_fields:
        if isinstance(field, models.DecimalField) and isinstance(value := getattr(instance, field.attname), Decimal):
            setattr(instance, field.attname, value.quantize(Decimal(1).scaleb(-field.decimal_places)))


def _reset_instance(instance, original):
    # Discard the values which a failed validation assigned to the instance
    if not instance.pk:
        return type(instance)()
    for field in instance._meta.concrete_fields:
        if field.name in original:
            setattr(instance, field.attname, original[field.name])
    return instance


def _save(form, original, supplied):
    instance = form.instance
    # Restore any fields which were not supplied. Their values pass through the form only for validation, which may
    # not preserve their representation (e.g. an empty string in place of null).
    for field in instance._meta.concrete_fields:
        if field.name in original and field.name not in supplied:
            setattr(instance, field.attname, original[field.name])
    _quantize_decimals(instance)
    return form.save()


def save_form(form_class, data, instance, *, user=None, trusted=(), protected=(), warnings=None, label=''):
    """
    Validate catalog data through a NetBox import form and save the resulting object. Objects referenced by the
    data are limited to those the user may view, except for fields listed in `trusted` (which are supplied by the
    importer rather than the catalog).

    A value which the form rejects for any field not listed in `protected` is replaced (with "other" for a
    required choice field, or else by leaving the field unchanged/at its default) and the substitution is
    appended to `warnings`. Raises ValidationError if the data cannot be validated.
    """
    data = {k: v for k, v in data.items() if v is not None}
    original = {}
    if instance.pk:
        instance.snapshot()
        form_fields = set(form_class._meta.fields or ())
        original = {
            field.name: getattr(instance, field.attname)
            for field in instance._meta.concrete_fields if field.name in form_fields
        }
    else:
        _fill_initial_values(form_class, data)

    form = _bind_form(form_class, data, instance, user, trusted)
    if form.is_valid():
        return _save(form, original, set(data))

    rejected = [name for name in form.errors if name in data and name not in protected]
    if len(rejected) != len(form.errors):
        raise ValidationError(_format_errors(form))

    for name in rejected:
        value = data.pop(name)
        field = form.fields[name]
        if field.required and hasattr(field, 'valid_value') and field.valid_value('other'):
            data[name] = 'other'
        elif not instance.pk and field.initial is not None:
            data[name] = field.initial
        msg = f"{label}: rejected {name} {value!r} ({' '.join(form.errors[name])})"
        logger.warning(msg)
        if warnings is not None:
            warnings.append(msg)

    instance = _reset_instance(instance, original)
    form = _bind_form(form_class, data, instance, user, trusted)
    if not form.is_valid():
        raise ValidationError(_format_errors(form))
    return _save(form, original, set(data))


def form_changes(form_class, data, instance, *, user=None, trusted=()):
    """
    Return True if saving catalog data through an import form would change the given object (or if the data is
    invalid). Nothing is saved.
    """
    data = {k: v for k, v in data.items() if v is not None}
    # Fields which are not supplied are left unchanged when the form is saved
    attnames = [field.attname for field in instance._meta.concrete_fields if field.name in data]
    original = {attname: getattr(instance, attname) for attname in attnames}
    form = _bind_form(form_class, data, copy.copy(instance), user, trusted)
    if not form.is_valid():
        return True
    _quantize_decimals(form.instance)
    return any(getattr(form.instance, attname) != value for attname, value in original.items())


def coerce_values(model, values, warnings=None):
    """
    Convert catalog values to the Python types of the given model's fields. A value which cannot be converted (or
    which fails the field's validators, e.g. for maximum length or range) is replaced with the field's default.
    """
    coerced = {}
    for name, value in values.items():
        try:
            field = model._meta.get_field(name)
        except FieldDoesNotExist:
            coerced[name] = value
            continue
        if field.is_relation:
            coerced[name] = value
            continue
        try:
            # Discard the time portion of a timestamp supplied for a date field
            if type(field) is models.DateField and isinstance(value, str):
                value = value.split('T')[0]
            value = field.to_python(value)
            if value is None and not field.null:
                value = field.get_default()
            field.run_validators(value)
        except ValidationError as e:
            msg = f"{model._meta.verbose_name}: rejected {name} {value!r} ({' '.join(e.messages)})"
            logger.warning(msg)
            if warnings is not None:
                warnings.append(msg)
            value = field.get_default()
        coerced[name] = value
    return coerced


def upsert(model, lookup, values, warnings=None):
    """
    Create or update an object matching `lookup`, recording a pre-change snapshot for updates.
    """
    values = coerce_values(model, values, warnings)
    instance = model.objects.filter(**lookup).first()
    if instance is None:
        instance = model(**lookup, **values)
        instance.full_clean(validate_unique=False, validate_constraints=False)
        instance.save()
        return instance, True

    instance.snapshot()
    for name, value in values.items():
        setattr(instance, name, value)
    instance.full_clean(validate_unique=False, validate_constraints=False)
    instance.save()
    return instance, False


def get_error_message(exc):
    """
    Return a message describing a validation error (ValidationError or AbortRequest) for reporting.
    """
    return '; '.join(getattr(exc, 'messages', None) or [str(exc)])


def enforce_object_permission(obj, user, action):
    """
    Raise PermissionsViolation if the user's object-level permissions don't permit the given action on a saved object.
    """
    model = type(obj)
    if getattr(model, '_netbox_private', False):
        return
    if not model.objects.restrict(user, action).filter(pk=obj.pk).exists():
        raise PermissionsViolation()


def _copy_event(event):
    # Copy the parts of a queued event which are modified in place when further changes are coalesced into it
    event = copy.copy(event)
    event.data['snapshots'] = dict(event.data.get('snapshots') or {})
    event.data['object_change_ids'] = list(event.data.get('object_change_ids') or [])
    return event


class _ScopedEventQueue(MutableMapping):
    """
    An overlay of an event queue which holds the events queued within a scope. An event already in the underlying
    queue is copied before it is modified, so the underlying queue is unchanged until the scope is committed.
    """
    def __init__(self, base):
        self.base = base
        self.events = {}
        self.removed = set()

    def __contains__(self, key):
        return key in self.events or (key not in self.removed and key in self.base)

    def __getitem__(self, key):
        if key not in self.events:
            if key in self.removed:
                raise KeyError(key)
            self.events[key] = _copy_event(self.base[key])
        return self.events[key]

    def __setitem__(self, key, value):
        self.events[key] = value
        self.removed.discard(key)

    def __delitem__(self, key):
        if key not in self:
            raise KeyError(key)
        self.events.pop(key, None)
        self.removed.add(key)

    def __iter__(self):
        yield from (key for key in self.base if key not in self.removed and key not in self.events)
        yield from self.events

    def __len__(self):
        return sum(1 for _ in self)

    def commit(self):
        for key in self.removed:
            self.base.pop(key, None)
        self.base.update(self.events)


class EventScope:
    """
    The events queued within an event_scope(), which are added to the enclosing queue unless discarded.
    """
    def __init__(self):
        self.discarded = False

    def discard(self):
        self.discarded = True


@contextmanager
def event_scope():
    """
    Queue events in a scope whose changes may be rolled back. Its events are added to the enclosing queue when the
    scope exits normally, unless discarded (by calling discard() on the yielded EventScope).
    """
    queue = _ScopedEventQueue(events_queue.get())
    token = events_queue.set(queue)
    scope = EventScope()
    try:
        yield scope
    finally:
        events_queue.reset(token)
    if not scope.discarded:
        queue.commit()


def get_or_create_manufacturer(name, user=None):
    """
    Return the manufacturer matching the given name (per find_manufacturer()), creating it if necessary.
    Raises PermissionsViolation if the user may not create it.
    """
    from dcim.models import Manufacturer

    if manufacturer := find_manufacturer(name):
        return manufacturer
    manufacturer = Manufacturer(name=name, slug=slugify(name))
    manufacturer.full_clean()
    manufacturer.save()
    if user is not None:
        enforce_object_permission(manufacturer, user, 'add')
    return manufacturer


def find_manufacturer(name):
    """
    Return the existing manufacturer to which the given name is mapped, or else which matches it by slug or
    (case-insensitive) name, if any.
    """
    from dcim.models import Manufacturer
    from ndx.models import ManufacturerMapping

    if not name:
        return None
    if mapping := ManufacturerMapping.objects.filter(name__iexact=name).select_related('manufacturer').first():
        return mapping.manufacturer
    return (
        Manufacturer.objects.filter(slug=slugify(name)).first() or
        Manufacturer.objects.filter(name__iexact=name).first()
    )


def parse_strict_date(value):
    """
    Parse a YYYY-MM-DD string to a date. Returns None for any other value (including partial dates).
    """
    if not isinstance(value, str):
        return None
    try:
        return datetime.strptime(value.strip(), '%Y-%m-%d').date()
    except ValueError:
        return None
