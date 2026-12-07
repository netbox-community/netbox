from functools import cached_property

from django.utils.translation import gettext_lazy as _
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers
from rest_framework.fields import DateField, DateTimeField, TimeField, empty

from netbox.api.fields import RelatedObjectCountField, merge_field_trees
from utilities.api import get_related_object_by_attrs, parse_field_paths

from .fields import NetBoxAPIHyperlinkedIdentityField, NetBoxURLHyperlinkedIdentityField

__all__ = (
    'BaseModelSerializer',
    'ValidatedModelSerializer',
)


class BaseModelSerializer(serializers.ModelSerializer):
    url = NetBoxAPIHyperlinkedIdentityField()
    display_url = NetBoxURLHyperlinkedIdentityField()
    display = serializers.SerializerMethodField(read_only=True)

    def __init__(self, *args, nested=False, fields=None, omit=None, include=None, **kwargs):
        """
        Extends the base __init__() method to support dynamic fields.

        :param nested: Set to True if this serializer is being employed within a parent serializer
        :param fields: An iterable of fields to include when rendering the serialized object, If nested is
            True but no fields are specified, Meta.brief_fields will be used.
        :param omit: An iterable of fields to omit from the serialized object. Dotted paths (e.g. "site.slug") omit
            fields from nested objects.
        :param include: An iterable of fields to add to those otherwise rendered, including any declared in
            Meta.optional_fields. Dotted paths (e.g. "interfaces.mtu") add fields to nested objects.
        """
        self.nested = nested
        self._include_fields = fields or []
        self._omit_fields = []
        self._include_tree = {}
        self._omit_tree = {}
        self.select_fields(include=include, omit=omit)

        # Disable validators for nested objects (which already exist)
        if self.nested:
            self.validators = []

        # If this serializer is nested but no fields have been specified,
        # default to using Meta.brief_fields (if set)
        if self.nested and not fields and not self._omit_fields:
            self._include_fields = getattr(self.Meta, 'brief_fields', None)

        super().__init__(*args, **kwargs)

    def select_fields(self, include=None, omit=None):
        """
        Add to the fields to include or omit, each given as an iterable of (possibly dotted) field paths or as a tree
        of them (see parse_field_paths()). Call before the serializer's fields are first accessed.
        """
        omit = parse_field_paths(omit or (), prune=True)
        self._omit_fields = [*self._omit_fields, *(name for name, subtree in omit.items() if not subtree)]
        nested_omit = {name: subtree for name, subtree in omit.items() if subtree}
        self._omit_tree = merge_field_trees(self._omit_tree, nested_omit)
        self._include_tree = merge_field_trees(self._include_tree, parse_field_paths(include or ()))

    @property
    def resolves_existing_object(self):
        """
        Indicates whether this serializer resolves its input to an existing object, rather than validating new data.
        """
        return self.nested

    def run_validation(self, data=empty):
        # An existing object needs no validation, so skip validators and validate()
        if self.resolves_existing_object:
            is_empty_value, data = self.validate_empty_values(data)
            if is_empty_value:
                return data
            return self.to_internal_value(data)

        return super().run_validation(data)

    def to_internal_value(self, data):

        # Expect to receive the attrs or PK identifying an existing object
        if self.resolves_existing_object:
            queryset = self.Meta.model.objects.all()
            request = self.context.get('request')
            user = request.user if request else None
            return get_related_object_by_attrs(queryset, data, user=user)

        return super().to_internal_value(data)

    def get_field_names(self, declared_fields, info):
        """
        Add any requested fields from Meta.optional_fields, which DRF would otherwise require to be listed in
        Meta.fields. Writable optional fields are always added, so that they accept input (see fields).
        """
        if not (optional_fields := getattr(self.Meta, 'optional_fields', ())):
            return super().get_field_names(declared_fields, info)

        requested = self._requested_fields
        writable = {
            name for name in optional_fields
            if (field := declared_fields.get(name)) is not None and not field.read_only
        }
        declared_fields = {name: field for name, field in declared_fields.items() if name not in optional_fields}
        field_names = super().get_field_names(declared_fields, info)
        return [
            *field_names,
            *(name for name in optional_fields if (name in requested or name in writable) and name not in field_names),
        ]

    @property
    def _requested_fields(self):
        return {*self._include_tree, *(self._include_fields or ())}

    @cached_property
    def fields(self):
        """
        Override the fields property to return only specifically requested fields if needed.
        """
        fields = super().fields

        # Include only requested fields
        if self._include_fields:
            for field_name in set(fields) - {*self._include_fields, *self._include_tree}:
                fields.pop(field_name, None)

        # Remove omitted fields
        for field_name in set(self._omit_fields):
            fields.pop(field_name, None)

        # Render writable optional fields only on request
        for field_name in set(getattr(self.Meta, 'optional_fields', ())) - self._requested_fields:
            if field := fields.get(field_name):
                field.write_only = True

        # Related object counts are populated by annotations applied to the viewset's queryset, but these
        # annotations are not applied when the object is represented as a nested (brief) related object. Omit
        # fields without a fallback when serializing a nested object to avoid advertising fields that will never be
        # populated (and which would otherwise be declared as required in the generated OpenAPI schema). See #22154.
        if self.nested:
            for field_name, field in list(fields.items()):
                if isinstance(field, RelatedObjectCountField) and not field.fallback_source:
                    fields.pop(field_name)

        # Pass any fields included in or omitted from nested objects to the fields rendering them
        for field_name in {*self._include_tree, *self._omit_tree} & set(fields):
            include = self._include_tree.get(field_name)
            omit = self._omit_tree.get(field_name)
            if include or omit:
                field = fields[field_name]
                field = getattr(field, 'child', None) or getattr(field, 'child_relation', None) or field
                if not hasattr(field, 'select_fields'):
                    raise serializers.ValidationError(
                        _("Cannot select fields beneath {name}.").format(name=field_name)
                    )
                field.select_fields(include=include, omit=omit)

        # Return dates and times as native objects where requested, unless a field sets its own format
        if self.context.get('native_values'):
            for field in fields.values():
                if isinstance(field, (DateField, DateTimeField, TimeField)) and not hasattr(field, 'format'):
                    field.format = None

        return fields

    @extend_schema_field(OpenApiTypes.STR)
    def get_display(self, obj):
        return str(obj)


