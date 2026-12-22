import logging
import re
import warnings
from collections import Counter
from contextlib import contextmanager
from copy import deepcopy
from types import SimpleNamespace

from django.conf import settings
from django.contrib import messages
from django.contrib.contenttypes.fields import GenericForeignKey, GenericRel
from django.core.exceptions import FieldDoesNotExist, ImproperlyConfigured, ValidationError
from django.db import IntegrityError, router, transaction
from django.db.models import ManyToManyField, ProtectedError, RestrictedError
from django.db.models.fields.reverse_related import ManyToManyRel
from django.forms import ModelMultipleChoiceField, MultipleHiddenInput
from django.http import Http404, HttpResponse, HttpResponseBadRequest, StreamingHttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.encoding import force_str
from django.utils.http import content_disposition_header
from django.utils.safestring import mark_safe
from django.utils.translation import gettext as _
from django_tables2.data import TableQuerysetData
from django_tables2.rows import BoundRow

from core.exceptions import JobFailed
from core.models import ObjectType
from core.signals import clear_events
from extras.choices import CustomFieldUIEditableChoices
from extras.models import CustomField, ExportTemplate
from extras.utils import has_custom_validators
from netbox.choices import ImportMethodChoices
from netbox.exporters import get_exporter
from netbox.forms.bulk_rename import NetBoxModelBulkRenameForm
from netbox.models.features import ChangeLoggingMixin, model_is_public
from netbox.object_actions import AddObject, BulkDelete, BulkEdit, BulkExport, BulkImport, BulkRename
from tenancy.models import ContactAssignment
from utilities.counters import buffer_counter_updates, flush_counter_updates
from utilities.error_handlers import handle_protectederror
from utilities.exceptions import AbortRequest, AbortTransaction, PermissionsViolation
from utilities.forms import BulkDeleteForm, BulkRenameForm, restrict_form_fields
from utilities.forms.bulk_import import BulkImportForm
from utilities.htmx import htmx_partial
from utilities.jobs import is_background_request, process_request_as_job
from utilities.permissions import get_permission_for_model
from utilities.query import reapply_model_ordering
from utilities.querydict import normalize_querydict
from utilities.request import safe_for_redirect
from utilities.string import title
from utilities.tables import get_table_configs
from utilities.views import GetReturnURLMixin, get_action_url

from .base import BaseMultiObjectView
from .mixins import ActionsMixin, TableMixin
from .utils import get_prerequisite_model

__all__ = (
    'BulkComponentCreateView',
    'BulkCreateView',
    'BulkDeleteView',
    'BulkEditView',
    'BulkImportView',
    'BulkRenameView',
    'ObjectListView',
)

EXPORT_CHUNK_SIZE = 1000


# TODO: Remove in NetBox v5.0.
# MPTT support is retained only for plugins whose tree models still derive from the
# deprecated MPTT-backed bases. NetBox core uses netbox.models.ltree.LtreeModel, whose
# database triggers maintain the tree on every write, so ltree (and non-tree) models
# need no special bulk handling. These two helpers confine all MPTT-specific bulk
# bookkeeping so it can be deleted in one place; for non-MPTT models they are no-ops.
@contextmanager
def _delay_mptt_updates(model):
    """
    Defer tree (lft/rght/tree_id) recomputation until the end of a bulk write for
    legacy MPTT models. A no-op context manager for ltree and non-tree models.
    """
    from mptt.models import MPTTModel

    if issubclass(model, MPTTModel):
        with model.objects.delay_mptt_updates():
            yield
    else:
        yield


def _rebuild_mptt_tree(model):
    """Rebuild the MPTT tree after a bulk edit for legacy MPTT models; else a no-op."""
    from mptt.models import MPTTModel

    if issubclass(model, MPTTModel):
        model.objects.rebuild()


