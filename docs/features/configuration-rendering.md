# Configuration Rendering

One of the critical aspects of operating a network is ensuring that every network node is configured correctly. By leveraging configuration templates and [context data](./context-data.md), NetBox can render complete configuration files for each device on your network.

```mermaid
flowchart TD
    ConfigContext & ConfigTemplate --> Config{{Rendered configuration}}

click ConfigContext "../../models/extras/configcontext/"
click ConfigTemplate "../../models/extras/configtemplate/"
```

## Configuration Templates

Configuration templates are written in the [Jinja2 templating language](https://jinja.palletsprojects.com/), and may be automatically populated from remote data sources. Context data is applied to a template during rendering to output a complete configuration file. Below is an example Jinja2 template which renders a simple network switch configuration file.

```jinja2
{% extends 'base.j2' %}

{% block content %}
    system {
        host-name {{ device.name }};
        domain-name example.com;
        time-zone UTC;
        authentication-order [ password radius ];
        ntp {
            {% for server in ntp_servers %}
                server {{ server }};
            {% endfor %}
        }
    }
    {% for interface in device.interfaces.all() %}
        {% include 'common/interface.j2' %}
    {% endfor %}
{% endblock %}
```

When rendered for a specific NetBox device, the template's `device` variable will be populated with the device instance, and `ntp_servers` will be pulled from the device's available context data. The resulting output will be a valid configuration segment that can be applied directly to a compatible network device.

### Context Data

The object for which the configuration is being rendered is made available as template context as `device` or `virtualmachine` for devices and virtual machines, respectively. The object's [config context](./context-data.md) data is merged into the top level of the context, along with any data passed when rendering through the REST API.

#### Legacy Rendering

By default, `device` and `virtualmachine` are live object instances, and NetBox model classes can be accessed by the app or plugin in which they reside. For example:

```
There are {{ dcim.Site.objects.count() }} sites.
```

!!! warning "Deprecation Warning"
    Access to live objects in config templates, through model classes (for example, `dcim.Site`) and through the `device` and `virtualmachine` objects, has been deprecated as of NetBox v4.8.0. Config templates can instead be rendered in restricted mode, selected by the [`TEMPLATE_RENDERING`](../configuration/system.md#template_rendering) configuration parameter, which will become the default in NetBox v5.0. Config context data and data passed through the REST API are not affected.

#### Restricted Rendering

When the [`TEMPLATE_RENDERING`](../configuration/system.md#template_rendering) configuration parameter selects `restricted` mode for config templates, or a template has restricted rendering enabled, templates are rendered in a restricted environment which permits access only to plain data, IP addresses, and dates and times:

* `device` and `virtualmachine` hold the object's REST API representation. Related objects and reverse relations (e.g. `device.interfaces`) are fetched as they're accessed, limited to those the requesting user is permitted to view.
* A choice field (e.g. `device.status`) renders as its value and is equal to it (e.g. `device.status == 'active'`), as in legacy mode, and holds its label as `.label`. Otherwise it's a dict holding `value` and `label`, so string methods need `.value` (e.g. `device.status.value.startswith('pl')`). Sorting and grouping use its value. A list of related objects (e.g. `device.tags`) provides `all()`, `count()`, and `first()`.
* Config context data and REST API request data are unchanged.
* Model classes aren't available. Use the [`query()`](../configuration/system.md#fetching-objects-with-query) function instead, which returns the objects matching the given REST API filters, limited to those the user is permitted to view. For example:

```
There are {{ query('dcim.site').count() }} sites.
```

Each variable provided by a plugin is included only if its value can be serialized to JSON, and a stored `finalize` environment parameter is ignored. The "Context Data" panel on an object's Render Config tab shows the context in this form, with related objects in their brief representation. Common changes needed when migrating a template:

| Legacy                                   | Restricted                                        |
|------------------------------------------|---------------------------------------------------|
| `{% for i in device.interfaces.all() %}` | Unchanged (or `{% for i in device.interfaces %}`) |
| `{{ device.cf.foo }}`                    | `{{ device.custom_fields.foo }}`                  |
| `{{ device.get_status_display() }}`      | `{{ device.status.label }}`                       |
| `{{ device.interfaces.all()[0].name }}`  | `{{ device.interfaces.first().name }}`            |
| `{{ dcim.Site.objects.count() }}`        | `{{ query('dcim.site').count() }}`                |

Some IPAM methods, such as `prefix.get_first_available_ip()`, have [no equivalent](../configuration/system.md#template_rendering) in restricted mode.

!!! warning "Permissions of the rendering user"
    In restricted mode, objects which the rendering user isn't permitted to view are left out of the rendered configuration without an error. For example, an interface's IP addresses which the user can't view are omitted, and the configuration renders as though they weren't assigned. Ensure that every user who renders configurations, including the accounts behind API tokens used by automation, can view all of the objects the template reads.

## Rendering Templates

### Device Configurations

NetBox provides a REST API endpoint specifically for rendering the default configuration template for a specific device. This is accomplished by sending a POST request to the device's unique URL, optionally including additional context data.

```no-highlight
curl -X POST \
-H "Authorization: Bearer $TOKEN" \
-H "Content-Type: application/json" \
-H "Accept: application/json; indent=4" \
http://netbox:8000/api/dcim/devices/123/render-config/ \
--data '{
  "extra_data": "abc123"
}'
```

This request will trigger resolution of the device's preferred config template in the following order:

* The config template assigned to the individual device
* The config template assigned to the device's role
* The config template assigned to the device's platform

If no config template has been assigned to any of these three objects, the request will fail.

The configuration can be rendered as JSON or as plaintext by setting the `Accept:` HTTP header. For example:

* `Accept: application/json`
* `Accept: text/plain`

### Overriding the Config Template

To render a specific config template against a device's context data - rather than the template resolved via the fallback chain above — include `config_template_id` in the request body:

```no-highlight
curl -X POST \
-H "Authorization: Bearer $TOKEN" \
-H "Content-Type: application/json" \
-H "Accept: application/json; indent=4" \
http://netbox:8000/api/dcim/devices/123/render-config/ \
--data '{
  "config_template_id": 42
}'
```

This is useful for rendering partial or alternative templates against a device's assembled context without changing any stored assignments. Any additional keys in the request body are passed into the template as context variables alongside the device's own config context data, as with standard rendering:

```no-highlight
--data '{
  "config_template_id": 42,
  "environment": "staging"
}'
```

!!! note "Permissions"
    Overriding the config template requires the requesting user to have `view` permission for the "Extras > Config Template" object type in addition to the `render_config` permission on the device.

The same override is available in the UI by appending `config_template_id` as a query parameter to the device's render config URL:

```no-highlight
/dcim/devices/123/render-config/?config_template_id=42
```

### General Purpose Use

NetBox config templates can also be rendered without being tied to any specific device, using a separate general purpose REST API endpoint. Any data included with a POST request to this endpoint will be passed as context data for the template.

```no-highlight
curl -X POST \
-H "Authorization: Bearer $TOKEN" \
-H "Content-Type: application/json" \
-H "Accept: application/json; indent=4" \
http://netbox:8000/api/extras/config-templates/123/render/ \
--data '{
  "foo": "abc",
  "bar": 123
}'
```

!!! note "Permissions"
    Rendering configuration templates via the REST API requires appropriate permissions for the relevant object type:

    * To render a device's configuration via `/api/dcim/devices/{id}/render-config/`, assign a permission for "DCIM > Device" with the `render_config` action.
    * To render a virtual machine's configuration via `/api/virtualization/virtual-machines/{id}/render-config/`, assign a permission for "Virtualization > Virtual Machine" with the `render_config` action.
    * To render a config template directly via `/api/extras/config-templates/{id}/render/`, assign a permission for "Extras > Config Template" with the `render` action.
