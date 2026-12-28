from django.contrib import messages
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import router, transaction
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import gettext_lazy as _
from django.utils.translation import ngettext
from django.views.generic import View

from core.choices import JobStatusChoices
from netbox.config import get_config
from netbox.context import current_request
from netbox.object_actions import AddObject, BulkDelete, BulkEdit, BulkExport, BulkImport, DeleteObject
from netbox.ui import layout
from netbox.ui.panels import ContextTablePanel
from netbox.views import generic
from netbox.views.generic.base import BaseObjectView
from utilities.exceptions import AbortRequest, PermissionsViolation
from utilities.htmx import htmx_partial
from utilities.paginator import get_paginate_count
from utilities.views import (
    ConditionalLoginRequiredMixin,
    ContentTypePermissionRequiredMixin,
    GetReturnURLMixin,
    ViewTab,
    get_default_template,
    register_model_view,
)

from . import filtersets, forms, tables
from .catalog import (
    annotate_entries,
    annotate_matches,
    get_component_tables,
    get_coverage,
    get_rename,
    redact_preview,
    search_catalog,
)
from .choices import FieldChoices, ImportRecordStatusChoices
from .client import NOT_FOUND, error_of, get_client
from .constants import CATALOG_MAX_PAGE_SIZE, WEB_URL
from .field_tracking import KEEP_NAME_PIN, UNIT_GROUPS, FieldState, get_catalog_name, get_field_states
from .importers import ImportAborted, get_importer, import_entries
from .importers.matching import redact_match
from .importers.metadata import apply_catalog_values, update_pinned_fields
from .importers.utils import enforce_object_permission, event_scope
from .importers.workflow import entry_is_retired, get_successor_ids, parse_ndx_id
from .jobs import ImportJob, PeriodicSyncJob, SyncJob, get_active_sync_job, get_last_sync_job
from .models import ImportRecord, ManufacturerMapping
from .ui import panels
from .ui.fields import get_field_label, get_field_rows
from .utils import can_change, can_import, can_view, is_enabled


class NDXView(ContentTypePermissionRequiredMixin, View):
    """
    Base class for views which interact with the NDX catalog.
    """
    def get_required_permission(self):
        return 'ndx.view_importrecord'

    def dispatch(self, request, *args, **kwargs):
        if not is_enabled():
            raise Http404(_("The NDX integration is not enabled."))
        return super().dispatch(request, *args, **kwargs)


#
# Catalog
#

class CatalogView(NDXView):
    """
    Browse and search the NDX catalog.
    """
    def get(self, request):
        client = get_client()
        # The list of vendors is needed only to render the filter form (a selected vendor is retained regardless)
        filter_form = forms.CatalogFilterForm(
            request.GET,
            vendors=None if htmx_partial(request) else client.get_all_vendors(),
        )
        filter_form.is_valid()
        params = filter_form.cleaned_data if filter_form.is_bound else {}

        # Retrieve only the requested page of results (along with the total count), limiting the page size to what
        # the NDX API returns in a single request
        per_page = get_paginate_count(request)
        if per_page < 1:
            per_page = get_config().PAGINATE_COUNT
        per_page = min(per_page, CATALOG_MAX_PAGE_SIZE)
        try:
            page = max(int(request.GET.get('page', 1)), 1)
        except ValueError:
            page = 1
        entries, total, page, error = search_catalog(
            client,
            request.user,
            page,
            per_page,
            q=params.get('q') or None,
            vendor=params.get('vendor') or None,
            entry_type=params.get('type') or None,
        )
        annotate_matches(entries, request.user)
        table = tables.CatalogEntryTable(entries, catalog_page=(page, per_page, total))
        table.configure(request)

        if htmx_partial(request):
            return render(request, 'ndx/htmx/catalog_table.html', {
                'table': table,
                'filter_form': filter_form,
                'catalog_error': error,
            })

        return render(request, 'ndx/catalog_list.html', {
            'table': table,
            'filter_form': filter_form,
            'catalog_error': error,
            'can_import': can_import(request.user),
        })


