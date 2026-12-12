# Security & Authentication Parameters

## ALLOWED_DATA_BACKENDS

!!! info "This parameter was introduced in NetBox v4.8."

Default: `None`

A list of the [data source](../models/core/datasource.md) backends available to users, identified by name (e.g. `['local', 'git']`). The names of the built-in backends are `local`, `git`, and `amazon-s3`; plugins may register others. If not defined, all registered backends are available. Set an empty list to disable data sources entirely.

Only allowed backends can be selected when creating a data source or changing its type, and only data sources using an allowed backend can be synchronized. Existing data sources whose backend isn't allowed remain in place and can still be edited (e.g. to disable them) or deleted, but scheduled synchronizations of these sources are skipped.

!!! note
    The REST API schema lists all registered backends. Creating a source with, or changing a source to, a disallowed backend is rejected. Existing sources can retain their type when edited.

---

## ALLOWED_URL_SCHEMES

!!! tip "Dynamic Configuration Parameter"

Default: `('file', 'ftp', 'ftps', 'http', 'https', 'irc', 'mailto', 'sftp', 'ssh', 'tel', 'telnet', 'tftp', 'vnc', 'xmpp')`

A list of permitted URL schemes referenced when rendering links within NetBox. This list is also enforced when validating the value of URL custom fields. Note that only the schemes specified in this list will be accepted: If adding your own, be sure to replicate all the default values as well (excluding those schemes which are not desirable).

!!! note
    Image sources (`<img src="...">`) are limited to HTTP(S) and relative URLs, subject to `ALLOWED_URL_SCHEMES`.

---

## AUTH_PASSWORD_VALIDATORS

This parameter acts as a pass-through for configuring Django's built-in password validators for local user accounts. These rules are applied whenever a user's password is created or updated to ensure that it meets minimum criteria such as length or complexity. The default configuration is shown below.

```python
AUTH_PASSWORD_VALIDATORS = [
    {
        "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
        "OPTIONS": {
            "min_length": 12,
        },
    },
    {
        "NAME": "utilities.password_validation.AlphanumericPasswordValidator",
    },
]
```

The default configuration enforces the follow criteria:

* A password must be at least 12 characters in length.
* A password must have at least one uppercase letter, one lowercase letter, and one numeric digit.

