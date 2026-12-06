import fnmatch
import os
import re
from decimal import Decimal
from types import FunctionType

from django.apps import apps
from django.conf import settings
from django.contrib.auth.context_processors import PermLookupDict, PermWrapper
from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _
from jinja2 import BaseLoader, TemplateNotFound
from jinja2.environment import TemplateModule
from jinja2.exceptions import TemplateSyntaxError, UndefinedError
from jinja2.filters import _GroupTuple
from jinja2.meta import find_referenced_templates
from jinja2.runtime import BlockReference, LoopContext, Macro, StrictUndefined, TemplateReference, Undefined
from jinja2.sandbox import SandboxedEnvironment, SecurityError
from jinja2.utils import Cycler, Joiner, Namespace, missing
from markupsafe import Markup
from rest_framework.utils.serializer_helpers import ReturnDict, ReturnList

from netbox.config import get_config
from netbox.constants import TEMPLATE_RENDERING_DEFAULT, TEMPLATE_RENDERING_FEATURES
from netbox.registry import registry
from utilities.template_objects import (
    NATIVE_VALUE_TYPES,
    ChoiceValue,
    RelatedObjectList,
    TemplateObject,
    TemplateObjectList,
    get_missing_field_hint,
    get_query_function,
    template_json_default,
)

__all__ = (
    'DEFAULT_JINJA2_FILTERS',
    'HTTP_HEADER_INVALID_CHARS_RE',
    'JINJA2_TEMPLATE_RE',
    'DataFileLoader',
    'RestrictedRenderState',
    'RestrictedSandboxedEnvironment',
    'RestrictedUndefined',
    'env_filter',
    'get_template_rendering_mode',
    'render_jinja2',
    'sanitize_http_header',
    'validate_jinja2_syntax',
)

# Control characters (C0 range plus DEL) which are invalid in an HTTP header value. Notably, this includes the
# carriage return and line feed characters used to smuggle additional headers (CR/LF injection).
HTTP_HEADER_INVALID_CHARS_RE = re.compile(r'[\x00-\x1f\x7f]')

# Matches the start of a Jinja2 expression, statement, or comment ({{, {%, {#), to detect whether a
# template-capable field (e.g. Webhook.payload_url) is being used as a literal value or a template.
JINJA2_TEMPLATE_RE = re.compile(r'\{[{%#]')


def env_filter(name):
    """
    Jinja2 filter which returns the value of an environment variable, provided its name matches one of the patterns
    listed in the JINJA_ENVIRONMENT_PARAMS configuration parameter. Patterns may include wildcards. Returns None if the
    variable is not defined or its name does not match an allowed pattern.
    """
    patterns = get_config().JINJA_ENVIRONMENT_PARAMS or []
    if not any(fnmatch.fnmatchcase(name, pattern) for pattern in patterns):
        return None
    return os.environ.get(name)


def sanitize_http_header(value):
    """
    Jinja2 filter which sanitizes a value for safe inclusion in a raw HTTP header by stripping newlines and other
    control characters. This guards against HTTP header (CR/LF) injection when interpolating untrusted data (e.g.
    user-controlled object attributes) into a webhook's additional headers.
    """
    return HTTP_HEADER_INVALID_CHARS_RE.sub('', str(value))


DEFAULT_JINJA2_FILTERS = {
    'env': env_filter,
}


class DataFileLoader(BaseLoader):
    """
    Custom Jinja2 loader to facilitate populating template content from DataFiles.
    """
    def __init__(self, data_source):
        self.data_source = data_source
        self._template_cache = {}

    def get_source(self, environment, template):
        DataFile = apps.get_model('core', 'DataFile')

        # Retrieve template content from cache
        try:
            template_source = self._template_cache[template]
        except KeyError:
            raise TemplateNotFound(template)

        # Find and pre-fetch referenced templates
        if referenced_templates := tuple(find_referenced_templates(environment.parse(template_source))):
            related_files = DataFile.objects.filter(source=self.data_source)
            # None indicates the use of dynamic resolution. If dependent files are statically
            # defined, we can filter by path for optimization.
            if None not in referenced_templates:
                related_files = related_files.filter(path__in=referenced_templates)
            self.cache_templates({
                df.path: df.data_as_string for df in related_files
            })

        return template_source, template, lambda: True

    def cache_templates(self, templates):
        self._template_cache.update(templates)


