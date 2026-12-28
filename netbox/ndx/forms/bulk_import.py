from django.utils.translation import gettext_lazy as _

from dcim.models import Manufacturer
from ndx.models import ManufacturerMapping
from utilities.forms import CSVModelForm
from utilities.forms.fields import CSVModelChoiceField

__all__ = (
    'ManufacturerMappingImportForm',
)


class ManufacturerMappingImportForm(CSVModelForm):
    manufacturer = CSVModelChoiceField(
        label=_('Manufacturer'),
        queryset=Manufacturer.objects.all(),
        to_field_name='name',
        help_text=_('Name of the local manufacturer')
    )

    class Meta:
        model = ManufacturerMapping
        fields = ('name', 'manufacturer')
