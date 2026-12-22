import hashlib
import importlib
import importlib.util
import os
import platform
import sys
import warnings
from functools import partial

import storages.utils  # type: ignore
from django.contrib.messages import constants as messages
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.core.validators import URLValidator
from django.utils.module_loading import import_string
from django.utils.translation import gettext_lazy as _

from core.exceptions import IncompatiblePluginError
from netbox.config import PARAMS as CONFIG_PARAMS
from netbox.constants import RQ_QUEUE_DEFAULT, RQ_QUEUE_HIGH, RQ_QUEUE_LOW, TEMPLATE_RENDERING_DEFAULT
from netbox.plugins import PluginConfig
from netbox.registry import registry
from netbox.settings_utils import (
    get_configuration_dir,
    get_param,
    load_configuration,
    parse_job_timeout,
    resolve_install_paths,
    secret_key_hint,
    social_auth_old_id_keys,
    validate_absolute_paths,
    validate_permissions_policy,
    validate_template_rendering,
    validate_webhook_default_timeout,
)
from utilities.release import load_release_data
from utilities.security import validate_peppers
from utilities.string import trailing_slash

#
# Environment setup
#

RELEASE = load_release_data()
VERSION = RELEASE.full_version  # Retained for backward compatibility
# Settings package directory (settings.py lives here in both checkout & wheel).
_SETTINGS_DIR = os.path.dirname(os.path.abspath(__file__))

# All wheel-vs-checkout path branching is centralized in resolve_install_paths(): a wheel
# bundles package data under netbox/_data and keeps mutable instance files under an external
# instance root (NETBOX_ROOT, default /opt/netbox); a checkout keeps both roots as the project
# directory, so archive/git behavior is unchanged.
_PATHS = resolve_install_paths(_SETTINGS_DIR, os.environ)
NETBOX_INSTALL_MODE = _PATHS.install_mode
BASE_DIR = _PATHS.base_dir
# Instance root for wheel installs (holds conf/, media/, reports/, scripts/, static/, units).
NETBOX_ROOT = _PATHS.netbox_root

# Validate the Python version
if sys.version_info < (3, 12):  # noqa: UP036
    raise RuntimeError(
        f"NetBox requires Python 3.12 or later. (Currently installed: Python {platform.python_version()})"
    )
# TODO: Remove in NetBox v5.0
if sys.version_info < (3, 14):
    warnings.warn(
        f"Support for Python 3.12 and 3.13 is deprecated and will be removed in NetBox v5.0. Please upgrade to "
        f"Python 3.14 or later before upgrading to NetBox v5.0. (Currently installed: Python "
        f"{platform.python_version()})",
        FutureWarning,
    )

#
# Configuration import
#

# Import the configuration module (wheel mode prefers NETBOX_ROOT/conf/configuration.py).
configuration = load_configuration(
    install_mode=NETBOX_INSTALL_MODE,
    install_root=NETBOX_ROOT,
    environ=os.environ,
)

# The directory holding the active configuration.py; ldap_config.py lives beside it.
CONFIGURATION_DIR = get_configuration_dir(configuration)

# Check for missing/conflicting database configuration parameters
if not hasattr(configuration, 'DATABASE') and not hasattr(configuration, 'DATABASES'):
    raise ImproperlyConfigured("The database configuration must be defined using DATABASE or DATABASES.")
elif hasattr(configuration, 'DATABASE') and hasattr(configuration, 'DATABASES'):
    raise ImproperlyConfigured("DATABASE and DATABASES may not be set together. The use of DATABASES is encouraged.")

# Set static config parameters
param = partial(get_param, configuration)
ADMINS = param('ADMINS', [], types=(list, tuple))
ALLOWED_DATA_BACKENDS = param('ALLOWED_DATA_BACKENDS', None, types=(list, tuple), allow_none=True)
ALLOWED_HOSTS = param('ALLOWED_HOSTS', types=(list, tuple))  # Required
API_TOKEN_PEPPERS = param('API_TOKEN_PEPPERS', {}, types=dict)
AUTH_PASSWORD_VALIDATORS = param('AUTH_PASSWORD_VALIDATORS', [
    {
        "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
        "OPTIONS": {
            "min_length": 12,
        },
    },
    {
        "NAME": "utilities.password_validation.AlphanumericPasswordValidator",
    },
], types=(list, tuple))
BASE_PATH = trailing_slash(param('BASE_PATH', '', types=str, allow_none=True))
BULK_UPDATE_CHUNK_SIZE = param('BULK_UPDATE_CHUNK_SIZE', 5000, types=int, min_value=1, allow_none=True)
CHANGELOG_SKIP_EMPTY_CHANGES = param('CHANGELOG_SKIP_EMPTY_CHANGES', True, types=bool)
CENSUS_REPORTING_ENABLED = param('CENSUS_REPORTING_ENABLED', True, types=bool)
CORS_ORIGIN_ALLOW_ALL = param('CORS_ORIGIN_ALLOW_ALL', False, types=bool)
CORS_ORIGIN_REGEX_WHITELIST = param('CORS_ORIGIN_REGEX_WHITELIST', [], types=(list, tuple))
CORS_ORIGIN_WHITELIST = param('CORS_ORIGIN_WHITELIST', [], types=(list, tuple))
CSRF_COOKIE_NAME = param('CSRF_COOKIE_NAME', 'csrftoken', types=str)
CSRF_COOKIE_PATH = f'/{BASE_PATH.rstrip("/")}'
CSRF_COOKIE_HTTPONLY = True
CSRF_COOKIE_SECURE = param('CSRF_COOKIE_SECURE', False, types=bool)
CSRF_TRUSTED_ORIGINS = param('CSRF_TRUSTED_ORIGINS', [], types=(list, tuple))
DATA_SOURCE_FOLLOW_SYMLINKS = param('DATA_SOURCE_FOLLOW_SYMLINKS', True, types=bool)
DATA_SOURCE_LOCAL_PATHS = param(
    'DATA_SOURCE_LOCAL_PATHS', None, types=(list, tuple), allow_none=True, validators=[validate_absolute_paths]
)
if DATA_SOURCE_LOCAL_PATHS is not None:
    DATA_SOURCE_LOCAL_PATHS = [os.fspath(path) for path in DATA_SOURCE_LOCAL_PATHS]
