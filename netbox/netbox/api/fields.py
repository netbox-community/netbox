from functools import cached_property

from django.contrib.contenttypes.fields import GenericRelation
from django.core.exceptions import ImproperlyConfigured, ObjectDoesNotExist
from django.db.backends.postgresql.psycopg_any import NumericRange
from django.db.models.fields.related_descriptors import ReverseManyToOneDescriptor
from django.utils.translation import gettext_lazy as _
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema_field
from netaddr import IPNetwork
from rest_framework import serializers
from rest_framework.exceptions import ValidationError
from rest_framework.fields import get_attribute
from rest_framework.relations import PrimaryKeyRelatedField, RelatedField

from utilities.data import get_inclusive_integer_range_bounds

__all__ = (
    'AttributesField',
    'ChoiceField',
    'ContentTypeField',
    'IPNetworkSerializer',
    'IntegerRangeSerializer',
    'RelatedObjectCountField',
    'RelatedObjectsField',
    'SerializedPKRelatedField',
    'get_nested_serializer_context',
)


def get_nested_serializer_context(context):
    """
    Return the context for a serializer instantiated by another (e.g. in a method field), preserving the request and
    any request for native values (see BaseModelSerializer).
    """
    nested_context = {'request': context.get('request')}
    if 'native_values' in context:
        nested_context['native_values'] = context['native_values']
    return nested_context


class FieldSelectionMixin:
    """
    Holds the fields to include or omit beneath a field which renders related objects through a nested serializer.
    """
    _include = None
    _omit = None

    def select_fields(self, include=None, omit=None):
        """Add trees of field paths to include in or omit from the nested serializer (see parse_field_paths())."""
        self._include = merge_field_trees(self._include, include)
        self._omit = merge_field_trees(self._omit, omit)

    def _get_nested_serializer(self, serializer_class, **kwargs):
        serializer = serializer_class(context=get_nested_serializer_context(self.context), **kwargs)
        if self._include or self._omit:
            serializer.select_fields(include=self._include, omit=self._omit)
        return serializer


def merge_field_trees(*trees):
    """Merge trees of field paths (see parse_field_paths())."""
    merged = {}
    for tree in trees:
        for name, subtree in (tree or {}).items():
            merged[name] = merge_field_trees(merged.get(name), subtree)
    return merged


class ChoiceField(serializers.Field):
    """
    Represent a ChoiceField as {'value': <DB value>, 'label': <string>}. Accepts a single value on write.

    :param choices: An iterable of choices in the form (value, key).
    :param allow_blank: Allow blank values in addition to the listed choices.
    """
    def __init__(self, choices, allow_blank=False, **kwargs):
        self.choiceset = choices
        self.allow_blank = allow_blank
        self._choices = dict()

        # Unpack grouped choices
        for k, v in choices:
            if type(v) in [list, tuple]:
                for k2, v2 in v:
                    self._choices[k2] = v2
            else:
                self._choices[k] = v

        super().__init__(**kwargs)

    def validate_empty_values(self, data):
        # Convert null to an empty string unless allow_null == True
        if data is None:
            if self.allow_null:
                return True, None
            data = ''
        return super().validate_empty_values(data)

    def to_representation(self, obj):
        if obj != '':
            # Use an empty string in place of the choice label if it cannot be resolved (i.e. because a previously
            # configured choice has been removed from FIELD_CHOICES).
            return {
                'value': obj,
                'label': self._choices.get(obj, ''),
            }
        return None

    def to_internal_value(self, data):
        if data == '':
            if self.allow_blank:
                return data
            raise ValidationError(_("This field may not be blank."))

        # Provide an explicit error message if the request is trying to write a dict or list
        if isinstance(data, (dict, list)):
            raise ValidationError(
                _('Value must be passed directly (e.g. "foo": 123); do not use a dictionary or list.')
            )

        # Check for string representations of boolean/integer values
        if hasattr(data, 'lower'):
            if data.lower() == 'true':
                data = True
            elif data.lower() == 'false':
                data = False
            else:
                try:
                    data = int(data)
                except ValueError:
                    pass

        try:
            if data in self._choices:
                return data
        except TypeError:  # Input is an unhashable type
            pass

        raise ValidationError(_("{value} is not a valid choice.").format(value=data))

    @property
    def choices(self):
        return self._choices


@extend_schema_field(OpenApiTypes.STR)
class ContentTypeField(RelatedField):
    """
    Represent a ContentType as '<app_label>.<model>'
    """
    default_error_messages = {
        "does_not_exist": _("Invalid content type: {content_type}"),
        "invalid": _("Invalid value. Specify a content type as '<app_label>.<model_name>'."),
    }

    def to_internal_value(self, data):
        try:
            app_label, model = data.split('.')
            # Scoped to the field's declared queryset, not the raw ContentType table (#22748).
            return self.get_queryset().get(app_label=app_label, model=model)
        except ObjectDoesNotExist:
            self.fail('does_not_exist', content_type=data)
        except (AttributeError, TypeError, ValueError):
            self.fail('invalid')

    def to_representation(self, obj):
        return f"{obj.app_label}.{obj.model}"


