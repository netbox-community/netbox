from django import forms
from django.utils.translation import gettext_lazy as _

from core.choices import *
from core.models import *
from netbox.context import current_request
from netbox.data_backends import get_data_backend_choices
from netbox.forms import NetBoxModelFilterSetForm, PrimaryModelFilterSetForm
from netbox.forms.mixins import SavedFiltersMixin
from users.models import User
from utilities.forms import BOOLEAN_WITH_BLANK_CHOICES, FilterForm, add_blank_choice
from utilities.forms.fields import (
    ContentTypeChoiceField,
    ContentTypeMultipleChoiceField,
    DynamicModelMultipleChoiceField,
    PositiveBigIntegerField,
    TagFilterField,
)
from utilities.forms.rendering import FieldSet
from utilities.forms.widgets import DateTimePicker

__all__ = (
    'ConfigRevisionFilterForm',
    'DataFileFilterForm',
    'DataSourceFilterForm',
    'JobFilterForm',
    'ObjectChangeFilterForm',
)


class DataSourceFilterForm(PrimaryModelFilterSetForm):
    model = DataSource
    fieldsets = (
        FieldSet('q', 'filter_id', 'tag'),
        FieldSet('type', 'status', 'enabled', 'sync_interval', name=_('Data Source')),
        FieldSet('revision', 'revision_author', 'revision_time__gte', 'revision_time__lte', name=_('Revision')),
        FieldSet('owner_group_id', 'owner_id', name=_('Ownership')),
    )
    type = forms.MultipleChoiceField(
        label=_('Type'),
        choices=get_data_backend_choices,
        required=False
    )
    status = forms.MultipleChoiceField(
        label=_('Status'),
        choices=DataSourceStatusChoices,
        required=False
    )
    enabled = forms.NullBooleanField(
        label=_('Enabled'),
        required=False,
        widget=forms.Select(
            choices=BOOLEAN_WITH_BLANK_CHOICES
        )
    )
    sync_interval = forms.ChoiceField(
        label=_('Sync interval'),
        choices=JobIntervalChoices,
        required=False
    )
    revision = forms.CharField(
        label=_('Revision'),
        required=False
    )
    revision_author = forms.CharField(
        label=_('Revision author'),
        required=False
    )
    revision_time__gte = forms.DateTimeField(
        label=_('Revision time after'),
        required=False,
        widget=DateTimePicker()
    )
    revision_time__lte = forms.DateTimeField(
        label=_('Revision time before'),
        required=False,
        widget=DateTimePicker()
    )
    tag = TagFilterField(model)


class DataFileFilterForm(NetBoxModelFilterSetForm):
    model = DataFile
    fieldsets = (
        FieldSet('q', 'filter_id'),
        FieldSet('source_id', name=_('File')),
    )
    source_id = DynamicModelMultipleChoiceField(
        queryset=DataSource.objects.all(),
        required=False,
        label=_('Data source')
    )


