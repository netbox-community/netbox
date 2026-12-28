"""Startup helpers for settings.py. Import-safe: no Django settings access at import time."""

import importlib
import importlib.util
import os
import re
import sys
import threading
import warnings
from types import SimpleNamespace
from typing import NamedTuple
from urllib.parse import urlsplit

from django.core.exceptions import ImproperlyConfigured
from rq.exceptions import TimeoutFormatError
from rq.queue import Queue
from rq.utils import parse_timeout

from netbox.constants import TEMPLATE_RENDERING_FEATURES, TEMPLATE_RENDERING_MODES

__all__ = (
    'InstallPaths',
    'get_configuration_dir',
    'get_ndx_configuration',
    'get_param',
    'load_configuration',
    'load_ldap_config',
    'parse_job_timeout',
    'resolve_install_paths',
    'secret_key_hint',
    'social_auth_old_id_keys',
    'validate_absolute_paths',
    'validate_permissions_policy',
    'validate_template_rendering',
    'validate_webhook_default_timeout',
)

# The module name starts with a digit, so it can't be imported with an import statement. An older
# social-auth-app-django has no backfill migration, which leaves nothing to derive.
try:
    SOCIAL_AUTH_BACKFILL_MIGRATION = importlib.import_module('social_django.migrations.0020_backfill_id_keys')
except ModuleNotFoundError:
    SOCIAL_AUTH_BACKFILL_MIGRATION = None

# social-auth-core 5.2.0 backend flags which switched the uid claim when ID_KEY was not set. Bitbucket's
# USERNAME_AS_ID is left out: 7.x still looks those rows up under its default ID key.
SOCIAL_AUTH_UID_FLAGS = (
    (('google-oauth2', 'google-onetap', 'google-openidconnect'), 'USE_UNIQUE_USER_ID', 'sub'),
    (('qiita',), 'IDENTIFIED_BY_PERMANENT_ID', 'permanent_id'),
)


# NDX configuration parameters mapped to the equivalent settings of the netbox_ndx plugin
NDX_PLUGIN_SETTINGS = {
    'NDX_API_TOKEN': 'api_token',
    'NDX_API_URL': 'api_url',
    'NDX_IMPORT_IMAGES': 'import_images',
    'NDX_SYNC_INTERVAL': 'sync_interval_minutes',
}


class InstallPaths(NamedTuple):
    """Filesystem layout resolved from the install mode (wheel vs. source checkout)."""
    install_mode: str      # 'wheel' or 'checkout'
    base_dir: str          # package data root (BASE_DIR)
    netbox_root: str       # instance root for mutable files (NETBOX_ROOT)
    docs_root: str         # documentation sources on a checkout, the pre-rendered site in a wheel (DOCS_ROOT default)
    static_docs_root: str  # built documentation, source of the STATICFILES 'docs' prefix


def resolve_install_paths(settings_dir, environ):
    """Resolve the install mode and filesystem roots for this NetBox installation.

    A wheel bundles package data (including the pre-rendered documentation site)
    under netbox/_data and keeps mutable instance files under an external instance root
    (NETBOX_ROOT, default /opt/netbox); a source checkout keeps the historical layout,
    where both roots are the project directory. All wheel-vs-checkout branching lives
    here so settings.py stays declarative.
    """
    bundled_data = os.path.join(settings_dir, '_data')
    if os.path.isdir(bundled_data):
        install_mode = 'wheel'
        base_dir = bundled_data
        netbox_root = os.path.abspath(environ.get('NETBOX_ROOT', '/opt/netbox'))
        docs_root = os.path.join(base_dir, 'docs')
        # The wheel bundles the pre-rendered documentation site at _data/docs; it serves as
        # both the DOCS_ROOT default and the STATICFILES 'docs' prefix source.
        static_docs_root = docs_root
    else:
        install_mode = 'checkout'
        base_dir = os.path.dirname(settings_dir)
        netbox_root = base_dir
        docs_root = os.path.join(os.path.dirname(base_dir), 'docs')
        static_docs_root = os.path.join(base_dir, 'project-static', 'docs')
    return InstallPaths(
        install_mode=install_mode,
        base_dir=base_dir,
        netbox_root=netbox_root,
        docs_root=docs_root,
        static_docs_root=static_docs_root,
    )