DATA_UPLOAD_MAX_MEMORY_SIZE = param('DATA_UPLOAD_MAX_MEMORY_SIZE', 2621440, types=int, allow_none=True)
DATABASE = param('DATABASE', None, types=dict, allow_none=True)  # Legacy DB definition
DATABASE_ROUTERS = param('DATABASE_ROUTERS', [], types=(list, tuple))
DATABASES = param('DATABASES', {'default': DATABASE}, types=dict)
DEBUG = param('DEBUG', False, types=bool)
DEFAULT_DASHBOARD = param('DEFAULT_DASHBOARD', None, types=(list, tuple), allow_none=True)
DEFAULT_PERMISSIONS = param('DEFAULT_PERMISSIONS', {
    # Permit users to manage their own bookmarks
    'extras.view_bookmark': ({'user': '$user'},),
    'extras.add_bookmark': ({'user': '$user'},),
    'extras.change_bookmark': ({'user': '$user'},),
    'extras.delete_bookmark': ({'user': '$user'},),
    # Permit users to manage their own notifications
    'extras.view_notification': ({'user': '$user'},),
    'extras.add_notification': ({'user': '$user'},),
    'extras.change_notification': ({'user': '$user'},),
    'extras.delete_notification': ({'user': '$user'},),
    # Permit users to manage their own subscriptions
    'extras.view_subscription': ({'user': '$user'},),
    'extras.add_subscription': ({'user': '$user'},),
    'extras.change_subscription': ({'user': '$user'},),
    'extras.delete_subscription': ({'user': '$user'},),
    # Permit users to manage their own API tokens
    'users.view_token': ({'user': '$user'},),
    'users.add_token': ({'user': '$user'},),
    'users.change_token': ({'user': '$user'},),
    'users.delete_token': ({'user': '$user'},),
}, types=dict)
DEVELOPER = param('DEVELOPER', False, types=bool)
DOCS_ROOT = param('DOCS_ROOT', _PATHS.docs_root, types=(str, os.PathLike), allow_none=True)
EMAIL = param('EMAIL', {}, types=dict)
STREAMING_EXPORTS = param('STREAMING_EXPORTS', False, types=bool)
EVENTS_PIPELINE = param('EVENTS_PIPELINE', [
    'extras.events.process_event_queue',
], types=(list, tuple))
EXEMPT_VIEW_PERMISSIONS = param('EXEMPT_VIEW_PERMISSIONS', [], types=(list, tuple))
FIELD_CHOICES = param('FIELD_CHOICES', {}, types=dict)
FILE_UPLOAD_MAX_MEMORY_SIZE = param('FILE_UPLOAD_MAX_MEMORY_SIZE', 2621440, types=int)
GRAPHQL_DEFAULT_VERSION = param('GRAPHQL_DEFAULT_VERSION', 1, types=int)
GRAPHQL_MAX_ALIASES = param('GRAPHQL_MAX_ALIASES', 10, types=int, min_value=0)
GRAPHQL_MAX_QUERY_DEPTH = param('GRAPHQL_MAX_QUERY_DEPTH', None, types=int, min_value=0, allow_none=True)
HOSTNAME = param('HOSTNAME', platform.node(), types=str)
HTTP_CLIENT_IP_HEADERS = param('HTTP_CLIENT_IP_HEADERS', (
    'HTTP_X_REAL_IP',
    'HTTP_X_FORWARDED_FOR',
    'REMOTE_ADDR',
), types=(list, tuple))
HTTP_PROXIES = param('HTTP_PROXIES', {}, types=dict, allow_none=True)
INTERNAL_IPS = param('INTERNAL_IPS', ('127.0.0.1', '::1'), types=(list, tuple))
ISOLATED_DEPLOYMENT = param('ISOLATED_DEPLOYMENT', False, types=bool)
JINJA_ENVIRONMENT_PARAMS = param('JINJA_ENVIRONMENT_PARAMS', [], types=(list, tuple))
JINJA_FILTERS = param('JINJA_FILTERS', param('JINJA2_FILTERS', {}, types=dict), types=dict)
LANGUAGE_CODE = param('DEFAULT_LANGUAGE', 'en-us', types=str)
LANGUAGE_COOKIE_PATH = CSRF_COOKIE_PATH
LOGGING = param('LOGGING', {}, types=dict)
LOGIN_PERSISTENCE = param('LOGIN_PERSISTENCE', False, types=bool)
LOGIN_REQUIRED = param('LOGIN_REQUIRED', True, types=bool)
LOGIN_TIMEOUT = param('LOGIN_TIMEOUT', None, types=int, min_value=1, allow_none=True)
LOGIN_FORM_HIDDEN = param('LOGIN_FORM_HIDDEN', False, types=bool)
LOGOUT_REDIRECT_URL = param('LOGOUT_REDIRECT_URL', 'home', types=str)
MEDIA_ROOT = param('MEDIA_ROOT', os.path.join(NETBOX_ROOT, 'media'), types=str).rstrip('/')
METRICS_ENABLED = param('METRICS_ENABLED', False, types=bool)
NDX_API_TOKEN = param('NDX_API_TOKEN', None, types=str, allow_none=True)
NDX_API_URL = param('NDX_API_URL', 'https://netboxlabs.com/ndx/api/v1', types=str)
NDX_IMPORT_IMAGES = param('NDX_IMPORT_IMAGES', True, types=bool)
NDX_SYNC_INTERVAL = param('NDX_SYNC_INTERVAL', 1440, types=int, min_value=0)
PERMISSIONS_POLICY = param('PERMISSIONS_POLICY', {
    'camera': [],
    'microphone': [],
    'geolocation': [],
    'payment': [],
    'usb': [],
    'hid': [],
    'serial': [],
    'bluetooth': [],
}, types=dict, validators=[validate_permissions_policy])
PLUGINS = param('PLUGINS', [], types=(list, tuple))
PLUGINS_CONFIG = param('PLUGINS_CONFIG', {}, types=dict)
PLUGINS_CATALOG_CONFIG = param('PLUGINS_CATALOG_CONFIG', {}, types=dict)
PROXY_ROUTERS = param('PROXY_ROUTERS', ['utilities.proxy.DefaultProxyRouter'], types=(list, tuple))
QUEUE_MAPPINGS = param('QUEUE_MAPPINGS', {}, types=dict)
REDIS = param('REDIS', types=dict)  # Required
RELEASE_CHECK_URL = param('RELEASE_CHECK_URL', None, types=str, allow_none=True)
REMOTE_AUTH_AUTO_CREATE_GROUPS = param('REMOTE_AUTH_AUTO_CREATE_GROUPS', False, types=bool)
REMOTE_AUTH_AUTO_CREATE_USER = param('REMOTE_AUTH_AUTO_CREATE_USER', False, types=bool)
REMOTE_AUTH_BACKEND = param('REMOTE_AUTH_BACKEND', 'netbox.authentication.RemoteUserBackend', types=(str, list, tuple))
REMOTE_AUTH_DEFAULT_GROUPS = param('REMOTE_AUTH_DEFAULT_GROUPS', [], types=(list, tuple))
REMOTE_AUTH_DEFAULT_PERMISSIONS = param('REMOTE_AUTH_DEFAULT_PERMISSIONS', {}, types=dict)
REMOTE_AUTH_ENABLED = param('REMOTE_AUTH_ENABLED', False, types=bool)
REMOTE_AUTH_GROUP_HEADER = param('REMOTE_AUTH_GROUP_HEADER', 'HTTP_REMOTE_USER_GROUP', types=str)
REMOTE_AUTH_GROUP_SEPARATOR = param('REMOTE_AUTH_GROUP_SEPARATOR', '|', types=str)
REMOTE_AUTH_GROUP_SYNC_ENABLED = param('REMOTE_AUTH_GROUP_SYNC_ENABLED', False, types=bool)
REMOTE_AUTH_HEADER = param('REMOTE_AUTH_HEADER', 'HTTP_REMOTE_USER', types=str)
REMOTE_AUTH_SUPERUSER_GROUPS = param('REMOTE_AUTH_SUPERUSER_GROUPS', [], types=(list, tuple))
REMOTE_AUTH_SUPERUSERS = param('REMOTE_AUTH_SUPERUSERS', [], types=(list, tuple))
REMOTE_AUTH_USER_EMAIL = param('REMOTE_AUTH_USER_EMAIL', 'HTTP_REMOTE_USER_EMAIL', types=str)
REMOTE_AUTH_USER_FIRST_NAME = param('REMOTE_AUTH_USER_FIRST_NAME', 'HTTP_REMOTE_USER_FIRST_NAME', types=str)
REMOTE_AUTH_USER_LAST_NAME = param('REMOTE_AUTH_USER_LAST_NAME', 'HTTP_REMOTE_USER_LAST_NAME', types=str)
# Required by extras/migrations/0109_script_models.py
REPORTS_ROOT = param('REPORTS_ROOT', os.path.join(NETBOX_ROOT, 'reports'), types=str).rstrip('/')
RQ = param('RQ', {}, types=dict)
if 'WORKER_CLASS' in RQ and RQ['WORKER_CLASS'] != 'utilities.rqworker.NetBoxRQWorker':
    warnings.warn(
        f"RQ['WORKER_CLASS'] is set to {RQ['WORKER_CLASS']!r}; NetBoxRQWorker's self-healing heartbeat "
        f"logic will not be applied. Workers may not automatically recover from a Redis outage."
    )
