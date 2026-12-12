# System Parameters

## BASE_PATH

Default: `None`

The base URL path to use when accessing NetBox. Do not include the scheme or domain name. For example, if installed at https://example.com/netbox/, set:

```python
BASE_PATH = 'netbox/'
```

---

## BULK_UPDATE_CHUNK_SIZE

Default: `5000`

The maximum number of rows to affect in a single SQL `UPDATE` statement when NetBox performs a bulk update across many objects (for example, when recalculating cached counters or backfilling custom field data). On very large tables, an unbounded update spanning millions of rows can exceed the database's configured statement timeout; splitting the work into batches of at most this many rows bounds each statement while keeping the overall operation atomic.

Must be a positive integer, or `None` to disable chunking and issue each bulk update as a single unbounded statement.

This parameter also determines when a custom field operation is deferred to a background job: creating a field with a default value, or deleting a field, is performed within the request only where the field's assigned object types hold no more than this many objects in total (see [field status](../customization/custom-fields.md#field-status)). Setting it to `None` therefore defers every such operation which affects any object.

```python
BULK_UPDATE_CHUNK_SIZE = 5000
```

---

## DATABASE_ROUTERS

Default: `[]` (empty list)

An iterable of [database routers](https://docs.djangoproject.com/en/stable/topics/db/multi-db/) to use for automatically selecting the appropriate database(s) for a query. This is useful only when [multiple databases](./required-parameters.md#databases) have been configured.

---

## DEFAULT_LANGUAGE

Default: `en-us` (US English)

Defines the default preferred language/locale for requests that do not specify one. (This parameter maps to Django's [`LANGUAGE_CODE`](https://docs.djangoproject.com/en/stable/ref/settings/#language-code) internal setting.)

---

## DOCS_ROOT

Default: `$INSTALL_ROOT/docs/`

The filesystem path to NetBox's documentation. This is used when presenting context-sensitive documentation in the web UI. By default, this will be the `docs/` directory within the root NetBox installation path. (Set this to `None` to disable the embedded documentation.)

---

## EMAIL

In order to send email, NetBox needs an email server configured. The following items can be defined within the `EMAIL` configuration parameter:

* `SERVER` - Hostname or IP address of the email server (required; use `localhost` if running locally)
* `PORT` - TCP port to use for the connection (default: `25`)
* `USERNAME` - Username with which to authenticate
* `PASSWORD` - Password with which to authenticate
* `USE_SSL` - Use SSL when connecting to the server (default: `False`)
* `USE_TLS` - Use TLS when connecting to the server (default: `False`)
* `SSL_CERTFILE` - Path to the PEM-formatted SSL certificate file (optional)
* `SSL_KEYFILE` - Path to the PEM-formatted SSL private key file (optional)
* `TIMEOUT` - Amount of time to wait for a connection, in seconds (default: `10`)
* `FROM_EMAIL` - Sender address for emails sent by NetBox

!!! note
    The `USE_SSL` and `USE_TLS` parameters are mutually exclusive.

!!! warning
    `SERVER` must be defined in order to send email: A deployment which omits it raises an `InvalidMailer` exception when attempting to send. Note that this is raised at send time rather than at startup, so a misconfiguration here will not be apparent until NetBox first tries to send mail.

Email is sent from NetBox only for critical events or if configured for [logging](#logging). If you would like to test the email server configuration, Django provides a convenient [send_mail()](https://docs.djangoproject.com/en/stable/topics/email/#send-mail) function accessible within the NetBox shell:

```no-highlight
(venv) $ python3 ./manage.py nbshell
>>> from django.core.mail import send_mail
>>> send_mail(
  'Test Email Subject',
  'Test Email Body',
  'noreply-netbox@example.com',
  ['users@example.com']
)
```

---

## HOSTNAME

Default: System hostname

The hostname displayed in the user interface identifying the system on which NetBox is running. If not defined, this defaults to the system hostname as reported by Python's `platform.node()`.

---

## HTTP_CLIENT_IP_HEADERS

Default:

```python
(
    'HTTP_X_REAL_IP',
    'HTTP_X_FORWARDED_FOR',
    'REMOTE_ADDR',
)
```

An ordered list of HTTP request headers inspected to determine the source IP address of a client request. The first header in the list which is present on the request is used; if none are found, the client IP cannot be determined. This is most commonly required when NetBox is deployed behind a reverse proxy which injects a proprietary client IP header (e.g. `HTTP_CF_CONNECTING_IP` for Cloudflare).

The client IP is used for source-address restrictions on API tokens and for logging failed login attempts.

!!! warning "Client IP trust"
    The headers listed here are trusted as the source of the client IP address. Trusting `X-Forwarded-For` (`HTTP_X_FORWARDED_FOR`) or `X-Real-IP` (`HTTP_X_REAL_IP`) is safe only when NetBox is deployed behind a reverse proxy that overwrites these headers with the real client address. If NetBox is reachable directly, or the proxy appends to or passes through a client-supplied value (NetBox uses the leftmost address, which the client controls when the proxy appends), a client can spoof its apparent IP address and defeat API token client IP restrictions. Deployments without a trusted proxy should set `HTTP_CLIENT_IP_HEADERS = ('REMOTE_ADDR',)`.

---

## HTTP_PROXIES

Default: `None`

A dictionary of HTTP proxies to use for outbound requests originating from NetBox (e.g. when sending webhook requests). Proxies should be specified by schema (HTTP and HTTPS) as per the [Python requests library documentation](https://requests.readthedocs.io/en/latest/user/advanced/#proxies). For example:

```python
HTTP_PROXIES = {
    'http': 'http://10.10.1.10:3128',
    'https': 'http://10.10.1.10:1080',
}
```

If more flexibility is needed in determining which proxy to use for a given request, consider implementing one or more custom proxy routers via the [`PROXY_ROUTERS`](#proxy_routers) parameter.

---

## INTERNAL_IPS

Default: `('127.0.0.1', '::1')`

A list of IP addresses recognized as internal to the system, used to control the display of debugging output. For
example, the debugging toolbar will be viewable only when a client is accessing NetBox from one of the listed IP
addresses (and [`DEBUG`](./development.md#debug) is `True`).

!!! info "Enabling the toolbar for all clients"
    Setting this parameter to an empty list will enable the toolbar for all requests provided debugging is enabled:

    ```python
    INTERNAL_IPS = []
    ```

---

## ISOLATED_DEPLOYMENT

Default: `False`

Set this configuration parameter to `True` for NetBox deployments which do not have Internet access. This will disable miscellaneous functionality which depends on access to the Internet.

!!! note
    If Internet access is available via a proxy, set [`HTTP_PROXIES`](#http_proxies) instead.

---

## JINJA_ENVIRONMENT_PARAMS

Default: `[]`

A list of system environment variable names which may be referenced from within Jinja templates via the built-in [`env`](#jinja_filters) filter. Patterns may include wildcards (matched using Python's `fnmatch` syntax). Any variable whose name does not match an entry in this list cannot be referenced from a template. For example:

```python
JINJA_ENVIRONMENT_PARAMS = [
    'WEBHOOK_TOKEN_*',
    'DEFAULT_SECRET_ID',
]
```

!!! info "Parameter names are case-sensitive"
    For example, `FOO_*` will match `FOO_BAR` but `foo_*` will not.

---

## JINJA_FILTERS

!!! info "Renamed in NetBox v4.7"
    This parameter was formerly named `JINJA2_FILTERS`. The old name is still supported for backward compatibility but is deprecated and will be removed in NetBox v5.0.

Default: `{}`

A dictionary of custom Jinja filters with the key being the filter name and the value being a callable. For more information see the [Jinja documentation](https://jinja.palletsprojects.com/en/3.1.x/api/#custom-filters). For example:

```python
def uppercase(x):
    return str(x).upper()

JINJA_FILTERS = {
    'uppercase': uppercase,
}
```

NetBox also registers the following filters by default. Any entry defined in `JINJA_FILTERS` with the same name will override the default.

| Filter | Description |
|---|---|
| `env` | Returns the value of the system environment variable with the given name, provided its name matches an entry in [`JINJA_ENVIRONMENT_PARAMS`](#jinja_environment_params). Returns `None` if the variable is not defined or its name is not whitelisted. |

For example, given `JINJA_ENVIRONMENT_PARAMS = ['WEBHOOK_TOKEN_*']`, a Jinja template may reference an environment variable as:

```
Authorization: Bearer {{ 'WEBHOOK_TOKEN_3' | env }}
```

!!! note "Restricted rendering"
    In [restricted mode](#template_rendering), filters receive the same values as the template: an object is a read-only, dictionary-like representation of its REST API data rather than a model instance. A filter's return value is subject to the same restrictions, so return plain data. See [restricted rendering](../plugins/development/config-templates.md#restricted-rendering) for an example which works in both modes.

!!! tip "Plugin-provided filters"
    Plugins can also register Jinja filters without requiring instance configuration. See [Jinja Config Templates](../plugins/development/config-templates.md) in the plugin development documentation. Instance-level `JINJA_FILTERS` always takes precedence over plugin-registered filters of the same name.

---

## LOGGING

By default, all messages of INFO severity or higher will be logged to the console. Additionally, if [`DEBUG`](./development.md#debug) is False and email access has been configured, ERROR and CRITICAL messages will be emailed to the users defined in [`ADMINS`](./miscellaneous.md#admins).

The Django framework on which NetBox runs allows for the customization of logging format and destination. Please consult the [Django logging documentation](https://docs.djangoproject.com/en/stable/topics/logging/) for more information on configuring this setting. Below is an example which will write all INFO and higher messages to a local file:

```python
LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'handlers': {
        'file': {
            'level': 'INFO',
            'class': 'logging.FileHandler',
            'filename': '/var/log/netbox.log',
        },
    },
    'loggers': {
        'django': {
            'handlers': ['file'],
            'level': 'INFO',
        },
    },
}
```

### Available Loggers

* `netbox.<app>.<model>` - Generic form for model-specific log messages
* `netbox.auth.*` - Authentication events
* `netbox.api.views.*` - Views which handle business logic for the REST API
* `netbox.event_rules` - Event rules
* `netbox.graphql.query` - GraphQL API requests (logged at `INFO`; see [GraphQL API logging](../integrations/graphql-api.md#logging))
* `netbox.jobs.*` - Background jobs
* `netbox.reports.*` - Report execution (`module.name`)
* `netbox.scripts.*` - Custom script execution (`module.name`)
* `netbox.views.*` - Views which handle business logic for the web UI

---

## MEDIA_ROOT

Default: `$INSTALL_ROOT/netbox/media/`

The file path to the location where media files (such as image attachments) are stored. By default, this is the `netbox/media/` directory within the base NetBox installation path.

---

## PROXY_ROUTERS

Default: `["utilities.proxy.DefaultProxyRouter"]`

A list of Python classes responsible for determining which proxy server(s) to use for outbound HTTP requests. Each item in the list can be the class itself or the dotted path to the class.

The `route()` method on each class must return a dictionary of candidate proxies arranged by protocol (e.g. `http` and/or `https`), or None if no viable proxy can be determined. The default class, `DefaultProxyRouter`, simply returns the content of [`HTTP_PROXIES`](#http_proxies).

---

## REPORTS_ROOT

Default: `$INSTALL_ROOT/netbox/reports/`

The file path to the location where [custom reports](../customization/reports.md) will be kept. By default, this is the `netbox/reports/` directory within the base NetBox installation path.

---

## SCRIPTS_ROOT

!!! warning "Deprecation Warning"
    The custom scripts functionality has been deprecated beginning in NetBox v4.7, and is scheduled for removal in NetBox v5.0. This parameter will be removed along with it.

Default: `$INSTALL_ROOT/netbox/scripts/`

The file path to the location where [custom scripts](../customization/custom-scripts.md) will be kept. By default, this is the `netbox/scripts/` directory within the base NetBox installation path.

---

## SEARCH_BACKEND

Default: `'netbox.search.backends.CachedValueSearchBackend'`

The dotted path to the desired search backend class. `CachedValueSearchBackend` is currently the only search backend provided in NetBox, however this setting can be used to enable a custom backend. 

---

## STORAGES

The backend storage engine for handling uploaded files such as [image attachments](../models/extras/imageattachment.md) and [custom scripts](../customization/custom-scripts.md). NetBox integrates with the [`django-storages`](https://django-storages.readthedocs.io/en/stable/) and [`django-storage-swift`](https://github.com/dennisv/django-storage-swift) libraries, which provide backends for several popular file storage services. If not configured, local filesystem storage will be used.

By default, the following configuration is used:

```python
STORAGES = {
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
```

Within the `STORAGES` dictionary, `"default"` is used for image uploads, "staticfiles" is for static files and `"scripts"` is used for custom scripts.

If using a remote storage such as S3 or an S3-compatible service, define the configuration as `STORAGES[key]["OPTIONS"]` for each storage item as needed. For example:

```python
STORAGES = {
    'default': {
        'BACKEND': 'storages.backends.s3.S3Storage',
        'OPTIONS': {
            'bucket_name': 'netbox',
            'access_key': 'access key',
            'secret_key': 'secret key',
            'region_name': 'us-east-1',
            'endpoint_url': 'https://s3.example.com',
            'location': 'media/',
        },
    },
    'staticfiles': {
        'BACKEND': 'storages.backends.s3.S3Storage',
        'OPTIONS': {
            'bucket_name': 'netbox',
            'access_key': 'access key',
            'secret_key': 'secret key',
            'region_name': 'us-east-1',
            'endpoint_url': 'https://s3.example.com',
            'location': 'static/',
        },
    },
    'scripts': {
        'BACKEND': 'storages.backends.s3.S3Storage',
        'OPTIONS': {
            'bucket_name': 'netbox',
            'access_key': 'access key',
            'secret_key': 'secret key',
            'region_name': 'us-east-1',
            'endpoint_url': 'https://s3.example.com',
            'location': 'scripts/',
            'file_overwrite': True,
        },
    },
}
```

`bucket_name` is required for `S3Storage`. When using an S3-compatible service, set `region_name` and `endpoint_url` according to your provider.

The specific configuration settings for each storage backend can be found in the [django-storages documentation](https://django-storages.readthedocs.io/en/latest/index.html).

!!! note
    Any keys defined in the `STORAGES` configuration parameter replace those in the default configuration. It is only necessary to define keys within the `STORAGES` for the specific backend(s) you wish to configure.

### Environment Variables and Third-Party Libraries

NetBox uses an explicit Python configuration approach rather than automatic environment variable detection. While this provides clear configuration management and version control capabilities, it affects how some third-party libraries like `django-storages` function within NetBox's context.

Many Django libraries (including `django-storages`) expect to automatically detect environment variables like `AWS_STORAGE_BUCKET_NAME` or `AWS_S3_ACCESS_KEY_ID`. However, NetBox's configuration processing prevents this automatic detection from working as documented in some of these libraries.

When using third-party libraries that rely on environment variable detection, you may need to explicitly read environment variables in your NetBox `configuration.py`:

```python
import os

STORAGES = {
    'default': {
        'BACKEND': 'storages.backends.s3.S3Storage',
        'OPTIONS': {
            'bucket_name': os.environ.get('AWS_STORAGE_BUCKET_NAME'),
            'access_key': os.environ.get('AWS_S3_ACCESS_KEY_ID'),
            'secret_key': os.environ.get('AWS_S3_SECRET_ACCESS_KEY'),
            'region_name': os.environ.get('AWS_S3_REGION_NAME'),
            'endpoint_url': os.environ.get('AWS_S3_ENDPOINT_URL'),
            'location': 'media/',
        }
    },
    'staticfiles': {
        'BACKEND': 'storages.backends.s3.S3Storage',
        'OPTIONS': {
            'bucket_name': os.environ.get('AWS_STORAGE_BUCKET_NAME'),
            'access_key': os.environ.get('AWS_S3_ACCESS_KEY_ID'),
            'secret_key': os.environ.get('AWS_S3_SECRET_ACCESS_KEY'),
            'region_name': os.environ.get('AWS_S3_REGION_NAME'),
            'endpoint_url': os.environ.get('AWS_S3_ENDPOINT_URL'),
            'location': 'static/',
        }
    },
}
```

This approach works because the environment variables are resolved during NetBox's configuration processing, before the third-party library attempts its own environment variable detection.

!!! warning "Configuration Behavior"
    Simply setting environment variables like `AWS_STORAGE_BUCKET_NAME` without explicitly reading them in your configuration will not work. The variables must be read using `os.environ.get()` within your `configuration.py` file.

---

## TEMPLATE_RENDERING

Default: `'legacy'`

Selects how each feature that renders user-authored Jinja templates builds its rendering context. Two modes are available:

* `legacy`: Templates have access to live objects and, in some cases, model classes. Permission to author these templates should be granted only to fully trusted users.
* `restricted`: Templates receive only static data. They are rendered in a stricter sandbox that permits attribute access and method calls only on basic data types (dicts, lists, strings, numbers, booleans, and `None`), IP addresses and prefixes (netaddr objects), and dates and times. These keep the same attributes and methods as in legacy mode, such as `.netmask` or `.strftime()`. Any other object renders as its string value, and accessing its attributes or methods raises an error. An undefined variable or attribute (e.g. a misspelled field name) raises an error rather than rendering an empty string, unless a template's `undefined` environment parameter is set. An attribute of `None` (e.g. `object.tenant.name` where no tenant is assigned) and Jinja's placeholders for missing results (e.g. `loop.nextitem` in the last iteration) render empty, as in legacy mode. Test for an optional key or list item with `.get()`, `first()`, or `is defined` (e.g. `request.GET.get('tab')`). Filters remain available, including those defined in [`JINJA_FILTERS`](#jinja_filters) and by plugins.

Set a single mode for all features, or a mode per feature. A feature omitted from the dictionary uses the default mode.

```python
TEMPLATE_RENDERING = 'restricted'

# or
TEMPLATE_RENDERING = {
    'custom_links': 'restricted',
    'export_templates': 'legacy',
}
```

| Feature | Key | Supports `restricted` |
|---|---|---|
| Config templates | `config_templates` | Yes |
| Custom links | `custom_links` | Yes |
| Export templates | `export_templates` | Yes |
| Webhooks | `webhooks` | Yes |

Where a feature uses `legacy` mode, individual objects can opt into restricted mode by enabling their restricted rendering field. This allows templates to be converted and checked one at a time, before the whole feature is switched to `restricted` mode. The field has no effect on a feature which uses `restricted` mode: all of its objects are rendered in restricted mode. A template included by another (e.g. with `{% include %}`) is rendered in the mode of the template which includes it.

Restricted templates can't call model methods or read model properties, and most have an equivalent field or can be replaced by [`query()`](#fetching-objects-with-query). The following IPAM methods and properties, which compute availability and utilization, have no equivalent in restricted mode. Templates which depend on them can't yet be converted.

| Model       | Methods and properties |
|-------------|------------------------|
| Aggregate   | `get_utilization()`, `get_available_prefixes()`, `get_first_available_prefix()` |
| Prefix      | `get_utilization()`, `get_available_prefixes()`, `get_first_available_prefix()`, `get_available_ips()`, `get_available_ip_count()`, `get_first_available_ip()` |
| IP range    | `utilization`, `first_available_ip`, `get_available_ips()`, `get_available_ip_count()`, `get_first_available_ip()` |
| IP address  | `get_next_available_ip()` |
| ASN range   | `get_available_asns()` |
| VLAN group  | `get_available_vids()`, `get_next_available_vid()` |

NetBox will fail to start if this parameter names an unknown feature or mode, or selects `restricted` for a feature that doesn't support it.

!!! warning "Default changes in NetBox v5.0"
    The default mode will change to `restricted` in NetBox v5.0.

### Fetching Objects with query()

In restricted mode, a template rendered on behalf of a user can call `query()` to fetch objects. It takes a model's label, followed by any of the filters accepted by the model's REST API endpoint, and returns the matching objects which the user is permitted to view:

```jinja2
{% for ip in query('ipam.ipaddress', parent='192.0.2.0/24', status='active', ordering='address') %}
{{ ip.address }} {{ ip.dns_name }}
{% endfor %}
```

* Filter values may be strings, numbers, booleans, `None` (which matches an empty value where the filter supports it, as `null` does in the REST API), and IP addresses, dates, times and choice values (e.g. `status=device.status`). Pass several values for a filter as a list or as the result of a filter such as `map()` (e.g. `id=devices | map(attribute='id')`). An empty list matches nothing. Saved filters are applied with `filter` (by slug) or `filter_id`.
* `ordering` takes the same values as the REST API's `ordering` parameter, as a comma-separated string or a list (e.g. `'-name'`).
* `limit` truncates the results to the given number of objects.
* The results are loaded in chunks as they're iterated, so long lists aren't held in memory. They provide `first()` and `count()`, and can be indexed and sliced. `count()` returns the number of matching objects, without applying `limit`.
* A feature may cap the number of objects a query can load. Loading more than that raises an error, unless a `limit` no greater than the cap is passed. Counting the results, `first()`, and indexes and slices within the cap aren't affected.

An unknown model, filter or ordering, or an invalid filter value, raises an error.

---

## TIME_ZONE

Default: `"UTC"`

The time zone NetBox will use when dealing with dates and times. It is recommended to use UTC time unless you have a specific need to use a local time zone. Please see the [list of available time zones](https://en.wikipedia.org/wiki/List_of_tz_database_time_zones).

---

## TRANSLATION_ENABLED

Default: `True`

Enables language translation for the user interface. (This parameter maps to Django's [USE_I18N](https://docs.djangoproject.com/en/stable/ref/settings/#std-setting-USE_I18N) setting.)
