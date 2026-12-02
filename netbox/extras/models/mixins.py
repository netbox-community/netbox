import importlib.abc
import importlib.util
import json
import logging
import os
import sys
import warnings
from collections import defaultdict

from django.apps import apps as django_apps
from django.core.exceptions import ValidationError
from django.core.files.storage import storages
from django.db import models
from django.http import HttpResponse
from django.utils.http import content_disposition_header
from django.utils.inspect import func_accepts_kwargs, func_supports_parameter
from django.utils.module_loading import import_string
from django.utils.translation import gettext_lazy as _
from jinja2 import TemplateError

from core.models import ObjectType
from extras.constants import DEFAULT_MIME_TYPE, JINJA_ENV_PARAMS_ALLOWED, SCRIPT_MODULE_NAME_PREFIX
from extras.utils import filename_from_model, filename_from_object
from netbox.constants import TEMPLATE_RENDERING_RESTRICTED
from netbox.plugins import PluginConfig
from utilities.jinja2 import RestrictedRenderState, get_template_rendering_mode, render_jinja2
from utilities.template_objects import TemplateDataJSONEncoder

__all__ = (
    'PythonModuleMixin',
    'RenderTemplateMixin',
    'RestrictedRenderingMixin',
)

logger = logging.getLogger(__name__)

# (model name, pk) of templates that have already emitted the stored 'finalize' deprecation warning (#23498)
_stored_finalize_warned = set()

# (plugin name, context key) of plugin Jinja context values already reported as omitted from restricted rendering
_plugin_context_warned = set()


def _call_with_supported_kwargs(method, **kwargs):
    """
    Call a method with only the keyword arguments it accepts, so that an override written before an argument was added
    (e.g. a plugin's get_context() without user) keeps working.
    """
    if not func_accepts_kwargs(method):
        kwargs = {name: value for name, value in kwargs.items() if func_supports_parameter(method, name)}
    return method(**kwargs)


class CustomStoragesLoader(importlib.abc.Loader):
    """
    Custom loader for exec_module to use django-storages instead of the file system.
    """
    def __init__(self, filename):
        self.filename = filename

    def create_module(self, spec):
        return None  # Use default module creation

    def exec_module(self, module):
        with storages["scripts"].open(self.filename, 'rb') as f:
            code = f.read()
        exec(compile(code, module.__file__, 'exec'), module.__dict__)


class PythonModuleMixin:

    def get_jobs(self, name):
        """
        Returns a list of Jobs associated with this specific script or report module
        :param name: The class name of the script or report
        :return: List of Jobs associated with this
        """
        return self.jobs.filter(
            name=name
        )

    @property
    def path(self):
        return os.path.splitext(self.file_path)[0]

    @property
    def python_name(self):
        path, filename = os.path.split(self.full_path)
        name = os.path.splitext(filename)[0]
        if name == '__init__':
            # File is a package
            return os.path.basename(path)
        return name

    def get_module(self):
        """
        Load the module using importlib, but use a custom loader to use django-storages
        instead of the file system.
        """
        # Load the module under a namespaced name rather than its bare name. Using the bare name
        # (e.g. "circuits") would replace the like-named core app package in sys.modules, breaking
        # app and migration graph resolution.
        module_name = f'{SCRIPT_MODULE_NAME_PREFIX}{self.python_name}'
        spec = importlib.util.spec_from_file_location(module_name, self.name)
        if spec is None:
            raise ModuleNotFoundError(f"Could not find module: {self.python_name}")
        spec.origin = self.full_path
        loader = CustomStoragesLoader(self.name)
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        loader.exec_module(module)

        return module


class TemplateRenderingModeMixin:
    """
    Determines whether an object's templates render in restricted mode.
    """
    # The TEMPLATE_RENDERING feature which governs this model's rendering (set by subclasses)
    template_rendering_feature = None

    def uses_restricted_rendering(self):
        """
        Return True if this object renders in restricted mode: either it's opted in (see RestrictedRenderingMixin), or
        TEMPLATE_RENDERING selects restricted mode for its feature.
        """
        # Test for the mixin, since a model may have an unrelated attribute named "restricted"
        return (isinstance(self, RestrictedRenderingMixin) and self.restricted) or (
            self.template_rendering_feature is not None and
            get_template_rendering_mode(self.template_rendering_feature) == TEMPLATE_RENDERING_RESTRICTED
        )


class RestrictedRenderingMixin(TemplateRenderingModeMixin, models.Model):
    """
    Enables opting an object into restricted template rendering where TEMPLATE_RENDERING selects legacy mode.
    """
    restricted = models.BooleanField(
        verbose_name=_('restricted rendering'),
        default=False,
        help_text=_('Render in restricted mode, even where legacy mode is configured')
    )

    class Meta:
        abstract = True