class ObjectListView(BaseMultiObjectView, ActionsMixin, TableMixin):
    """
    Display multiple objects, all the same type, as a table.

    Attributes:
        filterset: A django-filter FilterSet that is applied to the queryset
        filterset_form: The form class used to render filter options
        actions: An iterable of ObjectAction subclasses (see ActionsMixin)
    """
    template_name = 'generic/object_list.html'
    filterset = None
    filterset_form = None
    actions = (AddObject, BulkImport, BulkExport, BulkEdit, BulkRename, BulkDelete)

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        # TODO: Remove in NetBox v5.0
        for method in ('export_table', 'export_yaml'):
            if method in cls.__dict__:
                warnings.warn(
                    f"{cls.__name__} overrides ObjectListView.{method}(), which is deprecated and will be removed in "
                    f"NetBox v5.0.",
                    DeprecationWarning,
                    stacklevel=2,
                )

    def get_required_permission(self):
        return get_permission_for_model(self.queryset.model, 'view')

    #
    # Export methods
    #

    def get_export_rows(self, table, columns=None):
        """
        Return the column headers and an iterator of cell values for each row to be exported from the table.

        Args:
            table: The Table instance to export
            columns: A list of specific columns to include. If None, all columns will be exported.
        """
        exclude_columns = {'pk', 'actions'}
        all_columns = [col_name for col_name, _ in table.selected_columns + table.available_columns]
        if columns:
            exclude_columns.update({
                col for col in all_columns if col not in columns
            })

        # Ensure related objects are prefetched for every column that will be exported, not just
        # those currently visible in the configured table view.
        table._apply_prefetching(columns=[c for c in all_columns if c not in exclude_columns])

        export_columns = [
            column for column in table.columns.iterall()
            if not (column.column.exclude_from_export or column.name in exclude_columns)
        ]
        headers = [force_str(column.header, strings_only=True) for column in export_columns]

        def iter_rows():
            # Fetch records in chunks only when streaming, as this requires a server-side cursor
            if settings.STREAMING_EXPORTS and isinstance(table.data, TableQuerysetData):
                records = table.data.data.iterator(chunk_size=EXPORT_CHUNK_SIZE)
            else:
                records = table.data
            for record in records:
                row = BoundRow(record, table=table)
                yield [force_str(row.get_cell_value(column.name), strings_only=True) for column in export_columns]

        return headers, iter_rows()

    def get_export_response(self, exporter, data, filename=None):
        """
        Return an HTTP response delivering the exported data as a file attachment.

        Args:
            exporter: The Exporter instance which produced the data
            data: The exported data, as str or bytes, or as an iterable of chunks (streamed if STREAMING_EXPORTS is
                enabled)
            filename: The name of the file attachment. If None, will be determined automatically from the queryset
                model name.
        """
        filename = filename or f'netbox_{self.queryset.model._meta.verbose_name_plural}.{exporter.file_extension}'
        if isinstance(data, (bytearray, memoryview)):
            data = bytes(data)
        if settings.STREAMING_EXPORTS and not isinstance(data, (str, bytes)):
            response = StreamingHttpResponse(data, content_type=exporter.content_type)
        else:
            response = HttpResponse(data, content_type=exporter.content_type)
        response['Content-Disposition'] = content_disposition_header(as_attachment=True, filename=filename)
        return response

    # TODO: Remove in NetBox v5.0
    def export_yaml(self):
        """
        Deprecated: Export the queryset of objects as concatenated YAML documents.
        """
        warnings.warn(
            "ObjectListView.export_yaml() is deprecated and will be removed in NetBox v5.0.",
            DeprecationWarning,
            stacklevel=2,
        )
        return get_exporter('yaml').export(request=getattr(self, 'request', None), queryset=self.queryset)

    # TODO: Remove in NetBox v5.0
    def export_table(self, table, columns=None, filename=None, delimiter=None):
        """
        Deprecated: Export all table data in CSV format.

        Args:
            table: The Table instance to export
            columns: A list of specific columns to include. If None, all columns will be exported.
            filename: The name of the file attachment sent to the client. If None, will be determined automatically
                from the queryset model name.
            delimiter: The character used to separate columns (a comma is used by default)
        """
        warnings.warn(
            "ObjectListView.export_table() is deprecated and will be removed in NetBox v5.0.",
            DeprecationWarning,
            stacklevel=2,
        )
        exporter = get_exporter('csv')
        headers, rows = self.get_export_rows(table, columns)
        return self.get_export_response(exporter, exporter.write_rows(headers, rows, delimiter), filename)

    def export_template(self, template, request):
        """
        Render an ExportTemplate using the current queryset.

        Args:
            template: ExportTemplate instance
            request: The current request
        """
        try:
            return template.render_to_response(queryset=self.queryset, user=request.user)
        except Exception as e:
            messages.error(
                request,
                _("There was an error rendering the selected export template ({template}): {error}").format(
                    template=template.name,
                    error=e
                )
            )
            # Strip the `export` param and redirect user to the filtered objects list
            query_params = request.GET.copy()
            query_params.pop('export')
            redirect_url = f'{request.path}?{query_params.urlencode()}'
            if safe_for_redirect(redirect_url):
                return redirect(redirect_url)
            return redirect(get_action_url(self.queryset.model, action='list'))

    #
    # Request handlers
    #

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        return reapply_model_ordering(qs)

    def get(self, request):
        """
        GET request handler.

        Args:
            request: The current request
        """
        model = self.queryset.model
        object_type = ObjectType.objects.get_for_model(model)

        if self.filterset:
            self.queryset = self.filterset(request.GET, self.queryset, request=request).qs

        # Determine the available actions
        actions = self.get_permitted_actions(request.user)
        has_table_actions = any(action.multi for action in actions)

        if 'export' in request.GET:

            # Render an ExportTemplate
            if request.GET['export'] not in ('', 'table'):
                if request.GET.get('export_format'):
                    return HttpResponseBadRequest(
                        _("The export_format parameter cannot be used with an export template.")
                    )
                template = get_object_or_404(
                    ExportTemplate.objects.restrict(request.user, 'view'),
                    object_types=object_type,
                    name=request.GET['export'],
                )
                return self.export_template(template, request)

            # Export the current table view or all data, in the requested format (YAML or CSV by default)
            current_view = request.GET['export'] == 'table'
            if slug := request.GET.get('export_format'):
                exporter = get_exporter(slug)
                if not exporter or not exporter.supports_model(model) or (
                    current_view and not exporter.tabular
                ):
                    raise Http404(_("Invalid export format: {format}").format(format=slug))
            elif not current_view and get_exporter('yaml').supports_model(model):
                exporter = get_exporter('yaml')
            else:
                exporter = get_exporter('csv')
            if not exporter.tabular:
                # TODO: Remove in NetBox v5.0 along with export_yaml()
                if exporter.slug == 'yaml' and type(self).export_yaml is not ObjectListView.export_yaml:
                    return self.get_export_response(exporter, self.export_yaml())
                data = exporter.export(request=request, queryset=self.queryset)
                return self.get_export_response(exporter, data)

            table = self.get_table(self.queryset, request, has_table_actions)
            columns = [name for name, _ in table.selected_columns] if current_view else None

            # TODO: Remove in NetBox v5.0 along with export_table()
            if exporter.slug == 'csv' and type(self).export_table is not ObjectListView.export_table:
                return self.export_table(table, columns, delimiter=exporter.get_delimiter(request))

            headers, rows = self.get_export_rows(table, columns)
            data = exporter.export(request=request, queryset=self.queryset, headers=headers, rows=rows)
            return self.get_export_response(exporter, data)

        # Render the objects table
        table = self.get_table(self.queryset, request, has_table_actions)

        # If this is an HTMX request, return only the rendered table HTML
        if htmx_partial(request):
            if request.GET.get('embedded', False):
                table.embedded = True
                # Hide selection checkboxes
                if 'pk' in table.base_columns:
                    table.columns.hide('pk')
            return render(request, 'htmx/table.html', {
                'table': table,
                'model': model,
                'actions': actions,
            })

        context = {
            'model': model,
            'table': table,
            'table_configs': get_table_configs(table, request.user),
            'actions': actions,
            'filter_form': self.filterset_form(request.GET) if self.filterset_form else None,
            'prerequisite_model': get_prerequisite_model(self.queryset),
            **self.get_extra_context(request),
        }

        return render(request, self.template_name, context)


