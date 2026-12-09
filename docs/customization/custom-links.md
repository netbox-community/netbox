# Custom Links

Custom links allow users to display arbitrary hyperlinks to external content within NetBox object views. These are helpful for cross-referencing related records in systems outside NetBox. For example, you might create a custom link on the device view which links to the current device in a Network Monitoring System (NMS).

Custom links are created by navigating to Customization > Custom Links. Each link is associated with a particular NetBox object type (site, device, prefix, etc.) and will be displayed on relevant views. Each link has display text and a URL, and data from the NetBox item being viewed can be included in the link using [Jinja template code](https://jinja.palletsprojects.com/en/stable/) through the variable `object`, and custom fields through `object.cf`.

For example, you might define a link like this:

* Text: `View NMS`
* URL: `https://nms.example.com/nodes/?name={{ object.name }}`

When viewing a device named Router4, this link would render as:

```no-highlight
<a href="https://nms.example.com/nodes/?name=Router4">View NMS</a>
```

Custom links appear as buttons in the top right corner of the page. Numeric weighting can be used to influence the ordering of links, and each link can be enabled or disabled individually.

!!! warning
    Custom links rely on user-created code to generate arbitrary HTML output, which may be dangerous. Only grant permission to create or modify custom links to trusted users.

## Context Data

The following context data is available within the template when rendering a custom link's text or URL.

| Variable  | Description                                                                                                       |
|-----------|-------------------------------------------------------------------------------------------------------------------|
| `object`  | The NetBox object being displayed                                                                                 |
| `debug`   | A boolean indicating whether debugging is enabled                                                                 |
| `request` | A sanitized subset of the current request (see below)                                                             |
| `user`    | The current user (if authenticated)                                                                   |
| `perms`   | The [permissions](https://docs.djangoproject.com/en/stable/topics/auth/default/#permissions) assigned to the user |

!!! warning "Deprecation Warning"
    Direct access to the in-memory objects provided as `object` and `user` has been deprecated as of NetBox v4.8.0. Custom links can instead be rendered in [restricted mode](#restricted-rendering), which will become the default in NetBox v5.0. Restricted mode can be selected for all links by the [`TEMPLATE_RENDERING`](../configuration/system.md#template_rendering) configuration parameter, or for individual links by their restricted rendering setting, so links can be converted one at a time. The variable names themselves are not deprecated, and many custom links will continue to work as before. `perms` and `debug` are not affected, and `request` only slightly (see [Restricted Rendering](#restricted-rendering)).

!!! note "Changed in NetBox v4.7"
    For security, `request` no longer exposes the full WSGI request object. Only a safe subset of attributes is available: `request.id`, `request.path`, `request.path_info`, `request.method`, `request.GET` (the query parameters), and `request.user` (the username). Sensitive data such as cookies, headers, and session state is no longer accessible from within a custom link template.

While most of the context variables listed above will have consistent attributes, the object will be an instance of the specific object being viewed when the link is rendered. Different models have different fields and properties, so you may need to some research to determine the attributes available for use within your template for a specific object type.

Checking the REST API representation of an object is generally a convenient way to determine what attributes are available. You can also reference the NetBox source code directly for a comprehensive list.

### Restricted Rendering

When the [`TEMPLATE_RENDERING`](../configuration/system.md#template_rendering) configuration parameter selects `restricted` mode for custom links, or a link has restricted rendering enabled, links are rendered in a restricted environment which permits access only to plain data, IP addresses, and dates and times, and the context changes as follows:

| Variable  | Description                                                                                                       |
|-----------|-------------------------------------------------------------------------------------------------------------------|
| `object`  | The object's REST API representation. Related objects are fetched as they're accessed (e.g. `object.device.tenant.group.slug`), limited to those the user is permitted to view. |
| `user`    | A dictionary holding the user's `id`, `username`, `is_authenticated`, and `is_superuser`                         |
| `query()` | A [function](../configuration/system.md#fetching-objects-with-query) which returns objects matching the given REST API filters (e.g. `query('ipam.ipaddress', device_id=object.id)`), limited to those the user is permitted to view. Loading more than `MAX_PAGE_SIZE` objects (1,000 if it's 0) from a query raises an error, unless a smaller `limit` is passed. |

A choice field (e.g. `object.status`) renders as its value and is equal to it (e.g. `object.status == 'active'`), as in legacy mode, and holds its label as `.label`. Otherwise it's a dict holding `value` and `label`, so string methods need `.value` (e.g. `object.status.value.startswith('pl')`). Sorting and grouping use its value. A list of related objects (e.g. `object.tags`) provides `all()`, `count()`, and `first()`.

`debug`, `perms`, and `request` are unchanged, except that `request.GET` holds the last value of each query parameter. In a table column, the objects on the current page are represented in a single batch.

Most links work the same in both modes. Common changes needed when migrating a link:

| Legacy                                  | Restricted                                    |
|-----------------------------------------|-----------------------------------------------|
| `{{ object.cf.foo }}`                   | `{{ object.custom_fields.foo }}`              |
| `{{ object.get_absolute_url() }}`       | `{{ object.display_url }}`                    |
| `{{ object.get_status_display() }}`     | `{{ object.status.label }}`                   |
| `{{ object.get_config_context() }}`     | `{{ object.config_context }}`                 |
| `{% if request.GET.tab %}`              | `{% if request.GET.get('tab') %}`             |

An undefined variable or attribute raises an error, even in a condition such as `{% if object.custom_fields.foo %}`. Unlike config and export templates, custom links have no environment parameters to change this. Test for an optional key with `.get()` or `is defined` (e.g. `{% if object.custom_fields.foo is defined %}`).

Some IPAM methods, such as `object.get_utilization()`, have [no equivalent](../configuration/system.md#template_rendering) in restricted mode.

## Conditional Rendering

Only links which render with non-empty text are included on the page. You can employ conditional Jinja2 logic to control the conditions under which a link gets rendered.

For example, if you only want to display a link for active devices, you could set the link text to

```jinja2
{% if object.status == 'active' %}View NMS{% endif %}
```

The link will not appear when viewing a device with any status other than "active."

As another example, if you wanted to show only devices belonging to a certain manufacturer, you could do something like this:

```jinja2
{% if object.device_type.manufacturer.name == 'Cisco' %}View NMS{% endif %}
```

The link will only appear when viewing a device with a manufacturer name of "Cisco."

## Link Groups

Group names can be specified to organize links into groups. Links with the same group name will render as a dropdown menu beneath a single button bearing the name of the group.

## Table Columns

Custom links can also be included in object tables by selecting the desired links from the table configuration form. When displayed, each link will render as a hyperlink for its corresponding object. When exported (e.g. as CSV data), each link render only its URL.
