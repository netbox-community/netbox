import datetime
import decimal
import json

from django.core.serializers.json import DjangoJSONEncoder
from netaddr import IPAddress, IPNetwork
from rest_framework import ISO_8601, serializers
from rest_framework.utils.encoders import JSONEncoder

from utilities.datetime import datetime_from_timestamp

__all__ = (
    'API_NATIVE_VALUE_RENDERERS',
    'APIJSONEncoder',
    'ConfigJSONEncoder',
    'CustomFieldJSONEncoder',
    'JobLogDecoder',
    'render_native_values',
)

# Native values which REST API serializers return, mapped to the functions which render them for a response
# (datetime precedes date, its base class.) Dates and times are rendered by REST framework's own fields, in the current
# time zone.
API_NATIVE_VALUE_RENDERERS = {
    IPAddress: str,
    IPNetwork: str,
    datetime.datetime: serializers.DateTimeField(format=ISO_8601).to_representation,
    datetime.date: serializers.DateField(format=ISO_8601).to_representation,
    datetime.time: serializers.TimeField(format=ISO_8601).to_representation,
}


def _get_native_value_renderer(value):
    for value_type, renderer in API_NATIVE_VALUE_RENDERERS.items():
        if isinstance(value, value_type):
            return renderer
    return None


def render_native_values(data):
    """
    Return a copy of serialized data with its native values (e.g. IP addresses) rendered as they appear in REST API
    responses. Other values are unchanged.
    """
    # Plain scalars need no rendering
    if data is None or isinstance(data, (str, int, float)):
        return data
    if renderer := _get_native_value_renderer(data):
        return renderer(data)
    if isinstance(data, dict):
        return {key: render_native_values(value) for key, value in data.items()}
    if isinstance(data, (list, tuple)):
        return [render_native_values(item) for item in data]
    return data


class APIJSONEncoder(JSONEncoder):
    """
    Extend REST framework's JSON encoder to render the native values which serializers return (see
    API_NATIVE_VALUE_RENDERERS).
    """
    def default(self, obj):
        if renderer := _get_native_value_renderer(obj):
            return renderer(obj)
        return super().default(obj)


class CustomFieldJSONEncoder(DjangoJSONEncoder):
    """
    Override Django's built-in JSON encoder to save decimal values as JSON numbers.
    """
    def default(self, o):
        if isinstance(o, decimal.Decimal):
            return float(o)
        return super().default(o)


class ConfigJSONEncoder(DjangoJSONEncoder):
    """
    Override Django's built-in JSON encoder to serialize CustomValidator classes as strings.
    """
    def default(self, o):
        from extras.validators import CustomValidator

        if issubclass(type(o), CustomValidator):
            return type(o).__name__

        return super().default(o)


class JobLogDecoder(json.JSONDecoder):
    """
    Deserialize JobLogEntry timestamps.
    """
    def __init__(self, *args, **kwargs):
        kwargs['object_hook'] = self._deserialize_entry
        super().__init__(*args, **kwargs)

    def _deserialize_entry(self, obj: dict) -> dict:
        if obj.get('timestamp'):
            # Deserialize a timestamp string to a native datetime object
            try:
                obj['timestamp'] = datetime_from_timestamp(obj['timestamp'])
            except ValueError:
                pass
        return obj
