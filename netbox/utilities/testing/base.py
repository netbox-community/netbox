import json
from contextlib import contextmanager

from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.contrib.postgres.fields import ArrayField, RangeField
from django.core.exceptions import FieldDoesNotExist
from django.db import transaction
from django.db.models import DateField, DateTimeField, JSONField, ManyToManyField, ManyToManyRel
from django.forms.models import model_to_dict
from django.test import Client, override_settings
from django.test import TestCase as _TestCase
from netaddr import IPNetwork
from taggit.managers import TaggableManager

from core.choices import ObjectChangeActionChoices
from core.models import ObjectType
from users.models import ObjectPermission, User
from utilities.data import ranges_to_string
from utilities.object_types import object_type_identifier
from utilities.permissions import resolve_permission_type

from .utils import DUMMY_CF_DATA, extract_form_failures

__all__ = (
    'ModelTestCase',
    'TestCase',
)


# Store test client sessions in signed cookies rather than the database, which spares each test the several
# queries otherwise needed to log in its user
@override_settings(SESSION_ENGINE='django.contrib.sessions.backends.signed_cookies')
class TestCase(_TestCase):
    user_permissions = ()

    def setUp(self):

        # Create the test user and assign permissions
        self.user = User.objects.create_user(username='testuser')
        self.add_permissions(*self.user_permissions)

        # Initialize the test client
        self.client = Client()
        self.client.force_login(self.user)

    @contextmanager
    def cleanupSubTest(self, **params):
        """
        Context manager that wraps subTest with automatic cleanup.
        All database changes within the context will be rolled back.
        """
        sid = transaction.savepoint_create()

        try:
            with self.subTest(**params):
                yield
        finally:
            transaction.savepoint_rollback(sid)

    def assertSnapshotsTaken(self):
        """
        Context manager asserting that every object updated within a request had snapshot() called on it first,
        rather than having its pre-change data read back from the database.
        """
        return self.assertNoLogs('netbox.models.features', level='WARNING')

    #
    # Permissions management
    #

    def add_permissions(self, *names):
        """
        Assign a set of permissions to the test user. Accepts permission names in the form <app>.<action>_<model>.
        """
        for name in names:
            object_type, action = resolve_permission_type(name)
            obj_perm = ObjectPermission(name=name, actions=[action])
            obj_perm.save()
            obj_perm.users.add(self.user)
            obj_perm.object_types.add(object_type)

    def remove_permissions(self, *names):
        """
        Remove a set of permissions from the test user. Accepts permission names in the form <app>.<action>_<model>.
        """
        for name in names:
            object_type, action = resolve_permission_type(name)
            ObjectPermission.objects.filter(
                actions__contains=[action], object_types=object_type, users=self.user
            ).delete()

    #
    # Custom assertions
    #

    def assertObjectChange(self, objectchange, *, action, message=None):
        """
        Assert that an ObjectChange record has the expected attributes. If message is provided, it will be
        compared against objectchange.message.
        """
        # Verify the change action (create, update, delete)
        self.assertEqual(objectchange.action, action)

        # Verify the changelog message if provided
        if message is not None:
            self.assertEqual(objectchange.message, message)

        # Verify pre/postchange data presence and integrity based on action type
        if action == ObjectChangeActionChoices.ACTION_CREATE:
            self.assertIsNone(objectchange.prechange_data, "Expected prechange_data to be None for a create")
            self.assertIsNotNone(objectchange.postchange_data, "Expected postchange_data to be populated for a create")
        elif action == ObjectChangeActionChoices.ACTION_UPDATE:
            self.assertIsNotNone(objectchange.prechange_data, "Expected prechange_data to be populated for an update")
            self.assertIsNotNone(objectchange.postchange_data, "Expected postchange_data to be populated for an update")
            self.assertNotEqual(objectchange.prechange_data, objectchange.postchange_data)
        elif action == ObjectChangeActionChoices.ACTION_DELETE:
            self.assertIsNotNone(objectchange.prechange_data, "Expected prechange_data to be populated for a delete")
            self.assertIsNone(objectchange.postchange_data, "Expected postchange_data to be None for a delete")

    def assertHttpStatus(self, response, expected_status):
        """
        TestCase method. Provide more detail in the event of an unexpected HTTP response.
        """
        err_message = None
        # Construct an error message only if we know the test is going to fail
        if response.status_code != expected_status:
            if hasattr(response, 'data'):
                # REST API response; pass the response data through directly
                err = response.data
            else:
                # Attempt to extract form validation errors from the response HTML
                form_errors = extract_form_failures(response.content)
                err = form_errors or response.content or 'No data'
            err_message = f"Expected HTTP status {expected_status}; received {response.status_code}: {err}"
        self.assertEqual(response.status_code, expected_status, err_message)

    def assertNotCacheable(self, response):
        """
        TestCase method. Assert that a response instructs the browser not to persist its content
        to the local cache. Views which render potentially sensitive content (e.g. the contents of
        a synced data file) must not be written to the browser's cache, where they would remain
        readable after the session has ended.
        """
        cache_control = response.headers.get('Cache-Control', '')
        self.assertIn(
            'no-store',
            cache_control,
            f"Expected a no-store cache directive; received Cache-Control: '{cache_control}'"
        )


