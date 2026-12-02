# Export Templates

Export templates are used to render arbitrary data from a set of NetBox objects. For example, you might want to automatically generate a network monitoring service configuration from a list of device objects. See the [export templates documentation](../../customization/export-templates.md) for more information.

## Fields

### Name

The name of the export template. This will appear in the "export" dropdown list in the NetBox UI.

### Content Type

The type of NetBox object to which the export template applies.

### Data File

Template code may optionally be sourced from a remote [data file](../core/datafile.md), which is synchronized from a remote data source. When designating a data file, there is no need to specify local content for the template: It will be populated automatically from the data file.

### Template Code

Jinja2 template code for rendering the exported data.

!!! warning "Deprecation Warning"
    Use of `queryset` and model classes in template code has been deprecated as of NetBox v4.8.0, and is scheduled for removal in NetBox v5.0. See the [export templates documentation](../../customization/export-templates.md) for details.

### Environment Parameters

A dictionary of any additional parameters to pass when instantiating the [Jinja2 environment](https://jinja.palletsprojects.com/en/3.1.x/api/#jinja2.Environment). Jinja2 supports various optional parameters which can be used to modify its default behavior.

The `undefined` Jinja environment parameter, which must reference a Python class, can define a dotted path to the desired resource. For example:

```json
{
    "undefined": "jinja2.StrictUndefined"
}
```

!!! warning "Deprecation Warning"

    The `finalize` parameter has been deprecated as of NetBox v4.6.1, and is scheduled for removal in NetBox v5.0. It cannot be set on new or modified templates. Templates that already have it saved continue to honor it until then. Move any `finalize` logic into the template code itself.

### MIME Type

The MIME type to indicate in the response when rendering the export template (optional). Defaults to `text/plain`.

### File Name

The file name to give to the rendered export file (optional).

### File Extension

The file extension to append to the file name in the response (optional).

### As Attachment

If selected, the rendered content will be returned as a file attachment, rather than displayed directly in-browser (where supported).

### Restricted Rendering

If enabled, the template is rendered in [restricted mode](../../customization/export-templates.md#restricted-rendering), even where the [`TEMPLATE_RENDERING`](../../configuration/system.md#template_rendering) configuration parameter selects legacy mode. This allows templates to be converted to restricted mode one at a time. Where restricted mode is selected, it applies regardless of this setting.