def secret_key_hint(install_mode, base_dir):
    """Return the command to suggest in the SECRET_KEY-too-short error, based on install mode.

    generate_secret_key.py is not packaged in a wheel, so a wheel install points at the
    `netbox secret-key` console command instead of the (nonexistent) script path.
    """
    if install_mode == 'wheel':
        return 'netbox secret-key'
    return f'python {base_dir}/generate_secret_key.py'


def parse_job_timeout(value):
    """Normalize an RQ job timeout (i.e. RQ_DEFAULT_TIMEOUT) to a number of seconds.

    RQ accepts a timeout as an integer, as a numeric string, or as a duration string such as
    "1h", so its own parser is used to arrive at a value which can be compared against webhook
    timeouts. A negative timeout (-1 by convention) disables RQ's death penalty; that is reported
    as None, meaning that job execution is unbounded. An absent or zero timeout is *not* unbounded:
    RQ falls back to the queue's own default, which is reported in its place.
    """
    try:
        timeout = parse_timeout(value)
    except (TimeoutFormatError, TypeError):
        raise ImproperlyConfigured(
            f"RQ_DEFAULT_TIMEOUT must be a number of seconds or a duration string such as '1h' "
            f"(found {value!r})"
        )
    if timeout is None or timeout == 0:
        # Queue treats a null or zero default timeout as unset and substitutes its class default.
        return Queue.DEFAULT_TIMEOUT
    if timeout < 0:
        return None
    return timeout


def social_auth_old_id_keys(configuration):
    """Return the SOCIAL_AUTH_OLD_ID_KEYS value for social-auth-app-django's id_key backfill migration.

    The migration tags existing associations with each provider's default ID key, but under social-auth-core 5.2.0 a
    configured ID_KEY, or one of a few backend flags when ID_KEY was not set, changed which claim was stored as the
    uid. Each setting is resolved as social-auth-core does: the backend's own setting, else the global one. Configured
    entries take precedence. A configured value which is not a dict is returned untouched, for the migration to reject.
    """
    configured = getattr(configuration, 'SOCIAL_AUTH_OLD_ID_KEYS', {})
    if not isinstance(configured, dict):
        return configured

    def backend_setting(backend, name):
        default = getattr(configuration, f'SOCIAL_AUTH_{name}', None)
        return getattr(configuration, f"SOCIAL_AUTH_{backend.upper().replace('-', '_')}_{name}", default)

    derived = {}
    for backend in getattr(SOCIAL_AUTH_BACKFILL_MIGRATION, 'OLD_ID_KEYS', {}):
        if id_key := backend_setting(backend, 'ID_KEY'):
            derived[backend] = id_key
    for backends, flag, id_key in SOCIAL_AUTH_UID_FLAGS:
        for backend in backends:
            if backend_setting(backend, flag) and not backend_setting(backend, 'ID_KEY'):
                derived[backend] = id_key
    return {**derived, **configured}


def get_ndx_configuration(configuration):
    """Return a namespace of the NDX_* parameters defined by the configuration, for use with get_param().

    While the netbox_ndx plugin (which was integrated into NetBox v4.8) is still listed in PLUGINS, its settings are
    used in place of any parameter which is not defined.
    """
    params = {name: getattr(configuration, name) for name in NDX_PLUGIN_SETTINGS if hasattr(configuration, name)}

    plugins_config = getattr(configuration, 'PLUGINS_CONFIG', None)
    if 'netbox_ndx' not in (getattr(configuration, 'PLUGINS', None) or ()) or not isinstance(plugins_config, dict):
        return SimpleNamespace(**params)
    plugin_config = plugins_config.get('netbox_ndx') or {}

    inherited = {
        name: plugin_config[setting] for name, setting in NDX_PLUGIN_SETTINGS.items()
        if name not in params and plugin_config.get(setting) not in (None, '')
    }
    # The plugin disabled periodic syncs with a separate setting
    if 'NDX_SYNC_INTERVAL' not in params and plugin_config.get('auto_sync_enabled') is False:
        inherited['NDX_SYNC_INTERVAL'] = 0
    if inherited:
        warnings.warn(
            f"Using the settings of the netbox_ndx plugin in PLUGINS_CONFIG for {', '.join(sorted(inherited))}. The "
            f"NDX plugin was integrated into NetBox v4.8: Set these parameters and remove the plugin's configuration."
        )
    return SimpleNamespace(**params, **inherited)


