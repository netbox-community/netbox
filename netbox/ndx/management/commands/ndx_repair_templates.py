import uuid
from collections import defaultdict

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import router, transaction

from ndx.choices import ImportRecordMatchChoices
from ndx.client import error_of, get_client, retry_on_rate_limit
from ndx.importers import get_importer
from ndx.importers.dcim import (
    ComponentTemplatesMixin,
    count_port_mappings,
    get_template_dependents,
    normalize_dtl,
    order_for_removal,
    resolve_template_name,
)
from ndx.importers.workflow import parse_ndx_id
from ndx.models import ImportRecord
from ndx.utils import is_enabled
from netbox.registry import registry
from utilities.request import NetBoxFakeRequest, apply_request_processors

# Match methods of objects whose component templates are owned by the catalog
OWNED_METHODS = (ImportRecordMatchChoices.MATCH_CREATED, ImportRecordMatchChoices.MATCH_LEGACY)


class Command(BaseCommand):
    help = (
        "Remove component templates which conflict with others of the same type once their {vc_position} tokens are "
        "resolved, from objects created by importing NDX catalog entries. Of each set of conflicting templates, the "
        "one listed by the catalog is kept."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--apply',
            action='store_true',
            help="Delete the conflicting templates (otherwise, they are only reported)"
        )
        parser.add_argument(
            '--user',
            help="The user to which the deletions are attributed (required with --apply)"
        )

    def handle(self, *args, **options):
        if not is_enabled():
            raise CommandError("The NDX integration is not enabled. Set NDX_API_TOKEN to enable it.")

        if options['apply'] and not options['user']:
            raise CommandError("--user is required with --apply.")
        user = None
        if options['user']:
            try:
                user = get_user_model().objects.get(username=options['user'], is_active=True)
            except get_user_model().DoesNotExist:
                raise CommandError(f"Active user not found: {options['user']}")

        client = get_client()
        conflicts = []
        for record, obj, importer, groups in self.find_conflicts():
            if (parsed := parse_ndx_id(record.ndx_id)) is None:
                self.stdout.write(self.style.WARNING(f"{record.ndx_id}: skipped (invalid NDX ID)"))
                continue
            # Wait out any rate limit
            with retry_on_rate_limit():
                entry = client.get_entry(*parsed)
            if error := error_of(entry):
                self.stdout.write(self.style.WARNING(f"{record.ndx_id}: skipped ({error.title})"))
                continue
            dtl = normalize_dtl(entry.get('dtl'))[0]
            stale = defaultdict(dict)
            for key, model, templates in groups:
                names = {item.get('name') for item in dtl.get(key) or [] if isinstance(item, dict)}
                listed = [template for template in templates if template.name in names]
                template_names = ', '.join(template.name for template in templates)
                if len(listed) != 1:
                    self.stdout.write(self.style.WARNING(
                        f"{record.ndx_id}: skipped {key} {template_names} (the catalog lists "
                        f"{'none' if not listed else 'more than one'} of them)"
                    ))
                    continue
                stale[key].update({
                    template.pk: (template, listed[0], names) for template in templates if template.pk != listed[0].pk
                })
            # Remove children first, so that a parent whose children are all removed can be removed as well
            for key, items in stale.items():
                removed_pks = set()
                for pk, template in order_for_removal({pk: item[0] for pk, item in items.items()}):
                    _template, listed, names = items[pk]
                    if dependents := get_template_dependents(template, ignore=removed_pks):
                        self.stdout.write(self.style.WARNING(
                            f"{record.ndx_id}: kept {key} {template.name} (other templates depend on it: "
                            f"{', '.join(dependents)})"
                        ))
                        continue
                    removed_pks.add(pk)
                    message = f"{record.ndx_id}: {key} {template.name} conflicts with {listed.name}"
                    if count := count_port_mappings(template):
                        message += f" (and has {count} port mapping(s), which are restored by re-importing the entry)"
                    self.stdout.write(message)
                    conflicts.append((record, obj, importer, template, listed, names))

        if not conflicts:
            self.stdout.write(self.style.SUCCESS("No conflicting templates to remove."))
            return
        if not options['apply']:
            self.stdout.write(f"{len(conflicts)} template(s) to remove. Run with --apply to remove them.")
            return

        # Apply request processors so that changes are logged and attributed to the user
        request = NetBoxFakeRequest({
            'META': {},
            'COOKIES': {},
            'POST': {},
            'GET': {},
            'FILES': {},
            'user': user,
            'method': 'POST',
            'path': '',
            'id': uuid.uuid4(),
        })
        repaired = defaultdict(set)
        removed = 0
        failed = []
        try:
            with apply_request_processors(request):
                for record, obj, importer, template, listed, names in conflicts:
                    name, model = template.name, type(template)
                    # A failure to remove one template doesn't prevent the removal of others
                    try:
                        with transaction.atomic(using=router.db_for_write(model)):
                            template = self.lock_conflict(record, obj, importer, template, listed, names)
                            if template is not None:
                                template.snapshot()
                                template.delete()
                    except Exception as e:
                        self.stdout.write(self.style.ERROR(f"{obj}: failed to remove {name} ({e})"))
                        failed.append(f"{obj}: {name}")
                        continue
                    if template is None:
                        self.stdout.write(self.style.WARNING(
                            f"{record.ndx_id}: kept {name} (it has changed since it was checked)"
                        ))
                        continue
                    removed += 1
                    repaired[obj].add((importer, model))
        finally:
            # Recalculate the cached template counts of each object
            for obj, models in repaired.items():
                for importer, model in models:
                    if counter := registry['counter_fields'].get(model, {}).get(f'{importer.parent_field}_id'):
                        type(obj).objects.filter(pk=obj.pk).update(
                            **{counter: model.objects.filter(**{importer.parent_field: obj}).count()}
                        )
        self.stdout.write(self.style.SUCCESS(f"Removed {removed} template(s) from {len(repaired)} object(s)."))
        if failed:
            raise CommandError(f"Failed to remove {len(failed)} template(s): {'; '.join(failed)}")

    def lock_conflict(self, record, obj, importer, template, listed, names):
        """
        Lock and reload a template to be removed, along with the template listed by the catalog with which it conflicts.
        Returns the template, or None if it should no longer be removed.
        """
        # Lock the object before its templates, as when importing an entry
        type(obj).objects.select_for_update(of=('self',)).filter(pk=obj.pk).first()
        record = ImportRecord.objects.filter(
            pk=record.pk, object_type=record.object_type, object_id=obj.pk, match_method__in=OWNED_METHODS
        )
        if not record.exists():
            return None
        locked = type(template).objects.select_for_update(of=('self',)).filter(
            pk__in=(template.pk, listed.pk), **{importer.parent_field: obj}
        ).in_bulk()
        if len(locked) != 2:
            return None
        template, listed = locked[template.pk], locked[listed.pk]
        if (
            listed.name not in names or template.name in names or
            resolve_template_name(template.name) != resolve_template_name(listed.name) or
            get_template_dependents(template)
        ):
            return None
        return template

    def find_conflicts(self):
        """
        Yield each object created from the catalog which has conflicting component templates, as a tuple of its import
        record, the object, its importer, and a list of the conflicting templates (as tuples of the catalog key,
        template model, and templates).
        """
        records = ImportRecord.objects.filter(match_method__in=OWNED_METHODS).order_by('ndx_id')
        for record in records.prefetch_related('object').iterator(chunk_size=500):
            importer = get_importer(record.entry_type)
            if (obj := record.object) is None or not isinstance(importer, ComponentTemplatesMixin):
                continue
            groups = []
            for key, form_class in importer.component_forms.items():
                model = form_class._meta.model
                if key == 'port-mappings':
                    continue
                templates = defaultdict(list)
                for template in model.objects.filter(**{importer.parent_field: obj}).order_by('pk'):
                    templates[resolve_template_name(template.name)].append(template)
                groups.extend((key, model, group) for group in templates.values() if len(group) > 1)
            if groups:
                yield record, obj, importer, groups