class ModelTestCase(TestCase):
    """
    Parent class for TestCases which deal with models.
    """
    model = None

    def setUp(self):
        super().setUp()
        self.enterContext(self.assertSnapshotsTaken())

    def _get_queryset(self):
        """
        Return a base queryset suitable for use in test methods.
        """
        return self.model.objects.all()

    def prepare_instance(self, instance):
        """
        Test cases can override this method to perform any necessary manipulation of an instance prior to its evaluation
        against test data. For example, it can be used to decrypt a Secret's plaintext attribute.
        """
        return instance

    def model_to_dict(self, instance, fields, api=False):
        """
        Return a dictionary representation of an instance.
        """
        # Prepare the instance and call Django's model_to_dict() to extract all fields
        model_dict = model_to_dict(self.prepare_instance(instance), fields=fields)

        # Map any additional (non-field) instance attributes that were specified
        for attr in fields:
            if hasattr(instance, attr) and attr not in model_dict:
                model_dict[attr] = getattr(instance, attr)

        for key, value in list(model_dict.items()):
            try:
                field = instance._meta.get_field(key)
            except FieldDoesNotExist:
                # Attribute is not a model field
                continue

            # Handle ManyToManyFields
            if value and (
                type(field) in (ManyToManyField, ManyToManyRel) or isinstance(field, TaggableManager)
            ):
                # Resolve reverse M2M relationships
                if isinstance(field, ManyToManyRel):
                    value = getattr(instance, field.related_name).all()
                if field.related_model in (ContentType, ObjectType) and api:
                    model_dict[key] = sorted([object_type_identifier(ot) for ot in value])
                else:
                    model_dict[key] = sorted([obj.pk for obj in value])

            # Handle GenericForeignKeys
            elif value and type(field) is GenericForeignKey:
                model_dict[key] = value.pk

            # Handle API output
            elif api:
                # Replace ContentType numeric IDs with <app_label>.<model>
                if type(getattr(instance, key)) in (ContentType, ObjectType):
                    object_type = ObjectType.objects.get(pk=value)
                    model_dict[key] = object_type_identifier(object_type)

                # Convert IPNetwork instances to strings
                elif type(value) is IPNetwork:
                    model_dict[key] = str(value)

                # Convert date values to ISO 8601 strings (as rendered by the REST API). DateTimeField
                # subclasses DateField, so exclude it here to preserve existing datetime handling.
                elif isinstance(field, DateField) and not isinstance(field, DateTimeField) and value is not None:
                    model_dict[key] = value.isoformat()

                # Normalize arrays of numeric ranges (e.g. VLAN IDs or port ranges).
                # DB uses canonical half-open [lo, hi) via NumericRange; API uses inclusive [lo, hi].
                # Convert to inclusive pairs for stable API comparisons.
                elif type(field) is ArrayField and issubclass(type(field.base_field), RangeField):
                    model_dict[key] = [[r.lower, r.upper - 1] for r in value]

            else:
                # Convert ArrayFields (including subclasses) to CSV strings
                if isinstance(field, ArrayField):
                    if getattr(field.base_field, 'choices', None):
                        # Values for fields with pre-defined choices can be returned as lists
                        model_dict[key] = value
                    elif type(field.base_field) is ArrayField:
                        # Handle nested arrays (e.g. choice sets)
                        model_dict[key] = '\n'.join([f'{k},{v}' for k, v in value])
                    elif issubclass(type(field.base_field), RangeField):
                        # Handle arrays of numeric ranges (e.g. VLANGroup VLAN ID ranges)
                        model_dict[key] = ranges_to_string(value)
                    else:
                        model_dict[key] = ','.join([str(v) for v in value])

                # JSON
                if type(field) is JSONField and value is not None:
                    model_dict[key] = json.dumps(value)

        return model_dict

    #
    # Custom assertions
    #

    def assertInstanceEqual(self, instance, data, exclude=None, api=False):
        """
        Compare a model instance to a dictionary, checking that its attribute values match those specified
        in the dictionary.

        :param instance: Python object instance
        :param data: Dictionary of test data used to define the instance
        :param exclude: List of fields to exclude from comparison (e.g. passwords, which get hashed)
        :param api: Set to True is the data is a JSON representation of the instance
        """
        if exclude is None:
            exclude = []

        fields = [k for k in data.keys() if k not in exclude]
        model_dict = self.model_to_dict(instance, fields=fields, api=api)

        # Omit any dictionary keys which are not instance attributes or have been excluded
        model_data = {
            k: v for k, v in data.items() if hasattr(instance, k) and k not in exclude
        }

        self.assertDictEqual(model_dict, model_data)

        # Validate any custom field data, if present
        if getattr(instance, 'custom_field_data', None):
            self.assertDictEqual(instance.custom_field_data, DUMMY_CF_DATA)