class CatalogEntryView(NDXView):
    """
    Display a single catalog entry.
    """
    def get(self, request, vendor_slug, slug):
        entry = get_client().get_entry(vendor_slug, slug)
        if error := error_of(entry):
            if error.kind == NOT_FOUND:
                raise Http404(_("Catalog entry {id} not found").format(id=f'{vendor_slug}/{slug}'))
            messages.error(request, error.message)
            return redirect('ndx:catalog')
        annotate_entries([entry], request.user)
        importer = get_importer(entry.get('type') or 'device-type')

        # Determine the effect of importing the entry
        preview = match_hidden = None
        if importer is not None:
            preview = importer.preview(entry)
            match_hidden = redact_preview(preview, request.user)

        dtl = entry.get('dtl') or {}
        update_denied = (
            preview is not None and preview.match.obj is not None and not can_change(request.user, preview.match.obj)
        )
        # Importing a retired entry imports its replacement (if there is only one)
        if retired := entry_is_retired(entry):
            importable = bool(entry.get('superseded_by')) and not update_denied
        else:
            importable = preview is not None and not (
                preview.match.blocked or preview.match.ambiguous or update_denied
            )

        return render(request, 'ndx/catalog_entry.html', {
            'entry': entry,
            'dtl': dtl,
            'importer': importer,
            'preview': preview,
            'match_hidden': match_hidden,
            'rename': get_rename(preview, entry) if preview and not match_hidden else '',
            'conflict_labels': [
                get_field_label(importer.model, state.name) for state in preview.undecided
            ] if preview else [],
            'update_denied': update_denied,
            'retired': retired,
            'successors': [parsed for ndx_id in get_successor_ids(entry) if (parsed := parse_ndx_id(ndx_id))],
            'importable': importable,
            'template_changes': get_template_changes(preview) if preview and not match_hidden else '',
            'components': get_component_tables(importer, dtl),
            'coverage': get_coverage(entry),
            'can_import': importer is not None and can_import(request.user),
            'ndx_web_url': WEB_URL,
        })