class RenderTemplateMixin(TemplateRenderingModeMixin, models.Model):
    """
    Enables support for rendering templates.
    """
    template_code = models.TextField(
        verbose_name=_('template code'),
        help_text=_('Jinja template code.')
    )
    environment_params = models.JSONField(
        verbose_name=_('environment parameters'),
        blank=True,
        null=True,
        default=dict,
        help_text=_(
            'Any <a href="{url}">additional parameters</a> to pass when constructing the Jinja environment'
        ).format(url='https://jinja.palletsprojects.com/en/stable/api/#jinja2.Environment')
    )
    mime_type = models.CharField(
        max_length=50,
        blank=True,
        verbose_name=_('MIME type'),
        help_text=_('Defaults to <code>{default}</code>').format(default=DEFAULT_MIME_TYPE),
    )
    file_name = models.CharField(
        max_length=200,
        blank=True,
        help_text=_('Filename to give to the rendered export file')
    )
    file_extension = models.CharField(
        verbose_name=_('file extension'),
        max_length=15,
        blank=True,
        help_text=_('Extension to append to the rendered filename')
    )
    as_attachment = models.BooleanField(
        verbose_name=_('as attachment'),
        default=True,
        help_text=_("Download file as attachment")
    )

    class Meta:
        abstract = True

    def get_context(self, context=None, queryset=None, user=None):
        _context = defaultdict(dict)

        # Populate all public models for reference within the template
        # TODO: Remove in NetBox v5.0 for export templates only (config templates keep them)
        for object_type in ObjectType.objects.public():
            if model := object_type.model_class():
                _context[object_type.app_label][model.__name__] = model

        # Allow plugins to inject additional context (e.g. friendly-named namespaces)
        for app_config in django_apps.get_app_configs():
            if isinstance(app_config, PluginConfig):
                try:
                    _context.update(app_config.get_jinja_context())
                except Exception:
                    logger.exception("Plugin %r raised an exception in get_jinja_context()", app_config.name)

        if context is not None:
            _context.update(context)

        return _context

    def get_restricted_context(self, state, context=None, queryset=None):
        """
        Return the context for rendering in restricted mode: each plugin context value which can be serialized to
        JSON, and the given context. Model classes aren't included.
        """
        _context = {}
        for app_config in django_apps.get_app_configs():
            if isinstance(app_config, PluginConfig):
                try:
                    plugin_context = dict(app_config.get_jinja_context())
                except Exception:
                    logger.exception("Plugin %r raised an exception in get_jinja_context()", app_config.name)
                    continue
                omitted = []
                for key, value in plugin_context.items():
                    try:
                        _context[key] = json.loads(json.dumps(value, cls=TemplateDataJSONEncoder))
                    except Exception:
                        # Besides TypeError, a value can raise anything from its own methods (e.g. a RecursionError)
                        if (app_config.name, key) not in _plugin_context_warned:
                            _plugin_context_warned.add((app_config.name, key))
                            omitted.append(key)
                if omitted:
                    logger.warning(
                        "Omitting Jinja context from plugin %r which can't be serialized: %s",
                        app_config.name, ', '.join(omitted)
                    )

        if context is not None:
            _context.update(context)

        return _context

    def clean(self):
        super().clean()

        params = self.environment_params or {}
        for key, value in params.items():
            # finalize is deprecated: block new use but preserve existing stored values
            if key == 'finalize':
                raise ValidationError({
                    'environment_params': _(
                        'The "{key}" parameter is deprecated and may not be set on new or modified templates.'
                    ).format(key=key)
                })
            if key not in JINJA_ENV_PARAMS_ALLOWED:
                raise ValidationError({
                    'environment_params': _(
                        '"{key}" is not a permitted Jinja2 environment parameter.'
                    ).format(key=key)
                })
            allowed = JINJA_ENV_PARAMS_ALLOWED[key]
            if type(allowed) is dict:
                if value not in allowed:
                    raise ValidationError({
                        'environment_params': _(
                            'Invalid value "{value}" for parameter "{key}". '
                            'Allowed values are: {allowed}'
                        ).format(
                            value=value,
                            key=key,
                            allowed=', '.join(sorted(allowed.keys()))
                        )
                    })

    @staticmethod
    def _filter_environment_params(params):
        """
        Return a copy of params with only permitted keys. Keys not in the allowlist are
        stripped, except 'finalize', which is deprecated and stored-only.
        """
        return {
            key: value for key, value in params.items()
            if key in JINJA_ENV_PARAMS_ALLOWED or key == 'finalize'
        }

    @staticmethod
    def _resolve_mapped_params(params):
        """
        Resolve allowlisted params that have a value mapping (e.g. undefined class names)
        to their Python objects via direct dict lookup. Returns a new dict with resolved values;
        unresolved params are passed through unchanged.
        """
        resolved = {}
        for name, value in params.items():
            allowed = JINJA_ENV_PARAMS_ALLOWED.get(name)
            if type(allowed) is dict and value in allowed:
                resolved[name] = allowed[value]
            else:
                resolved[name] = value
        return resolved

    @staticmethod
    def _resolve_finalize(params):
        """
        Resolve the deprecated 'finalize' parameter via import_string(). Call
        _restrict_finalize_to_stored() first. clean() blocks new use.
        """
        if 'finalize' in params and type(params['finalize']) is str:
            return {**params, 'finalize': import_string(params['finalize'])}
        return params

    def _restrict_finalize_to_stored(self, params):
        """
        Return a copy of params with 'finalize' replaced by the value stored on this template's
        database record, or removed if the template has no stored value. Raises TemplateError if
        this saved template's row is gone or its stored code differs from this instance's. Runs
        one query when params contain 'finalize', and none otherwise.
        """
        if 'finalize' not in params:
            return params
        stored_finalize = None
        if self.pk is not None:
            stored = type(self)._base_manager.using(self._state.db).filter(pk=self.pk).values_list(
                'environment_params', 'template_code'
            ).first()
            # Fail instead of rendering code the stored row no longer backs, which gives different output (#23375).
            if stored is None or stored[1] != self.template_code:
                raise TemplateError(
                    _('The template differs from the saved template. Reload the template and try again.')
                )
            stored_finalize = (stored[0] or {}).get('finalize')
        if stored_finalize is None:
            logger.warning(
                'Ignoring the deprecated "finalize" environment parameter on %s (pk=%s): '
                'it is not stored on the template.',
                type(self).__name__, self.pk,
            )
            return {key: value for key, value in params.items() if key != 'finalize'}
        # Track warned templates here: the warnings registry resets whenever any code changes the warning filters.
        warned_key = (type(self).__name__, self.pk)
        if warned_key not in _stored_finalize_warned:
            _stored_finalize_warned.add(warned_key)
            warnings.warn(
                f'The "finalize" environment parameter stored on {type(self).__name__} (pk={self.pk}) is deprecated '
                'and will be removed in NetBox v5.0. Move its logic into the template code.',
                FutureWarning,
            )
        return {**params, 'finalize': stored_finalize}

    def get_environment_params(self, restricted=False):
        """
        Pre-processing of any defined Jinja environment parameters. A stored finalize is ignored in restricted mode.
        """
        # Shallow-copy so resolved values don't replace the strings on the model field.
        params = dict(self.environment_params or {})
        params = self._filter_environment_params(params)
        params = self._resolve_mapped_params(params)
        if restricted:
            params.pop('finalize', None)
            return params
        params = self._restrict_finalize_to_stored(params)
        params = self._resolve_finalize(params)
        return params

    def prepare_render(self, context=None, queryset=None, user=None):
        """
        Return the context the template renders with, and the RestrictedRenderState for the render (None in legacy
        mode). In restricted mode, rendering runs on behalf of the given user.
        """
        if not self.uses_restricted_rendering():
            context = _call_with_supported_kwargs(self.get_context, context=context, queryset=queryset, user=user)
            return context, None
        state = RestrictedRenderState(user)
        return self.get_restricted_context(state, context=context, queryset=queryset), state

    def render(self, context=None, queryset=None, user=None):
        """
        Render the template with the provided context. The context is passed to the Jinja2 environment as a dictionary.
        In restricted mode, rendering runs on behalf of the given user.
        """
        return self.render_prepared(*self.prepare_render(context=context, queryset=queryset, user=user))

    def render_prepared(self, context, state=None):
        """
        Render the template with a context and render state returned by prepare_render().
        """
        env_params = _call_with_supported_kwargs(self.get_environment_params, restricted=state is not None)
        debug = getattr(self, 'debug', False)
        output = render_jinja2(
            self.template_code,
            context,
            env_params,
            getattr(self, 'data_file', None),
            debug=debug,
            restricted=state,
        )

        # Replace CRLF-style line terminators
        output = output.replace('\r\n', '\n')

        return output

    def render_to_response(self, context=None, queryset=None, user=None):
        output = _call_with_supported_kwargs(self.render, context=context, queryset=queryset, user=user)
        mime_type = self.mime_type or DEFAULT_MIME_TYPE

        # Build the response
        response = HttpResponse(output, content_type=mime_type)

        # Keep any script in output shown inline (e.g. HTML) from running, as for image attachments
        if not self.as_attachment and self.uses_restricted_rendering():
            response['Content-Security-Policy'] = "sandbox; default-src 'none'"

        if self.as_attachment:
            extension = f'.{self.file_extension}' if self.file_extension else ''
            if self.file_name:
                filename = self.file_name
            elif queryset is not None:
                filename = filename_from_model(queryset.model)
            elif context:
                filename = filename_from_object(context)
            else:
                filename = "output"
            filename = f'{filename}{extension}'
            response['Content-Disposition'] = content_disposition_header(as_attachment=True, filename=filename)

        return response