else:
    RQ.setdefault('WORKER_CLASS', 'utilities.rqworker.NetBoxRQWorker')
RQ_DEFAULT_TIMEOUT = param('RQ_DEFAULT_TIMEOUT', 300, allow_none=True)  # Validated by parse_job_timeout()
RQ_RETRY_INTERVAL = param('RQ_RETRY_INTERVAL', 60, types=(int, list, tuple))
RQ_RETRY_MAX = param('RQ_RETRY_MAX', 0, types=int, min_value=0)
SCRIPTS_ENABLED = param('SCRIPTS_ENABLED', True, types=bool)
SCRIPTS_ROOT = param('SCRIPTS_ROOT', os.path.join(NETBOX_ROOT, 'scripts'), types=str).rstrip('/')
SEARCH_BACKEND = param('SEARCH_BACKEND', 'netbox.search.backends.CachedValueSearchBackend', types=str)
SECRET_KEY = param('SECRET_KEY', types=str)  # Required
SECURE_CSP = param('SECURE_CSP', {}, types=dict)
SECURE_CSP_REPORT_ONLY = param('SECURE_CSP_REPORT_ONLY', {}, types=dict)
SECURE_HSTS_INCLUDE_SUBDOMAINS = param('SECURE_HSTS_INCLUDE_SUBDOMAINS', False, types=bool)
SECURE_HSTS_PRELOAD = param('SECURE_HSTS_PRELOAD', False, types=bool)
SECURE_HSTS_SECONDS = param('SECURE_HSTS_SECONDS', 0, types=int, min_value=0)
SECURE_SSL_REDIRECT = param('SECURE_SSL_REDIRECT', False, types=bool)
SENTRY_CONFIG = param('SENTRY_CONFIG', {}, types=dict)
SENTRY_ENABLED = param('SENTRY_ENABLED', False, types=bool)
SENTRY_TAGS = param('SENTRY_TAGS', {}, types=dict)
SESSION_COOKIE_NAME = param('SESSION_COOKIE_NAME', 'sessionid', types=str)
SESSION_COOKIE_PATH = CSRF_COOKIE_PATH
SESSION_COOKIE_SECURE = param('SESSION_COOKIE_SECURE', False, types=bool)
SESSION_FILE_PATH = param('SESSION_FILE_PATH', None, types=(str, os.PathLike), allow_none=True)
STORAGE_BACKEND = param('STORAGE_BACKEND', None, types=str, allow_none=True)
STORAGE_CONFIG = param('STORAGE_CONFIG', None, types=dict, allow_none=True)
STORAGES = param('STORAGES', {}, types=dict)
TEMPLATE_RENDERING = param(
    'TEMPLATE_RENDERING', TEMPLATE_RENDERING_DEFAULT, types=(str, dict), validators=[validate_template_rendering]
)
TIME_ZONE = param('TIME_ZONE', 'UTC', types=str)
TRANSLATION_ENABLED = param('TRANSLATION_ENABLED', True, types=bool)
WEBHOOK_DEFAULT_TIMEOUT = param('WEBHOOK_DEFAULT_TIMEOUT', 60)
validate_webhook_default_timeout(WEBHOOK_DEFAULT_TIMEOUT, parse_job_timeout(RQ_DEFAULT_TIMEOUT))
DISK_BASE_UNIT = param('DISK_BASE_UNIT', 1000, choices=(1000, 1024))
RAM_BASE_UNIT = param('RAM_BASE_UNIT', 1000, choices=(1000, 1024))

# Load any dynamic configuration parameters which have been hard-coded in the configuration file
for config_param in CONFIG_PARAMS:
    if hasattr(configuration, config_param.name):
        globals()[config_param.name] = getattr(configuration, config_param.name)

# Enforce minimum length for SECRET_KEY
if len(SECRET_KEY) < 50:
    raise ImproperlyConfigured(
        f"SECRET_KEY must be at least 50 characters in length. To generate a suitable key, run the following command:\n"
        f"  {secret_key_hint(NETBOX_INSTALL_MODE, BASE_DIR)}"
    )

# Validate API token peppers
if API_TOKEN_PEPPERS:
    validate_peppers(API_TOKEN_PEPPERS)
else:
    warnings.warn("API_TOKEN_PEPPERS is not defined. v2 API tokens cannot be used.")

# Validate update repo URL and timeout
if RELEASE_CHECK_URL:
    try:
        URLValidator()(RELEASE_CHECK_URL)
    except ValidationError:
        raise ImproperlyConfigured(
            "RELEASE_CHECK_URL must be a valid URL. Example: https://api.github.com/repos/netbox-community/netbox"
        )

# Validate NDX API URL
try:
    URLValidator()(NDX_API_URL)
except ValidationError:
    raise ImproperlyConfigured("NDX_API_URL must be a valid URL. Example: https://netboxlabs.com/ndx/api/v1")