class CatalogEntryReviewView(NDXView):
    """
    Review the effect of importing a catalog entry, select the existing object (if any) to which it is imported, and
    decide whether to keep any local values which differ from the catalog's.
    """
    def get_entry(self, request, vendor_slug, slug):
        entry = get_client().get_entry(vendor_slug, slug)
        if error := error_of(entry):
            if error.kind == NOT_FOUND:
                raise Http404(_("Catalog entry {id} not found").format(id=f'{vendor_slug}/{slug}'))
            return None, error
        entry = annotate_entries([entry], request.user)[0]
        if (importer := get_importer(entry.get('type') or 'device-type')) is None:
            raise Http404(_("Entries of type {type} cannot be imported.").format(type=entry.get('type')))
        return entry, importer

    def get_context(self, request, entry, importer, data):
        model = importer.model
        target = None
        if target_pk := data.get('target'):
            try:
                target = model.objects.restrict(request.user, 'view').filter(pk=int(target_pk)).first()
            except ValueError:
                pass
            if target is None:
                messages.warning(request, _("The selected {object_type} was not found.").format(
                    object_type=model._meta.verbose_name
                ))

        auto = importer.preview(entry)
        redact_match(auto.match, request.user)
        # Selecting the automatically matched object is equivalent to selecting none
        if target is not None and auto.match.obj is not None and target.pk == auto.match.obj.pk:
            target = None
        preview = importer.preview(entry, target=target) if target is not None else auto
        # The automatically matched object is omitted if the user may not view it
        auto_object = auto.match.obj
        if auto_object is not None and not can_view(request.user, auto_object):
            auto_object = None
        match_hidden = redact_preview(preview, request.user)
        match = preview.match

        rows = get_field_rows(match.obj, preview.states) if not match_hidden else []
        decisions = []
        for row in rows:
            if row['state'].differs:
                # Only a field which is already pinned has a default, as choosing the local value pins the field
                default = FieldChoices.CHOICE_LOCAL if row['state'].status == FieldState.PINNED else ''
                row['choice'] = data.get(f'field_{row["state"].name}') or default
                decisions.append(row)

        unit_fields = {name for unit, measurements in UNIT_GROUPS for name in (unit, *measurements)}

        # The object (if any) which the entry's import record will no longer track
        unlinked = None
        if match.obj is not None and match.record is not None and not match.linked:
            unlinked = match.record.object
            if unlinked is not None and not can_view(request.user, unlinked):
                unlinked = None

        form = forms.CatalogEntryReviewForm(model, data={'target': target.pk if target else ''})
        form.is_valid()
        if target is not None and match.blocked:
            form.add_error('target', match.blocked)

        return {
            'entry': entry,
            'importer': importer,
            'form': form,
            'preview': preview,
            'auto': auto.match,
            'auto_object': auto_object,
            'auto_hidden': auto.match.obj is not None and auto_object is None,
            'candidates': [obj for obj in auto.match.candidates if can_view(request.user, obj)],
            'target': target,
            'match': match,
            'match_hidden': match_hidden,
            'update_denied': match.obj is not None and not can_change(request.user, match.obj),
            'updated_fields': [
                row['label'] for row in rows
                if row['state'].write or row.get('choice') == FieldChoices.CHOICE_CATALOG
            ],
            'decisions': decisions,
            'unit_decisions': any(row['state'].name in unit_fields for row in decisions),
            'unlinked': unlinked,
            'catalog_templates': sum(
                len(value) for key, value in (entry.get('dtl') or {}).items()
                if key in getattr(importer, 'component_forms', {}) and isinstance(value, list)
            ),
            'can_import': can_import(request.user),
        }

    def get(self, request, vendor_slug, slug):
        entry, importer = self.get_entry(request, vendor_slug, slug)
        if entry is None:
            messages.error(request, importer.message)
            return redirect('ndx:catalog')
        if entry_is_retired(entry):
            # There is nothing to review, as the entry itself can't be imported
            return redirect('ndx:catalog_entry', vendor_slug=vendor_slug, slug=slug)
        context = self.get_context(request, entry, importer, request.GET)
        return render(request, 'ndx/catalog_entry_review.html', context)

    def post(self, request, vendor_slug, slug):
        entry, importer = self.get_entry(request, vendor_slug, slug)
        if entry is None:
            messages.error(request, importer.message)
            return redirect('ndx:catalog')
        if entry_is_retired(entry):
            return redirect('ndx:catalog_entry', vendor_slug=vendor_slug, slug=slug)
        context = self.get_context(request, entry, importer, request.POST)
        if request.POST.get('action') != 'import':
            # Display the effect of importing to the selected object
            return render(request, 'ndx/catalog_entry_review.html', context)

        preview, match = context['preview'], context['match']
        if not can_import(request.user):
            raise PermissionDenied(_("You do not have permission to import catalog entries."))
        if context['match_hidden'] or context['update_denied']:
            raise PermissionDenied(_("You do not have permission to modify the matched object."))
        if match.blocked or match.ambiguous:
            messages.error(request, match.blocked or _("Select the object to which the entry is imported."))
            return render(request, 'ndx/catalog_entry_review.html', context)
        if request.POST.get('hash') != preview.hash:
            messages.warning(request, _(
                "The object or the catalog entry has changed since this page was loaded. Review the changes before "
                "importing."
            ))
            return render(request, 'ndx/catalog_entry_review.html', context)

        choices = {
            state.name: choice for state in preview.differs
            if (choice := request.POST.get(f'field_{state.name}')) in FieldChoices.values()
        }
        try:
            result = import_entries(
                [entry['ndx_id']], request.user, target=context['target'], choices=choices
            )[0]
        except ImportAborted as e:
            messages.error(request, _("Import aborted: {error}").format(error=e))
            return render(request, 'ndx/catalog_entry_review.html', context)
        return render_import_result(request, result)


def render_import_result(request, result, return_url=None):
    """
    Report the result of importing a single catalog entry, and redirect to the imported object. An entry which cannot
    be imported redirects to `return_url`, or else to the catalog entry (or to its review, if it matched several
    objects).
    """
    if result.success:
        if result.component_errors or result.conflicts:
            messages.warning(request, result.message)
        else:
            messages.success(request, result.message)
    elif result.skipped:
        messages.warning(request, result.message)
    else:
        messages.error(request, _("Failed to import {id}: {errors}").format(
            id=result.ndx_id, errors='; '.join(map(str, result.errors))
        ))
    for msg in [*result.warnings, *result.component_errors, *result.image_errors, *result.notes]:
        messages.warning(request, msg)

    if result.success:
        return redirect(result.object.get_absolute_url())
    vendor_slug, _sep, slug = result.ndx_id.partition('/')
    if result.candidates:
        return redirect('ndx:catalog_entry_review', vendor_slug=vendor_slug, slug=slug)
    return redirect(return_url or reverse('ndx:catalog_entry', kwargs={'vendor_slug': vendor_slug, 'slug': slug}))


