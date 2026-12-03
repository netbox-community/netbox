import io
import json
import logging
import random
import re
import string
from contextlib import contextmanager
from unittest.mock import patch

from django.contrib.auth.models import Permission
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import DEFAULT_DB_ALIAS, transaction
from django.utils.text import slugify
from PIL import Image

from core.models import ObjectType
from dcim.models import Device, DeviceRole, DeviceType, Manufacturer, Site
from extras.choices import CustomFieldTypeChoices
from extras.models import CustomField, Tag
from ipam.models import IPAddress
from users.models import User
from virtualization.models import Cluster, ClusterType, VirtualMachine


def post_data(data):
    """
    Take a dictionary of test data (suitable for comparison to an instance) and return a dict suitable for POSTing.
    """
    ret = {}

    for key, value in data.items():
        if value is None:
            ret[key] = ''
        elif type(value) in (list, tuple):
            if value and hasattr(value[0], 'pk'):
                # Value is a list of instances
                ret[key] = [v.pk for v in value]
            else:
                ret[key] = value
        elif hasattr(value, 'pk'):
            # Value is an instance
            ret[key] = value.pk
        else:
            ret[key] = str(value)

    return ret


def create_test_device(name, site=None, **attrs):
    """
    Convenience method for creating a Device (e.g. for component testing).
    """
    if site is None:
        site, _ = Site.objects.get_or_create(name='Site 1', slug='site-1')
    manufacturer, _ = Manufacturer.objects.get_or_create(name='Manufacturer 1', slug='manufacturer-1')
    devicetype, _ = DeviceType.objects.get_or_create(model='Device Type 1', manufacturer=manufacturer)
    devicerole, _ = DeviceRole.objects.get_or_create(name='Device Role 1', slug='device-role-1')
    device = Device.objects.create(name=name, site=site, device_type=devicetype, role=devicerole, **attrs)

    return device


def create_test_image(filename):
    """
    Convenience method for creating an uploaded PNG image file.
    """
    image = io.BytesIO()
    Image.new('RGB', (1, 1)).save(image, format='PNG')
    return SimpleUploadedFile(name=filename, content=image.getvalue(), content_type='image/png')


def create_test_virtualmachine(name):
    """
    Convenience method for creating a VirtualMachine.
    """
    cluster_type, _ = ClusterType.objects.get_or_create(name='Cluster Type 1', slug='cluster-type-1')
    cluster, _ = Cluster.objects.get_or_create(name='Cluster 1', type=cluster_type)
    virtual_machine = VirtualMachine.objects.create(name=name, cluster=cluster)

    return virtual_machine


def create_test_nat_ip_pair(
    real_address='10.0.0.10/32', nat_address='198.51.100.10/32', inside_interface=None, outside_interface=None
):
    """
    Convenience method for creating an inside IP and its NAT outside IP.

    Optionally, assign either address to an Interface or VMInterface.
    Returns (real_ip, nat_ip).
    """
    real_ip = IPAddress(address=real_address)
    if inside_interface is not None:
        real_ip.assigned_object = inside_interface
    real_ip.save()

    nat_ip = IPAddress(address=nat_address, nat_inside=real_ip)
    if outside_interface is not None:
        nat_ip.assigned_object = outside_interface
    nat_ip.save()

    return real_ip, nat_ip


def create_test_user(username='testuser', permissions=None):
    """
    Create a User with the given permissions.
    """
    user = User.objects.create_user(username=username)
    if permissions is None:
        permissions = ()
    for perm_name in permissions:
        app, codename = perm_name.split('.')
        perm = Permission.objects.get(content_type__app_label=app, codename=codename)
        user.user_permissions.add(perm)

    return user


def create_tags(*names):
    """
    Create and return a Tag instance for each name given.
    """
    tags = [Tag(name=name, slug=slugify(name)) for name in names]
    Tag.objects.bulk_create(tags)
    return tags