class BulkCreateView(GetReturnURLMixin, BaseMultiObjectView):
    """
    Create new objects in bulk.

    form: Form class which provides the `pattern` field
    model_form: The ModelForm used to create individual objects
    pattern_target: Name of the field to be evaluated as a pattern (if any)
    """
    form = None
    model_form = None
    pattern_target = ''
    pattern_template_fields = ()
    htmx_template_name = 'htmx/bulk_add_form.html'

    def get_required_permission(self):
        return get_permission_for_model(self.queryset.model, 'add')

    def get_pattern_context(self, value):
        """
        Return a context mapping for substituting the generated pattern value into
        model form fields.

        By default, the field named by ``pattern_target`` is supported as a
        placeholder, e.g. ``{vid}``.
        """
        if not self.pattern_target:
            return {}

        return {
            self.pattern_target: str(value),
        }

    def render_pattern_template(self, template, value):
        """
        Replace pattern placeholders in a single form field value.
        """
        rendered = str(template)

        for key, replacement in self.get_pattern_context(value).items():
            rendered = rendered.replace(f'{{{key}}}', replacement)

        return rendered

    def apply_pattern_template_fields(self, data, value):
        """
        Apply the generated pattern value to any configured template fields.
        """
        for field_name in self.pattern_template_fields:
            if field_name not in data:
                continue

            # QueryDict values may be multi-valued; preserve that behavior.
            if hasattr(data, 'getlist') and hasattr(data, 'setlist'):
                data.setlist(field_name, [
                    self.render_pattern_template(field_value, value)
                    for field_value in data.getlist(field_name)
                ])
            else:
                data[field_name] = self.render_pattern_template(data[field_name], value)

        return data

    def get_model_form_data(self, form, request, value):
        """
        Return the submitted data to use when instantiating the model form for a
        single generated pattern value.
        """
        data = request.POST.copy()
        data[self.pattern_target] = value

        return self.apply_pattern_template_fields(data, value)

    def add_model_form_errors(self, form, model_form, value):
        """
        Copy validation errors from the generated object's model form back onto
        the pattern form for display.
        """
        errors = model_form.errors.as_data()

        if errors.get(self.pattern_target):
            form.add_error('pattern', errors.pop(self.pattern_target))

        for field_name, field_errors in errors.items():
            if field_name == '__all__':
                field_label = _('General')
            elif field_name in model_form.fields:
                field_label = model_form.fields[field_name].label
            else:
                field_label = field_name

            for error in field_errors:
                for message in error.messages:
                    form.add_error(
                        None,
                        _('{value}: {field}: {error}').format(
                            value=value,
                            field=field_label,
                            error=message,
                        )
                    )

    def _create_objects(self, form, request):
        new_objects = []

        # Create objects from the expanded. Abort the transaction on the first validation error.
        for value in form.cleaned_data['pattern']:

            # Reinstantiate the model form each time to avoid overwriting the same instance. Use a mutable
            # copy of the POST QueryDict so that we can update the target field value.
            model_form = self.model_form(self.get_model_form_data(form, request, value))
            restrict_form_fields(model_form, request.user)

            # Validate each new object independently.
            if model_form.is_valid():
                model_form.instance._changelog_message = model_form.cleaned_data.get('changelog_message', '')
                obj = model_form.save()
                new_objects.append(obj)
            else:
                self.add_model_form_errors(form, model_form, value)

                # Abort the transaction and break out of the loop.
                raise AbortTransaction()

        return new_objects

    def _get_context(self, request, form, model_form):
        model = self.queryset.model
        return {
            'object': None,
            'obj_type': model._meta.verbose_name,
            'obj_type_plural': model._meta.verbose_name_plural,
            'form': form,
            'model_form': model_form,
            'return_url': self.get_return_url(request),
            'add_url': get_action_url(model, 'add'),
            **self.get_extra_context(request),
        }

    #
    # Request handlers
    #

    def get(self, request):
        # Set initial values for visible form fields from query args
        initial = {}
        for field in getattr(self.model_form._meta, 'fields', []):
            if request.GET.get(field):
                initial[field] = request.GET[field]

        form = self.form()
        model_form = self.model_form(initial=initial)
        restrict_form_fields(model_form, request.user)

        # HTMX partial: only re-render the model form fields
        if htmx_partial(request):
            return render(request, self.htmx_template_name, {
                'model_form': model_form,
            })

        return render(request, self.template_name, self._get_context(request, form, model_form))

    def post(self, request):
        logger = logging.getLogger('netbox.views.BulkCreateView')
        model = self.queryset.model
        form = self.form(request.POST)
        model_form = self.model_form(request.POST)
        restrict_form_fields(model_form, request.user)

        # HTMX partial: only re-render the model form fields
        if htmx_partial(request):
            return render(request, self.htmx_template_name, {
                'model_form': model_form,
            })

        if form.is_valid():
            logger.debug("Form validation was successful")

            try:
                with transaction.atomic(using=router.db_for_write(model)):
                    new_objs = self._create_objects(form, request)

                    # Enforce object-level permissions
                    if self.queryset.filter(pk__in=[obj.pk for obj in new_objs]).count() != len(new_objs):
                        raise PermissionsViolation

                # If we make it to this point, validation has succeeded on all new objects.
                msg = f"Added {len(new_objs)} {model._meta.verbose_name_plural}"
                logger.info(msg)
                messages.success(request, msg)

                if '_addanother' in request.POST and safe_for_redirect(request.path):
                    return redirect(request.path)
                return redirect(self.get_return_url(request))

            except (AbortTransaction, IntegrityError):
                clear_events.send(sender=self)

            except (AbortRequest, PermissionsViolation) as e:
                logger.debug(e.message)
                form.add_error(None, e.message)
                clear_events.send(sender=self)

        else:
            logger.debug("Form validation failed")

        return render(request, self.template_name, self._get_context(request, form, model_form))


