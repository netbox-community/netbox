import re

from django import forms
from django.utils.translation import gettext_lazy as _

from netbox.models.features import ChangeLoggingMixin
from utilities.api import get_permitted_leaf_fields, get_requesting_user
from utilities.forms.fields import CSVQuerysetMixin, QueryField
from utilities.forms.mixins import BackgroundJobMixin, FilterModifierMixin

__all__ = (
    'BulkDeleteForm',
    'BulkEditForm',
    'BulkRenameForm',
    'CSVModelForm',
    'ConfirmationForm',
    'DeleteForm',
    'FilterForm',
    'TableConfigForm',
)


class ConfirmationForm(forms.Form):
    """
    A generic confirmation form. The form is not valid unless the `confirm` field is checked.
    """
    return_url = forms.CharField(
        required=False,
        widget=forms.HiddenInput()
    )
    confirm = forms.BooleanField(
        required=True,
        widget=forms.HiddenInput(),
        initial=True
    )


class DeleteForm(ConfirmationForm):
    """
    Confirm the deletion of an object, optionally providing a changelog message.
    """
    changelog_message = forms.CharField(
        required=False,
        max_length=200
    )

    def __init__(self, *args, instance=None, **kwargs):
        super().__init__(*args, **kwargs)

        # Hide the changelog_message filed if the model doesn't support change logging
        if instance is None or not issubclass(instance._meta.model, ChangeLoggingMixin):
            self.fields.pop('changelog_message')


class BulkEditForm(BackgroundJobMixin, forms.Form):
    """
    Provides bulk edit support for objects.

    Attributes:
        nullable_fields: A list of field names indicating which fields support being set to null/empty
    """
    nullable_fields = ()


class BulkRenameForm(forms.Form):
    """
    An extendable form to be used for renaming objects in bulk.
    """
    find = forms.CharField(
        strip=False
    )
    replace = forms.CharField(
        strip=False,
        required=False
    )
    use_regex = forms.BooleanField(
        required=False,
        initial=True,
        label=_('Use regular expressions')
    )

    def clean(self):
        super().clean()

        # Validate regular expression in "find" field
        if self.cleaned_data['use_regex']:
            try:
                re.compile(self.cleaned_data['find'])
            except re.error:
                raise forms.ValidationError({
                    'find': "Invalid regular expression"
                })


class BulkDeleteForm(BackgroundJobMixin, ConfirmationForm):
    pk = forms.ModelMultipleChoiceField(
        queryset=None,
        widget=forms.MultipleHiddenInput
    )
    changelog_message = forms.CharField(
        required=False,
        max_length=200
    )

    def __init__(self, model, *args, **kwargs):
        super().__init__(*args, **kwargs)

        self.fields['pk'].queryset = model.objects.all()

        # Hide the changelog_message filed if the model doesn't support change logging
        if model is None or not issubclass(model, ChangeLoggingMixin):
            self.fields.pop('changelog_message')