def extract_form_failures(content):
    """
    Given raw HTML content from an HTTP response, return a list of form errors.
    """
    FORM_ERROR_REGEX = r'<!-- FORM-ERROR (.*) -->'
    return re.findall(FORM_ERROR_REGEX, str(content))


@contextmanager
def disable_warnings(logger_name):
    """
    Temporarily suppress expected warning messages to keep the test output clean.
    """
    logger = logging.getLogger(logger_name)
    current_level = logger.level
    logger.setLevel(logging.ERROR)
    yield
    logger.setLevel(current_level)


@contextmanager
def disable_logging(level=logging.CRITICAL):
    """
    Temporarily suppress log messages at or below the specified level (default: critical).
    """
    # Capture the current disable level so it can be restored on exit (rather than assuming
    # NOTSET), which keeps nested calls well-behaved. The teardown runs inside a finally block so
    # logging is always restored even if the wrapped block raises.
    previous_level = logging.root.manager.disable
    logging.disable(level)
    try:
        yield
    finally:
        logging.disable(previous_level)


#
# Custom field testing
#

DUMMY_CF_DATA = {
    'text_field': 'foo123',
    'integer_field': 456,
    'decimal_field': 456.12,
    'boolean_field': True,
    'json_field': {'abc': 123},
}


def add_custom_field_data(form_data, model):
    """
    Create some custom fields for the model and add a value for each to the form data.

    Args:
        form_data: The dictionary of form data to be updated
        model: The model of the object the form seeks to create or modify
    """
    object_type = ObjectType.objects.get_for_model(model)
    custom_fields = (
        CustomField(type=CustomFieldTypeChoices.TYPE_TEXT, name='text_field', default='foo'),
        CustomField(type=CustomFieldTypeChoices.TYPE_INTEGER, name='integer_field', default=123),
        CustomField(type=CustomFieldTypeChoices.TYPE_DECIMAL, name='decimal_field', default=123.45),
        CustomField(type=CustomFieldTypeChoices.TYPE_BOOLEAN, name='boolean_field', default=False),
        CustomField(type=CustomFieldTypeChoices.TYPE_JSON, name='json_field', default='{"x": "y"}'),
    )
    CustomField.objects.bulk_create(custom_fields)
    for cf in custom_fields:
        cf.object_types.set([object_type])

    form_data.update({
        f'cf_{k}': v if type(v) is str else json.dumps(v)
        for k, v in DUMMY_CF_DATA.items()
    })


#
# Misc utilities
#

def get_random_string(length, charset=None):
    """
    Return a random string of the given length.
    """
    characters = string.ascii_letters + string.digits  # a-z, A-Z, 0-9
    return ''.join(random.choice(characters) for __ in range(length))


#
# Database routing
#

class UnpinnedQuery(Exception):
    """Raised when a query which should have been pinned to a connection is routed instead."""


class PinnedConnectionRouter:
    """
    Fails any read or write of the given models which is not pinned to an explicit database
    alias. Django consults DATABASE_ROUTERS only for queries which name no connection, so a
    signal handler which threads through the alias supplied by the signal never reaches
    this router. Each test leaves out the model being saved, as Django routes that save
    itself.
    """
    def __init__(self, *models):
        self.models = models

    def _check(self, model, **hints):
        if model in self.models:
            raise UnpinnedQuery(f"{model.__name__} query was routed rather than pinned to a connection")

    db_for_read = _check
    db_for_write = _check


#
# Transactions
#

@contextmanager
def simulate_autocommit(module, *aliases):
    """
    Make `module` report autocommit for the given connections (default: the default one), which TestCase cannot
    reach. Actual transaction handling is unchanged: use captureOnCommitCallbacks() to run deferred callbacks.
    """
    aliases = aliases or (DEFAULT_DB_ALIAS,)

    class AutocommitTransaction:
        def __getattr__(self, name):
            return getattr(transaction, name)

        def get_autocommit(self, using=None):
            return (using or DEFAULT_DB_ALIAS) in aliases or transaction.get_autocommit(using)

    with patch(f'{module}.transaction', AutocommitTransaction()):
        yield
