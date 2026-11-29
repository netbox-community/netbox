import django_tables2 as tables
from django.contrib.contenttypes.models import ContentType
from django.db.models import QuerySet
from django.utils.html import format_html
from django.utils.translation import gettext_lazy as _

from ndx.choices import ImportRecordStatusChoices

__all__ = (
    'ImportRecordColumn',
)


class ImportRecordColumn(tables.Column):
    """
    Display a badge linking to the NDX import record (if any) of each object.
    """
    def __init__(self, *args, **kwargs):
        kwargs.setdefault('verbose_name', _('NDX'))
        kwargs.setdefault('accessor', tables.A('pk'))
        kwargs.setdefault('orderable', False)
        kwargs.setdefault('empty_values', ())
        super().__init__(*args, **kwargs)

    @staticmethod
    def get_import_records(table, current_page=True):
        """
        Return the import records of the table's objects which the requesting user may view, keyed by object ID.
        Rendering requires only the current page (if paginated), whereas an export includes every row. Retrieved with
        a single query and cached on the table.
        """
        from ndx.models import ImportRecord

        cache_attr = '_ndx_import_records' if current_page else '_ndx_all_import_records'
        if (records := getattr(table, cache_attr, None)) is None:
            # The request is attached when the table is configured
            if (request := getattr(table, 'request', None)) is None:
                records = ImportRecord.objects.none()
            else:
                records = ImportRecord.objects.restrict(request.user, 'view')
            records = records.filter(object_type=ContentType.objects.get_for_model(table._meta.model))
            if current_page and (page := getattr(table, 'page', None)):
                records = records.filter(object_id__in=[row.record.pk for row in page.object_list])
            elif isinstance(queryset := getattr(table.data, 'data', None), QuerySet):
                records = records.filter(object_id__in=queryset.values('pk'))
            records = {record.object_id: record for record in records}
            setattr(table, cache_attr, records)
        return records

    def render(self, value, table):
        if (record := self.get_import_records(table).get(value)) is None:
            return ''
        # Indicate an import record which is not current
        color = 'blue' if record.status == ImportRecordStatusChoices.STATUS_CURRENT else record.get_status_color()
        return format_html(
            '<a href="{}"><span class="badge text-bg-{}" title="{}">NDX</span></a>',
            record.get_absolute_url(), color, record.get_status_display(),
        )

    def value(self, value, table):
        return 'NDX' if value in self.get_import_records(table, current_page=False) else ''
