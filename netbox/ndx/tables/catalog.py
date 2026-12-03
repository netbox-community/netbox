import django_tables2 as tables
from django.utils.translation import gettext_lazy as _

from ndx.constants import CATALOG_MAX_PAGE_SIZE
from netbox.tables import BaseTable, columns
from utilities.paginator import EnhancedPaginator

from .template_code import CATALOG_ENRICHMENT, CATALOG_ENTRY_LINK, CATALOG_IMPORTED, CATALOG_SOURCE

__all__ = (
    'CatalogEntryTable',
    'CatalogPaginator',
)


class CatalogPaginator(EnhancedPaginator):
    """
    Paginate a single page of results retrieved from the NDX API, given the total number of results.
    """
    def __init__(self, object_list, per_page, count):
        # Each page is retrieved separately, so a short last page is never merged into the one preceding it
        super().__init__(object_list, per_page, orphans=0)
        self._count = count

    @property
    def count(self):
        return self._count

    def page(self, number):
        return self._get_page(self.object_list, self.validate_number(number), self)

    def get_page_lengths(self):
        return [length for length in super().get_page_lengths() if length <= CATALOG_MAX_PAGE_SIZE]


class CatalogEntryTable(BaseTable):
    """
    Entries retrieved from the NDX catalog.
    """
    pk = columns.ToggleColumn(
        accessor=tables.A('ndx_id'),
        visible=True
    )
    model = columns.TemplateColumn(
        template_code=CATALOG_ENTRY_LINK,
        verbose_name=_('Model')
    )
    manufacturer = tables.Column(
        verbose_name=_('Manufacturer')
    )
    part_number = tables.Column(
        verbose_name=_('Part Number')
    )
    type = tables.Column(
        verbose_name=_('Type')
    )
    source = columns.TemplateColumn(
        template_code=CATALOG_SOURCE,
        verbose_name=_('Source')
    )
    enrichment = columns.TemplateColumn(
        accessor=tables.A('enrichment_flags'),
        template_code=CATALOG_ENRICHMENT,
        verbose_name=_('Enrichment')
    )
    imported = columns.TemplateColumn(
        accessor=tables.A('import_record'),
        template_code=CATALOG_IMPORTED,
        verbose_name=_('Imported')
    )

    exempt_columns = ('pk',)

    def __init__(self, *args, catalog_page=None, **kwargs):
        """
        `catalog_page` is a tuple of the page number, page size, and total number of results, of which the table's
        data is a single page.
        """
        self.catalog_page = catalog_page
        super().__init__(*args, **kwargs)

    def paginate(self, *args, **kwargs):
        if self.catalog_page is None:
            return super().paginate(*args, **kwargs)
        # Ignore the page and page size requested of the table, which were applied when the data was retrieved
        number, per_page, total = self.catalog_page
        self.paginator = CatalogPaginator(self.rows, per_page, total)
        self.page = self.paginator.page(number)
        return self

    class Meta(BaseTable.Meta):
        empty_text = _('No catalog entries found')
        fields = (
            'pk', 'model', 'manufacturer', 'part_number', 'type', 'source', 'enrichment', 'imported',
        )
        default_columns = (
            'pk', 'model', 'manufacturer', 'part_number', 'type', 'source', 'enrichment', 'imported',
        )
        orderable = False