class CatalogImportView(GetReturnURLMixin, NDXView):
    """
    Import one or more catalog entries. A single entry is imported immediately; multiple entries are imported by a
    background job.
    """
    default_return_url = 'ndx:catalog'

    def post(self, request):
        if not can_import(request.user):
            raise PermissionDenied(_("You do not have permission to import catalog entries."))

        ndx_ids = request.POST.getlist('pk')
        if not ndx_ids:
            messages.warning(request, _("No catalog entries were selected."))
            return redirect(self.get_return_url(request))

        if len(ndx_ids) > 1:
            job = ImportJob.enqueue_for(request, ndx_ids)
            messages.success(request, _("Queued job #{id} to import {count} catalog entries").format(
                id=job.pk, count=len(ndx_ids)
            ))
            return redirect(job.get_absolute_url())

        try:
            result = import_entries(ndx_ids, request.user)[0]
        except ImportAborted as e:
            messages.error(request, _("Import aborted: {error}").format(error=e))
            return redirect(self.get_return_url(request))

        return render_import_result(request, result, return_url=self.get_return_url(request))


#
# Sync status
#

class SyncStatusView(NDXView):
    """
    Display the status of catalog synchronization.
    """
    def get(self, request):
        client = get_client()
        auth = client.verify_auth(use_cache=True)
        records = ImportRecord.objects.restrict(request.user, 'view')
        job = get_last_sync_job()
        job_data = job.data if job and isinstance(job.data, dict) else {}

        return render(request, 'ndx/sync_status.html', {
            'api_url': client.api_url,
            'auth_error': error_of(auth),
            'tier': auth.get('tier') or job_data.get('tier'),
            'job': job,
            'catalog_count': job_data.get('catalog_count'),
            'changed_count': job_data.get('changed'),
            'sync_error': job.error or job_data.get('error') if job else None,
            'running_job': get_active_sync_job(),
            'next_job': PeriodicSyncJob.get_jobs().filter(
                status=JobStatusChoices.STATUS_SCHEDULED
            ).order_by('scheduled').first(),
            'imported_count': records.count(),
            'check_required': records.filter(status=ImportRecordStatusChoices.STATUS_CHECK_REQUIRED).count(),
            'unknown': records.filter(status=ImportRecordStatusChoices.STATUS_UNKNOWN).count(),
            'can_import': can_import(request.user),
        })


class SyncView(NDXView):
    """
    Queue a catalog sync job.
    """
    def get_required_permission(self):
        return 'ndx.sync_importrecord'

    def post(self, request):
        if job := get_active_sync_job():
            messages.info(request, _("A catalog sync is already in progress (job #{id})").format(id=job.pk))
        else:
            job = SyncJob.enqueue(user=request.user)
            messages.success(request, _("Queued job #{id} to sync with the NDX catalog").format(id=job.pk))
        return redirect('ndx:sync_status')


class ApplyUpdatesView(NDXView):
    """
    Re-import all imported entries which require a check for updates.
    """
    def post(self, request):
        if not can_import(request.user):
            raise PermissionDenied(_("You do not have permission to import catalog entries."))

        ndx_ids = list(
            ImportRecord.objects.restrict(request.user, 'view').filter(
                status=ImportRecordStatusChoices.STATUS_CHECK_REQUIRED
            )
            .values_list('ndx_id', flat=True)
        )
        if not ndx_ids:
            messages.info(request, _("No updates are available."))
            return redirect('ndx:sync_status')

        job = ImportJob.enqueue_for(request, ndx_ids)
        messages.success(request, _("Queued job #{id} to update {count} imported entries").format(
            id=job.pk, count=len(ndx_ids)
        ))
        return redirect(job.get_absolute_url())


#
# Import records
#

