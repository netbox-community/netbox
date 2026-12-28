import django_tables2 as tables
from django.utils.translation import gettext_lazy as _

from ndx.models import ImportRecord, ManufacturerMapping, Provenance
from netbox.tables import BaseTable, NetBoxTable, columns

from .template_code import IMPORT_RECORD_CONFLICTS, PROVENANCE_SOURCE

__all__ = (
    'ImportRecordTable',
    'ManufacturerMappingTable',
    'ProvenanceTable',
)


class ImportRecordTable(NetBoxTable):
    ndx_id = tables.Column(
        verbose_name=_('NDX ID'),
        linkify=True
    )
    object_type = columns.ContentTypeColumn(
        verbose_name=_('Object Type')
    )
    object = tables.Column(
        verbose_name=_('Object'),
        linkify=True,
        orderable=False
    )
    source = columns.ChoiceFieldColumn(
        verbose_name=_('Source')
    )
    status = columns.ChoiceFieldColumn(
        verbose_name=_('Status')
    )
    match_method = columns.ChoiceFieldColumn(
        verbose_name=_('Match Method')
    )
    conflicts = columns.TemplateColumn(
        template_code=IMPORT_RECORD_CONFLICTS,
        verbose_name=_('Conflicts'),
        orderable=False
    )
    pinned_fields = columns.ArrayColumn(
        verbose_name=_('Pinned Fields'),
        orderable=False
    )
    last_imported = columns.DateTimeColumn(
        verbose_name=_('Last Imported')
    )
    actions = columns.ActionsColumn(
        actions=('delete', 'changelog')
    )

    class Meta(NetBoxTable.Meta):
        model = ImportRecord
        fields = (
            'pk', 'id', 'ndx_id', 'entry_type', 'vendor_slug', 'object_type', 'object', 'source', 'checksum',
            'status', 'match_method', 'conflicts', 'pinned_fields', 'last_imported', 'created', 'last_updated',
            'actions',
        )
        default_columns = (
            'pk', 'ndx_id', 'object_type', 'object', 'source', 'status', 'match_method', 'conflicts', 'last_imported',
        )


class ManufacturerMappingTable(NetBoxTable):
    name = tables.Column(
        verbose_name=_('Name'),
        linkify=True
    )
    manufacturer = tables.Column(
        verbose_name=_('Manufacturer'),
        linkify=True
    )

    class Meta(NetBoxTable.Meta):
        model = ManufacturerMapping
        fields = ('pk', 'id', 'name', 'manufacturer', 'created', 'last_updated', 'actions')
        default_columns = ('pk', 'name', 'manufacturer')


class ProvenanceTable(BaseTable):
    field = tables.Column(
        verbose_name=_('Field')
    )
    source = columns.TemplateColumn(
        template_code=PROVENANCE_SOURCE,
        verbose_name=_('Source')
    )
    type = tables.Column(
        verbose_name=_('Type')
    )
    confidence = tables.Column(
        verbose_name=_('Confidence')
    )
    retrieved = columns.DateColumn(
        verbose_name=_('Retrieved')
    )
    note = tables.Column(
        verbose_name=_('Note')
    )

    class Meta(BaseTable.Meta):
        model = Provenance
        fields = ('field', 'source', 'type', 'confidence', 'retrieved', 'note')
        default_columns = ('field', 'source', 'type', 'confidence', 'retrieved', 'note')