def validate_webhook_default_timeout(timeout, job_timeout):
    """Validate WEBHOOK_DEFAULT_TIMEOUT, including against the background job timeout.

    job_timeout is the normalized RQ_DEFAULT_TIMEOUT (see parse_job_timeout()), or None if job
    execution is unbounded. A webhook timeout which meets or exceeds the job timeout leaves no
    room for the request's own timeout to apply, as the worker will terminate the job first.
    """
    if not isinstance(timeout, int) or not 1 <= timeout <= 3600:
        raise ImproperlyConfigured(
            f"WEBHOOK_DEFAULT_TIMEOUT must be an integer between 1 and 3600 (found {timeout!r})"
        )
    if job_timeout is not None and timeout >= job_timeout:
        raise ImproperlyConfigured(
            f"WEBHOOK_DEFAULT_TIMEOUT ({timeout}) must be less than RQ_DEFAULT_TIMEOUT ({job_timeout} seconds), "
            f"which caps the total runtime of the background job."
        )


def validate_absolute_paths(name, value):
    """Validate that every entry in a list of filesystem paths is an absolute path (a string or path-like object)."""
    for path in value:
        fspath = os.fspath(path) if isinstance(path, (str, os.PathLike)) else None
        if not isinstance(fspath, str):
            raise ImproperlyConfigured(f"{name} must contain only strings or path-like objects (found {path!r})")
        if not os.path.isabs(fspath):
            raise ImproperlyConfigured(f"{name} must contain only absolute paths (found {path!r})")


def validate_template_rendering(name, value):
    """Validate TEMPLATE_RENDERING, which is either a single mode or a dict mapping features to modes."""
    if isinstance(value, str):
        if value not in TEMPLATE_RENDERING_MODES:
            raise ImproperlyConfigured(
                f"{name} contains the unknown mode {value!r} (valid modes: {', '.join(TEMPLATE_RENDERING_MODES)})"
            )
        if unsupported := [f for f, modes in TEMPLATE_RENDERING_FEATURES.items() if value not in modes]:
            raise ImproperlyConfigured(
                f"{name}: the {value!r} mode is not supported by {', '.join(unsupported)}. "
                "Set a mode per feature instead."
            )
        return
    for feature, mode in value.items():
        if feature not in TEMPLATE_RENDERING_FEATURES:
            raise ImproperlyConfigured(
                f"{name} contains the unknown feature {feature!r} "
                f"(valid features: {', '.join(TEMPLATE_RENDERING_FEATURES)})"
            )
        if mode not in TEMPLATE_RENDERING_MODES:
            raise ImproperlyConfigured(
                f"{name} contains the unknown mode {mode!r} (valid modes: {', '.join(TEMPLATE_RENDERING_MODES)})"
            )
        if mode not in TEMPLATE_RENDERING_FEATURES[feature]:
            raise ImproperlyConfigured(f"{name}: {feature} does not support the {mode!r} mode")


_LABEL = r'[A-Za-z0-9_]([A-Za-z0-9_-]*[A-Za-z0-9_])?'
ORIGIN_NETLOC_RE = re.compile(rf'(\*\.)?{_LABEL}(\.{_LABEL})*(:[0-9]+)?|\[[0-9A-Fa-f:.]+\](:[0-9]+)?')


FEATURE_NAME_RE = re.compile(r'[a-z][a-z0-9-]*')


def validate_permissions_policy(name, value):
    """Validate PERMISSIONS_POLICY.

    Feature names are checked for header-safe characters only, not against a list of known features.

    Each value must be a list or tuple whose entries are 'self', '*', or a bare http(s) origin.
    Anything else would be emitted into the header verbatim and silently discarded by browsers.
    """
    for feature, entries in value.items():
        if not isinstance(feature, str) or FEATURE_NAME_RE.fullmatch(feature) is None:
            raise ImproperlyConfigured(
                f"{name} contains the invalid feature name {feature!r}: names start with a lowercase letter, then "
                "lowercase letters, digits and hyphens"
            )
        if not isinstance(entries, (list, tuple)):
            raise ImproperlyConfigured(
                f"{name}[{feature!r}] must be a list or tuple of allowed origins (found {entries!r})"
            )
        for entry in entries:
            if entry in ('self', '*'):
                continue
            if entry in ("'self'", "'none'"):
                raise ImproperlyConfigured(
                    f"{name}[{feature!r}] contains the CSP keyword {entry!r}: use 'self' without the CSP quotes "
                    f"(CSP.SELF is not accepted), or an empty list to deny the feature"
                )
            if not _is_origin(entry):
                raise ImproperlyConfigured(
                    f"{name}[{feature!r}] contains {entry!r}, which is not 'self', '*', or an origin such as "
                    f"'https://scan.example.com'"
                )