@register_model_view(ImportRecord, 'list', path='', detail=False)
class ImportRecordListView(generic.ObjectListView):
    queryset = ImportRecord.objects.all()
    filterset = filtersets.ImportRecordFilterSet
    filterset_form = forms.ImportRecordFilterForm
    table = tables.ImportRecordTable
    actions = (BulkExport, BulkDelete)


@register_model_view(ImportRecord)
class ImportRecordView(generic.ObjectView):
    queryset = ImportRecord.objects.select_related('enrichment')
    actions = (DeleteObject,)
    layout = layout.Layout(
        layout.Row(
            layout.Column(
                panels.ImportRecordAttributesPanel(),
                panels.EnrichmentLifecyclePanel(),
                panels.EnrichmentPlatformPanel(),
            ),
            layout.Column(
                panels.EnrichmentPowerThermalPanel(),
                panels.EnrichmentEnvironmentalPanel(),
            ),
        ),
        layout.Row(
            layout.Column(
                panels.ImportRecordFieldsPanel(),
                ContextTablePanel('provenance_table', title=_('Provenance')),
                panels.EnrichmentExtensionsPanel(),
            ),
        ),
    )

    def get_extra_context(self, request, instance):
        enrichment = getattr(instance, 'enrichment', None)
        provenance_table = None
        if enrichment is not None and enrichment.provenance.exists():
            provenance_table = tables.ProvenanceTable(enrichment.provenance.all(), orderable=False)
            provenance_table.configure(request)
        return {
            'provenance_table': provenance_table,
            'catalog_url': reverse('ndx:catalog_entry', kwargs={
                'vendor_slug': instance.vendor_slug, 'slug': instance.slug
            }) if is_enabled() else None,
            'ndx_web_url': WEB_URL,
            # Re-importing an entry updates its object
            'can_import': is_enabled() and can_import(request.user) and (
                instance.object is None or can_change(request.user, instance.object)
            ),
            'review_url': get_review_url(instance) if is_enabled() and instance.object is not None else None,
        }


@register_model_view(ImportRecord, 'delete')
class ImportRecordDeleteView(generic.ObjectDeleteView):
    queryset = ImportRecord.objects.all()


@register_model_view(ImportRecord, 'bulk_delete', path='delete', detail=False)
class ImportRecordBulkDeleteView(generic.BulkDeleteView):
    queryset = ImportRecord.objects.all()
    filterset = filtersets.ImportRecordFilterSet
    table = tables.ImportRecordTable


def get_template_changes(preview):
    """
    Summarize the changes which importing an entry makes to the component templates of its matched object.
    """
    totals = {
        action: sum(component[action] for component in preview.components)
        for action in ('add', 'update', 'rename', 'remove')
    }
    changes = [
        message.format(count=totals[action]) for action, message in (
            ('add', ngettext("adds {count} template", "adds {count} templates", totals['add'])),
            ('update', ngettext("updates {count} template", "updates {count} templates", totals['update'])),
            ('rename', ngettext("renames {count} template", "renames {count} templates", totals['rename'])),
            ('remove', ngettext("removes {count} template", "removes {count} templates", totals['remove'])),
        ) if totals[action]
    ]
    if not changes:
        return ''
    return _("Importing this entry {changes}.").format(changes=', '.join(changes))


def get_review_url(record):
    return reverse('ndx:catalog_entry_review', kwargs={'vendor_slug': record.vendor_slug, 'slug': record.slug})


