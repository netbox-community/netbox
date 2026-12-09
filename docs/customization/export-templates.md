# Export Templates

NetBox allows users to define custom templates that can be used when exporting objects. To create an export template, navigate to Customization > Export Templates.

Each export template is associated with a certain type of object. For instance, if you create an export template for VLANs, your custom template will appear under the "Export" button on the VLANs list. Each export template must have a name, and may optionally designate a specific export [MIME type](https://developer.mozilla.org/en-US/docs/Web/HTTP/Basics_of_HTTP/MIME_types) and/or file extension.

Export templates must be written in [Jinja2](https://jinja.palletsprojects.com/).

!!! note
    The name `table` is reserved for internal use.

!!! warning
    Export templates are rendered using user-submitted code, which may pose security risks under certain conditions. Only grant permission to create or modify export templates to trusted users.

The list of objects returned from the database when rendering an export template is stored in the `queryset` variable, which you'll typically want to iterate through using a `for` loop. Object properties can be access by name. For example:

```jinja2
{% for rack in queryset %}
Rack: {{ rack.name }}
Site: {{ rack.site.name }}
Height: {{ rack.u_height }}U
{% endfor %}
```

!!! warning "Deprecation Warning"
    The `queryset` variable and the model classes available in export templates (for example, `dcim.Device`) have been deprecated as of NetBox v4.8.0. Export templates can instead be rendered in restricted mode, selected by the [`TEMPLATE_RENDERING`](../configuration/system.md#template_rendering) configuration parameter, which will become the default in NetBox v5.0.

To access custom fields of an object within a template, use the `cf` attribute. For example, `{{ obj.cf.color }}` will return the value (if any) for a custom field named `color` on `obj`.

If you need to use the config context data in an export template, you'll should use the function `get_config_context` to get all the config context data. For example:

```
{% for server in queryset %}
{% set data = server.get_config_context() %}
{{ data.syslog }}
{% endfor %}
```

The `as_attachment` attribute of an export template controls its behavior when rendered. If true, the rendered content will be returned to the user as a downloadable file. If false, it will be displayed within the browser. (This may be handy e.g. for generating HTML content.)

A MIME type and file extension can optionally be defined for each export template. The default MIME type is `text/plain`.

## Restricted Rendering

When the [`TEMPLATE_RENDERING`](../configuration/system.md#template_rendering) configuration parameter selects `restricted` mode for export templates, or a template has restricted rendering enabled, templates are rendered in a restricted environment which permits access only to plain data, IP addresses, and dates and times, with the following context:

| Variable  | Description |
|-----------|-------------|
| `objects` | The exported objects, each holding its REST API representation, in place of `queryset`. Related objects and reverse relations (e.g. `site.devices`) are fetched as they're accessed, limited to those the user is permitted to view. |
| `user`    | A dictionary holding the `id`, `username`, `is_authenticated`, and `is_superuser` of the user exporting the objects |
| `query()` | A [function](../configuration/system.md#fetching-objects-with-query) which returns the objects matching the given REST API filters (e.g. `query('ipam.ipaddress', parent=prefix.prefix)`), limited to those the user is permitted to view |

A choice field (e.g. `site.status`) renders as its value and is equal to it (e.g. `site.status == 'active'`), as in legacy mode, and holds its label as `.label`. Otherwise it's a dict holding `value` and `label`, so string methods need `.value` (e.g. `site.status.value.startswith('pl')`). Sorting and grouping use its value. A list of related objects (e.g. `site.tags`) provides `all()`, `count()`, and `first()`.

Model classes (e.g. `dcim.Site`) aren't available, and each variable provided by a plugin is included only if its value can be serialized to JSON. A stored `finalize` environment parameter is ignored. Content which isn't served as an attachment is sent with a `Content-Security-Policy: sandbox; default-src 'none'` header, as image attachments are. Any scripts it contains don't run, and inline HTML output can't use inline styles or load images, stylesheets, or fonts.

In legacy mode, `objects` and `user` are also provided, so templates can be migrated one at a time before switching modes. Common changes needed when migrating a template:

| Legacy                                                                 | Restricted                                                                                    |
|------------------------------------------------------------------------|-----------------------------------------------------------------------------------------------|
| `{% for d in queryset %}`                                              | `{% for d in objects %}`                                                                      |
| `{{ d.cf.foo }}`                                                       | `{{ d.custom_fields.foo }}`                                                                   |
| `{{ d.get_absolute_url() }}`                                           | `{{ d.display_url }}`                                                                         |
| `{{ d.get_status_display() }}`                                         | `{{ d.status.label }}`                                                                        |
| `{{ d.get_config_context() }}`                                         | `{{ d.config_context }}`                                                                      |
| `{{ prefix.get_child_ips().filter(interface__name='Bu1').first() }}`   | `{{ query('ipam.ipaddress', parent=prefix.prefix, vrf_id=vrf_id, interface='Bu1').first() }}` |
| `{{ prefix.get_child_ranges().first() }}`                              | `{{ query('ipam.iprange', parent=prefix.prefix, vrf_id=vrf_id).first() }}`                    |
| `{% if prefix.tags.contains(extras.Tag.objects.get(slug='static')) %}` | `{% if 'static' in prefix.tags | map(attribute='slug') %}`                                   |
| `{{ prefix.get_utilization() }}`                                       | No equivalent (see [`TEMPLATE_RENDERING`](../configuration/system.md#template_rendering))     |

`get_child_ips()` and `get_child_ranges()` return only the objects in the prefix's VRF, so pass its ID as `vrf_id`, or `None` for the global table (e.g. `{% set vrf_id = prefix.vrf.id if prefix.vrf else None %}`). The exception is a container prefix in the global table, for which `get_child_ips()` returns IP addresses in any VRF: omit `vrf_id` to match it.

## REST API Integration

When it is necessary to provide authentication credentials (such as when [`LOGIN_REQUIRED`](../configuration/security.md#login_required) has been enabled), it is recommended to render export templates via the REST API. This allows the client to specify an authentication token. To render an export template via the REST API, make a `GET` request to the model's list endpoint and append the `export` parameter specifying the export template name. For example:

```
GET /api/dcim/sites/?export=MyTemplateName
```

Note that the body of the response will contain only the rendered export template content, as opposed to a JSON object or list.

## Example

Here's an example device export template that will generate a simple Nagios configuration from a list of devices.

```
{% for device in queryset %}{% if device.status and device.primary_ip %}define host{
        use                     generic-switch
        host_name               {{ device.name }}
        address                 {{ device.primary_ip.address.ip }}
}
{% endif %}{% endfor %}
```

The generated output will look something like this:

```
define host{
        use                     generic-switch
        host_name               switch1
        address                 192.0.2.1
}
define host{
        use                     generic-switch
        host_name               switch2
        address                 192.0.2.2
}
define host{
        use                     generic-switch
        host_name               switch3
        address                 192.0.2.3
}
```