class RestrictedUndefined(StrictUndefined):
    """
    The default undefined type for restricted rendering: an undefined name or attribute (e.g. a misspelled field) raises
    an error when used. Attributes of None (e.g. object.tenant.name for a null tenant) and Jinja's placeholders for
    missing results (e.g. loop.nextitem in the last iteration, or the first item of an empty list) are lenient, as in
    legacy mode.
    """
    __slots__ = ()

    def __new__(cls, hint=None, obj=missing, name=None, exc=UndefinedError):
        if obj is None or (obj is missing and name is None):
            return Undefined(hint=hint, obj=obj, name=name, exc=exc)
        return super().__new__(cls)


class RestrictedSandboxedEnvironment(SandboxedEnvironment):
    """
    A sandboxed Jinja2 environment which permits attribute access and method calls only on plain data types.
    """
    # Matched by exact type, since a subclass may add its own methods
    allowed_types = (
        dict, list, tuple, str, int, float, Decimal, bool, type(None), range,
        ReturnDict, ReturnList,  # Serializer output
        Markup, _GroupTuple,  # Escaped strings and groupby() results
        *NATIVE_VALUE_TYPES,  # IP addresses, dates and times
        TemplateObject, TemplateObjectList, ChoiceValue, RelatedObjectList,
    )
    # Jinja's own template objects, matched including subclasses (e.g. StrictUndefined)
    allowed_template_types = (
        BlockReference, Cycler, Joiner, LoopContext, Macro, Namespace, TemplateModule, TemplateReference, Undefined,
    )
    # Accessed only by item (e.g. perms.dcim.view_site), so that their attributes (such as the user) aren't reachable
    item_only_types = (PermWrapper, PermLookupDict)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Jinja's built-in globals (range, dict, namespace, etc.) are the only functions and classes which may be called
        self.allowed_callables = tuple(self.globals.values())
        self.policies['json.dumps_kwargs'] = {'sort_keys': True, 'default': template_json_default}

    def is_allowed(self, obj):
        return type(obj) in self.allowed_types or isinstance(obj, self.allowed_template_types)

    def is_safe_attribute(self, obj, attr, value):
        return self.is_allowed(obj) and super().is_safe_attribute(obj, attr, value)

    def is_safe_callable(self, obj):
        if not super().is_safe_callable(obj):
            return False
        if any(obj is allowed for allowed in self.allowed_callables):
            return True
        # Unwrap the sandbox's str.format() wrapper, then permit only methods of (or calls to) allowed types
        if isinstance(obj, FunctionType):
            obj = getattr(obj, '__wrapped__', obj)
        return self.is_allowed(getattr(obj, '__self__', obj))

    def getattr(self, obj, attribute):
        if type(obj) in self.item_only_types:
            return super().getitem(obj, attribute)
        if not self.is_allowed(obj):
            return self.unsafe_undefined(obj, attribute)
        return self._explain_undefined(obj, attribute, super().getattr(obj, attribute))

    def getitem(self, obj, argument):
        if not (self.is_allowed(obj) or type(obj) in self.item_only_types):
            return self.unsafe_undefined(obj, argument)
        return self._explain_undefined(obj, argument, super().getitem(obj, argument))

    def _explain_undefined(self, obj, name, value):
        # Explain why a field of an object (or an attribute of a list of objects) is missing, e.g. a legacy name
        if isinstance(value, Undefined) and isinstance(name, str) and (hint := get_missing_field_hint(obj, name)):
            return self.undefined(hint=hint, obj=obj, name=name)
        return value

    def unsafe_undefined(self, obj, attribute):
        # Fail rather than rendering an empty string
        raise SecurityError(f"Access to attribute {attribute!r} of {type(obj).__name__!r} object is not permitted.")