# Fall back to the API token configured for the NDX plugin, which was integrated into NetBox v4.8
if not NDX_API_TOKEN and (_ndx_plugin_token := (PLUGINS_CONFIG.get('netbox_ndx') or {}).get('api_token')):
    NDX_API_TOKEN = _ndx_plugin_token
    warnings.warn(
        "NDX_API_TOKEN is not set; using the API token configured for the netbox_ndx plugin in PLUGINS_CONFIG. The "
        "NDX plugin was integrated into NetBox v4.8: Set NDX_API_TOKEN and remove the plugin's configuration."
    )

# Validate configured proxy routers
for path in PROXY_ROUTERS:
    if type(path) is str:
        try:
            import_string(path)
        except ImportError:
            raise ImproperlyConfigured(f"Invalid path in PROXY_ROUTERS: {path}")

# Warn on the presence of deprecated configuration parameters
if not LOGIN_REQUIRED:
    warnings.warn(
        "LOGIN_REQUIRED is deprecated and will be removed in NetBox v5.0. Unauthenticated access to the application "
        "will no longer be supported. Please plan to require authentication for all users before upgrading.",
        FutureWarning,
    )
elif hasattr(configuration, 'LOGIN_REQUIRED'):
    warnings.warn(
        "LOGIN_REQUIRED is deprecated and will be removed in NetBox v5.0. This parameter can be removed from your "
        "configuration file.",
        FutureWarning,
    )
if hasattr(configuration, 'JINJA2_FILTERS'):
    warnings.warn(
        "JINJA2_FILTERS has been renamed to JINJA_FILTERS and the old name will be removed in NetBox v5.0. Please "
        "update your configuration file to use JINJA_FILTERS instead.",
        DeprecationWarning,
    )


#
# Database
#

# Verify that a default database has been configured
if 'default' not in DATABASES:
    raise ImproperlyConfigured("No default database has been configured.")

# Set the database engine
if 'ENGINE' not in DATABASES['default']:
    DATABASES['default'].update({
        'ENGINE': 'django_prometheus.db.backends.postgresql' if METRICS_ENABLED else 'django.db.backends.postgresql'
    })


#
# Storage backend
#

if STORAGE_BACKEND is not None:
    if not STORAGES:
        raise ImproperlyConfigured(
            "STORAGE_BACKEND and STORAGES are both set, remove the deprecated STORAGE_BACKEND setting."
        )
    else:
        warnings.warn(
            "STORAGE_BACKEND is deprecated, use the new STORAGES setting instead.",
            FutureWarning,
        )

if STORAGE_CONFIG is not None:
    warnings.warn(
        "STORAGE_CONFIG is deprecated, use the new STORAGES setting instead.",
        FutureWarning,
    )

# Default STORAGES for Django
DEFAULT_STORAGES = {
    "default": {
        "BACKEND": "django.core.files.storage.FileSystemStorage",
    },
    "staticfiles": {
        "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage",
    },
    "scripts": {
        "BACKEND": "extras.storage.ScriptFileSystemStorage",
        "OPTIONS": {
            "allow_overwrite": True,
        },
    },
}
STORAGES = DEFAULT_STORAGES | STORAGES

# TODO: This code is deprecated and needs to be removed in the future
if STORAGE_BACKEND is not None:
    STORAGES['default']['BACKEND'] = STORAGE_BACKEND

# Monkey-patch django-storages to fetch settings from STORAGE_CONFIG
if STORAGE_CONFIG is not None:
    def _setting(name, default=None):
        if name in STORAGE_CONFIG:
            return STORAGE_CONFIG[name]
        return globals().get(name, default)
    storages.utils.setting = _setting

# django-storage-swift
if STORAGE_BACKEND == 'swift.storage.SwiftStorage':
    try:
        import swift.utils  # noqa: F401
    except ModuleNotFoundError as e:
        if getattr(e, 'name') == 'swift':
            raise ImproperlyConfigured(
                f"STORAGE_BACKEND is set to {STORAGE_BACKEND} but django-storage-swift is not present. "
                "It can be installed by running 'pip install django-storage-swift'."
            )
        raise e

    # Load all SWIFT_* settings from the user configuration
    for name, value in STORAGE_CONFIG.items():
        if name.startswith('SWIFT_'):
            globals()[name] = value
# TODO: End of deprecated code

#
# Redis
#

# Background task queuing
if 'tasks' not in REDIS:
    raise ImproperlyConfigured("REDIS section in configuration.py is missing the 'tasks' subsection.")
TASKS_REDIS = REDIS['tasks']
TASKS_REDIS_HOST = TASKS_REDIS.get('HOST', 'localhost')
TASKS_REDIS_PORT = TASKS_REDIS.get('PORT', 6379)
TASKS_REDIS_URL = TASKS_REDIS.get('URL')
TASKS_REDIS_SENTINELS = TASKS_REDIS.get('SENTINELS', [])
TASKS_REDIS_USING_SENTINEL = all([
    isinstance(TASKS_REDIS_SENTINELS, (list, tuple)),
    len(TASKS_REDIS_SENTINELS) > 0
])
TASKS_REDIS_SENTINEL_SERVICE = TASKS_REDIS.get('SENTINEL_SERVICE', 'default')
TASKS_REDIS_SENTINEL_TIMEOUT = TASKS_REDIS.get('SENTINEL_TIMEOUT', 10)
TASKS_REDIS_USERNAME = TASKS_REDIS.get('USERNAME', '')
TASKS_REDIS_PASSWORD = TASKS_REDIS.get('PASSWORD', '')
TASKS_REDIS_DATABASE = TASKS_REDIS.get('DATABASE', 0)
TASKS_REDIS_SSL = TASKS_REDIS.get('SSL', False)
TASKS_REDIS_SKIP_TLS_VERIFY = TASKS_REDIS.get('INSECURE_SKIP_TLS_VERIFY', False)
TASKS_REDIS_CA_CERT_PATH = TASKS_REDIS.get('CA_CERT_PATH', False)

# Caching
if 'caching' not in REDIS:
    raise ImproperlyConfigured("REDIS section in configuration.py is missing caching subsection.")
CACHING_REDIS_HOST = REDIS['caching'].get('HOST', 'localhost')
CACHING_REDIS_PORT = REDIS['caching'].get('PORT', 6379)
CACHING_REDIS_DATABASE = REDIS['caching'].get('DATABASE', 0)
CACHING_REDIS_USERNAME = REDIS['caching'].get('USERNAME', '')
CACHING_REDIS_USERNAME_HOST = '@'.join(filter(None, [CACHING_REDIS_USERNAME, CACHING_REDIS_HOST]))
CACHING_REDIS_PASSWORD = REDIS['caching'].get('PASSWORD', '')
CACHING_REDIS_SENTINELS = REDIS['caching'].get('SENTINELS', [])
CACHING_REDIS_SENTINEL_SERVICE = REDIS['caching'].get('SENTINEL_SERVICE', 'default')
CACHING_REDIS_PROTO = 'rediss' if REDIS['caching'].get('SSL', False) else 'redis'
CACHING_REDIS_SKIP_TLS_VERIFY = REDIS['caching'].get('INSECURE_SKIP_TLS_VERIFY', False)
CACHING_REDIS_CA_CERT_PATH = REDIS['caching'].get('CA_CERT_PATH', False)
CACHING_REDIS_URL = REDIS['caching'].get('URL', f'{CACHING_REDIS_PROTO}://{CACHING_REDIS_USERNAME_HOST}:{CACHING_REDIS_PORT}/{CACHING_REDIS_DATABASE}')