def _is_origin(entry):
    """
    Return True if entry is exactly a lowercase http(s) scheme, an ASCII host and an optional valid port.

    The host charset is strict because the entry is written into a structured-field header, where one
    bad character makes the browser drop the whole policy.
    """
    if not isinstance(entry, str):
        return False
    try:
        parts = urlsplit(entry)
        parts.port  # Raises ValueError if the port is not a number from 0 to 65535
    except ValueError:
        return False
    return (
        parts.scheme in ('http', 'https')
        and entry == f'{parts.scheme}://{parts.netloc}'
        and ORIGIN_NETLOC_RE.fullmatch(parts.netloc) is not None
    )


def _import_module(name):
    """Import a configuration module by dotted path.

    Preserve NetBox's historical behavior: a friendly ImproperlyConfigured when the module
    itself is absent, but re-raise the original error when the module exists yet imports
    something else that is missing.
    """
    try:
        return importlib.import_module(name)
    except ModuleNotFoundError as e:
        if e.name == name:
            raise ImproperlyConfigured(
                f"Specified configuration module ({name}) not found. Please define "
                f"netbox/netbox/configuration.py per the documentation, or specify an alternate "
                f"module in the NETBOX_CONFIGURATION environment variable."
            )
        raise


# Serializes cache checks, module execution, and the temporary sys.path change.
# Reentrant because configuration code may load another path-based module.
_import_lock = threading.RLock()


