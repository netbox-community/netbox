# REST API

Plugins can declare custom endpoints on NetBox's REST API to retrieve or manipulate models or other data. These behave very similarly to views, except that instead of rendering arbitrary content using a template, data is returned in JSON format using a serializer.

Generally speaking, there aren't many NetBox-specific components to implementing REST API functionality in a plugin. NetBox employs the [Django REST Framework](https://www.django-rest-framework.org/) (DRF) for its REST API, and plugin authors will find that they can largely replicate the same patterns found in NetBox's implementation. Some brief examples are included here for reference.

## Code Layout

The recommended approach is to separate API serializers, views, and URLs into separate modules under the `api/` directory to keep things tidy, particularly for larger projects. The file at `api/__init__.py` can import the relevant components from each submodule to allow import all API components directly from elsewhere. However, this is merely a convention and not strictly required.

```no-highlight
project-name/
  - plugin_name/
    - api/
      - __init__.py
      - serializers.py
      - urls.py
      - views.py
    ...
```

## Serializers

### Model Serializers

Serializers are responsible for converting Python objects to JSON data suitable for conveying to consumers, and vice versa. NetBox provides the `NetBoxModelSerializer` class for use by plugins to handle the assignment of tags and custom field data. (These features can also be included ad hoc via the `CustomFieldModelSerializer` and `TaggableModelSerializer` classes.)

The default nested representation of an object is defined by the `brief_fields` attributes under the serializer's `Meta` class. (Older versions of NetBox required the definition of a separate nested serializer.)

When a serializer is used with `nested=True`, it resolves its input to an existing object and does not run its validators or `validate()` method.

In addition to the base NetBoxModelSerializer class, the following serializer classes are also available for subclasses of standard base models.

| Model Class             | Serializer Class                                       |
|-------------------------|--------------------------------------------------------|
| `PrimaryModel`          | `netbox.api.serializers.PrimaryModelSerializer`        |
| `OrganizationalModel`   | `netbox.api.serializers.OrganizationalModelSerializer` |
| `NestedLtreeGroupModel` | `netbox.api.serializers.NestedGroupModelSerializer`    |

#### Example

To create a serializer for a plugin model, subclass `NetBoxModelSerializer` in `api/serializers.py`. Specify the model class and the fields to include within the serializer's `Meta` class.

```python
# api/serializers.py
from rest_framework import serializers
from netbox.api.serializers import NetBoxModelSerializer
from my_plugin.models import MyModel

class MyModelSerializer(NetBoxModelSerializer):
    foo = SiteSerializer(nested=True, allow_null=True)

    class Meta:
        model = MyModel
        fields = ('id', 'foo', 'bar', 'baz')
        brief_fields = ('id', 'url', 'display', 'bar')
```

#### Optional Fields

!!! info "This feature was introduced in NetBox v4.8."

A serializer can declare fields which are rendered only when a client requests them with the `include` query parameter (or names them in `fields`). Typically these are lists of related child objects, declared with `RelatedObjectsField`, which takes the name of a reverse relation, a many-to-many field, or a `GenericRelation` on the model. List them in `Meta.optional_fields`, and not in `Meta.fields`.

```python
from netbox.api.fields import RelatedObjectsField

class MyModelSerializer(NetBoxModelSerializer):
    foo = SiteSerializer(nested=True, allow_null=True)
    widgets = RelatedObjectsField('widgets')

    class Meta:
        model = MyModel
        fields = ('id', 'foo', 'bar', 'baz')
        brief_fields = ('id', 'url', 'display', 'bar')
        optional_fields = ('widgets',)
```

`RelatedObjectsField` renders each related object in its brief format, using the serializer for the related model. It lists only the objects the requesting user is permitted to view, and the viewset prefetches them automatically. (A serializer instantiated without a request in its context, such as in a script, lists every related object.)

An optional field can also be a writable field declared on the serializer, such as a `SerializedPKRelatedField` for a many-to-many field. It accepts input on every write, but is rendered only on request.