# Configure Django's default cache to use Redis
CACHES = {
    'default': {
        'BACKEND': 'django_redis.cache.RedisCache',
        'LOCATION': CACHING_REDIS_URL,
        'OPTIONS': {
            'CLIENT_CLASS': 'django_redis.client.DefaultClient',
            'USERNAME': CACHING_REDIS_USERNAME,
            'PASSWORD': CACHING_REDIS_PASSWORD,
        }
    }
}

if CACHING_REDIS_SENTINELS:
    DJANGO_REDIS_CONNECTION_FACTORY = 'django_redis.pool.SentinelConnectionFactory'
    CACHES['default']['LOCATION'] = f'{CACHING_REDIS_PROTO}://{CACHING_REDIS_SENTINEL_SERVICE}/{CACHING_REDIS_DATABASE}'
    CACHES['default']['OPTIONS']['CLIENT_CLASS'] = 'django_redis.client.SentinelClient'
    CACHES['default']['OPTIONS']['SENTINELS'] = CACHING_REDIS_SENTINELS
if CACHING_REDIS_SKIP_TLS_VERIFY:
    CACHES['default']['OPTIONS'].setdefault('CONNECTION_POOL_KWARGS', {})
    CACHES['default']['OPTIONS']['CONNECTION_POOL_KWARGS']['ssl_cert_reqs'] = False
if CACHING_REDIS_CA_CERT_PATH:
    CACHES['default']['OPTIONS'].setdefault('CONNECTION_POOL_KWARGS', {})
    CACHES['default']['OPTIONS']['CONNECTION_POOL_KWARGS']['ssl_ca_certs'] = CACHING_REDIS_CA_CERT_PATH

# Merge in KWARGS for additional parameters
if caching_redis_kwargs := REDIS['caching'].get('KWARGS'):
    CACHES['default']['OPTIONS'].setdefault('CONNECTION_POOL_KWARGS', {})
    CACHES['default']['OPTIONS']['CONNECTION_POOL_KWARGS'].update(caching_redis_kwargs)


#
# Sessions
#

if LOGIN_TIMEOUT is not None:
    # Django default is 1209600 seconds (14 days)
    SESSION_COOKIE_AGE = LOGIN_TIMEOUT
SESSION_SAVE_EVERY_REQUEST = bool(LOGIN_PERSISTENCE)
if SESSION_FILE_PATH is not None:
    SESSION_ENGINE = 'django.contrib.sessions.backends.file'


#
# Email
#

MAILERS = {
    'default': {
        'BACKEND': 'django.core.mail.backends.smtp.EmailBackend',
        'OPTIONS': {
            'host': EMAIL.get('SERVER'),
            'port': EMAIL.get('PORT', 25),
            'username': EMAIL.get('USERNAME'),
            'password': EMAIL.get('PASSWORD'),
            'use_ssl': EMAIL.get('USE_SSL', False),
            'use_tls': EMAIL.get('USE_TLS', False),
            'ssl_certfile': EMAIL.get('SSL_CERTFILE'),
            'ssl_keyfile': EMAIL.get('SSL_KEYFILE'),
            'timeout': EMAIL.get('TIMEOUT', 10),
        },
    },
}
EMAIL_SUBJECT_PREFIX = '[NetBox] '
SERVER_EMAIL = EMAIL.get('FROM_EMAIL')


#
# Django core settings
#

INSTALLED_APPS = [
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'django.contrib.humanize',
    'django.contrib.postgres',
    'django.forms',
    'corsheaders',
    'debug_toolbar',
    'django_filters',
    'django_htmx',
    'django_tables2',
    'django_prometheus',
    'strawberry_django',
    'mptt',  # TODO: Remove in NetBox v5.0
    'rest_framework',
    'social_django',
    'sorl.thumbnail',
    'taggit',
    'timezone_field',
    'core',
    'account',
    'circuits',
    'dcim',
    'ipam',
    'extras',
    'ndx',
    'tenancy',
    'users',
    'utilities',
    'virtualization',
    'vpn',
    'wireless',
    'django_rq',  # Must come after extras to allow overriding management commands
    'drf_spectacular',
    'drf_spectacular_sidecar',
]
if not DEBUG and 'collectstatic' not in sys.argv:
    INSTALLED_APPS.remove('debug_toolbar')

# Middleware
MIDDLEWARE = [
    'corsheaders.middleware.CorsMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.locale.LocaleMiddleware',
    'netbox.middleware.CommonMiddleware',  # Replaces django.middleware.common.CommonMiddleware
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
    'django.middleware.security.SecurityMiddleware',
    'django.middleware.csp.ContentSecurityPolicyMiddleware',
    'netbox.middleware.PermissionsPolicyMiddleware',
    'django_htmx.middleware.HtmxMiddleware',
    'netbox.middleware.RemoteUserMiddleware',
    'netbox.middleware.LoginRequiredMiddleware',
    'netbox.middleware.CoreMiddleware',
    'netbox.middleware.MaintenanceModeMiddleware',
    'netbox.middleware.SocialAuthExceptionMiddleware',
]

if DEBUG:
    MIDDLEWARE = [
        "strawberry_django.middlewares.debug_toolbar.DebugToolbarMiddleware",
        *MIDDLEWARE,
    ]

if METRICS_ENABLED:
    # If metrics are enabled, add the before & after Prometheus middleware
    MIDDLEWARE = [
        'netbox.middleware.PrometheusBeforeMiddleware',
        *MIDDLEWARE,
        'netbox.middleware.PrometheusAfterMiddleware',
    ]

# URLs
ROOT_URLCONF = 'netbox.urls'

# Templates
TEMPLATES_DIR = BASE_DIR + '/templates'
TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [TEMPLATES_DIR],
        'APP_DIRS': True,
        'OPTIONS': {
            'builtins': [
                'utilities.templatetags.builtins.filters',
                'utilities.templatetags.builtins.tags',
            ],
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'django.template.context_processors.media',
                'django.template.context_processors.csp',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
                'netbox.context_processors.settings',
                'netbox.context_processors.config',
                'netbox.context_processors.registry',
                'netbox.context_processors.preferences',
            ],
        },
    },
]

# This allows us to override Django's stock form widget templates
FORM_RENDERER = 'django.forms.renderers.TemplatesSetting'