class ValidatedModelSerializer(BaseModelSerializer):
    """
    Extends the built-in ModelSerializer to enforce calling full_clean() on a copy of the associated instance during
    validation. (DRF does not do this by default; see https://github.com/encode/django-rest-framework/issues/3144)

    Serializers may declare `model_clean_fields` in Meta, naming scalar model fields whose clean()-normalized values
    must reach the database. DRF builds a fresh instance from the validated data on create, discarding what clean()
    wrote.
    """

    # Bypass DRF's built-in validation of unique constraints due to DRF bug #9410. Rely instead
    # on our own custom model validation (below).
    def get_unique_together_constraints(self, model):
        return []

    def validate(self, data):
        attrs = data.copy()

        # Skip ManyToManyFields
        opts = self.Meta.model._meta
        m2m_values = {}
        for field in [*opts.local_many_to_many, *opts.related_objects]:
            if field.name in attrs:
                m2m_values[field.name] = attrs.pop(field.name)

        # Run clean() on an instance of the model
        if self.instance is None:
            instance = self.Meta.model(**attrs)
        else:
            instance = self.instance
            for k, v in attrs.items():
                setattr(instance, k, v)
        instance._m2m_values = m2m_values
        # Skip uniqueness validation of individual fields inside `full_clean()` (this is handled by the serializer)
        instance.full_clean(validate_unique=False)

        # Preserve any normalization performed by model.clean() (e.g. stale custom field pruning)
        if 'custom_field_data' in attrs:
            data['custom_field_data'] = instance.custom_field_data

        for field_name in getattr(self.Meta, 'model_clean_fields', ()):
            data[field_name] = getattr(instance, field_name)

        return data
