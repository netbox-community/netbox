# Jinja Config Templates

!!! info "This feature was introduced in NetBox v4.7."

NetBox uses [Jinja](https://jinja.palletsprojects.com/) to render [configuration templates](../../features/configuration-rendering.md). Plugins can extend this rendering pipeline in two complementary ways:

1. **Register custom filters** — make new template filters available by name in every config template.
2. **Inject context variables** — add extra variables that are available inside every config template and export template render.

---

## Registering Jinja Filters

### Via `jinja_env.py` (auto-discovery)

Create a file named `jinja_env.py` in your plugin root and expose a dict called `filters`. NetBox will auto-discover and register it when the plugin loads.

```python title="my_plugin/jinja_env.py"
def prefix_list(device):
    """Return all prefixes assigned to a device's interfaces."""
    return [
        str(ip.address)
        for iface in device.interfaces.all()
        for ip in iface.ip_addresses.all()
    ]

filters = {
    'prefix_list': prefix_list,
}
```

The filter is then available in any config template:

```jinja2
{% for prefix in device | prefix_list %}
  network {{ prefix }}
{% endfor %}
```

### Via `register_jinja_filters()`

You can also register filters programmatically inside your plugin's `ready()` method:

```python title="my_plugin/__init__.py"
from netbox.plugins import PluginConfig

class MyPluginConfig(PluginConfig):
    name = 'my_plugin'
    # ...

    def ready(self):
        super().ready()
        from netbox.plugins.registration import register_jinja_filters
        from .jinja_env import filters
        register_jinja_filters(filters)
```

`register_jinja_filters()` accepts a `dict` mapping filter names to callables. It raises `TypeError` if passed a non-dict or if any value is not callable.

### Precedence

The full filter precedence from lowest to highest is: **NetBox built-in filters** (e.g. `env`) → **plugin-registered filters** → **instance [`JINJA_FILTERS`](../../configuration/system.md#jinja_filters)**. Instance-level filters always win, so site admins can override anything without touching a plugin.

If two plugins register a filter with the same name, the later-loaded plugin's version wins and NetBox will log a warning.

For example, if `my_plugin` registers a `prefix_list` filter but a site needs different behaviour, the operator can replace it in `configuration.py` without touching the plugin:

```python title="configuration.py"
def prefix_list(device):
    # Site-local override: include only loopback prefixes
    return [
        str(ip.address)
        for iface in device.interfaces.filter(type='loopback')
        for ip in iface.ip_addresses.all()
    ]

JINJA_FILTERS = {
    'prefix_list': prefix_list,
}
```

### Restricted Rendering

When templates are rendered in [restricted mode](../../configuration/system.md#template_rendering), filters receive the same values as the template. An object is a read-only, dictionary-like representation of its REST API data (e.g. `device['name']` or `device['interfaces']`) rather than a model instance, so model attributes and methods such as `device.interfaces.filter()` aren't available, and the filter above would fail. Return plain data, such as strings, numbers, lists, and dictionaries: a restricted template can't access the attributes of other objects, such as model instances.

Filters themselves run outside the sandbox, so a filter which queries the database isn't limited to the objects the rendering user is permitted to view.

To support both modes, have the template pass an object's ID (e.g. `{{ device.id | loopback_addresses }}`), and look up the data from it:

```python
from ipam.models import IPAddress

def loopback_addresses(device_id):
    return [
        str(ip.address)
        for ip in IPAddress.objects.filter(interface__device_id=device_id, interface__type='virtual')
    ]
```

---

## Injecting Context Variables

Override `get_jinja_context()` in your `PluginConfig` subclass to inject additional variables into every config template and export template render context.

```python title="my_plugin/__init__.py"
from netbox.plugins import PluginConfig

class MyPluginConfig(PluginConfig):
    name = 'my_plugin'
    # ...

    def get_jinja_context(self):
        from .utils import MyNamespace
        return {
            'my_plugin': MyNamespace(),
        }
```

The returned dict is merged into the template context, so `my_plugin` becomes available by name inside every config template and export template:

```jinja2
{% set records = my_plugin.lookup(device.name) %}
```

!!! warning "Startup cost"
    `get_jinja_context()` is called on **every** config template and export template render, not once at startup. Keep it fast. Defer expensive lookups to the object you return rather than performing them in `get_jinja_context()` itself.

!!! note "Conflict avoidance"
    Choose context variable names that are unlikely to collide with NetBox's built-in template variables (`device`, `queryset`, etc.) or with those contributed by other plugins. Prefixing with your plugin name is strongly recommended.

    In addition, avoid top-level app-label names (`dcim`, `ipam`, `virtualization`, etc.). The auto-populated template context maps each app label to a dict of its public model classes; returning a key like `'dcim'` from `get_jinja_context()` will silently replace that entire namespace.

!!! note "No per-render context"
    `get_jinja_context()` receives no arguments — it has no access to the object being rendered or the caller-supplied context. It is intended for plugin-global namespaces (e.g. a lazily-evaluated query helper). Per-object logic belongs in the template itself or in a custom filter.

!!! note "Restricted rendering"
    When templates are rendered in [restricted mode](../../configuration/system.md#template_rendering), only values which can be serialized to JSON (e.g. strings, numbers, lists, and dictionaries) are included. Values are converted as if serialized to JSON, so IP addresses and dates are received as strings. Others, such as the namespace object above, are omitted, and a warning is logged.

---

## Rendering Configurations

!!! info "This feature was introduced in NetBox v4.8."

Devices and virtual machines provide two methods for rendering their configuration outside of a web request, for example from a background job, a custom script, or a management command. For the same template and extra context, these produce the same output as the "Render Config" tab in the UI and the `render-config` REST API endpoint.

### `render_config(config_template=None, extra_context=None, user=None)`

Renders and returns the object's configuration as text. If `config_template` is not given, the template is resolved from the object, its role, or its platform (in that order). Returns `None` if no template applies. Rendering errors are raised to the caller.

When config templates are rendered in [restricted mode](../../features/configuration-rendering.md#restricted-rendering), the template runs on behalf of `user`, which is required (rendering without it raises a `ValueError`): related objects and `query()` results are limited to those the user is permitted to view. Objects, querysets, and related managers passed in `extra_context` (including in lists and dictionaries) are represented in the same way as the rendered object and its related objects. A sliced queryset (e.g. `device.interfaces.all()[:5]`) takes the same slice of the objects the user is permitted to view. Each object in a list is loaded on its own, so pass many objects as a queryset, which is loaded in batches. A values queryset (e.g. `Device.objects.values_list('name', flat=True)`) is passed as its values. IP addresses, dates and times are passed as they are, and other values are converted to plain data.

```python
from dcim.models import Device
from users.models import User

device = Device.objects.get(name='router1')
user = User.objects.get(username='automation')
config = device.render_config(extra_context={'deploy_id': 42}, user=user)
```

!!! tip "Rendering many objects"
    Resolving each object's config template, and computing any config context that isn't cached, can take extra queries per object. When rendering many objects, preload the template relationships and annotate the queryset so that both are fetched in the same query:

    ```python
    devices = (
        Device.objects
        .select_related('config_template', 'role__config_template', 'platform__config_template')
        .annotate_config_context_data(only_invalidated=True)
    )

    user = User.objects.get(username='automation')
    for device in devices:
        config = device.render_config(user=user)
    ```

    In restricted mode, each object is also loaded and serialized to its REST API representation for the template, which preloading doesn't avoid.

### `get_render_context(extra_context=None)`

Returns the context used to render the object's config template: its [config context](../../features/context-data.md) data, then any extra context, then the object itself under its model name (`device` or `virtualmachine`). The object always takes precedence, so extra context can't replace it.

!!! note "Permissions"
    Neither method checks permissions on the object being rendered, even in restricted mode. If you render a configuration on behalf of a user, confirm that the user has the `render_config` and `view` permissions for the object, as the UI and REST API do. If you pass a `config_template` the user selected, also confirm that they have `view` permission for that template. Likewise, confirm that the user has `view` permission for any objects you pass in `extra_context`. In restricted mode, querysets of objects are limited to the objects the user may view, but individual objects and values querysets aren't checked.