# Set up authentication backends
if type(REMOTE_AUTH_BACKEND) not in (list, tuple):
    REMOTE_AUTH_BACKEND = [REMOTE_AUTH_BACKEND]
AUTHENTICATION_BACKENDS = [
    *REMOTE_AUTH_BACKEND,
    'netbox.authentication.ObjectPermissionBackend',
]

# Use our custom User model
AUTH_USER_MODEL = 'users.User'

# Authentication URLs
LOGIN_URL = f'/{BASE_PATH}login/'
LOGIN_REDIRECT_URL = f'/{BASE_PATH}'

# Use timezone-aware datetime objects
USE_TZ = True

# Toggle language translation support
USE_I18N = TRANSLATION_ENABLED

# WSGI
WSGI_APPLICATION = 'netbox.wsgi.application'
SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
USE_X_FORWARDED_HOST = True
X_FRAME_OPTIONS = 'SAMEORIGIN'

# Static files (CSS, JavaScript, Images)
# STATIC_ROOT is deliberately not a configuration parameter; static files are collected to <NETBOX_ROOT>/static.
STATIC_ROOT = os.path.join(NETBOX_ROOT, 'static')
STATIC_URL = f'/{BASE_PATH}static/'
STATICFILES_DIRS = (
    os.path.join(BASE_DIR, 'project-static', 'dist'),
    os.path.join(BASE_DIR, 'project-static', 'img'),
    os.path.join(BASE_DIR, 'project-static', 'js'),
    # May not exist on a checkout until `manage.py upgrade --build-docs` runs (wheels bundle
    # the pre-rendered site); collectstatic tolerates that.
    ('docs', _PATHS.static_docs_root),  # Prefix with /docs
)
STATICFILES_FINDERS = (
    'django.contrib.staticfiles.finders.FileSystemFinder',
    'netbox.staticfiles.AppDirectoriesFinder',
)

# Media URL
MEDIA_URL = f'/{BASE_PATH}media/'

# Disable default limit of 1000 fields per request. Needed for bulk deletion of objects. (Added in Django 1.10.)
DATA_UPLOAD_MAX_NUMBER_FIELDS = None

# Messages
MESSAGE_TAGS = {
    messages.ERROR: 'danger',
}

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

SERIALIZATION_MODULES = {
    'json': 'utilities.serializers.json',
}

DEBUG_TOOLBAR_CONFIG = {
    'SHOW_TOOLBAR_CALLBACK': 'utilities.debug.show_toolbar',
}


#
# Permissions & authentication
#

# Exclude potentially sensitive models from wildcard view exemption. These may still be exempted
# by specifying the model individually in the EXEMPT_VIEW_PERMISSIONS configuration parameter.
EXEMPT_EXCLUDE_MODELS = (
    ('extras', 'configrevision'),
    ('users', 'group'),
    ('users', 'objectpermission'),
    ('users', 'token'),
    ('users', 'user'),
)

# All URLs starting with a string listed here are exempt from maintenance mode enforcement
MAINTENANCE_EXEMPT_PATHS = (
    f'/{BASE_PATH}core/config-revisions/',  # Allow modifying the configuration
    LOGIN_URL,
    f'/{BASE_PATH}logout/',
    f'/{BASE_PATH}oauth/',  # Single sign-on
    f'/{BASE_PATH}api/users/tokens/provision/',  # Allow provisioning API tokens
)


#
# Sentry
#

if SENTRY_ENABLED:
    try:
        import sentry_sdk
    except ModuleNotFoundError:
        raise ImproperlyConfigured("SENTRY_ENABLED is True but the sentry-sdk package is not installed.")

    # Build the Sentry initialization parameters
    sentry_config = {
        'sample_rate': 1.0,
        'send_default_pii': False,
        'traces_sample_rate': 0,
        # TODO: Support proxy routing
        'http_proxy': HTTP_PROXIES.get('http') if HTTP_PROXIES else None,
        'https_proxy': HTTP_PROXIES.get('https') if HTTP_PROXIES else None,
    }
    sentry_config.update(SENTRY_CONFIG)
    # Check for a DSN
    if not sentry_config.get('dsn'):
        raise ImproperlyConfigured(
            "Sentry is enabled but a DSN has not been specified. Set one under the SENTRY_CONFIG parameter."
        )

    # Initialize the SDK
    sentry_sdk.init(
        release=RELEASE.full_version,
        **sentry_config
    )
    # Assign any configured tags
    for k, v in SENTRY_TAGS.items():
        sentry_sdk.set_tag(k, v)


#
# Census collection
#

# Calculate a unique deployment ID from the secret key
DEPLOYMENT_ID = hashlib.sha256(SECRET_KEY.encode('utf-8')).hexdigest()[:16]
CENSUS_URL = 'https://census.netbox.oss.netboxlabs.com/api/v1/'


#
# NetBox Copilot
#

NETBOX_COPILOT_URL = 'https://static.copilot.netboxlabs.ai/load.js'


#
# Django social auth
#

SOCIAL_AUTH_PIPELINE = (
    'social_core.pipeline.social_auth.social_details',
    'social_core.pipeline.social_auth.social_names',
    'social_core.pipeline.social_auth.social_uid',
    'social_core.pipeline.social_auth.auth_allowed',
    'social_core.pipeline.social_auth.social_user',
    'social_core.pipeline.user.get_username',
    'social_core.pipeline.user.create_user',
    'social_core.pipeline.social_auth.associate_user',
    'netbox.authentication.user_default_groups_handler',
    'social_core.pipeline.social_auth.load_extra_data',
    'social_core.pipeline.user.user_details',
)

# Redirect users back to the login page (surfacing the error via the messages framework) when an
# SSO/SAML authentication failure occurs, rather than raising an HTTP 500. Full exceptions are still
# raised when DEBUG is enabled. LOGIN_URL is an absolute path which respects BASE_PATH; the social
# auth middleware passes this value directly to an HttpResponseRedirect without reversing it.
SOCIAL_AUTH_LOGIN_ERROR_URL = LOGIN_URL
SOCIAL_AUTH_RAISE_EXCEPTIONS = DEBUG

# Load all SOCIAL_AUTH_* settings from the user configuration
for name in dir(configuration):
    if name.startswith('SOCIAL_AUTH_'):
        globals()[name] = getattr(configuration, name)

# SOCIAL_AUTH_OLD_ID_KEYS tells social-auth-app-django's id_key backfill migration which associations were created
# under a configured ID_KEY or uid flag (#23661). Can be removed once that need has passed.
SOCIAL_AUTH_OLD_ID_KEYS = social_auth_old_id_keys(configuration)

# Warn if a custom pipeline omits the step which enforces allowlists
if 'social_core.pipeline.social_auth.auth_allowed' not in SOCIAL_AUTH_PIPELINE:
    warnings.warn(
        "SOCIAL_AUTH_PIPELINE does not include social_core.pipeline.social_auth.auth_allowed; allowlist settings "
        "such as WHITELISTED_EMAILS and WHITELISTED_DOMAINS will not be enforced."
    )

