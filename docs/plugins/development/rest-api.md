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

| Model Class           | Serializer Class                                       |
|-----------------------|--------------------------------------------------------|
| `PrimaryModel`        | `netbox.api.serializers.PrimaryModelSerializer`        |
| `OrganizationalModel` | `netbox.api.serializers.OrganizationalModelSerializer` |
| `NestedGroupModel`    | `netbox.api.serializers.NestedGroupModelSerializer`    |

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

!!! info "This behavior was introduced in NetBox v4.8."

Serializers return some values as native Python objects, which are converted to strings only when a response is rendered:

* IP addresses and prefixes (e.g. from `ipam.api.field_serializers.IPAddressField`) are netaddr `IPNetwork` objects.
* Dates and times (e.g. `created` and `last_updated`) are `date`, `datetime`, and `time` objects. This applies to every `DateField`, `DateTimeField`, and `TimeField` which doesn't set its own `format`, including those on plugin serializers.

Code which handles serialized data outside of NetBox's own response rendering must convert these values:

* To encode serialized data as JSON (e.g. with `json.dumps()` or `JsonResponse`), use `utilities.json.APIJSONEncoder`.
* To store serialized data or pass it on as a dictionary (e.g. in a `JSONField` or a background job's result), convert it first with `utilities.json.render_native_values()`, which returns a copy with these values rendered as strings.
* A view which sets its own `renderer_classes` should use `netbox.api.renderers.JSONRenderer` rather than REST framework's `JSONRenderer`.
* Tests which compare these values to strings should read them from `response.json()` rather than `response.data`.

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