def _import_from_path(module_name, path):
    """Load a configuration module from an explicit file path.

    The module is registered in sys.modules while it executes, and the file's directory is
    placed on sys.path for that duration so the module can import siblings, matching normal
    import semantics closely enough for configuration files. A module already loaded under the
    same name from the same path is reused, while the same name from a different path replaces
    it. A failed load leaves the previous entry in place. Loading is serialized so that a
    concurrent caller cannot observe a module mid-execution.
    """
    path = os.path.abspath(path)
    with _import_lock:
        existing = sys.modules.get(module_name)
        existing_path = getattr(existing, '__file__', None)
        if existing_path and os.path.abspath(existing_path) == path:
            return existing
        module_dir = os.path.dirname(path)
        spec = importlib.util.spec_from_file_location(module_name, path)
        if spec is None or spec.loader is None:
            raise ImproperlyConfigured(f"Unable to load configuration file {path}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        sys.path.insert(0, module_dir)
        try:
            spec.loader.exec_module(module)
        except Exception:
            if sys.modules.get(module_name) is module:
                if existing is None:
                    del sys.modules[module_name]
                else:
                    sys.modules[module_name] = existing
            raise
        finally:
            # Remove only the entry this helper inserted at index 0.
            if sys.path and sys.path[0] == module_dir:
                sys.path.pop(0)
        return module


def get_configuration_dir(module):
    """Return the directory containing a loaded configuration module (None if unknown)."""
    source = getattr(module, '__file__', None)
    return os.path.dirname(os.path.abspath(source)) if source else None


def load_configuration(*, install_mode, install_root, environ):
    """Import and return NetBox's configuration module.

    An explicit NETBOX_CONFIGURATION module always wins. In wheel mode, prefer
    <install_root>/conf/configuration.py, loaded by file path (so a stale source tree at
    <install_root>/netbox cannot shadow it and no generic 'configuration' module is left in
    sys.modules), then
    fall back to the legacy <install_root>/netbox/netbox/configuration.py with a migration
    warning. In checkout mode, keep the historical default module.
    """
    explicit = environ.get('NETBOX_CONFIGURATION')
    if explicit:
        return _import_module(explicit)

    if install_mode == 'wheel':
        conf_dir = os.path.join(install_root, 'conf')
        preferred = os.path.join(conf_dir, 'configuration.py')
        legacy = os.path.join(install_root, 'netbox', 'netbox', 'configuration.py')
        if os.path.isfile(preferred):
            if os.path.isfile(legacy):
                warnings.warn(
                    f"Both {preferred} and the legacy {legacy} exist; using {preferred} and "
                    f"ignoring the legacy file.",
                    RuntimeWarning,
                )
            return _import_from_path('netbox_local_configuration', preferred)
        if os.path.isfile(legacy):
            warnings.warn(
                f"Loaded NetBox configuration from the legacy source-tree path {legacy}. For a "
                f"pip-installed NetBox, move it to {preferred}.",
                RuntimeWarning,
            )
            return _import_from_path('netbox_legacy_configuration', legacy)
        raise ImproperlyConfigured(
            f"No NetBox configuration found. For a pip-installed NetBox, create {preferred}, "
            f"or set NETBOX_CONFIGURATION to an importable module."
        )

    return _import_module('netbox.configuration')


_MISSING = object()


def _warn_legacy_value(name, problem):
    warnings.warn(
        f"Configuration parameter {name} {problem}. This will raise an error in NetBox v5.0.",
        FutureWarning,
        stacklevel=3,
    )


def get_param(configuration, name, default=_MISSING, *, types=None, choices=None, min_value=None,
              max_value=None, min_length=None, allow_none=False, validators=()):
    """
    Retrieve and validate a parameter from the configuration module. Raises ImproperlyConfigured if
    the parameter is required (no default given) and missing, or if its value fails validation.
    Default values are returned as-is (not validated).
    """
    if not hasattr(configuration, name):
        if default is _MISSING:
            raise ImproperlyConfigured(f"Required parameter {name} is missing from configuration.")
        return default
    value = getattr(configuration, name)

    if value is None:
        if allow_none:
            return value
        # TODO: Raise ImproperlyConfigured in v5.0
        if default is not _MISSING:
            _warn_legacy_value(name, "must not be None; using the default value")
            return default
        raise ImproperlyConfigured(f"{name} must not be None.")

    if types is not None:
        types = types if isinstance(types, tuple) else (types,)
        # TODO: Remove these conversions in v5.0
        if bool in types and int not in types and type(value) is int:
            _warn_legacy_value(name, f"must be True or False (found {value!r})")
            value = bool(value)
        elif list in types and isinstance(value, (set, frozenset)) and not isinstance(value, types):
            _warn_legacy_value(name, f"must be a list or tuple (found {type(value).__name__})")
            value = list(value)
        # bool is a subclass of int; reject True/False unless bool is explicitly permitted
        if not isinstance(value, types) or (isinstance(value, bool) and bool not in types):
            expected = ' or '.join(t.__name__ for t in types)
            raise ImproperlyConfigured(f"{name} must be of type {expected} (found {type(value).__name__})")
    if choices is not None and value not in choices:
        raise ImproperlyConfigured(f"{name} must be one of {', '.join(map(repr, choices))} (found {value!r})")
    if min_value is not None and value < min_value:
        raise ImproperlyConfigured(f"{name} must be at least {min_value} (found {value!r})")
    if max_value is not None and value > max_value:
        raise ImproperlyConfigured(f"{name} must not exceed {max_value} (found {value!r})")
    if min_length is not None and len(value) < min_length:
        raise ImproperlyConfigured(f"{name} must be at least {min_length} characters in length")
    for validator in validators:
        validator(name, value)  # Expected to raise ImproperlyConfigured

    return value


def load_ldap_config(config_dir, *, allow_legacy_fallback=False):
    """Load ldap_config.py from the active configuration directory (settings.CONFIGURATION_DIR).

    One rule for every install method: the active ldap_config.py is the one next to the
    active configuration.py. Checkout installs may additionally allow a legacy fallback to
    the historical netbox/netbox/ldap_config.py module, because a custom NETBOX_CONFIGURATION
    can live outside the source tree while LDAP config stayed inside it; the fallback warns
    so those installs can migrate to the sibling rule.
    """
    path = os.path.join(config_dir, 'ldap_config.py') if config_dir else None
    if path and os.path.isfile(path):
        return _import_from_path('netbox.ldap_config', path)
    if allow_legacy_fallback:
        try:
            module = importlib.import_module('netbox.ldap_config')
        except ModuleNotFoundError as e:
            if e.name != 'netbox.ldap_config':
                raise
        else:
            warnings.warn(
                "Loaded LDAP configuration from the legacy netbox/netbox/ldap_config.py module. "
                "Move ldap_config.py into the directory containing the active configuration.py; "
                "this fallback may be removed in a future release.",
                RuntimeWarning,
            )
            return module
    if not config_dir:
        raise ImproperlyConfigured(
            "LDAP configuration file not found: unable to determine the directory containing "
            "configuration.py."
        )
    raise ImproperlyConfigured(
        "LDAP configuration file not found: Check that ldap_config.py has been created "
        "alongside configuration.py. For a pip-installed NetBox, this is "
        "NETBOX_ROOT/conf/ldap_config.py."
    )