# Force usage of PostgreSQL's JSONB field for extra data
SOCIAL_AUTH_JSONFIELD_ENABLED = True
SOCIAL_AUTH_CLEAN_USERNAME_FUNCTION = 'users.utils.clean_username'

SOCIAL_AUTH_USER_MODEL = AUTH_USER_MODEL

#
# Django Prometheus
#

PROMETHEUS_EXPORT_MIGRATIONS = False


#
# Django filters
#

FILTERS_NULL_CHOICE_LABEL = 'None'
FILTERS_NULL_CHOICE_VALUE = 'null'


#
# Django REST framework (API)
#

REST_FRAMEWORK_VERSION = '.'.join(RELEASE.version.split('-')[0].split('.')[:2])  # Use major.minor as API version
REST_FRAMEWORK = {
    'ALLOWED_VERSIONS': [REST_FRAMEWORK_VERSION],
    'COERCE_DECIMAL_TO_STRING': False,
    'DEFAULT_AUTHENTICATION_CLASSES': (
        'rest_framework.authentication.SessionAuthentication',
        'netbox.api.authentication.TokenAuthentication',
    ),
    'DEFAULT_FILTER_BACKENDS': (
        'netbox.api.filters.NetBoxFilterBackend',
        'netbox.api.filters.OrderingFilter',
    ),
    'DEFAULT_METADATA_CLASS': 'netbox.api.metadata.BulkOperationMetadata',
    'DEFAULT_PAGINATION_CLASS': 'netbox.api.pagination.NetBoxPagination',
    'DEFAULT_PARSER_CLASSES': (
        'rest_framework.parsers.JSONParser',
        'rest_framework.parsers.MultiPartParser',
    ),
    'DEFAULT_PERMISSION_CLASSES': (
        'netbox.api.authentication.TokenPermissions',
    ),
    'DEFAULT_RENDERER_CLASSES': (
        'rest_framework.renderers.JSONRenderer',
        'netbox.api.renderers.FormlessBrowsableAPIRenderer',
    ),
    'DEFAULT_SCHEMA_CLASS': 'core.api.schema.NetBoxAutoSchema',
    'DEFAULT_VERSION': REST_FRAMEWORK_VERSION,
    'DEFAULT_VERSIONING_CLASS': 'rest_framework.versioning.AcceptHeaderVersioning',
    # Align REST framework's key for errors which pertain to no particular field with Django's
    # (django.core.exceptions.NON_FIELD_ERRORS), so that the API reports such an error under one key
    # rather than two. Model validation errors reach a response by way of full_clean(), and so are
    # keyed by Django; errors raised by a serializer or field are keyed by REST framework. Without
    # this, which of the two a client must read depends on the layer which rejected the request.
    'NON_FIELD_ERRORS_KEY': '__all__',
    'SCHEMA_COERCE_METHOD_NAMES': {
        # Default mappings
        'retrieve': 'read',
        'destroy': 'delete',
        # Custom operations
        'bulk_destroy': 'bulk_delete',
    },
    'VIEW_NAME_FUNCTION': 'utilities.api.get_view_name',
}

#
# DRF Spectacular
#

SPECTACULAR_SETTINGS = {
    'TITLE': 'NetBox REST API',
    'LICENSE': {'name': 'Apache v2 License'},
    'VERSION': RELEASE.full_version,
    'COMPONENT_SPLIT_REQUEST': True,
    'REDOC_DIST': 'SIDECAR',
    'SERVERS': [{
        'url': '',
        'description': 'NetBox',
    }],
    'SWAGGER_UI_DIST': 'SIDECAR',
    'SWAGGER_UI_FAVICON_HREF': 'SIDECAR',
    'POSTPROCESSING_HOOKS': [],
    # Integer path parameters (e.g. <int:pk>) carry 64-bit object IDs
    'PATH_CONVERTER_OVERRIDES': {
        'int': {'type': 'integer', 'format': 'int64'},
    },
}

#
# Django RQ (events backend)
#

if TASKS_REDIS_USING_SENTINEL:
    RQ_PARAMS = {
        'SENTINELS': TASKS_REDIS_SENTINELS,
        'MASTER_NAME': TASKS_REDIS_SENTINEL_SERVICE,
        'SOCKET_TIMEOUT': None,
        'CONNECTION_KWARGS': {
            'socket_connect_timeout': TASKS_REDIS_SENTINEL_TIMEOUT
        },
    }
elif TASKS_REDIS_URL:
    RQ_PARAMS = {
        'URL': TASKS_REDIS_URL,
        'SSL': TASKS_REDIS_SSL,
        'SSL_CERT_REQS': None if TASKS_REDIS_SKIP_TLS_VERIFY else 'required',
    }
else:
    RQ_PARAMS = {
        'HOST': TASKS_REDIS_HOST,
        'PORT': TASKS_REDIS_PORT,
        'SSL': TASKS_REDIS_SSL,
        'SSL_CERT_REQS': None if TASKS_REDIS_SKIP_TLS_VERIFY else 'required',
    }
RQ_PARAMS.update({
    'DB': TASKS_REDIS_DATABASE,
    'USERNAME': TASKS_REDIS_USERNAME,
    'PASSWORD': TASKS_REDIS_PASSWORD,
    'DEFAULT_TIMEOUT': RQ_DEFAULT_TIMEOUT,
})
if TASKS_REDIS_CA_CERT_PATH:
    RQ_PARAMS.setdefault('REDIS_CLIENT_KWARGS', {})
    RQ_PARAMS['REDIS_CLIENT_KWARGS']['ssl_ca_certs'] = TASKS_REDIS_CA_CERT_PATH

# Merge in KWARGS for additional parameters
if tasks_redis_kwargs := TASKS_REDIS.get('KWARGS'):
    RQ_PARAMS.setdefault('REDIS_CLIENT_KWARGS', {})
    RQ_PARAMS['REDIS_CLIENT_KWARGS'].update(tasks_redis_kwargs)

# Define named RQ queues
RQ_QUEUES = {
    RQ_QUEUE_HIGH: RQ_PARAMS,
    RQ_QUEUE_DEFAULT: RQ_PARAMS,
    RQ_QUEUE_LOW: RQ_PARAMS,
}
# Add any queues defined in QUEUE_MAPPINGS
RQ_QUEUES.update({
    queue: RQ_PARAMS for queue in set(QUEUE_MAPPINGS.values()) if queue not in RQ_QUEUES
})

#
# Localization
#

