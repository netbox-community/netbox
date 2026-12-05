from django import template
from django.utils.html import escape
from django.utils.safestring import mark_safe

from core.models import ObjectType
from extras.models import CustomLink
from netbox.choices import ButtonColorChoices
from utilities.request import get_safe_request_context

register = template.Library()

LINK_BUTTON = '<a href="{}"{} class="btn btn-sm btn-{}">{}</a>\n'

GROUP_BUTTON = """
<div class="dropdown">
    <button
        class="btn btn-sm btn-{} dropdown-toggle"
        type="button"
        data-bs-toggle="dropdown"
        aria-expanded="false">
        {}
    </button>
    <ul class="dropdown-menu dropdown-menu-end">
        {}
    </ul>
</div>
"""

GROUP_LINK = '<li><a class="dropdown-item" href="{}"{}>{}</a></li>\n'


@register.simple_tag(takes_context=True)
def custom_links(context, obj):
    """
    Render all applicable links for the given object.
    """
    user = context['request'].user
    object_type = ObjectType.objects.get_for_model(obj)
    custom_links = CustomLink.objects.restrict(user, 'view').filter(object_types=object_type, enabled=True)
    if not custom_links:
        return ''

    # Pass select context data when rendering the CustomLink. Each context is built only if a link renders in its mode.
    legacy_context = render_state = restricted_context = context_error = None

    def render_link(cl):
        nonlocal legacy_context, render_state, restricted_context, context_error
        if not cl.uses_restricted_rendering():
            if legacy_context is None:
                legacy_context = {
                    'object': obj,
                    'debug': context.get('debug', False),  # django.template.context_processors.debug
                    'request': get_safe_request_context(context['request']),  # Sanitized subset of the request
                    'user': context['user'],  # django.contrib.auth.context_processors.auth
                    'perms': context['perms'],  # django.contrib.auth.context_processors.auth
                }
            return cl.render(legacy_context)
        if render_state is None:
            render_state = CustomLink.get_render_state(context['request'])
            try:
                restricted_context = CustomLink.get_restricted_context(
                    obj, render_state, context['request'], debug=context.get('debug', False)
                )
            except Exception as e:
                context_error = e
        if context_error is not None:
            raise context_error
        return cl.render(restricted_context, restricted=render_state)

    template_code = ''
    group_names = {}

    for cl in custom_links:

        # Organize custom links by group
        if cl.group_name and cl.group_name in group_names:
            group_names[cl.group_name].append(cl)
        elif cl.group_name:
            group_names[cl.group_name] = [cl]

        # Add non-grouped links
        else:
            button_class = 'outline-secondary' if cl.button_class == ButtonColorChoices.DEFAULT else cl.button_class
            try:
                if rendered := render_link(cl):
                    template_code += LINK_BUTTON.format(
                        rendered['link'], rendered['link_target'], button_class, rendered['text']
                    )
            except Exception as e:
                template_code += f'<a class="btn btn-sm btn-outline-secondary" disabled="disabled" ' \
                                 f'title="{escape(e)}"><i class="mdi mdi-alert"></i> {escape(cl.name)}</a>\n'

    # Add grouped links to template
    for group, links in group_names.items():

        links_rendered = []

        for cl in links:
            try:
                if rendered := render_link(cl):
                    links_rendered.append(
                        GROUP_LINK.format(rendered['link'], rendered['link_target'], rendered['text'])
                    )
            except Exception as e:
                links_rendered.append(
                    f'<li><a class="dropdown-item" disabled="disabled" title="{escape(e)}"><span class="text-muted">'
                    f'<i class="mdi mdi-alert"></i> {escape(cl.name)}</span></a></li>'
                )

        if links_rendered:
            template_code += GROUP_BUTTON.format(
                links[0].button_class, escape(group), ''.join(links_rendered)
            )

    return mark_safe(template_code)