class CSVModelForm(forms.ModelForm):
    """
    ModelForm used for the import of objects in CSV format.
    """
    id = forms.IntegerField(
        label=_('ID'),
        required=False,
        help_text=_('Numeric ID of an existing object to update (if not creating a new object)')
    )

    def __init__(self, *args, headers=None, user=None, **kwargs):
        self.headers = headers or {}
        self._unsupported_attribute_references = []
        self._attribute_references_without_user = []
        super().__init__(*args, **kwargs)

        # Modify the model form to accommodate any customized to_field_name properties. A related object referenced
        # by an attribute named in the header is resolved considering only what the user (or else the user of the
        # current request) may view. Outside a request and without a user, it is not resolved, and clean() reports
        # an error.
        if any(to_field is not None for to_field in self.headers.values()):
            try:
                user = get_requesting_user(user)
            except RuntimeError:
                user = None
        for field_name, to_field in self.headers.items():
            if to_field is not None:
                field = self.fields[field_name]
                field.to_field_name = to_field
                if user is None and hasattr(field, 'queryset'):
                    field.queryset = field.queryset.none()
                    self._attribute_references_without_user.append(field_name)
                elif isinstance(field, CSVQuerysetMixin):
                    field.attribute_reference = True
                    field.user = user
                elif hasattr(field, 'queryset'):
                    # This field type cannot restrict a lookup across relations to viewable objects, so it may
                    # only compare a single field returned by the REST API, of objects the user may view. `pk` is
                    # an alias for the primary key.
                    model = field.queryset.model
                    leaf_field = model._meta.pk.name if to_field == 'pk' else to_field
                    if leaf_field not in get_permitted_leaf_fields(model):
                        field.queryset = field.queryset.none()
                        self._unsupported_attribute_references.append(field_name)
                    elif hasattr(field.queryset, 'restrict'):
                        field.queryset = field.queryset.restrict(user, 'view')

    @property
    def _refused_attribute_references(self):
        """
        Fields whose header names an attribute which cannot be resolved. clean() reports each as a form error.
        """
        return [*self._unsupported_attribute_references, *self._attribute_references_without_user]

    def get_related_filter(self, path, field_name, value):
        """
        Return filter parameters matching objects related through `path` to the object identified by `value` in the
        field `field_name`. Used to limit one field's queryset by the value of another.
        """
        field = self.fields[field_name]
        if field_name in self._refused_attribute_references:
            return {f'{path}__in': field.queryset.none()}
        if not getattr(field, 'attribute_reference', False):
            return {f'{path}__{field.to_field_name}': value}
        try:
            return {f'{path}__in': field.filter_by_value(value)}
        except forms.ValidationError:
            # The field reports the error itself
            return {f'{path}__in': field.queryset.none()}

    def clean(self):
        # Flag any invalid CSV headers
        for header in self.headers:
            if header not in self.fields:
                raise forms.ValidationError(
                    _("Unrecognized header: {name}").format(name=header)
                )

        # A header which references an attribute that cannot be resolved is an error for the whole form. The field's
        # own errors (e.g. an invalid choice) only restate it.
        if self._refused_attribute_references:
            for field_name in self._refused_attribute_references:
                self._errors.pop(field_name, None)
            errors = [
                _("Unsupported header: {name} ({field} cannot be referenced by {attribute})").format(
                    name=f'{field_name}.{self.headers[field_name]}',
                    field=field_name,
                    attribute=self.headers[field_name],
                )
                for field_name in self._unsupported_attribute_references
            ]
            if self._attribute_references_without_user:
                errors.append(
                    _("No user available to enforce view permissions. Pass the user to the import form.")
                )
            raise forms.ValidationError(errors)

        return super().clean()

    def _get_validation_exclusions(self):
        # Model validation would otherwise report a missing value for each field whose header cannot be resolved
        exclusions = super()._get_validation_exclusions()
        exclusions.update(self._refused_attribute_references)
        return exclusions


class FilterForm(FilterModifierMixin, forms.Form):
    """
    Base Form class for FilterSet forms.
    """
    q = QueryField(
        required=False,
        label=_('Search')
    )


class TableConfigForm(forms.Form):
    """
    Form for configuring user's table preferences.
    """
    available_columns = forms.MultipleChoiceField(
        choices=[],
        required=False,
        widget=forms.SelectMultiple(
            attrs={'size': 10, 'class': 'form-select'}
        ),
        label=_('Available Columns')
    )
    columns = forms.MultipleChoiceField(
        choices=[],
        required=False,
        widget=forms.SelectMultiple(
            attrs={'size': 10, 'class': 'form-select select-all'}
        ),
        label=_('Selected Columns')
    )

    def __init__(self, table, *args, **kwargs):
        self.table = table

        super().__init__(*args, **kwargs)

        # Initialize columns field based on table attributes
        if table:
            self.fields['available_columns'].choices = table.available_columns
            self.fields['columns'].choices = table.selected_columns

    @property
    def table_name(self):
        return self.table.__class__.__name__
