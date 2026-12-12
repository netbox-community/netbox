from django.db.models import Count
from django.urls import reverse
from django.utils.http import urlencode
from django.utils.translation import gettext_lazy as _

from core.choices import JobStatusChoices
from netbox.ui import attrs, panels


class DataSourcePanel(panels.ObjectAttributesPanel):
    title = _('Data Source')
    name = attrs.TextAttr('name')
    type = attrs.ChoiceAttr('type')
    enabled = attrs.BooleanAttr('enabled')
    status = attrs.ChoiceAttr('status')
    sync_interval = attrs.ChoiceAttr('sync_interval', label=_('Sync interval'))
    last_synced = attrs.DateTimeAttr('last_synced', label=_('Last synced'))
    revision = attrs.TemplatedAttr(
        'revision',
        label=_('Revision'),
        template_name='core/datasource/attrs/revision.html',
    )
    revision_message = attrs.TemplatedAttr(
        'revision_message',
        label=_('Revision message'),
        template_name='core/datasource/attrs/revision_message.html',
    )
    revision_author = attrs.TextAttr('revision_author', label=_('Revision author'))
    revision_time = attrs.DateTimeAttr('revision_time', label=_('Revision time'))
    description = attrs.TextAttr('description')
    source_url = attrs.TemplatedAttr(
        'source_url',
        label=_('URL'),
        template_name='core/datasource/attrs/source_url.html',
    )
    ignore_rules = attrs.TemplatedAttr(
        'ignore_rules',
        label=_('Ignore rules'),
        template_name='core/datasource/attrs/ignore_rules.html',
    )


class DataSourceBackendPanel(panels.ObjectPanel):
    template_name = 'core/panels/datasource_backend.html'
    title = _('Backend')


class DataFilePanel(panels.ObjectAttributesPanel):
    title = _('Data File')
    source = attrs.RelatedObjectAttr('source', linkify=True)
    path = attrs.TextAttr('path', style='font-monospace', copy_button=True)
    last_updated = attrs.DateTimeAttr('last_updated')
    size = attrs.TemplatedAttr('size', template_name='core/datafile/attrs/size.html')
    hash = attrs.TextAttr('hash', label=_('SHA256 hash'), style='font-monospace', copy_button=True)


class DataFileContentPanel(panels.ObjectPanel):
    template_name = 'core/panels/datafile_content.html'
    title = _('Content')


class ParentJobAttr(attrs.RelatedObjectAttr):
    """
    A job's parent, if the user is permitted to view it.
    """
    def render(self, obj, context):
        if not obj.can_view_parent(context['perms'].user):
            return self.placeholder
        return super().render(obj, context)


class JobPanel(panels.ObjectAttributesPanel):
    title = _('Job')
    object_type = attrs.TemplatedAttr(
        'object_type',
        label=_('Object type'),
        template_name='core/job/attrs/object_type.html',
    )
    name = attrs.TextAttr('name')
    source = attrs.TextAttr('source')
    is_system = attrs.BooleanAttr('is_system', label=_('System job'))
    status = attrs.ChoiceAttr('status')
    error = attrs.TextAttr('error')
    user = attrs.TextAttr('user', label=_('Created by'))
    access = attrs.ChoiceAttr('access')
    parent = ParentJobAttr('parent', linkify=True, label=_('Parent job'))


class ChildJobsPanel(panels.ObjectsTablePanel):
    """
    Lists a job's direct children, with a count of them per status. Hidden if there are none.
    """
    template_name = 'core/panels/child_jobs.html'
    title = _('Child jobs')

    def __init__(self, **kwargs):
        super().__init__(
            model='core.job',
            filters={'parent_id': lambda ctx: ctx['object'].pk},
            exclude_columns=['parent'],
            **kwargs,
        )

    def get_context(self, context):
        ctx = super().get_context(context)
        job = ctx['object']
        children = job.children.all()
        if request := ctx['request']:
            children = children.restrict(request.user, 'view')
        counts = dict(children.order_by().values_list('status').annotate(count=Count('pk')))
        list_url = reverse('core:job_list')
        ctx['status_counts'] = [
            {
                'text': f'{counts[status]} {label}',
                'color': JobStatusChoices.colors.get(status),
                'url': f'{list_url}?{urlencode({"parent_id": job.pk, "status": status})}',
            }
            for status, label in JobStatusChoices if status in counts
        ]
        return ctx

    def should_render(self, context):
        return bool(context['status_counts']) and super().should_render(context)


class JobSchedulingPanel(panels.ObjectAttributesPanel):
    title = _('Scheduling')
    created = attrs.DateTimeAttr('created')
    scheduled = attrs.TemplatedAttr('scheduled', template_name='core/job/attrs/scheduled.html')
    started = attrs.DateTimeAttr('started')
    completed = attrs.DateTimeAttr('completed')
    execution_time = attrs.DurationAttr('execution_time')
    lifetime = attrs.DurationAttr('lifetime_duration', label=_('Lifetime'))
    expires = attrs.DateTimeAttr('expires')
    queue = attrs.TextAttr('queue_name', label=_('Queue'))


class ObjectChangePanel(panels.ObjectAttributesPanel):
    title = _('Change')
    time = attrs.DateTimeAttr('time')
    user = attrs.TemplatedAttr(
        'user_name',
        label=_('User'),
        template_name='core/objectchange/attrs/user.html',
    )
    action = attrs.ChoiceAttr('action')
    changed_object_type = attrs.TextAttr(
        'changed_object_type',
        label=_('Object type'),
    )
    changed_object = attrs.TemplatedAttr(
        'object_repr',
        label=_('Object'),
        template_name='core/objectchange/attrs/changed_object.html',
    )
    message = attrs.TextAttr('message')
    request_id = attrs.TemplatedAttr(
        'request_id',
        label=_('Request ID'),
        template_name='core/objectchange/attrs/request_id.html',
    )