class BulkImportView(GetReturnURLMixin, BaseMultiObjectView):
    """
    Import objects in bulk (CSV/JSON/YAML format).

    Attributes:
        model_form: The form used to create each imported object
        related_object_forms: A mapping of import field names to the forms used to create related objects
        related_object_permissions: Permissions required to import related objects, by field name (defaults to
            the add permission for the related model)
    """
    template_name = 'generic/bulk_import.html'
    model_form = None
    related_object_forms = dict()
    related_object_permissions = dict()

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._related_object_permissions = self._get_related_object_permissions()

    def get_required_permission(self):
        return get_permission_for_model(self.queryset.model, 'add')

    def _get_related_object_permissions(self):
        """
        Map each related object field to the permissions required to import it. Private models (e.g.
        PortTemplateMapping) can't be assigned permissions, so the view must declare a stand-in for them.
        """
        permissions = {}
        for field_name, related_object_form in self.related_object_forms.items():
            model = related_object_form.Meta.model
            if field_name in self.related_object_permissions:
                perms = self.related_object_permissions[field_name]
                permissions[field_name] = (perms,) if isinstance(perms, str) else tuple(perms)
            elif model_is_public(model):
                permissions[field_name] = (get_permission_for_model(model, 'add'),)
            else:
                raise ImproperlyConfigured(
                    f"{self.__class__.__name__} must declare related_object_permissions for {field_name}."
                )
        return permissions

    def prep_related_object_data(self, parent, data):
        """
        Hook to modify the data for related objects before it's passed to the related object form (for example, to
        assign a parent object).
        """
        return data

    def _get_form_fields(self):
        form = self.model_form()
        required_fields = {}
        optional_fields = {}

        # Return only visible fields, with required fields listed first
        for field in form.visible_fields():
            if field.is_hidden:
                continue
            if field.field.required:
                required_fields[field.name] = field.field
            else:
                optional_fields[field.name] = field.field

        return {**required_fields, **optional_fields}

    def _compile_form_errors(self, errors, index, prefix=None):
        error_messages = []
        for field_name, errors in errors.items():
            prefix = f'{prefix}.' if prefix else ''
            if field_name == '__all__':
                field_name = ''
            for err in errors:
                error_messages.append(f"Record {index} {prefix}{field_name}: {err}")
        return error_messages

    def _save_object(self, model_form, request, parent_idx):
        _action = 'Updated' if model_form.instance.pk else 'Created'

        # Save the primary object. Object-level permissions are enforced in aggregate by
        # create_and_update_objects() once all records have been processed.
        obj = self.save_object(model_form, request)

        # Iterate through the related object forms (if any), validating and saving each instance.
        for field_name, related_object_form in self.related_object_forms.items():

            related_objects = model_form.data.get(field_name, list())
            if not isinstance(related_objects, list):
                raise ValidationError(
                    self._compile_form_errors(
                        {field_name: [_("Must be a list.")]},
                        index=parent_idx
                    )
                )

            # Require permission to create each type of related object being imported
            model = related_object_form.Meta.model
            enforce_permissions = model_is_public(model)
            if related_objects:
                for permission in self._related_object_permissions[field_name]:
                    if not request.user.has_perm(permission):
                        raise ValidationError(
                            self._compile_form_errors(
                                {field_name: [_("Permission {permission} is required.").format(permission=permission)]},
                                index=parent_idx
                            )
                        )

            related_obj_pks = []
            flush_each = has_custom_validators(model)
            for i, rel_obj_data in enumerate(related_objects, start=1):
                if not isinstance(rel_obj_data, dict):
                    raise ValidationError(
                        self._compile_form_errors(
                            {f'{field_name}[{i}]': [_("Must be a dictionary.")]},
                            index=parent_idx,
                        )
                    )

                rel_obj_data = self.prep_related_object_data(obj, rel_obj_data)
                f = related_object_form(rel_obj_data)

                for subfield_name, field in f.fields.items():
                    if subfield_name not in rel_obj_data and hasattr(field, 'initial'):
                        f.data[subfield_name] = field.initial

                if flush_each:
                    # Custom validation may reference the counters changed by prior objects
                    flush_counter_updates(using=router.db_for_write(model))
                if f.is_valid():
                    related_obj = f.save()
                    related_obj_pks.append(related_obj.pk)
                else:
                    # Replicate errors on the related object form to the import form for display and abort
                    raise ValidationError(
                        self._compile_form_errors(f.errors, index=parent_idx, prefix=f'{field_name}[{i}]')
                    )

            # Enforce object-level permissions on related objects
            if enforce_permissions and related_obj_pks and hasattr(model.objects, 'restrict'):
                # Permission constraints may reference the buffered counters
                flush_counter_updates(using=router.db_for_write(model))
                permitted = model.objects.restrict(request.user, 'add').filter(pk__in=related_obj_pks)
                if permitted.count() != len(related_obj_pks):
                    raise ValidationError(
                        self._compile_form_errors(
                            {field_name: [PermissionsViolation.message]},
                            index=parent_idx
                        )
                    )

        if is_background_request(request):
            request.job.logger.info(f'{_action} {obj}')

        return obj

    def save_object(self, object_form, request):
        """
        Provide a hook to modify the object immediately before saving it (e.g. to encrypt secret data).

        Args:
            object_form: The model form instance
            request: The current request
        """
        return object_form.save()

    def _process_import_records(self, form, request, records, prefetched_objects):
        """
        Process CSV import records and save objects.
        """
        saved_objects = []
        flush_each = has_custom_validators(self.queryset.model)

        for i, record in enumerate(records, start=1):
            object_id = int(record.pop('id')) if record.get('id') else None

            # Determine whether this object is being created or updated
            if object_id:
                try:
                    instance = prefetched_objects[object_id]
                except KeyError:
                    raise ValidationError(
                        self._compile_form_errors(
                            {'id': [_("Object with ID {id} does not exist").format(id=object_id)]},
                            index=i
                        )
                    )

                # Take a snapshot for change logging
                if instance.pk and hasattr(instance, 'snapshot'):
                    instance.snapshot()

            else:
                instance = self.queryset.model()

                # For newly created objects, apply any default values for custom fields
                for cf in CustomField.objects.get_for_model(self.queryset.model):
                    if cf.ui_editable != CustomFieldUIEditableChoices.YES:
                        # Skip custom fields which are not editable via the UI
                        continue
                    field_name = f'cf_{cf.name}'
                    if field_name not in record:
                        record[field_name] = cf.default

            # Record changelog message (if any)
            instance._changelog_message = form.cleaned_data.get('changelog_message', '')

            # Instantiate the model form for the object
            model_form_kwargs = {
                'data': record,
                'instance': instance,
            }
            if hasattr(form, '_csv_headers'):
                model_form_kwargs['headers'] = form._csv_headers  # Add CSV headers
                model_form_kwargs['user'] = request.user
            model_form = self.model_form(**model_form_kwargs)

            # When updating, omit all form fields other than those specified in the record. (No
            # fields are required when modifying an existing object.)
            if object_id:
                unused_fields = [f for f in model_form.fields if f not in record]
                for field_name in unused_fields:
                    del model_form.fields[field_name]

            restrict_form_fields(model_form, request.user)

            if flush_each:
                # Custom validation may reference the counters changed by prior records
                flush_counter_updates(using=router.db_for_write(self.queryset.model))
            if model_form.is_valid():
                obj = self._save_object(model_form, request, i)
                saved_objects.append(obj)
            else:
                # Raise model form errors
                raise ValidationError(
                    self._compile_form_errors(model_form.errors, index=i)
                )

        return saved_objects

    def create_and_update_objects(self, form, request):
        records = list(form.cleaned_data['data'])

        # Prefetch objects to be updated, if any
        prefetch_ids = [int(record['id']) for record in records if record.get('id')]

        # check for duplicate IDs
        duplicate_pks = [pk for pk, count in Counter(prefetch_ids).items() if count > 1]
        if duplicate_pks:
            error_msg = _(
                "Duplicate objects found: {model} with ID(s) {ids} appears multiple times"
            ).format(
                model=title(self.queryset.model._meta.verbose_name),
                ids=', '.join(str(pk) for pk in sorted(duplicate_pks))
            )
            raise ValidationError(error_msg)

        # A record which references an existing object by ID performs an update rather than a creation. The bulk
        # import view is gated only on the 'add' permission, but updating an existing object requires 'change' (as
        # enforced by the REST API). Require the 'change' permission at the model level before permitting any updates,
        # and restrict the prefetched objects to those the user is permitted to change (object-level enforcement).
        update_pks = set(prefetch_ids)
        if prefetch_ids:
            change_permission = get_permission_for_model(self.queryset.model, 'change')
            if not request.user.has_perm(change_permission):
                raise ValidationError(
                    _(
                        "This import includes {count} record(s) that reference an existing object by ID and would "
                        "update it, which requires the {permission} permission. Remove the ID column to create new "
                        "objects instead."
                    ).format(count=len(prefetch_ids), permission=change_permission)
                )
            change_queryset = self.queryset.model.objects.restrict(request.user, 'change')
        else:
            change_queryset = self.queryset.model.objects

        prefetched_objects = {
            obj.pk: obj
            for obj in change_queryset.filter(id__in=prefetch_ids)
        } if prefetch_ids else {}

        # Delay tree updates until all saves are complete (MPTT plugin models only;
        # no-op for ltree). TODO: Remove the wrapper in v5.0 (see _delay_mptt_updates).
        with _delay_mptt_updates(self.queryset.model):
            saved_objects = self._process_import_records(form, request, records, prefetched_objects)

        # Enforce object-level permissions in aggregate. Newly created objects are constrained by the 'add'
        # permission (self.queryset is already restricted to 'add'); updated objects by 'change' (reusing the
        # queryset built above, so no additional per-record work). This runs inside the caller's atomic
        # transaction, so any violation rolls back the entire import. Buffered counter updates are written first,
        # as permission constraints may reference them.
        flush_counter_updates(using=router.db_for_write(self.queryset.model))
        created_pks = [obj.pk for obj in saved_objects if obj.pk not in update_pks]
        if self.queryset.filter(pk__in=created_pks).count() != len(created_pks):
            raise PermissionsViolation()
        updated_pks = [obj.pk for obj in saved_objects if obj.pk in update_pks]
        if updated_pks and change_queryset.filter(pk__in=updated_pks).count() != len(updated_pks):
            raise PermissionsViolation()

        return saved_objects

    #
    # Request handlers
    #

    def get(self, request):
        model = self.model_form._meta.model
        form = BulkImportForm()
        if not issubclass(model, ChangeLoggingMixin):
            form.fields.pop('changelog_message')

        return render(request, self.template_name, {
            'model': model,
            'form': form,
            'fields': self._get_form_fields(),
            'import_method': ImportMethodChoices.DIRECT,
            'return_url': self.get_return_url(request),
            **self.get_extra_context(request),
        })

    def post(self, request):
        logger = logging.getLogger('netbox.views.BulkImportView')
        model = self.model_form._meta.model
        form = BulkImportForm(request.POST, request.FILES)
        if not issubclass(model, ChangeLoggingMixin):
            form.fields.pop('changelog_message')

        if form.is_valid():
            logger.debug("Import form validation was successful")
            redirect_url = get_action_url(model, action='list')

            # If indicated, defer this request to a background job & redirect the user
            if form.cleaned_data['background_job']:
                job_name = _('Bulk import {count} {object_type}').format(
                    count=len(form.cleaned_data['data']),
                    object_type=model._meta.verbose_name_plural,
                )
                if process_request_as_job(self.__class__, request, name=job_name):
                    return redirect(redirect_url)

            try:
                # Iterate through data and bind each record to a new model form instance. Object-level
                # permissions are enforced within create_and_update_objects().
                using = router.db_for_write(model)
                with transaction.atomic(using=using), buffer_counter_updates(using=using):
                    new_objects = self.create_and_update_objects(form, request)

                msg = _('Imported {count} {object_type}').format(
                    count=len(new_objects),
                    object_type=model._meta.verbose_name_plural
                )
                logger.info(msg)

                # Handle background job
                if is_background_request(request):
                    request.job.logger.info(msg)
                    return None

                messages.success(request, msg)
                return redirect(f"{redirect_url}?modified_by_request={request.id}")

            except (AbortRequest, PermissionsViolation, ValidationError) as e:
                err_messages = e.messages if type(e) is ValidationError else [e.message]
                for msg in err_messages:
                    logger.debug(msg)
                    form.add_error(None, msg)
                    if is_background_request(request):
                        request.job.logger.error(msg)
                        request.job.logger.warning("Bulk import aborted")
                clear_events.send(sender=self)
                if is_background_request(request):
                    raise JobFailed

        else:
            logger.debug("Form validation failed")

        return render(request, self.template_name, {
            'model': model,
            'form': form,
            'fields': self._get_form_fields(),
            # Return the user to the tab they submitted, so a rejected import shows its own error
            'import_method': form.cleaned_data.get('import_method') or ImportMethodChoices.DIRECT,
            'return_url': self.get_return_url(request),
            **self.get_extra_context(request),
        })


