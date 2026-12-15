import django_filters
from django.contrib.contenttypes.models import ContentType
from django.db.models import Q
from django.utils.translation import gettext as _

from dcim.models import Manufacturer
from netbox.filtersets import ChangeLoggedModelFilterSet
from utilities.filters import MultiValueContentTypeFilter
from utilities.filtersets import register_filterset

from .choices import *
from .models import *

__all__ = (
    'EnrichmentFilterSet',
    'ImportRecordFilterSet',
    'ManufacturerMappingFilterSet',
)


@register_filterset
class ImportRecordFilterSet(ChangeLoggedModelFilterSet):
    q = django_filters.CharFilter(
        method='search',
        label=_('Search'),
    )
    object_type = MultiValueContentTypeFilter()
    object_type_id = django_filters.ModelMultipleChoiceFilter(
        queryset=ContentType.objects.all(),
        distinct=False,
        label=_('Object type (ID)'),
    )
    source = django_filters.MultipleChoiceFilter(
        choices=ImportRecordSourceChoices,
        distinct=False,
    )
    status = django_filters.MultipleChoiceFilter(
        choices=ImportRecordStatusChoices,
        distinct=False,
    )
    has_enrichment = django_filters.BooleanFilter(
        field_name='enrichment',
        lookup_expr='isnull',
        exclude=True,
        label=_('Has enrichment'),
    )
    match_method = django_filters.MultipleChoiceFilter(
        choices=ImportRecordMatchChoices,
        distinct=False,
    )
    has_conflicts = django_filters.BooleanFilter(
        method='filter_has_conflicts',
        label=_('Has conflicts'),
    )
    pinned_fields = django_filters.CharFilter(
        method='filter_pinned_fields',
        label=_('Pinned field'),
    )

    class Meta:
        model = ImportRecord
        fields = (
            'id', 'object_id', 'ndx_id', 'entry_type', 'vendor_slug', 'checksum',
            'last_imported',
        )

    def search(self, queryset, name, value):
        if not value.strip():
            return queryset
        return queryset.filter(
            Q(ndx_id__icontains=value) |
            Q(vendor_slug__icontains=value)
        )

    def filter_has_conflicts(self, queryset, name, value):
        if value is None:
            return queryset
        return queryset.exclude(conflicts=[]) if value else queryset.filter(conflicts=[])

    def filter_pinned_fields(self, queryset, name, value):
        if not value:
            return queryset
        return queryset.filter(pinned_fields__contains=[value])


@register_filterset
class EnrichmentFilterSet(ChangeLoggedModelFilterSet):
    q = django_filters.CharFilter(
        method='search',
        label=_('Search'),
    )
    import_record_id = django_filters.ModelMultipleChoiceFilter(
        field_name='import_record',
        queryset=ImportRecord.objects.all(),
        distinct=False,
        label=_('Import record (ID)'),
    )

    class Meta:
        model = Enrichment
        fields = (
            'id', 'tdp_watts', 'airflow_cfm', 'cooling_type', 'ga_date', 'eol_announced', 'eos_date', 'eosw_date',
            'eosec_date', 'last_support_date', 'max_operating_temp_c', 'min_operating_temp_c',
            'max_operating_humidity', 'min_operating_humidity', 'max_operating_altitude_m', 'ingress_protection',
            'mtbf_hours', 'typical_power_draw_watts', 'max_power_draw_watts', 'noise_level_dba',
            'power_capacity_watts', 'nos', 'nos_family', 'snmp_sys_object_id', 'snmp_vendor_oid_prefix',
            'has_lifecycle', 'has_thermal', 'has_environmental', 'has_operational', 'has_platform', 'has_snmp',
        )

    def search(self, queryset, name, value):
        if not value.strip():
            return queryset
        return queryset.filter(
            Q(import_record__ndx_id__icontains=value) |
            Q(nos__icontains=value) |
            Q(nos_family__icontains=value)
        )


@register_filterset
class ManufacturerMappingFilterSet(ChangeLoggedModelFilterSet):
    q = django_filters.CharFilter(
        method='search',
        label=_('Search'),
    )
    manufacturer_id = django_filters.ModelMultipleChoiceFilter(
        field_name='manufacturer',
        queryset=Manufacturer.objects.all(),
        distinct=False,
        label=_('Manufacturer (ID)'),
    )
    manufacturer = django_filters.ModelMultipleChoiceFilter(
        field_name='manufacturer__slug',
        queryset=Manufacturer.objects.all(),
        distinct=False,
        to_field_name='slug',
        label=_('Manufacturer (slug)'),
    )

    class Meta:
        model = ManufacturerMapping
        fields = ('id', 'name')

    def search(self, queryset, name, value):
        if not value.strip():
            return queryset
        return queryset.filter(
            Q(name__icontains=value) |
            Q(manufacturer__name__icontains=value)
        )