#### Native Values

!!! info "This feature was introduced in NetBox v4.8."

Serializers represent IP addresses, prefixes, dates, and times as strings. Code which needs them as native Python objects can request this by setting `native_values` in the serializer's context:

```python
serializer = MyModelSerializer(instance, context={'request': request, 'native_values': True})
```

This affects the following fields:

* IP addresses and prefixes (`ipam.api.field_serializers.IPAddressField` and `IPNetworkField`, and `netbox.api.fields.IPNetworkSerializer`) are netaddr `IPNetwork` objects.
* Dates and times from `DateField`, `DateTimeField`, and `TimeField` fields on serializers which inherit from `NetBoxModelSerializer` or another of NetBox's base serializers are returned as the instance holds them, without formatting or parsing: normally as `date`, `datetime`, and `time` objects. A value assigned as a string (e.g. on an instance which hasn't been reloaded from the database) remains a string. Datetimes aren't converted to the configured time zone. A field which sets its own `format` keeps it. Dates and times within other fields, such as custom field data, are unaffected by this option.

Nested serializers declared as fields receive the option automatically. A serializer which instantiates another itself (e.g. for a `SerializerMethodField`) should pass its context on with `get_nested_serializer_context()`:

```python
from netbox.api.fields import get_nested_serializer_context

class MyModelSerializer(NetBoxModelSerializer):
    site = serializers.SerializerMethodField()

    def get_site(self, obj):
        serializer = SiteSerializer(obj.site, nested=True, context=get_nested_serializer_context(self.context))
        return serializer.data
```

## Viewsets

Just as in the user interface, a REST API view handles the business logic of displaying and interacting with NetBox objects. NetBox provides the `NetBoxModelViewSet` class, which extends DRF's built-in `ModelViewSet` to handle bulk operations and object validation.

Unlike the user interface, typically only a single view set is required per model: This view set handles all request types (`GET`, `POST`, `DELETE`, etc.).

### Example

To create a viewset for a plugin model, subclass `NetBoxModelViewSet` in `api/views.py`, and define the `queryset` and `serializer_class` attributes.

```python
# api/views.py
from netbox.api.viewsets import NetBoxModelViewSet
from my_plugin.models import MyModel
from .serializers import MyModelSerializer

class MyModelViewSet(NetBoxModelViewSet):
    queryset = MyModel.objects.all()
    serializer_class = MyModelSerializer
```

### Background Processing

Viewsets derived from `NetBoxModelViewSet` accept `?background=true` on bulk write requests, which defers the write to a background job and returns `HTTP 202 Accepted`. The job's result, including the serialized response body, is stored on the job record and is readable by any user permitted to view jobs.

If a viewset's response can contain a value that must not be retained, such as a secret returned only at creation time, disable background processing for that endpoint:

```python
class MyModelViewSet(NetBoxModelViewSet):
    queryset = MyModel.objects.all()
    serializer_class = MyModelSerializer
    background_enabled = False
```

A bulk write to that endpoint with `background=true` is then rejected with an `HTTP 400` response.

## Routers

Routers map URLs to REST API views (endpoints). NetBox does not provide any custom components for this; the [`DefaultRouter`](https://www.django-rest-framework.org/api-guide/routers/#defaultrouter) class provided by DRF should suffice for most use cases.

Routers should be exposed in `api/urls.py`. This file **must** define a variable named `urlpatterns`.

### Example

```python
# api/urls.py
from netbox.api.routers import NetBoxRouter
from .views import MyModelViewSet

router = NetBoxRouter()
router.register('my-model', MyModelViewSet)
urlpatterns = router.urls
```

This will make the plugin's view accessible at `/api/plugins/my-plugin/my-model/`.

!!! warning
    The examples provided here are intended to serve as a minimal reference implementation only. This documentation does not address authentication, performance, or myriad other concerns that plugin authors may need to address.