Although it is not recommended, the default validation rules can be disabled by setting `AUTH_PASSWORD_VALIDATORS = []` in the configuration file. For more detail on customizing password validation, please see [the Django documentation](https://docs.djangoproject.com/en/stable/topics/auth/passwords/#password-validation).

---

## CORS_ORIGIN_ALLOW_ALL

Default: `False`

If `True`, cross-origin resource sharing (CORS) requests will be accepted from all origins. If False, a whitelist will be used (see below).

---

## CORS_ORIGIN_WHITELIST

## CORS_ORIGIN_REGEX_WHITELIST

These settings specify a list of origins that are authorized to make cross-site API requests. Use
`CORS_ORIGIN_WHITELIST` to define a list of exact hostnames, or `CORS_ORIGIN_REGEX_WHITELIST` to define a set of regular 
expressions. (These settings have no effect if `CORS_ORIGIN_ALLOW_ALL` is `True`.) For example:

```python
CORS_ORIGIN_WHITELIST = [
    'https://example.com',
]
```

---

## CSRF_COOKIE_NAME

Default: `csrftoken`

The name of the cookie to use for the cross-site request forgery (CSRF) authentication token. See the [Django documentation](https://docs.djangoproject.com/en/stable/ref/settings/#csrf-cookie-name) for more detail.

---

## CSRF_COOKIE_SECURE

Default: `False`

If `True`, the cookie employed for cross-site request forgery (CSRF) protection will be marked as secure, meaning that it can only be sent across an HTTPS connection.

---

## CSRF_TRUSTED_ORIGINS

Default: `[]`

Defines a list of trusted origins for unsafe (e.g. `POST`) requests. This is a pass-through to Django's [`CSRF_TRUSTED_ORIGINS`](https://docs.djangoproject.com/en/stable/ref/settings/#csrf-trusted-origins) setting. Note that each host listed must specify a scheme (e.g. `http://` or `https://`).

```python
CSRF_TRUSTED_ORIGINS = (
    'http://netbox.local',
    'https://netbox.local',
)
```

---

## DATA_SOURCE_FOLLOW_SYMLINKS

!!! info "This parameter was introduced in NetBox v4.8."

Default: `True`

Determines whether [data source](../models/core/datasource.md) synchronization follows symbolic links to files. A symbolic link may point to a file outside of the data source, such as elsewhere on the NetBox server. This applies to all data source types, including symbolic links committed to a git repository.

!!! warning
    While this is enabled, anyone who can commit to a repository used as a data source can have NetBox store the contents of a local file (e.g. its own configuration, including `SECRET_KEY` and database credentials) as a data file. Unless every data source is fully trusted, consider setting this to `False`.

When set to `False`, symbolic links are ignored, and their targets are not synchronized. A previously synchronized file that is now reached through a symbolic link (or whose parent directory is now a symbolic link) is removed at the next synchronization.

Regardless of this setting, synchronization doesn't descend into symbolic links to directories when looking for new files.

For local data sources, which are read in place, symbolic links are detected separately from reading the files, so a file replaced by a symbolic link during synchronization may still be read. Data sources which are copied before synchronization (e.g. git repositories) aren't affected.

---

## DATA_SOURCE_LOCAL_PATHS

!!! info "This parameter was introduced in NetBox v4.8."

Default: `None`

A list of directories on the local filesystem from which [data sources](../models/core/datasource.md) may read. A local data source, or a git data source which clones a local repository, must use a path within one of these directories. When set to `None` (the default), any local path is permitted. Set this to an empty list to prohibit all local paths. (To disable local data sources entirely, omit `local` from [`ALLOWED_DATA_BACKENDS`](#allowed_data_backends).)

```python
DATA_SOURCE_LOCAL_PATHS = [
    '/opt/netbox-data',
]
```

Each entry must be an absolute path, given as a string or `pathlib.Path`. Paths are compared after resolving any symbolic links. While this parameter is set, files within a local data source which resolve to a location outside these directories (e.g. via a symbolic link) are not synchronized.

Data sources which already exist are also subject to this restriction. A data source whose path is not permitted can't be synchronized, and can be saved only while it's disabled, so it must be disabled or given a permitted path before any other change.

!!! note
    This parameter restricts only the paths which data sources read in place, and the paths of local git repositories (including any git directory, common directory, or alternates they reference, and any symbolic links within these). The parameter doesn't apply to the contents of data copied before synchronization (e.g. a cloned git repository), whose symbolic links may still point to any local file. To keep such data sources from reading local files, set [`DATA_SOURCE_FOLLOW_SYMLINKS`](#data_source_follow_symlinks) to `False`.

---

## DEFAULT_PERMISSIONS

Default:

```python
{
    'users.view_token': ({'user': '$user'},),
    'users.add_token': ({'user': '$user'},),
    'users.change_token': ({'user': '$user'},),
    'users.delete_token': ({'user': '$user'},),
}
```

This parameter defines object permissions that are applied automatically to _any_ authenticated user, regardless of what permissions have been defined in the database. By default, this parameter is defined to allow all users to manage their own API tokens, however it can be overriden for any purpose.

For example, to allow all users to create a device role beginning with the word "temp," you could configure the following:

```python
DEFAULT_PERMISSIONS = {
    'dcim.add_devicerole': (
        {'name__startswith': 'temp'},
    )
}
```

!!! warning
    Setting a custom value for this parameter will overwrite the default permission mapping shown above. If you want to retain the default mapping, be sure to reproduce it in your custom configuration.

---

## EXEMPT_VIEW_PERMISSIONS

Default: `[]` (Empty list)

A list of NetBox models to exempt from the enforcement of view permissions. Models listed here will be viewable by all users, both authenticated and anonymous.

List models in the form `<app>.<model>`. For example:

```python
EXEMPT_VIEW_PERMISSIONS = [
    'dcim.site',
    'dcim.region',
    'ipam.prefix',
]
```

To exempt _all_ models from view permission enforcement, set the following. (Note that `EXEMPT_VIEW_PERMISSIONS` must be an iterable.)

```python
EXEMPT_VIEW_PERMISSIONS = ['*']
```

!!! note
    Using a wildcard will not affect certain potentially sensitive models, such as user permissions. If there is a need to exempt these models, they must be specified individually.

---

## LOGIN_PERSISTENCE

Default: `False`

If `True`, the lifetime of a user's authentication session will be automatically reset upon each valid request. For example, if [`LOGIN_TIMEOUT`](#login_timeout) is configured to 14 days, and a user whose session is due to expire in five days makes a NetBox request (with a valid session cookie), the session's lifetime will be reset to 14 days.

Note that enabling this setting causes NetBox to update a user's session in the database (or file, as configured per [`SESSION_FILE_PATH`](#session_file_path)) with each request, which may introduce significant overhead in very active environments. It also permits an active user to remain authenticated to NetBox indefinitely.

---

## LOGIN_REQUIRED

!!! warning "Legacy Configuration Parameter"
    The `LOGIN_REQUIRED` configuration parameter is deprecated and will be removed in NetBox v5.0. Unauthenticated access to the application will no longer be supported once this configuration parameter is removed.

Default: `True`

When enabled, only authenticated users are permitted to access any part of NetBox. Disabling this will allow unauthenticated users to access most areas of NetBox (but not make any changes).

---

## LOGIN_TIMEOUT

Default: `None`

The lifetime (in seconds) of the authentication cookie issued to a NetBox user upon login. If set to `None` (the default), Django's [`SESSION_COOKIE_AGE`](https://docs.djangoproject.com/en/stable/ref/settings/#session-cookie-age) is used, which defaults to two weeks (1,209,600 seconds).

---

## LOGIN_FORM_HIDDEN

Default: `False`

Option to hide the login form when only SSO authentication is in use. 

!!! warning
    If the SSO provider is unreachable, login to NetBox will be impossible if this option is enabled. The only recourse is to disable it in the local configuration and restart the NetBox service.

---

## LOGOUT_REDIRECT_URL

Default: `'home'`

The view name or URL to which a user is redirected after logging out.

---

## PERMISSIONS_POLICY

Default:

```python
PERMISSIONS_POLICY = {
    'camera': [],
    'microphone': [],
    'geolocation': [],
    'payment': [],
    'usb': [],
    'hid': [],
    'serial': [],
    'bluetooth': [],
}
```

Defines the `Permissions-Policy` header sent with HTML responses, which controls which browser features NetBox pages may use. See the [MDN documentation](https://developer.mozilla.org/en-US/docs/Web/HTTP/Reference/Headers/Permissions-Policy) for the syntax and the list of features.

Your dictionary replaces the default entirely, so copy the default and edit it. For example, to re-allow the camera for NetBox's own origin:

```python
PERMISSIONS_POLICY = {
    'camera': ['self'],
    'microphone': [],
    'geolocation': [],
    'payment': [],
    'usb': [],
    'hid': [],
    'serial': [],
    'bluetooth': [],
}
```

Set `PERMISSIONS_POLICY = {}` to send no header. Values are checked at startup, and Django's quoted `CSP.SELF` is not accepted here.

---

## SCRIPTS_ENABLED

!!! info "This parameter was introduced in NetBox v4.8."

!!! warning "Deprecation Warning"
    The custom scripts functionality has been deprecated beginning in NetBox v4.7, and is scheduled for removal in NetBox v5.0. This parameter will be removed along with it.

Default: `True`

Set this to `False` to disable NetBox's built-in [custom scripts](../customization/custom-scripts.md). This setting does not affect scripts provided by plugins. While disabled:

* Scripts are removed from the navigation menu, and the script views and REST API endpoints return a 404 response.
* Script modules can't be created, either by upload or from a data source. Script modules aren't updated when their data sources are synchronized.
* The script action type is unavailable for event rules. Existing event rules which run a script are skipped, and a warning is logged.
* Scheduled and queued script jobs fail without running. Recurring jobs remain scheduled and fail at each occurrence, subject to their configured notification policy.
* The `runscript` management command exits with an error.

Existing script modules, scripts, and job results are retained, so setting this back to `True` restores them.

---

## SECURE_CSP

Default: `{}`

Defines a Content Security Policy (CSP) to be sent with every response in the `Content-Security-Policy` header. This is a pass-through to Django's [`SECURE_CSP`](https://docs.djangoproject.com/en/stable/ref/settings/#secure-csp) setting: directives are mapped to lists of sources, using the constants in `django.utils.csp.CSP`. Include `CSP.NONCE` in a directive to have a fresh nonce generated for each request, which is added to the header whenever the rendered page uses it. If empty (the default), no header is sent.

```python
from django.utils.csp import CSP

SECURE_CSP = {
    'default-src': [CSP.SELF],
    'script-src': [CSP.SELF, CSP.NONCE],
}
```

---

## SECURE_CSP_REPORT_ONLY

Default: `{}`

Defines a Content Security Policy to be sent in the `Content-Security-Policy-Report-Only` header. The browser reports violations of this policy without blocking anything, which makes it useful for testing a policy before enforcing it with [`SECURE_CSP`](#secure_csp). This is a pass-through to Django's [`SECURE_CSP_REPORT_ONLY`](https://docs.djangoproject.com/en/stable/ref/settings/#secure-csp-report-only) setting, and takes the same form as `SECURE_CSP`. If empty (the default), no header is sent.

---

## SECURE_HSTS_INCLUDE_SUBDOMAINS

Default: `False`

If `True`, the `includeSubDomains` directive will be included in the HTTP Strict Transport Security (HSTS) header. This directive instructs the browser to apply the HSTS policy to all subdomains of the current domain.

---

## SECURE_HSTS_PRELOAD

Default: `False`

If `True`, the `preload` directive will be included in the HTTP Strict Transport Security (HSTS) header. This directive instructs the browser to preload the site in HTTPS. Browsers that use the HSTS preload list will force the site to be accessed via HTTPS even if the user types HTTP in the address bar.

---

## SECURE_HSTS_SECONDS

Default: `0`

If set to a non-zero integer value, the SecurityMiddleware sets the HTTP Strict Transport Security (HSTS) header on all responses that do not already have it. This will instruct the browser that the website must be accessed via HTTPS, blocking any HTTP request.

---

## SECURE_SSL_REDIRECT

Default: `False`

If `True`, all non-HTTPS requests will be automatically redirected to use HTTPS.

!!! warning
    Ensure that your frontend HTTP daemon has been configured to forward the HTTP scheme correctly before enabling this option. An incorrectly configured frontend may result in a looping redirect.

---

## SESSION_COOKIE_NAME

Default: `sessionid`

The name used for the session cookie. See the [Django documentation](https://docs.djangoproject.com/en/stable/ref/settings/#session-cookie-name) for more detail.

---

## SESSION_COOKIE_SECURE

Default: `False`

If `True`, the cookie employed for session authentication will be marked as secure, meaning that it can only be sent across an HTTPS connection.

---

## SESSION_FILE_PATH

Default: `None`

HTTP session data is used to track authenticated users when they access NetBox. By default, NetBox stores session data in its PostgreSQL database. However, this inhibits authentication to a standby instance of NetBox without write access to the database. Alternatively, a local file path may be specified here and NetBox will store session data as files instead of using the database. Note that the NetBox system user must have read and write permissions to this path.