class IPNetworkSerializer(serializers.Serializer):
    """
    Representation of an IP network value (e.g. 192.0.2.0/24).
    """
    def to_representation(self, instance):
        if self.context.get('native_values'):
            return instance if isinstance(instance, IPNetwork) else IPNetwork(instance)
        return str(instance)

    def to_internal_value(self, value):
        return IPNetwork(value)


class SerializedPKRelatedField(FieldSelectionMixin, PrimaryKeyRelatedField):
    """
    Extends PrimaryKeyRelatedField to return a serialized object on read. This is useful for representing related
    objects in a ManyToManyField while still allowing a set of primary keys to be written.
    """
    def __init__(self, serializer, nested=False, **kwargs):
        self.serializer = serializer
        self.nested = nested
        self.pk_field = kwargs.pop('pk_field', None)

        super().__init__(**kwargs)

    # One per field instance, which DRF copies for every serializer instance
    @cached_property
    def _nested_serializer(self):
        return self._get_nested_serializer(self.serializer, nested=self.nested)

    def to_representation(self, value):
        return self._nested_serializer.to_representation(value)


@extend_schema_field(OpenApiTypes.INT64)
class RelatedObjectCountField(serializers.ReadOnlyField):
    """
    Represents a read-only integer count of related objects (e.g. the number of racks assigned to a site). This field
    is detected by get_annotations_for_serializer() when determining the annotations to be added to a queryset
    depending on the serializer fields selected for inclusion in the response.

    :param relation: A reverse relation or a GenericRelation
    :param fallback_source: Attribute read when unannotated, as on exports and writes, which need field_prefetches
    """
    def __init__(self, relation, *, fallback_source=None, **kwargs):
        self.relation = relation
        self.fallback_source = fallback_source

        super().__init__(**kwargs)

    def get_attribute(self, instance):
        if not self.fallback_source:
            return super().get_attribute(instance)
        try:
            return get_attribute(instance, self.source_attrs)
        except (AttributeError, KeyError):
            return get_attribute(instance, self.fallback_source.split('.'))


class RelatedObjectsField(FieldSelectionMixin, serializers.Field):
    """
    Represents the objects of a reverse relation (e.g. the interfaces of a device) as a read-only list of their nested
    representations. Declare it in the serializer's Meta.optional_fields, so that it is rendered only when requested.
    The list includes only the objects the requesting user is permitted to view (or all, without a request).

    :param relation: The name of a reverse relation, a many-to-many field, or a GenericRelation
    """
    def __init__(self, relation, **kwargs):
        self.relation = relation
        kwargs['read_only'] = True
        super().__init__(**kwargs)

    @property
    def to_attr(self):
        """The attribute to which get_prefetches_for_serializer() prefetches the permitted objects."""
        return f'_included_{self.relation}'

    def get_related_model(self, model):
        # Covers reverse many-to-one and many-to-many relations, many-to-many fields, and GenericRelations
        descriptor = getattr(model, self.relation, None)
        if not isinstance(descriptor, ReverseManyToOneDescriptor):
            raise ImproperlyConfigured(
                f"RelatedObjectsField requires a reverse relation, a many-to-many field, or a GenericRelation; "
                f"{model.__name__}.{self.relation} is none of these."
            )
        # A field declared on this model (rather than on the related one) points to the related model
        if isinstance(descriptor.field, GenericRelation) or not getattr(descriptor, 'reverse', True):
            return descriptor.field.related_model
        return descriptor.field.model

    def get_serializer_class(self, model):
        # Resolved lazily to avoid circular imports between serializer modules
        from utilities.api import get_serializer_for_model
        return get_serializer_for_model(self.get_related_model(model))

    @cached_property
    def _nested_serializer(self):
        return self._get_nested_serializer(self.get_serializer_class(self.parent.Meta.model), nested=True)

    def get_attribute(self, instance):
        try:
            return getattr(instance, self.to_attr)
        except AttributeError:
            # Not prefetched
            queryset = getattr(instance, self.relation).all()
            if request := self.context.get('request'):
                queryset = queryset.restrict(request.user, 'view')
            return queryset

    def to_representation(self, value):
        return [self._nested_serializer.to_representation(obj) for obj in value]


class IntegerRangeSerializer(serializers.Serializer):
    """
    Represents a range of integers.
    """
    def to_internal_value(self, data):
        if not isinstance(data, (list, tuple)) or len(data) != 2:
            raise ValidationError(_("Ranges must be specified in the form (lower, upper)."))
        if type(data[0]) is not int or type(data[1]) is not int:
            raise ValidationError(_("Range boundaries must be defined as integers."))

        return NumericRange(data[0], data[1] + 1, bounds='[)')

    def to_representation(self, instance):
        return get_inclusive_integer_range_bounds(instance)


class AttributesField(serializers.JSONField):
    """
    Custom attributes stored as JSON data.
    """
    def to_internal_value(self, data):
        data = super().to_internal_value(data)

        # If updating an object, start with the initial attribute data. This enables the client to modify
        # individual attributes without having to rewrite the entire field.
        if data and self.parent.instance:
            initial_data = getattr(self.parent.instance, self.source, None) or {}
            return {**initial_data, **data}

        return data