@register_model_view(ImportRecord, 'fields')
class ImportRecordFieldsView(GetReturnURLMixin, BaseObjectView):
    """
    Keep the local values of an imported object's fields which differ from the catalog, or replace them with the
    catalog's values (as of the last import).
    """
    queryset = ImportRecord.objects.all()

    def get_required_permission(self):
        return 'ndx.change_importrecord'

    def get(self, request, pk):
        return redirect(get_object_or_404(self.queryset, pk=pk).get_absolute_url())

    def post(self, request, pk):
        record = get_object_or_404(self.queryset, pk=pk)
        return_url = self.get_return_url(request, record)
        if (obj := record.object) is None:
            messages.error(request, _("The object tracked by this import record no longer exists."))
            return redirect(return_url)
        if not can_view(request.user, obj):
            raise PermissionDenied(_("You do not have permission to view the object tracked by this import record."))

        states = {state.name: state for state in get_field_states(obj, record)}
        action = request.POST.get('action')
        if action == 'catalog_all':
            # Apply values to all fields which differ
            action, names = FieldChoices.CHOICE_CATALOG, None
        else:
            names = [name for name in request.POST.getlist('field') if name in states]
        if names == [] or action not in FieldChoices.values():
            messages.warning(request, _("No fields were selected."))
            return redirect(return_url)

        try:
            with event_scope():
                if action == FieldChoices.CHOICE_CATALOG:
                    names = apply_catalog_values(record, names, request.user)
                else:
                    update_pinned_fields(record, pin=names)
        except PermissionsViolation:
            messages.error(request, _("You do not have permission to modify {object}.").format(object=obj))
            return redirect(return_url)
        except (AbortRequest, ValidationError) as e:
            messages.error(request, _("Unable to apply the catalog values: {error}").format(
                error='; '.join(getattr(e, 'messages', None) or [str(e)])
            ))
            return redirect(return_url)

        if not names:
            messages.info(request, _("There are no catalog values to apply."))
            return redirect(return_url)
        labels = ', '.join(str(get_field_label(type(obj), name)) for name in names)
        if action == FieldChoices.CHOICE_CATALOG:
            messages.success(request, _("Applied the catalog values of {fields}.").format(fields=labels))
        else:
            messages.success(request, _("Kept the local values of {fields}.").format(fields=labels))
        return redirect(return_url)


@register_model_view(ImportRecord, 'rename')
class ImportRecordRenameView(GetReturnURLMixin, BaseObjectView):
    """
    Rename an object created from the catalog to match the catalog's current model name, or keep its local name.
    """
    queryset = ImportRecord.objects.all()

    def get_required_permission(self):
        return 'ndx.change_importrecord'

    def get(self, request, pk):
        return redirect(get_object_or_404(self.queryset, pk=pk).get_absolute_url())

    def post(self, request, pk):
        record = get_object_or_404(self.queryset, pk=pk)
        return_url = self.get_return_url(request, record)
        if (obj := record.object) is None:
            messages.error(request, _("The object tracked by this import record no longer exists."))
            return redirect(return_url)
        if not can_view(request.user, obj):
            raise PermissionDenied(_("You do not have permission to view the object tracked by this import record."))

        if request.POST.get('action') == 'keep':
            try:
                with event_scope():
                    update_pinned_fields(record, pin=[KEEP_NAME_PIN])
            except AbortRequest as e:
                messages.error(request, e.message)
                return redirect(return_url)
            messages.success(request, _("Kept the name {name}.").format(name=obj.model))
            return redirect(return_url)

        # Only an object created by importing the entry is renamed
        if not record.is_owned:
            raise PermissionDenied(_("Only objects created by importing a catalog entry can be renamed."))
        model = type(obj)
        if not request.user.has_perm(f'{model._meta.app_label}.change_{model._meta.model_name}'):
            raise PermissionDenied()
        name = str(record.catalog_values.get('model') or '').strip()
        if not name or obj.model == name:
            messages.info(request, _("{object} already has the catalog's name.").format(object=obj))
            return redirect(return_url)

        old_name = obj.model
        try:
            with event_scope(), transaction.atomic(using=router.db_for_write(model)):
                enforce_object_permission(obj, request.user, 'change')
                obj.snapshot()
                obj.model = name
                obj.full_clean()
                obj.save()
                enforce_object_permission(obj, request.user, 'change')
                # Later catalog renames are offered again
                if KEEP_NAME_PIN in record.pinned_fields:
                    update_pinned_fields(record, unpin=[KEEP_NAME_PIN])
        except PermissionsViolation:
            messages.error(request, _("You do not have permission to modify {object}.").format(object=old_name))
            return redirect(return_url)
        except (AbortRequest, ValidationError) as e:
            messages.error(request, _("Unable to rename {object}: {error}").format(
                object=old_name, error='; '.join(getattr(e, 'messages', None) or [str(e)])
            ))
            return redirect(return_url)
        messages.success(request, _("Renamed {old_name} to {name}.").format(old_name=old_name, name=name))
        return redirect(return_url)