class BulkEditView(GetReturnURLMixin, BaseMultiObjectView):
    """
    Edit objects in bulk.

    Attributes:
        filterset: FilterSet to apply when deleting by QuerySet
        form: The form class used to edit objects in bulk
    """
    template_name = 'generic/bulk_edit.html'
    filterset = None
    form = None

    def get_required_permission(self):
        return get_permission_for_model(self.queryset.model, 'change')

    def pre_save_operations(self, form, obj):
        """
        This method is called for each object in _update_objects immediately before full_clean() and
        save(). Override to modify the object from form fields that don't map directly to a model field
        (e.g. add/remove-style deltas), so the change is validated and persisted within the single
        bulk-edit save. No-op by default.
        """
        pass

    def post_save_operations(self, form, obj):
        """
        This method is called for each object in _update_objects. Override to perform additional object-level
        operations that are specific to a particular ModelForm.
        """
        # Add/remove tags
        if form.cleaned_data.get('add_tags', None):
            obj.tags.add(*form.cleaned_data['add_tags'])
        if form.cleaned_data.get('remove_tags', None):
            obj.tags.remove(*form.cleaned_data['remove_tags'])

        # Remove/add contact assignments
        if form.cleaned_data.get('remove_contacts') or form.cleaned_data.get('add_contacts'):
            self._update_contact_assignments(form, obj)

    def _update_contact_assignments(self, form, obj):
        object_type = ObjectType.objects.get_for_model(obj)
        assignments = ContactAssignment.objects.filter(object_type=object_type, object_id=obj.pk)
        changelog_message = form.cleaned_data.get('changelog_message')

        # Removal precedes addition so that a contact's role can be replaced in a single operation
        if remove_contacts := form.cleaned_data.get('remove_contacts'):
            for assignment in assignments.filter(contact__in=remove_contacts):
                assignment.snapshot()
                assignment._changelog_message = changelog_message
                assignment.delete()

        if add_contacts := form.cleaned_data.get('add_contacts'):
            role = form.cleaned_data.get('contact_role')
            priority = form.cleaned_data.get('contact_priority') or None
            existing = {
                a.contact_id: a for a in assignments.filter(role=role, contact__in=add_contacts)
            }
            cf_defaults = CustomField.objects.get_defaults_for_model(ContactAssignment)
            for contact in add_contacts:
                # Apply a specified priority to an existing assignment rather than duplicating it
                if assignment := existing.get(contact.pk):
                    if priority is None or assignment.priority == priority:
                        continue
                    assignment.snapshot()
                    assignment.priority = priority
                    pk_list = self._contact_assignments['change']
                else:
                    assignment = ContactAssignment(
                        object=obj, contact=contact, role=role, priority=priority,
                        custom_field_data=dict(cf_defaults),
                    )
                    pk_list = self._contact_assignments['add']
                assignment._changelog_message = changelog_message
                try:
                    assignment.full_clean()
                except ValidationError as e:
                    raise ValidationError(
                        _("Unable to assign contact {contact} to {object}: {error}").format(
                            contact=contact, object=obj, error='; '.join(e.messages)
                        )
                    )
                assignment.save()
                pk_list.append(assignment.pk)

    def _check_contact_removal_permission(self, form):
        """
        Verify that the user may delete every contact assignment targeted for removal.
        """
        if remove_contacts := form.cleaned_data.get('remove_contacts'):
            to_delete = ContactAssignment.objects.filter(
                object_type=ObjectType.objects.get_for_model(self.queryset.model),
                object_id__in=self.queryset.filter(pk__in=form.cleaned_data['pk']).values('pk'),
                contact__in=remove_contacts,
            )
            if to_delete.restrict(self.request.user, 'delete').count() != to_delete.count():
                raise PermissionsViolation

    def _check_contact_assignment_permissions(self):
        """
        Verify that the user was permitted to create or modify every affected contact assignment.
        """
        for action, pk_list in self._contact_assignments.items():
            if pk_list:
                permitted = ContactAssignment.objects.restrict(self.request.user, action).filter(pk__in=pk_list)
                if permitted.count() != len(pk_list):
                    raise PermissionsViolation

    def _update_objects(self, form, request):
        custom_fields = getattr(form, 'custom_fields', {})
        standard_fields = [
            field for field in form.fields if field not in list(custom_fields) + ['pk']
        ]
        nullified_fields = request.POST.getlist('_nullify')
        updated_objects = []
        model_fields = {}
        m2m_fields = {}

        # Build list of model fields and m2m fields for later iteration
        for name in standard_fields:
            try:
                model_field = self.queryset.model._meta.get_field(name)
                if isinstance(model_field, (ManyToManyField, ManyToManyRel)):
                    m2m_fields[name] = model_field
                elif isinstance(model_field, GenericRel):
                    # Ignore generic relations (these may be used for other purposes in the form)
                    continue
                else:
                    model_fields[name] = model_field
            except FieldDoesNotExist:
                # This form field is used to modify a field rather than set its value directly
                model_fields[name] = None

        # Contact assignment permissions are checked once for all objects rather than per object
        self._contact_assignments = {'add': [], 'change': []}
        self._check_contact_removal_permission(form)

        for obj in self.queryset.filter(pk__in=form.cleaned_data['pk']):

            # Take a snapshot of change-logged models
            if hasattr(obj, 'snapshot'):
                obj.snapshot()

            # Attach the changelog message (if any) to the object
            obj._changelog_message = form.cleaned_data.get('changelog_message')

            # Update standard fields. If a field is listed in _nullify, delete its value.
            for name, model_field in model_fields.items():
                # Handle nullification
                if name in form.nullable_fields and name in nullified_fields:
                    if type(model_field) is GenericForeignKey:
                        setattr(obj, name, None)
                    else:
                        setattr(obj, name, None if model_field.null else '')
                # Normal fields
                elif name in form.changed_data:
                    setattr(obj, name, form.cleaned_data[name])

            # Update custom fields
            for name, customfield in custom_fields.items():
                if not name.startswith('cf_'):
                    raise ImproperlyConfigured(
                        _("Custom field form field name must begin with 'cf_': {name}").format(name=name)
                    )
                cf_name = name[3:]  # Strip cf_ prefix
                if name in form.nullable_fields and name in nullified_fields:
                    obj.custom_field_data[cf_name] = None
                elif name in form.changed_data:
                    obj.custom_field_data[cf_name] = customfield.serialize(form.cleaned_data[name])

            # Store M2M values for validation
            obj._m2m_values = {}
            for field in obj._meta.local_many_to_many:
                if value := form.cleaned_data.get(field.name):
                    obj._m2m_values[field.name] = list(value)
                elif field.name in nullified_fields:
                    obj._m2m_values[field.name] = []

            # Apply any form-driven modifications that don't map directly to a model field (e.g.
            # add/remove deltas) before validation, so they're part of this single save.
            self.pre_save_operations(form, obj)

            obj.full_clean()
            obj.save()
            updated_objects.append(obj)

            # Handle M2M fields after save
            for name, m2m_field in m2m_fields.items():
                if name in form.nullable_fields and name in nullified_fields:
                    getattr(obj, name).clear()
                elif form.cleaned_data[name]:
                    getattr(obj, name).set(form.cleaned_data[name])

            self.post_save_operations(form, obj)

            if is_background_request(request):
                request.job.logger.info(f"Updated {obj}")

        self._check_contact_assignment_permissions()

        # Rebuild the tree for MPTT plugin models (no-op for ltree; its triggers keep
        # the tree current). TODO: Remove in v5.0 (see _rebuild_mptt_tree).
        _rebuild_mptt_tree(self.queryset.model)

        return updated_objects

    #
    # Request handlers
    #

    def get(self, request):
        return redirect(self.get_return_url(request))

    def post(self, request, **kwargs):
        logger = logging.getLogger('netbox.views.BulkEditView')
        model = self.queryset.model

        # If we are editing *all* objects in the queryset, replace the PK list with all matched objects.
        if request.POST.get('_all') and self.filterset is not None:
            pk_list = self.filterset(request.GET, self.queryset.values_list('pk', flat=True), request=request).qs
        else:
            pk_list = request.POST.getlist('pk')

        # Include the PK list as initial data for the form
        initial_data = {'pk': pk_list}

        # Check for other contextual data needed for the form. We avoid passing all of request.GET because the
        # filter values will conflict with the bulk edit form fields.
        # TODO: Find a better way to accomplish this
        if 'device' in request.GET:
            initial_data['device'] = request.GET.get('device')
        elif 'device_type' in request.GET:
            initial_data['device_type'] = request.GET.get('device_type')
        elif 'virtual_machine' in request.GET:
            initial_data['virtual_machine'] = request.GET.get('virtual_machine')

        post_data = request.POST.copy()
        post_data.setlist('pk', pk_list)

        # An HTMX request without "_apply" is a dependent-field refresh (e.g. changing a content type), not a
        # submission. Build the form unbound with the submitted state as initial data so fields reconfigure
        # without surfacing validation errors before the user clicks Apply.
        if htmx_partial(request) and '_apply' not in request.POST:
            initial_data.update(normalize_querydict(post_data))
            initial_data['pk'] = pk_list
            form = self.form(initial=initial_data)
        else:
            form = self.form(post_data, initial=initial_data)
        restrict_form_fields(form, request.user)

        if '_apply' in request.POST:
            if form.is_valid():
                logger.debug("Form validation was successful")

                # If indicated, defer this request to a background job & redirect the user
                if form.cleaned_data['background_job']:
                    job_name = _('Bulk edit {count} {object_type}').format(
                        count=len(form.cleaned_data['pk']),
                        object_type=model._meta.verbose_name_plural,
                    )
                    if process_request_as_job(self.__class__, request, name=job_name):
                        return redirect(self.get_return_url(request))

                try:
                    with transaction.atomic(using=router.db_for_write(model)):
                        updated_objects = self._update_objects(form, request)

                        # Enforce object-level permissions
                        object_count = self.queryset.filter(pk__in=[obj.pk for obj in updated_objects]).count()
                        if object_count != len(updated_objects):
                            raise PermissionsViolation

                    msg = _('Updated {count} {object_type}').format(
                        count=len(updated_objects),
                        object_type=model._meta.verbose_name_plural,
                    )
                    logger.info(msg)

                    # Handle background job
                    if is_background_request(request):
                        request.job.logger.info(msg)
                        return None

                    messages.success(self.request, msg)
                    return redirect(self.get_return_url(request))

                except (AbortRequest, PermissionsViolation, ValidationError) as e:
                    err_messages = e.messages if type(e) is ValidationError else [e.message]
                    for msg in err_messages:
                        logger.debug(msg)
                        form.add_error(None, msg)
                        if is_background_request(request):
                            request.job.logger.error(msg)
                    clear_events.send(sender=self)
                    if is_background_request(request):
                        raise JobFailed

            else:
                logger.debug("Form validation failed")

        # Retrieve objects being edited
        table = self.table(self.queryset.filter(pk__in=pk_list), orderable=False)
        if not table.rows:
            messages.warning(
                request,
                _("No {object_type} were selected.").format(object_type=model._meta.verbose_name_plural)
            )
            return redirect(self.get_return_url(request))

        return render(request, self.template_name, {
            'model': model,
            'form': form,
            'table': table,
            'return_url': self.get_return_url(request),
            **self.get_extra_context(request),
        })