class JobFilterForm(SavedFiltersMixin, FilterForm):
    model = Job
    fieldsets = (
        FieldSet('q', 'filter_id'),
        FieldSet('object_type_id', 'source', 'is_system', 'status', 'queue_name', name=_('Job')),
        FieldSet('user_id', 'access', name=_('Access')),
        FieldSet('parent_id', 'has_parent', name=_('Hierarchy')),
        FieldSet('created__before', 'created__after', 'scheduled__before', 'scheduled__after', name=_('Scheduling')),
        FieldSet(
            'started__before', 'started__after', 'completed__before', 'completed__after', 'execution_time__gte',
            'execution_time__lte', name=_('Execution')
        ),
        FieldSet('expires__before', 'expires__after', name=_('Expiration')),
    )
    object_type_id = ContentTypeChoiceField(
        label=_('Object Type'),
        queryset=ObjectType.objects.with_feature('jobs'),
        required=False,
    )
    source = forms.MultipleChoiceField(
        label=_('Source'),
        required=False
    )
    is_system = forms.NullBooleanField(
        label=_('System job'),
        required=False,
        help_text=_('No also includes jobs whose classification is unknown'),
        widget=forms.Select(
            choices=BOOLEAN_WITH_BLANK_CHOICES
        )
    )
    status = forms.MultipleChoiceField(
        label=_('Status'),
        choices=JobStatusChoices,
        required=False
    )
    queue_name = forms.CharField(
        label=_('Queue'),
        required=False
    )
    user_id = DynamicModelMultipleChoiceField(
        queryset=User.objects.all(),
        required=False,
        label=_('User')
    )
    access = forms.MultipleChoiceField(
        label=_('Access'),
        choices=JobAccessChoices,
        required=False
    )
    parent_id = DynamicModelMultipleChoiceField(
        queryset=Job.objects.all(),
        required=False,
        label=_('Parent job')
    )
    has_parent = forms.NullBooleanField(
        required=False,
        label=_('Has a parent job'),
        widget=forms.Select(
            choices=BOOLEAN_WITH_BLANK_CHOICES
        )
    )
    created__after = forms.DateTimeField(
        label=_('Created after'),
        required=False,
        widget=DateTimePicker()
    )
    created__before = forms.DateTimeField(
        label=_('Created before'),
        required=False,
        widget=DateTimePicker()
    )
    scheduled__after = forms.DateTimeField(
        label=_('Scheduled after'),
        required=False,
        widget=DateTimePicker()
    )
    scheduled__before = forms.DateTimeField(
        label=_('Scheduled before'),
        required=False,
        widget=DateTimePicker()
    )
    started__after = forms.DateTimeField(
        label=_('Started after'),
        required=False,
        widget=DateTimePicker()
    )
    started__before = forms.DateTimeField(
        label=_('Started before'),
        required=False,
        widget=DateTimePicker()
    )
    completed__after = forms.DateTimeField(
        label=_('Completed after'),
        required=False,
        widget=DateTimePicker()
    )
    completed__before = forms.DateTimeField(
        label=_('Completed before'),
        required=False,
        widget=DateTimePicker()
    )
    execution_time__gte = forms.DurationField(
        label=_('Execution time (minimum)'),
        required=False,
        help_text=_('Seconds, or HH:MM:SS')
    )
    execution_time__lte = forms.DurationField(
        label=_('Execution time (maximum)'),
        required=False,
        help_text=_('Seconds, or HH:MM:SS')
    )
    expires__after = forms.DateTimeField(
        label=_('Expires after'),
        required=False,
        widget=DateTimePicker()
    )
    expires__before = forms.DateTimeField(
        label=_('Expires before'),
        required=False,
        widget=DateTimePicker()
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        # Use recorded sources so removed plugins remain selectable
        jobs = Job.objects.exclude(source='')
        if request := current_request.get():
            jobs = jobs.restrict(request.user, 'view')
        sources = jobs.order_by('source').values_list('source', flat=True).distinct()
        self.fields['source'].choices = [(source, source) for source in sources]

        # Don't display a selected parent job which the user isn't permitted to view
        if request:
            self.fields['parent_id'].queryset = Job.objects.restrict(request.user, 'view')


class ObjectChangeFilterForm(SavedFiltersMixin, FilterForm):
    model = ObjectChange
    fieldsets = (
        FieldSet('q', 'filter_id'),
        FieldSet('time_before', 'time_after', name=_('Time')),
        FieldSet('action', 'user_id', 'changed_object_type_id', 'changed_object_id', name=_('Attributes')),
    )
    time_after = forms.DateTimeField(
        required=False,
        label=_('After'),
        widget=DateTimePicker()
    )
    time_before = forms.DateTimeField(
        required=False,
        label=_('Before'),
        widget=DateTimePicker()
    )
    action = forms.ChoiceField(
        label=_('Action'),
        choices=add_blank_choice(ObjectChangeActionChoices),
        required=False
    )
    user_id = DynamicModelMultipleChoiceField(
        queryset=User.objects.all(),
        required=False,
        label=_('User')
    )
    changed_object_type_id = ContentTypeMultipleChoiceField(
        queryset=ObjectType.objects.with_feature('change_logging'),
        required=False,
        label=_('Object Type'),
    )
    changed_object_id = PositiveBigIntegerField(
        label=_('Object ID'),
        required=False,
    )


class ConfigRevisionFilterForm(SavedFiltersMixin, FilterForm):
    model = ConfigRevision
    fieldsets = (
        FieldSet('q', 'filter_id'),
    )
