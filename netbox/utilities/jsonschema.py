from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum
from typing import Any
from urllib.parse import urldefrag

import jsonschema
from django import forms
from django.contrib.postgres.forms import SimpleArrayField
from django.core.exceptions import ValidationError
from django.core.validators import RegexValidator
from django.utils.translation import gettext_lazy as _
from jsonschema.exceptions import SchemaError
from jsonschema.exceptions import ValidationError as JSONValidationError
from jsonschema.validators import validator_for
from jsonschema_specifications import REGISTRY as SPECIFICATIONS
from referencing import Registry, Resource, Specification
from referencing.exceptions import InvalidAnchor, NoSuchAnchor, PointerToNowhere, Unresolvable
from referencing.jsonschema import specification_with

from utilities.string import title
from utilities.templatetags.builtins.filters import render_markdown
from utilities.validators import MultipleOfValidator

__all__ = (
    'JSONSchemaProperty',
    'PropertyTypeEnum',
    'StringFormatEnum',
    'validate_json',
    'validate_schema',
)


class PropertyTypeEnum(Enum):
    STRING = 'string'
    INTEGER = 'integer'
    NUMBER = 'number'
    BOOLEAN = 'boolean'
    ARRAY = 'array'
    OBJECT = 'object'


class StringFormatEnum(Enum):
    EMAIL = 'email'
    URI = 'uri'
    IRI = 'iri'
    UUID = 'uuid'
    DATE = 'date'
    TIME = 'time'
    DATETIME = 'datetime'


FORM_FIELDS = {
    PropertyTypeEnum.STRING.value: forms.CharField,
    PropertyTypeEnum.INTEGER.value: forms.IntegerField,
    PropertyTypeEnum.NUMBER.value: forms.FloatField,
    PropertyTypeEnum.BOOLEAN.value: forms.BooleanField,
    PropertyTypeEnum.ARRAY.value: SimpleArrayField,
    PropertyTypeEnum.OBJECT.value: forms.JSONField,
}

STRING_FORM_FIELDS = {
    StringFormatEnum.EMAIL.value: forms.EmailField,
    StringFormatEnum.URI.value: forms.URLField,
    StringFormatEnum.IRI.value: forms.URLField,
    StringFormatEnum.UUID.value: forms.UUIDField,
    StringFormatEnum.DATE.value: forms.DateField,
    StringFormatEnum.TIME.value: forms.TimeField,
    StringFormatEnum.DATETIME.value: forms.DateTimeField,
}


