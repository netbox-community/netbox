from django import forms
from django.utils.translation import gettext_lazy as _

from dcim.models import Manufacturer
from ndx.models import ManufacturerMapping
from netbox.forms.mixins import ChangelogMessageMixin
from utilities.forms.fields import DynamicModelChoiceField
from utilities.forms.rendering import FieldSet

__all__ = (
    'CatalogEntryReviewForm',
    'ManufacturerMappingForm',
)


class ManufacturerMappingForm(ChangelogMessageMixin, forms.ModelForm):
    manufacturer = DynamicModelChoiceField(
        label=_('Manufacturer'),
        queryset=Manufacturer.objects.all(),
        help_text=_('The local manufacturer to which catalog entries of this manufacturer are imported')
    )

    fieldsets = (
        FieldSet('name', 'manufacturer', name=_('Manufacturer Mapping')),
    )

    class Meta:
        model = ManufacturerMapping
        fields = ('name', 'manufacturer')


class CatalogEntryReviewForm(forms.Form):
    """
    Select the existing object (if any) to which a catalog entry is imported.
    """
    target = DynamicModelChoiceField(
        queryset=Manufacturer.objects.none(),
        required=False,
        selector=True,
        help_text=_('Leave empty to import to the object matched automatically (if any)')
    )

    def __init__(self, model, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['target'].queryset = model.objects.all()
        self.fields['target'].label = _('Existing {object_type}').format(object_type=model._meta.verbose_name)