class BulkRenameView(GetReturnURLMixin, BaseMultiObjectView):
    """
    An extendable view for renaming objects in bulk.

    Attributes:
        field_name: The name of the object attribute to rename (defaults to "name"). Used when
            rename_fields is not set; kept for backward compatibility with plugins.
        rename_fields: Tuple of field names that can be selected for renaming. When two or more
            fields are listed, the form renders a checkbox per field so the user can apply the
            find/replace pattern to any combination of them simultaneously.
    """
    field_name = 'name'
    rename_fields = ()
    template_name = 'generic/bulk_rename.html'
    # Match BulkEditView/BulkDeleteView behavior: allow passing a FilterSet
    # so "Select all N matching query" can expand across the full queryset.
    filterset = None

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        # Use the changelog-aware form for models that support change logging
        base_form = (
            NetBoxModelBulkRenameForm
            if issubclass(self.queryset.model, ChangeLoggingMixin)
            else BulkRenameForm
        )

        self.form = type('_Form', (base_form,), {
            'pk': ModelMultipleChoiceField(
                queryset=self.queryset,
                widget=MultipleHiddenInput(),
            ),
        })

    def get_required_permission(self):
        return get_permission_for_model(self.queryset.model, 'change')

    def _rename_objects(self, form, selected_objects, field_names=None):
        if field_names is None:
            field_names = [self.field_name]

        find = form.cleaned_data['find']
        replace = form.cleaned_data['replace']
        use_regex = form.cleaned_data['use_regex']
        renamed_pks = []

        for obj in selected_objects:
            # Take a snapshot of change-logged models
            if hasattr(obj, 'snapshot'):
                obj.snapshot()

            new_values = {}
            for field in field_names:
                current = getattr(obj, field, '') or ''
                if use_regex:
                    try:
                        new_values[field] = re.sub(find, replace, current)
                    # Catch regex group reference errors
                    except re.error:
                        new_values[field] = current
                else:
                    new_values[field] = current.replace(find, replace)

            obj.new_names = SimpleNamespace(**new_values)
            obj.has_changes = any(
                new_values[f] != (getattr(obj, f, '') or '') for f in field_names
            )
            renamed_pks.append(obj.pk)

        return renamed_pks

    def post(self, request):
        logger = logging.getLogger('netbox.views.BulkRenameView')
        # Default field list: either all rename_fields or the single legacy field_name
        field_names = list(self.rename_fields) if self.rename_fields else [self.field_name]

        # If we are editing *all* objects in the queryset, replace the PK list with all matched objects.
        if request.POST.get('_all') and self.filterset is not None:
            pk_list = self.filterset(request.GET, self.queryset.values_list('pk', flat=True), request=request).qs
        else:
            pk_list = request.POST.getlist('pk')

        selected_objects = self.queryset.filter(pk__in=pk_list)

        if '_preview' in request.POST or '_apply' in request.POST:
            form = self.form(request.POST, initial={'pk': pk_list})

            if form.is_valid():
                submitted = [
                    f for f in request.POST.getlist('field_names')
                    if self.rename_fields and f in self.rename_fields
                ]
                if self.rename_fields and not submitted:
                    form.add_error(None, _("Select at least one field to rename."))
                elif submitted:
                    field_names = submitted
                if not form.errors:
                    try:
                        with transaction.atomic(using=router.db_for_write(self.queryset.model)):
                            renamed_pks = self._rename_objects(form, selected_objects, field_names)

                            if '_apply' in request.POST:
                                # Delay tree updates until all saves are complete (MPTT
                                # plugin models only; no-op for ltree).
                                # TODO: Remove the wrapper in v5.0 (see _delay_mptt_updates).
                                with _delay_mptt_updates(self.queryset.model):
                                    for obj in selected_objects:
                                        for field in field_names:
                                            setattr(obj, field, getattr(obj.new_names, field))
                                        obj._changelog_message = form.cleaned_data.get('changelog_message', '')
                                        obj.save()

                                # Enforce constrained permissions
                                if self.queryset.filter(pk__in=renamed_pks).count() != len(selected_objects):
                                    raise PermissionsViolation

                                messages.success(
                                    request,
                                    _("Renamed {count} {object_type}").format(
                                        count=len(selected_objects),
                                        object_type=self.queryset.model._meta.verbose_name_plural
                                    )
                                )
                                return redirect(self.get_return_url(request))

                    except IntegrityError as e:
                        messages.error(self.request, ", ".join(e.args))
                        clear_events.send(sender=self)

                    except (AbortRequest, PermissionsViolation) as e:
                        logger.debug(e.message)
                        form.add_error(None, e.message)
                        clear_events.send(sender=self)

        else:
            form = self.form(initial={'pk': pk_list})

        return render(request, self.template_name, {
            'rename_fields': self.rename_fields,
            'selected_field_names': field_names,
            'form': form,
            'obj_type_plural': self.queryset.model._meta.verbose_name_plural,
            'selected_objects': selected_objects,
            'return_url': self.get_return_url(request),
        })