class RestrictedRenderState:
    """
    State shared across a single restricted render: the user on whose behalf it runs, the maximum number of objects
    query() may return (if any), a cache of fetched objects, and the serializers which represent them.
    """
    def __init__(self, user=None, max_results=None):
        self.user = user
        self.max_results = max_results
        self.cache = {}
        self.serializers = {}


#
# Utility functions
#

def _jinja2_filters(filters=None):
    """
    Build the Jinja2 filter table: default < plugin-registered < instance JINJA_FILTERS < filters
    passed for this call, in increasing precedence. Instance-level config wins over
    plugin-registered filters so site admins can override anything. Filters passed for this call
    take precedence over all of them, so that context-specific (e.g. sanitization) filters cannot
    be shadowed. Shared by render_jinja2() and validate_jinja2_syntax() so both see an identical
    filter table.
    """
    return {
        **DEFAULT_JINJA2_FILTERS,
        **registry['plugins'].get('jinja_filters', {}),
        **get_config().JINJA_FILTERS,
        **(filters or {}),
    }


def get_template_rendering_mode(feature):
    """
    Return the TEMPLATE_RENDERING mode configured for the given feature (e.g. 'export_templates').
    """
    if feature not in TEMPLATE_RENDERING_FEATURES:
        raise ValueError(f"Unknown template rendering feature: {feature}")
    if isinstance(settings.TEMPLATE_RENDERING, str):
        return settings.TEMPLATE_RENDERING
    return settings.TEMPLATE_RENDERING.get(feature, TEMPLATE_RENDERING_DEFAULT)


def render_jinja2(template_code, context, environment_params=None, data_file=None, debug=False, filters=None,
                  restricted=None):
    """
    Render a Jinja2 template with the provided context. Return the rendered content.

    If debug is True, the Jinja2 debug extension is enabled to assist with template development.

    The optional `filters` argument is a mapping of additional Jinja2 filters to make available for this render only
    (e.g. context-specific sanitization filters). These take precedence over the default and user-configured filters.

    Pass a RestrictedRenderState as `restricted` to render in the restricted environment, which uses RestrictedUndefined
    unless `environment_params` sets `undefined`. If the state has a user, the query() function is available.
    """
    if restricted is not None and not isinstance(restricted, RestrictedRenderState):
        raise TypeError(f"restricted must be a RestrictedRenderState or None (found {type(restricted).__name__})")
    environment_params = dict(environment_params or {})
    if restricted is not None:
        environment_params.pop('finalize', None)
        environment_params.setdefault('undefined', RestrictedUndefined)

    if debug:
        extensions = list(environment_params.get('extensions', []))
        if 'jinja2.ext.debug' not in extensions:
            extensions.append('jinja2.ext.debug')
        environment_params['extensions'] = extensions

    if 'loader' not in environment_params:
        if data_file:
            loader = DataFileLoader(data_file.source)
            loader.cache_templates({
                data_file.path: template_code
            })
        else:
            loader = BaseLoader()
        environment_params['loader'] = loader

    environment_class = SandboxedEnvironment if restricted is None else RestrictedSandboxedEnvironment
    environment = environment_class(**environment_params)
    environment.filters.update(_jinja2_filters(filters))

    # Provide query() where rendering runs on behalf of a user
    if restricted is not None and restricted.user is not None:
        environment.globals['query'] = query = get_query_function(restricted)
        environment.allowed_callables += (query,)

    if data_file:
        template = environment.get_template(data_file.path)
    else:
        template = environment.from_string(source=template_code)
    return template.render(**context)


def validate_jinja2_syntax(template_code, filters=None):
    """
    Validate that template_code is syntactically well-formed Jinja2 -- including that any filters
    it references are registered -- without rendering it, so no context data is required. Pass the
    same `filters` used at render time (see render_jinja2()) for an identical filter table. Raises
    django.core.exceptions.ValidationError on failure.
    """
    environment = SandboxedEnvironment(loader=BaseLoader())
    environment.filters.update(_jinja2_filters(filters))
    try:
        environment.compile(template_code)
    except TemplateSyntaxError as e:
        raise ValidationError(_("Invalid template: {error}").format(error=e))
