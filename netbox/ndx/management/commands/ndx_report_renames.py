from django.core.management.base import BaseCommand

from ndx.choices import ImportRecordMatchChoices
from ndx.field_tracking import get_catalog_name
from ndx.models import ImportRecord


class Command(BaseCommand):
    help = "List imported objects whose model names have since been changed in the NDX catalog"

    def add_arguments(self, parser):
        parser.add_argument(
            '--vendor',
            help="Limit the report to entries from the specified vendor (slug)"
        )
        parser.add_argument(
            '--include-matched',
            action='store_true',
            help="Include existing objects which were matched to catalog entries (rather than created from them)"
        )

    def handle(self, *args, **options):
        records = ImportRecord.objects.order_by('ndx_id')
        if options['vendor']:
            records = records.filter(vendor_slug=options['vendor'])
        if not options['include_matched']:
            records = records.filter(
                match_method__in=(ImportRecordMatchChoices.MATCH_CREATED, ImportRecordMatchChoices.MATCH_LEGACY)
            )

        count = 0
        for record in records.prefetch_related('object').iterator(chunk_size=500):
            if name := get_catalog_name(record, record.object):
                self.stdout.write(f"{record.ndx_id}: {record.object.model} -> {name}")
                count += 1
        if count:
            self.stdout.write(f"{count} object(s) have been renamed in the catalog.")
        else:
            self.stdout.write(self.style.SUCCESS("No objects have been renamed in the catalog."))
