from django import forms
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import FieldError, MultipleObjectsReturned, ObjectDoesNotExist
from django.db.models import Q
from django.utils.translation import gettext_lazy as _

from utilities.api import filter_by_attribute_reference, get_requesting_user, match_attribute_references
from utilities.choices import unpack_grouped_choices
from utilities.object_types import object_type_identifier

__all__ = (
    'CSVChoiceField',
    'CSVContentTypeField',
    'CSVModelChoiceField',
    'CSVModelMultipleChoiceField',
    'CSVMultipleChoiceField',
    'CSVMultipleContentTypeField',
    'CSVQuerysetMixin',
    'CSVTypedChoiceField',
)


class CSVSelectWidget(forms.Select):
    """
    Custom Select widget for CSV imports that treats blank values as omitted.
    This allows model defaults to be applied when a CSV field is present but empty.
    """
    def value_omitted_from_data(self, data, files, name):
        # Check if value is omitted using parent behavior
        if super().value_omitted_from_data(data, files, name):
            return True
        # Treat blank/empty strings as omitted to allow model defaults
        value = data.get(name)
        return value == '' or value is None


class CSVChoicesMixin:
    STATIC_CHOICES = True

    def __init__(self, *, choices=(), **kwargs):
        super().__init__(choices=choices, **kwargs)
        self.choices = unpack_grouped_choices(choices)


class CSVChoiceField(CSVChoicesMixin, forms.ChoiceField):
    """
    A CSV field which accepts a single selection value.
    Treats blank CSV values as omitted to allow model defaults.
    """
    widget = CSVSelectWidget


class CSVMultipleChoiceField(CSVChoicesMixin, forms.MultipleChoiceField):
    """
    A CSV field which accepts multiple selection values.
    """
    def to_python(self, value):
        if not value:
            return []
        if not isinstance(value, str):
            raise forms.ValidationError(_("Invalid value for a multiple choice field: {value}").format(value=value))
        return value.split(',')


class CSVTypedChoiceField(forms.TypedChoiceField):
    """
    A CSV field for typed choice values.
    Treats blank CSV values as omitted to allow model defaults.
    """
    STATIC_CHOICES = True
    widget = CSVSelectWidget


class CSVQuerysetMixin:
    """
    Provides lookup of objects in a CSV field's queryset by a single CSV value. A value may be resolved by a related
    object attribute named in the column header (e.g. `site.slug`), considering only objects and fields the user could
    read through the REST API. CSVModelForm sets `attribute_reference` and `user`. Without a user, the user of the
    current request is used. Outside a request, RuntimeError is raised.
    """
    attribute_reference = False
    user = None

    def filter_by_value(self, value):
        """
        Return the objects in the field's queryset matching a single CSV value.
        """
        if not self.attribute_reference:
            return self.queryset.filter(**{self.to_field_name or 'pk': value})
        user = get_requesting_user(self.user)
        return filter_by_attribute_reference(self.queryset, {self.to_field_name: value}, user)

    def _check_values(self, value):
        """
        Resolve each value of a multiple choice field by its attribute reference.
        """
        if not self.attribute_reference:
            return super()._check_values(value)
        items = list(dict.fromkeys(value))
        matches = match_attribute_references(
            self.queryset, [{self.to_field_name: item} for item in items], get_requesting_user(self.user)
        )
        for item, pks in zip(items, matches):
            if not pks:
                raise forms.ValidationError(
                    self.error_messages['invalid_choice'], code='invalid_choice', params={'value': item}
                )
        return self.queryset.filter(pk__in=set().union(*matches))


class CSVModelChoiceField(CSVQuerysetMixin, forms.ModelChoiceField):
    """
    Extends Django's `ModelChoiceField` to provide additional validation for CSV values.
    """
    default_error_messages = {
        'invalid_choice': _('Object not found: %(value)s'),
    }

    def to_python(self, value):
        try:
            if self.attribute_reference and value not in self.empty_values:
                return self.filter_by_value(value).get()
            return super().to_python(value)
        except ObjectDoesNotExist:
            raise forms.ValidationError(
                self.error_messages['invalid_choice'], code='invalid_choice', params={'value': value}
            )
        except MultipleObjectsReturned:
            raise forms.ValidationError(
                _('"{value}" is not a unique value for this field; multiple objects were found').format(value=value)
            )
        except FieldError:
            raise forms.ValidationError(
                _('"{field_name}" is an invalid accessor field name.').format(field_name=self.to_field_name)
            )


class CSVModelMultipleChoiceField(CSVQuerysetMixin, forms.ModelMultipleChoiceField):
    """
    Extends Django's `ModelMultipleChoiceField` to support comma-separated values.
    """
    default_error_messages = {
        'invalid_choice': _('Object not found: %(value)s'),
    }

    def clean(self, value):
        if not isinstance(value, list):
            value = value.split(',') if value else []
        return super().clean(value)


class CSVContentTypeField(CSVModelChoiceField):
    """
    CSV field for referencing a single content type, in the form `<app>.<model>`.
    """
    STATIC_CHOICES = True

    def prepare_value(self, value):
        return object_type_identifier(value)

    def to_python(self, value):
        if not value:
            return None
        try:
            app_label, model = value.split('.')
        except ValueError:
            raise forms.ValidationError(_('Object type must be specified as "<app>.<model>"'))
        try:
            return self.queryset.get(app_label=app_label, model=model)
        except ObjectDoesNotExist:
            raise forms.ValidationError(_('Invalid object type'))


class CSVMultipleContentTypeField(CSVQuerysetMixin, forms.ModelMultipleChoiceField):
    """
    CSV field for referencing one or more content types, in the form `<app>.<model>`.
    """
    STATIC_CHOICES = True

    # TODO: Improve validation of selected ContentTypes
    def prepare_value(self, value):
        if not value:
            return None
        if type(value) is str:
            ct_filter = Q()
            for name in value.split(','):
                app_label, model = name.split('.')
                ct_filter |= Q(app_label=app_label, model=model)
            return list(ContentType.objects.filter(ct_filter).values_list('pk', flat=True))
        return object_type_identifier(value)