@dataclass
class JSONSchemaProperty:
    type: PropertyTypeEnum = PropertyTypeEnum.STRING.value
    title: str | None = None
    description: str | None = None
    default: Any = None
    enum: list | None = None

    # Strings
    minLength: int | None = None
    maxLength: int | None = None
    pattern: str | None = None  # Regex
    format: StringFormatEnum | None = None

    # Numbers
    minimum: int | float | None = None
    maximum: int | float | None = None
    multipleOf: int | float | None = None

    # Arrays
    items: dict | None = field(default_factory=dict)

    def to_form_field(self, name, required=False):
        """
        Instantiate and return a Django form field suitable for editing the property's value.
        """
        field_class = self.field_class
        field_kwargs = {
            'label': self.title or title(name),
            'help_text': render_markdown(self.description),
            'required': required,
            'initial': self.default,
        }

        # Choices
        if self.type == PropertyTypeEnum.ARRAY.value and (item_enums := self.items.get('enum')):
            field_kwargs['choices'] = [(v, v) for v in item_enums]
        elif self.enum:
            choices = [(v, v) for v in self.enum]
            if not required:
                choices = [(None, ''), *choices]
            field_kwargs['choices'] = choices
            if issubclass(field_class, forms.TypedChoiceField):
                # The widget submits each choice as a string; map it back to the enum member so a
                # non-string enum (e.g. integer) keeps the type the schema validates it against.
                field_kwargs['coerce'] = {str(v): v for v in self.enum}.get

        # Arrays
        if self.type == PropertyTypeEnum.ARRAY.value:
            if not self.items.get('enum'):
                items_type = self.items.get('type', PropertyTypeEnum.STRING.value)
                field_kwargs['base_field'] = FORM_FIELDS[items_type]()

        # String validation
        if self.type == PropertyTypeEnum.STRING.value:
            # Checking against CharField is safe because the other CharField-derived fields are
            # ruled out by the "is a string" check above. UUIDField is the exception: it cleans to
            # a uuid.UUID, which the length validators can't call len() on.
            if issubclass(field_class, forms.CharField) and not issubclass(field_class, forms.UUIDField):
                if self.minLength is not None:
                    field_kwargs['min_length'] = self.minLength
                if self.maxLength is not None:
                    field_kwargs['max_length'] = self.maxLength
            if self.pattern is not None:
                field_kwargs['validators'] = [
                    RegexValidator(regex=self.pattern)
                ]

        # Integer/number validation
        elif self.type in (PropertyTypeEnum.INTEGER.value, PropertyTypeEnum.NUMBER.value):
            if issubclass(field_class, forms.IntegerField):
                field_kwargs['widget'] = forms.NumberInput(attrs={'step': 'any'})
                if self.minimum is not None:
                    field_kwargs['min_value'] = self.minimum
                if self.maximum is not None:
                    field_kwargs['max_value'] = self.maximum
            if self.multipleOf:
                field_kwargs['validators'] = [
                    MultipleOfValidator(multiple=self.multipleOf)
                ]

        return self.field_class(**field_kwargs)

    @property
    def field_class(self):
        """
        Resolve the property's type (and string format, if specified) to the appropriate field class.
        """
        if self.type == PropertyTypeEnum.ARRAY.value and self.items.get('enum'):
            return forms.MultipleChoiceField
        if self.enum:
            if self.type == PropertyTypeEnum.ARRAY.value:
                return forms.MultipleChoiceField
            return forms.TypedChoiceField
        if self.type == PropertyTypeEnum.STRING.value and self.format is not None:
            try:
                return STRING_FORM_FIELDS[self.format]
            except KeyError:
                raise ValueError(f"Unsupported string format type: {self.format}")
        try:
            return FORM_FIELDS[self.type]
        except KeyError:
            raise ValueError(f"Unknown property type: {self.type}")


def validate_json(data, schema):
    """
    Validate data against a JSON schema without retrieving remote references. Raises jsonschema's ValidationError if
    the data is invalid or a reference cannot be resolved.
    """
    try:
        # An empty registry has no means of retrieval, unlike the default used by jsonschema
        jsonschema.validate(data, schema=schema, registry=Registry())
    except Unresolvable as e:
        raise JSONValidationError(get_resolution_error_message(e, schema)) from e
    except (AttributeError, TypeError, ValueError) as e:
        # Raised when looking up some references, or when a reference's target is not a valid schema
        raise JSONValidationError(_("Invalid JSON schema definition: {error}").format(error=e)) from e


def get_resolution_error_message(error, schema):
    """
    Return a user-friendly message for a reference within a schema which could not be resolved.
    """
    # jsonschema wraps most (but not all) exceptions raised by referencing
    if isinstance(error.__cause__, Unresolvable):
        error = error.__cause__

    if isinstance(error, (InvalidAnchor, NoSuchAnchor, PointerToNowhere)):
        fragment = error.ref if isinstance(error, PointerToNowhere) else error.anchor
        # Identify the target document only if it's not the schema itself
        uri = '' if error.resource.contents is schema else error.resource.id() or ''
        reference = f'{uri}#{fragment}'
    else:
        reference = error.ref
        if urldefrag(reference).url:
            return _("Unable to resolve schema reference {reference} (remote references are not supported)").format(
                reference=reference
            )

    return _("Unable to resolve schema reference {reference}").format(reference=reference)