def get_import_record(obj):
    """
    Return the import record of an object (if any) which the current user may view, cached on the object.
    """
    if not hasattr(obj, '_ndx_import_record'):
        queryset = ImportRecord.objects.all()
        if (request := current_request.get()) is not None:
            queryset = queryset.restrict(request.user, 'view')
        obj._ndx_import_record = queryset.filter(
            object_type=ContentType.objects.get_for_model(obj),
            object_id=obj.pk,
        ).first()
    return obj._ndx_import_record


class ObjectImportRecordView(ConditionalLoginRequiredMixin, View):
    """
    Display the NDX import record of an object (such as a device type), and compare its fields with the catalog.
    Registered for the model of each importer.
    """
    tab = ViewTab(
        label=_('NDX'),
        badge=lambda obj: len(record.conflicts) if (record := get_import_record(obj)) else None,
        visible=lambda obj: get_import_record(obj) is not None,
        permission='ndx.view_importrecord',
        weight=2000
    )

    def get(self, request, model, **kwargs):
        if not request.user.has_perm('ndx.view_importrecord'):
            raise PermissionDenied()
        obj = get_object_or_404(model.objects.restrict(request.user, 'view'), **kwargs)
        record = get_object_or_404(
            ImportRecord.objects.restrict(request.user, 'view'),
            object_type=ContentType.objects.get_for_model(model),
            object_id=obj.pk,
        )
        change_perm = f'{model._meta.app_label}.change_{model._meta.model_name}'
        can_change_record = request.user.has_perm('ndx.change_importrecord') and can_change(request.user, record)

        return render(request, 'ndx/object_import_record.html', {
            'object': obj,
            'record': record,
            'catalog_name': get_catalog_name(record, obj),
            'can_keep_name': can_change_record,
            'can_rename': (
                record.is_owned and can_change_record and request.user.has_perm(change_perm) and
                can_change(request.user, obj)
            ),
            'review_url': get_review_url(record) if is_enabled() else None,
            'attributes_panel': panels.ImportRecordAttributesPanel(accessor='record'),
            'fields_panel': panels.ImportRecordFieldsPanel(accessor='record'),
            'base_template': get_default_template(model),
            'tab': self.tab,
        })


#
# Manufacturer mappings
#

@register_model_view(ManufacturerMapping, 'list', path='', detail=False)
class ManufacturerMappingListView(generic.ObjectListView):
    queryset = ManufacturerMapping.objects.all()
    filterset = filtersets.ManufacturerMappingFilterSet
    filterset_form = forms.ManufacturerMappingFilterForm
    table = tables.ManufacturerMappingTable
    actions = (AddObject, BulkImport, BulkExport, BulkEdit, BulkDelete)


@register_model_view(ManufacturerMapping)
class ManufacturerMappingView(generic.ObjectView):
    queryset = ManufacturerMapping.objects.all()
    layout = layout.SimpleLayout(
        left_panels=[panels.ManufacturerMappingPanel()],
    )


@register_model_view(ManufacturerMapping, 'add', detail=False)
@register_model_view(ManufacturerMapping, 'edit')
class ManufacturerMappingEditView(generic.ObjectEditView):
    queryset = ManufacturerMapping.objects.all()
    form = forms.ManufacturerMappingForm


@register_model_view(ManufacturerMapping, 'delete')
class ManufacturerMappingDeleteView(generic.ObjectDeleteView):
    queryset = ManufacturerMapping.objects.all()


@register_model_view(ManufacturerMapping, 'bulk_import', path='import', detail=False)
class ManufacturerMappingBulkImportView(generic.BulkImportView):
    queryset = ManufacturerMapping.objects.all()
    model_form = forms.ManufacturerMappingImportForm


@register_model_view(ManufacturerMapping, 'bulk_edit', path='edit', detail=False)
class ManufacturerMappingBulkEditView(generic.BulkEditView):
    queryset = ManufacturerMapping.objects.all()
    filterset = filtersets.ManufacturerMappingFilterSet
    table = tables.ManufacturerMappingTable
    form = forms.ManufacturerMappingBulkEditForm


@register_model_view(ManufacturerMapping, 'bulk_delete', path='delete', detail=False)
class ManufacturerMappingBulkDeleteView(generic.BulkDeleteView):
    queryset = ManufacturerMapping.objects.all()
    filterset = filtersets.ManufacturerMappingFilterSet
    table = tables.ManufacturerMappingTable