# Supported translation languages
LANGUAGES = (
    ('cs', _('Czech')),
    ('da', _('Danish')),
    ('de', _('German')),
    ('en', _('English')),
    ('es', _('Spanish')),
    ('fr', _('French')),
    ('it', _('Italian')),
    ('ja', _('Japanese')),
    ('ko', _('Korean')),
    ('lv', _('Latvian')),
    ('nl', _('Dutch')),
    ('pl', _('Polish')),
    ('pt', _('Portuguese')),
    ('ru', _('Russian')),
    ('tr', _('Turkish')),
    ('uk', _('Ukrainian')),
    ('zh', _('Chinese')),
)
LOCALE_PATHS = (
    BASE_DIR + '/translations',
)

#
# Strawberry (GraphQL)
#
STRAWBERRY_DJANGO = {
    "DEFAULT_PK_FIELD_NAME": "id",
    "TYPE_DESCRIPTION_FROM_MODEL_DOCSTRING": True,
    "PAGINATION_DEFAULT_LIMIT": 100,
    # Disable the library's max-limit cap (introduced in strawberry-graphql-django 0.85); NetBox enforces its own
    # page-size ceiling via MAX_PAGE_SIZE in netbox.graphql.pagination.apply_pagination().
    "PAGINATION_MAX_LIMIT": None,
}

#
# Plugins
#

PLUGIN_CATALOG_URL = 'https://api.netbox.oss.netboxlabs.com/v1/plugins'

# Plugins whose functionality has been integrated into NetBox, mapped to the release that absorbed them
INTEGRATED_PLUGINS = {
    'netbox_ndx': 'v4.8',
}

EVENTS_PIPELINE = list(EVENTS_PIPELINE)
if 'extras.events.process_event_queue' not in EVENTS_PIPELINE:
    EVENTS_PIPELINE.insert(0, 'extras.events.process_event_queue')

# Ignore any configured plugins whose functionality has been integrated into NetBox
for plugin_name in PLUGINS:
    if plugin_name in INTEGRATED_PLUGINS:
        warnings.warn(
            f"Skipping plugin {plugin_name}: its functionality was integrated into NetBox "
            f"{INTEGRATED_PLUGINS[plugin_name]}. Remove it from PLUGINS."
        )
PLUGINS = [plugin_name for plugin_name in PLUGINS if plugin_name not in INTEGRATED_PLUGINS]

# Register any configured plugins
for plugin_name in PLUGINS:
    try:
        # Import the plugin module
        plugin = importlib.import_module(plugin_name)
    except ModuleNotFoundError as e:
        if getattr(e, 'name') == plugin_name:
            raise ImproperlyConfigured(
                f"Unable to import plugin {plugin_name}: Module not found. Check that the plugin module has been "
                f"installed within the correct Python environment."
            )
        raise e

    try:
        # Load the PluginConfig
        plugin_config: PluginConfig = plugin.config
    except AttributeError:
        raise ImproperlyConfigured(
            f"Plugin {plugin_name} does not provide a 'config' variable. This should be defined in the plugin's "
            f"__init__.py file and point to the PluginConfig subclass."
        )

    # Validate version compatibility and user-provided configuration settings and assign defaults
    if plugin_name not in PLUGINS_CONFIG:
        PLUGINS_CONFIG[plugin_name] = {}
    try:
        plugin_config.validate(PLUGINS_CONFIG[plugin_name], RELEASE.version)
    except IncompatiblePluginError as e:
        warnings.warn(f'Unable to load plugin {plugin_name}: {e}')
        continue

    # Register the plugin as installed successfully
    registry['plugins']['installed'].append(plugin_name)

    plugin_module = "{}.{}".format(plugin_config.__module__, plugin_config.__name__)  # type: ignore

    # Gather additional apps to load alongside this plugin
    django_apps = plugin_config.django_apps
    if plugin_name in django_apps:
        django_apps.pop(plugin_name)
    if plugin_module not in django_apps:
        django_apps.append(plugin_module)

    # Test if we can import all modules (or its parent, for PluginConfigs and AppConfigs)
    for app in django_apps:
        if "." in app:
            parts = app.split(".")
            spec = importlib.util.find_spec(".".join(parts[:-1]))
        else:
            spec = importlib.util.find_spec(app)
        if spec is None:
            raise ImproperlyConfigured(
                f"Failed to load django_apps specified by plugin {plugin_name}: {django_apps} "
                f"The module {app} cannot be imported. Check that the necessary package has been "
                f"installed within the correct Python environment."
            )

    INSTALLED_APPS.extend(django_apps)

    # Preserve uniqueness of the INSTALLED_APPS list, we keep the last occurrence
    sorted_apps = reversed(list(dict.fromkeys(reversed(INSTALLED_APPS))))
    INSTALLED_APPS = list(sorted_apps)

    # Add middleware
    plugin_middleware = plugin_config.middleware
    if plugin_middleware and type(plugin_middleware) in (list, tuple):
        MIDDLEWARE.extend(plugin_middleware)

    # Create RQ queues dedicated to the plugin
    # we use the plugin name as a prefix for queue name's defined in the plugin config
    # ex: mysuperplugin.mysuperqueue1
    if type(plugin_config.queues) is not list:
        raise ImproperlyConfigured(f"Plugin {plugin_name} queues must be a list.")
    RQ_QUEUES.update({
        f"{plugin_name}.{queue}": RQ_PARAMS for queue in plugin_config.queues
    })

    events_pipeline = plugin_config.events_pipeline
    if events_pipeline:
        if type(events_pipeline) in (list, tuple):
            EVENTS_PIPELINE.extend(events_pipeline)
        else:
            raise ImproperlyConfigured(f"events_pipline in plugin: {plugin_name} must be a list or tuple")


#
# Monkey-patching
#

from django.db import models  # noqa: E402
from strawberry.schema.types.scalar import DEFAULT_SCALAR_REGISTRY  # noqa: E402
from strawberry_django import pagination  # noqa: E402
from strawberry_django.fields.field import StrawberryDjangoField  # noqa: E402
from strawberry_django.fields.types import field_type_map  # noqa: E402

from netbox.graphql.pagination import OffsetPaginationInput, apply_pagination  # noqa: E402
from netbox.graphql.scalars import BigInt, BigIntScalar  # noqa: E402

# Override strawberry-django's OffsetPaginationInput class to add the `start` parameter
pagination.OffsetPaginationInput = OffsetPaginationInput

# Patch StrawberryDjangoField to use our custom `apply_pagination()` method with support for cursor-based pagination
StrawberryDjangoField.apply_pagination = apply_pagination

# Map 64-bit integer model fields to the BigInt scalar, since GraphQL's Int type is limited to 32 bits
field_type_map.update({
    models.BigIntegerField: BigInt,
    models.PositiveBigIntegerField: BigInt,
})

# Register the BigInt scalar by default, so that any Strawberry schema (including one built by a plugin) can resolve it
# without having to declare it in its own scalar_map
DEFAULT_SCALAR_REGISTRY[BigInt] = BigIntScalar


# UNSUPPORTED FUNCTIONALITY: Import any local overrides.
try:
    from .local_settings import *
    _UNSUPPORTED_SETTINGS = True
except ImportError:
    pass
