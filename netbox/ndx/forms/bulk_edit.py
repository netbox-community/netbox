from django import forms
from django.utils.translation import gettext_lazy as _

from dcim.models import Manufacturer
from ndx.models import ManufacturerMapping
from netbox.forms.mixins import ChangelogMessageMixin
from utilities.forms import BulkEditForm
from utilities.forms.fields import DynamicModelChoiceField

__all__ = (
    'ManufacturerMappingBulkEditForm',
)


class ManufacturerMappingBulkEditForm(ChangelogMessageMixin, BulkEditForm):
    pk = forms.ModelMultipleChoiceField(
        queryset=ManufacturerMapping.objects.all(),
        widget=forms.MultipleHiddenInput
    )
    manufacturer = DynamicModelChoiceField(
        label=_('Manufacturer'),
        queryset=Manufacturer.objects.all(),
        required=False
    )

    nullable_fields = ()