def get_specification(validator_class):
    """
    Return the referencing specification for the JSON schema draft implemented by a validator class.
    """
    return specification_with(
        validator_class.ID_OF(validator_class.META_SCHEMA),
        default=Specification.OPAQUE
    )


def get_subresources(resource, validator_class):
    """
    Yield the subschemas of a JSON schema resource, including those which referencing overlooks in older drafts.
    """
    yield from resource.subresources()

    subschemas = []
    if 'dependencies' in validator_class.VALIDATORS:
        subschemas.extend(resource.contents.get('dependencies', {}).values())
    for keyword in ('disallow', 'extends', 'type'):
        if keyword in validator_class.VALIDATORS:
            value = resource.contents.get(keyword)
            subschemas.extend(value if type(value) is list else [value])
    for subschema in subschemas:
        yield Resource.from_contents(subschema, default_specification=get_specification(validator_class))


def get_remote_references(schema):
    """
    Return a sorted list of all references within a valid JSON schema which point outside the schema itself. (The
    standard JSON Schema metaschemas ship with jsonschema, and are not considered remote.)
    """
    ValidatorClass = validator_for(schema)
    root = get_specification(ValidatorClass).create_resource(schema)
    remote_references = set()
    seen = set()

    # Walk only the locations which hold subschemas, as "$ref" may also appear as a property name or literal value
    queue = [(root, SPECIFICATIONS.resolver_with_root(root), ValidatorClass)]
    while queue:
        resource, resolver, validator_class = queue.pop()
        if not isinstance(resource.contents, Mapping):
            continue
        # A subschema may declare its own draft, which also applies to its descendants
        validator_class = validator_for(resource.contents, default=validator_class)
        # References may be recursive, and a subschema may be reached under more than one draft
        key = (id(resource.contents), validator_class)
        if key in seen:
            continue
        seen.add(key)

        for keyword in ('$ref', '$dynamicRef'):
            reference = resource.contents.get(keyword)
            if keyword not in validator_class.VALIDATORS or type(reference) is not str:
                continue
            try:
                resolved = resolver.lookup(reference)
            except (InvalidAnchor, NoSuchAnchor, PointerToNowhere):
                # The target document is known, so the reference is broken rather than remote
                continue
            except Unresolvable:
                if urldefrag(reference).url:
                    remote_references.add(reference)
                continue
            except (AttributeError, TypeError) as e:
                # referencing cannot search some valid schemas (e.g. where "dependencies" mixes schemas and lists)
                raise ValueError(
                    _("Unable to resolve schema reference {reference}").format(reference=reference)
                ) from e
            # The target may be somewhere not otherwise recognized as holding a subschema
            target = Resource.from_contents(
                resolved.contents, default_specification=get_specification(validator_class)
            )
            queue.append((target, resolved.resolver, validator_class))

        for subresource in get_subresources(resource, validator_class):
            if isinstance(subresource.contents, Mapping):
                # A subschema may declare its own base URI
                queue.append((subresource, resolver.in_subresource(subresource), validator_class))

    return sorted(remote_references)


def validate_schema(schema):
    """
    Check that a minimum JSON schema definition is defined, and that it contains no remote references.
    """
    # Pass on empty values
    if schema in (None, ''):
        return
    # Provide some basic sanity checking (not provided by jsonschema)
    if type(schema) is not dict:
        raise ValidationError(_("Invalid JSON schema definition"))
    try:
        ValidatorClass = validator_for(schema)
        ValidatorClass.check_schema(schema)
    except SchemaError as e:
        raise ValidationError(_("Invalid JSON schema definition: {error}").format(error=e))
    try:
        remote_references = get_remote_references(schema)
    except (AttributeError, TypeError, ValueError) as e:
        # Raised for a malformed URI, or a reference to something other than a valid schema
        raise ValidationError(_("Invalid JSON schema definition: {error}").format(error=e))
    if remote_references:
        raise ValidationError(
            _("Remote references are not supported in JSON schemas: {references}").format(
                references=', '.join(remote_references)
            )
        )