class BulkDeleteView(GetReturnURLMixin, BaseMultiObjectView):
    """
    Delete objects in bulk.

    Attributes:
        filterset: FilterSet to apply when deleting by QuerySet
        table: The table used to display devices being deleted
    """
    template_name = 'generic/bulk_delete.html'
    filterset = None
    table = None

    def get_required_permission(self):
        return get_permission_for_model(self.queryset.model, 'delete')

    #
    # Request handlers
    #

    def get(self, request):
        return redirect(self.get_return_url(request))

    def post(self, request, **kwargs):
        logger = logging.getLogger('netbox.views.BulkDeleteView')
        model = self.queryset.model

        # Are we deleting *all* objects in the queryset or just a selected subset?
        if request.POST.get('_all'):
            qs = model.objects.all()
            if self.filterset is not None:
                qs = self.filterset(request.GET, qs, request=request).qs
            pk_list = qs.only('pk').values_list('pk', flat=True)
        else:
            pk_list = [int(pk) for pk in request.POST.getlist('pk')]

        if '_confirm' in request.POST:
            form = BulkDeleteForm(model, request.POST)
            if form.is_valid():
                logger.debug("Form validation was successful")

                # If indicated, defer this request to a background job & redirect the user
                if form.cleaned_data['background_job']:
                    job_name = _('Bulk delete {count} {object_type}').format(
                        count=len(form.cleaned_data['pk']),
                        object_type=model._meta.verbose_name_plural,
                    )
                    if process_request_as_job(self.__class__, request, name=job_name):
                        return redirect(self.get_return_url(request))

                # Delete objects
                queryset = self.queryset.filter(pk__in=pk_list)
                deleted_count = queryset.count()
                try:
                    with transaction.atomic(using=router.db_for_write(model)):
                        for obj in queryset:

                            # Take a snapshot of change-logged models
                            if hasattr(obj, 'snapshot'):
                                obj.snapshot()

                            # Attach the changelog message (if any) to the object
                            obj._changelog_message = form.cleaned_data.get('changelog_message')

                            # Delete the object
                            obj.delete()

                            if is_background_request(request):
                                request.job.logger.info(f"Deleted {obj}")

                    msg = _('Deleted {count} {object_type}').format(
                        count=deleted_count,
                        object_type=model._meta.verbose_name_plural
                    )
                    logger.info(msg)

                    # Handle background job
                    if is_background_request(request):
                        request.job.logger.info(msg)
                        return None

                    messages.success(request, msg)

                except (ProtectedError, RestrictedError) as e:
                    logger.warning(f"Caught {type(e)} while attempting to delete objects")
                    clear_events.send(sender=self)
                    if is_background_request(request):
                        request.job.logger.error(
                            _("Deletion failed due to the presence of one or more dependent objects.")
                        )
                        raise JobFailed
                    handle_protectederror(queryset, request, e)

                except AbortRequest as e:
                    logger.debug(e.message)
                    clear_events.send(sender=self)
                    if is_background_request(request):
                        request.job.logger.error(e.message)
                        raise JobFailed
                    messages.error(request, mark_safe(e.message))

                return redirect(self.get_return_url(request))

            logger.debug("Form validation failed")

        else:
            form = BulkDeleteForm(model, initial={
                'pk': pk_list,
                'return_url': self.get_return_url(request),
            })

        # Retrieve objects being deleted
        table = self.table(self.queryset.filter(pk__in=pk_list), orderable=False)
        if not table.rows:
            messages.warning(
                request,
                _("No {object_type} were selected.").format(object_type=model._meta.verbose_name_plural)
            )
            return redirect(self.get_return_url(request))

        return render(request, self.template_name, {
            'model': model,
            'form': form,
            'table': table,
            'return_url': self.get_return_url(request),
            **self.get_extra_context(request),
        })


#
# Device/VirtualMachine components
#

class BulkComponentCreateView(GetReturnURLMixin, BaseMultiObjectView):
    """
    Add one or more components (e.g. interfaces, console ports, etc.) to a set of Devices or VirtualMachines.
    """
    template_name = 'generic/bulk_add_component.html'
    parent_model = None
    parent_field = None
    form = None
    model_form = None
    filterset = None
    table = None

    def get_required_permission(self):
        return f'dcim.add_{self.queryset.model._meta.model_name}'

    def post(self, request):
        logger = logging.getLogger('netbox.views.BulkComponentCreateView')
        parent_model_name = self.parent_model._meta.verbose_name_plural
        model_name = self.queryset.model._meta.verbose_name_plural
        parent_queryset = self.parent_model.objects.restrict(request.user, 'view')

        # Are we editing *all* objects in the queryset or just a selected subset?
        if request.POST.get('_all') and self.filterset is not None:
            queryset = self.filterset(request.GET, parent_queryset.only('pk'), request=request).qs
            pk_list = [obj.pk for obj in queryset]
        else:
            pk_list = [int(pk) for pk in request.POST.getlist('pk')]

        selected_objects = parent_queryset.filter(pk__in=pk_list)
        if not selected_objects:
            messages.warning(
                request,
                _("No {object_type} were selected.").format(object_type=self.parent_model._meta.verbose_name_plural)
            )
            return redirect(self.get_return_url(request))
        table = self.table(selected_objects, orderable=False)

        if '_create' in request.POST:
            # Drop any selected parent objects which the user is not permitted to view
            post_data = request.POST.copy()
            post_data.setlist('pk', [obj.pk for obj in selected_objects])
            form = self.form(post_data)
            restrict_form_fields(form, request.user)

            if form.is_valid():
                logger.debug("Form validation was successful")

                # If indicated, defer this request to a background job & redirect the user
                if form.cleaned_data['background_job']:
                    job_name = _('Bulk add {count} {object_type}').format(
                        count=len(form.cleaned_data['pk']),
                        object_type=self.queryset.model._meta.verbose_name_plural,
                    )
                    if process_request_as_job(self.__class__, request, name=job_name):
                        return redirect(self.get_return_url(request))

                new_components = []
                data = deepcopy(form.cleaned_data)
                changelog_message = data.pop('changelog_message', '')
                data.pop('background_job', None)
                replication_data = {
                    field: data.pop(field) for field in form.replication_fields
                }

                try:
                    with transaction.atomic(using=router.db_for_write(self.queryset.model)):

                        for obj in data['pk']:

                            pattern_count = len(replication_data[form.replication_fields[0]])
                            for i in range(pattern_count):
                                component_data = {
                                    self.parent_field: obj.pk
                                }
                                component_data.update(data)
                                for field, values in replication_data.items():
                                    if values:
                                        component_data[field] = values[i]

                                component_form = self.model_form(component_data)
                                if component_form.is_valid():
                                    if changelog_message:
                                        component_form.instance._changelog_message = changelog_message
                                    instance = component_form.save()
                                    logger.debug(f"Created {instance} on {instance.parent_object}")
                                    new_components.append(instance)
                                else:
                                    for field, errors in component_form.errors.as_data().items():
                                        for e in errors:
                                            err_msg = '{}: {}'.format(obj, ', '.join(e))
                                            form.add_error(field, err_msg)
                                            if is_background_request(request):
                                                request.job.logger.error(err_msg)

                        # Enforce object-level permissions
                        component_ids = [obj.pk for obj in new_components]
                        if self.queryset.filter(pk__in=component_ids).count() != len(new_components):
                            raise PermissionsViolation

                except IntegrityError:
                    clear_events.send(sender=self)
                    if is_background_request(request):
                        request.job.logger.error(_("An integrity error occurred while creating components"))
                        raise JobFailed

                except (AbortRequest, PermissionsViolation) as e:
                    logger.debug(e.message)
                    form.add_error(None, e.message)
                    clear_events.send(sender=self)
                    if is_background_request(request):
                        request.job.logger.error(e.message)
                        raise JobFailed

                if not form.errors:
                    msg = _("Added {count} {component} to {parent_count} {parent}.").format(
                        count=len(new_components),
                        component=model_name,
                        parent_count=len(form.cleaned_data['pk']),
                        parent=parent_model_name,
                    )
                    logger.info(msg)

                    # Handle background job
                    if is_background_request(request):
                        request.job.logger.info(msg)
                        return None

                    messages.success(request, msg)

                    return redirect(self.get_return_url(request))

            else:
                logger.debug("Form validation failed")

        else:
            form = self.form(initial={'pk': [obj.pk for obj in selected_objects]})
            restrict_form_fields(form, request.user)

        return render(request, self.template_name, {
            'form': form,
            'parent_model_name': parent_model_name,
            'model_name': model_name,
            'table': table,
            'return_url': self.get_return_url(request),
        })
