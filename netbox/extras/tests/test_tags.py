from django.apps import apps
from django.db import models
from django.test import SimpleTestCase
from django.urls import reverse
from rest_framework import status

from core.models import ObjectType
from dcim.models import Site
from extras.managers import NetBoxTaggableManagerField
from netbox.models.features import TagsMixin
from utilities.testing import APITestCase, create_tags, disable_warnings


class TaggedItemTestCase(APITestCase):
    """
    Test the application of Tags to and item (a Site, for example) upon creation (POST) and modification (PATCH).
    """
    def test_create_tagged_item(self):
        tags = create_tags("Foo", "Bar", "Baz")
        data = {
            'name': 'Test Site',
            'slug': 'test-site',
            'tags': [t.pk for t in tags]
        }
        url = reverse('dcim-api:site-list')
        self.add_permissions('dcim.add_site')

        response = self.client.post(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_201_CREATED)
        self.assertListEqual(
            sorted([t['id'] for t in response.data['tags']]),
            sorted(data['tags'])
        )
        site = Site.objects.get(pk=response.data['id'])
        self.assertListEqual(
            sorted([t.name for t in site.tags.all()]),
            sorted(["Foo", "Bar", "Baz"])
        )

    def test_update_tagged_item(self):
        site = Site.objects.create(
            name='Test Site',
            slug='test-site'
        )
        site.tags.add("Foo", "Bar", "Baz")
        create_tags("New Tag")
        data = {
            'tags': [
                {"name": "Foo"},
                {"name": "Bar"},
                {"name": "New Tag"},
            ]
        }
        self.add_permissions('dcim.change_site', 'extras.view_tag')
        url = reverse('dcim-api:site-detail', kwargs={'pk': site.pk})

        response = self.client.patch(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertListEqual(
            sorted([t['name'] for t in response.data['tags']]),
            sorted([t['name'] for t in data['tags']])
        )
        site = Site.objects.get(pk=response.data['id'])
        self.assertListEqual(
            sorted([t.name for t in site.tags.all()]),
            sorted(["Foo", "Bar", "New Tag"])
        )

    def test_clear_tagged_item(self):
        site = Site.objects.create(
            name='Test Site',
            slug='test-site'
        )
        site.tags.add("Foo", "Bar", "Baz")
        data = {
            'tags': []
        }
        self.add_permissions('dcim.change_site')
        url = reverse('dcim-api:site-detail', kwargs={'pk': site.pk})

        response = self.client.patch(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertEqual(len(response.data['tags']), 0)
        site = Site.objects.get(pk=response.data['id'])
        self.assertEqual(len(site.tags.all()), 0)

    def test_add_tags_by_attributes_on_create_requires_view_permission(self):
        create_tags('Foo')
        data = {
            'name': 'Test Site',
            'slug': 'test-site',
            'add_tags': [{'name': 'Foo'}],
        }
        url = reverse('dcim-api:site-list')
        self.add_permissions('dcim.add_site')

        response = self.client.post(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertIn('Related object not found', str(response.data['add_tags']))
        self.assertFalse(Site.objects.exists())

        self.add_permissions('extras.view_tag')
        response = self.client.post(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_201_CREATED)
        site = Site.objects.get(pk=response.data['id'])
        self.assertListEqual([t.name for t in site.tags.all()], ['Foo'])

    def test_add_tags_errors_are_reported_with_other_field_errors(self):
        create_tags('Foo')
        data = {
            'name': 'Test Site',
            'slug': 'not a slug',
            'add_tags': [{'name': 'Foo'}],
        }
        self.add_permissions('dcim.add_site')

        response = self.client.post(reverse('dcim-api:site-list'), data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertIn('slug', response.data)
        self.assertIn('Related object not found', str(response.data['add_tags']))

    def test_add_tags_by_attributes_on_update_requires_view_permission(self):
        site = Site.objects.create(name='Test Site', slug='test-site')
        create_tags('Foo')
        data = {
            'add_tags': [{'name': 'Foo'}],
        }
        url = reverse('dcim-api:site-detail', kwargs={'pk': site.pk})
        self.add_permissions('dcim.change_site')

        response = self.client.patch(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertIn('Related object not found', str(response.data['add_tags']))
        self.assertFalse(site.tags.exists())

        self.add_permissions('extras.view_tag')
        response = self.client.patch(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertListEqual([t.name for t in site.tags.all()], ['Foo'])

    def test_remove_tags_by_attributes_requires_view_permission(self):
        site = Site.objects.create(name='Test Site', slug='test-site')
        site.tags.add('Foo', 'Bar')
        data = {
            'remove_tags': [{'name': 'Foo'}],
        }
        url = reverse('dcim-api:site-detail', kwargs={'pk': site.pk})
        self.add_permissions('dcim.change_site')

        response = self.client.patch(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertIn('Related object not found', str(response.data['remove_tags']))
        self.assertListEqual(sorted(t.name for t in site.tags.all()), ['Bar', 'Foo'])

        self.add_permissions('extras.view_tag')
        response = self.client.patch(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_200_OK)
        self.assertListEqual([t.name for t in site.tags.all()], ['Bar'])

    def test_remove_tags_by_attributes_on_create_requires_view_permission(self):
        create_tags('Foo')
        data = {
            'name': 'Test Site',
            'slug': 'test-site',
            'remove_tags': [{'name': 'Foo'}],
        }
        url = reverse('dcim-api:site-list')
        self.add_permissions('dcim.add_site')

        response = self.client.post(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertIn('Related object not found', str(response.data['remove_tags']))
        self.assertFalse(Site.objects.exists())

        self.add_permissions('extras.view_tag')
        response = self.client.post(url, data, format='json', **self.header)
        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertIn('remove_tags', response.data)
        self.assertFalse(Site.objects.exists())

    def test_tags_by_attributes_cannot_traverse_object_types(self):
        """
        Object types cannot be restricted by view permission, so a tag reference must not traverse them.
        """
        tag = create_tags('Foo')[0]
        tag.object_types.set([ObjectType.objects.get_for_model(Site)])
        url = reverse('dcim-api:site-list')
        self.add_permissions('dcim.add_site', 'extras.view_tag')

        for model in ('site', 'xyz'):
            with self.subTest(model=model):
                data = {
                    'name': 'Test Site',
                    'slug': 'test-site',
                    'tags': [{'name': 'Foo', 'object_types__model': model}],
                }
                with disable_warnings('django.request'):
                    response = self.client.post(url, data, format='json', **self.header)
                self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
                self.assertIn('cannot be traversed', str(response.data['tags']))

                data['tags'] = []
                data['add_tags'] = [{'name': 'Foo', 'object_types__model': model}]
                response = self.client.post(url, data, format='json', **self.header)
                self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
                self.assertIn('cannot be traversed', str(response.data['add_tags']))
        self.assertFalse(Site.objects.exists())

    def test_add_and_remove_tags_lookup_errors(self):
        """
        add_tags and remove_tags are not declared serializer fields, so their errors are not converted by DRF.
        """
        site = Site.objects.create(name='Test Site', slug='test-site')
        create_tags('Foo', 'Bar')
        url = reverse('dcim-api:site-detail', kwargs={'pk': site.pk})
        self.add_permissions('dcim.change_site', 'extras.view_tag')

        for field_name in ('add_tags', 'remove_tags'):
            for tags, message in (
                ([{'name': 'Baz'}], 'Related object not found'),
                ([0], 'Related object not found'),
                ([{'name__startswith': 'Q'}], 'Related object not found'),
                ([{'weight': 1000}], 'Multiple objects match'),
                ([{'nonexistent': 'Foo'}], 'is not a permitted lookup field'),
                ([{'weight': 'abc'}], 'expected a number'),
                (['Foo'], 'Related objects must be referenced by numeric ID or by dictionary of attributes'),
                ([None], 'may not be null'),
                ('Foo', 'Expected a list of items'),
            ):
                with self.subTest(field_name=field_name, tags=tags):
                    response = self.client.patch(url, {field_name: tags}, format='json', **self.header)
                    self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
                    self.assertIn(message, str(response.data[field_name]))
        self.assertFalse(site.tags.exists())

    def test_add_and_remove_tags_by_id(self):
        """
        A primary key reference keeps its existing behavior. Only attribute-based lookups check view permission.
        """
        site = Site.objects.create(name='Test Site', slug='test-site')
        foo, bar = create_tags('Foo', 'Bar')
        url = reverse('dcim-api:site-detail', kwargs={'pk': site.pk})
        self.add_permissions('dcim.change_site')

        for view_permission in (False, True):
            if view_permission:
                self.add_permissions('extras.view_tag')
            with self.subTest(view_permission=view_permission):
                site.tags.set([bar])

                response = self.client.patch(url, {'add_tags': [foo.pk]}, format='json', **self.header)
                self.assertHttpStatus(response, status.HTTP_200_OK)
                self.assertListEqual(sorted(t.name for t in site.tags.all()), ['Bar', 'Foo'])

                response = self.client.patch(url, {'remove_tags': [{'id': bar.pk}]}, format='json', **self.header)
                self.assertHttpStatus(response, status.HTTP_200_OK)
                self.assertListEqual([t.name for t in site.tags.all()], ['Foo'])


class TagsMixinCollisionTestCase(SimpleTestCase):
    """
    Two TagsMixin-derived models that share a class name (e.g. introduced by separate plugins)
    must not collide on Tag's reverse accessor. Regression test for #22301.
    """
    def _make_taggable_model(self, app_label, name='Foo'):
        # Build a model dynamically and register a cleanup to remove it from the global app
        # registry so subsequent test runs (and other tests in this process) don't see ghost
        # models leak in via apps.get_models().
        model = type(name, (TagsMixin, models.Model), {
            '__module__': self.__class__.__module__,
            'Meta': type('Meta', (), {'app_label': app_label}),
        })
        self.addCleanup(apps.all_models[app_label].pop, name.lower(), None)
        self.addCleanup(apps.clear_cache)
        return model

    def test_same_named_taggable_models_in_different_apps(self):
        foo_a = self._make_taggable_model('dcim')
        foo_b = self._make_taggable_model('ipam')

        # Without the fix, Django's system checks raise fields.E304 on these two models.
        self.assertEqual(foo_a.check(), [])
        self.assertEqual(foo_b.check(), [])

        # Each model should resolve to its own unique related_name on the Tag relation.
        rn_a = foo_a._meta.get_field('tags').remote_field.related_name
        rn_b = foo_b._meta.get_field('tags').remote_field.related_name
        self.assertNotEqual(rn_a, rn_b)

    def test_deconstruct_emits_upstream_path(self):
        """
        NetBoxTaggableManagerField.deconstruct() must emit the upstream taggit path and drop
        related_name, so existing migrations remain valid and no AlterField is produced for
        every TagsMixin consumer.
        """
        model = self._make_taggable_model('dcim', name='DeconstructProbe')
        field = model._meta.get_field('tags')
        self.assertIsInstance(field, NetBoxTaggableManagerField)
        _name, path, _args, kwargs = field.deconstruct()
        self.assertEqual(path, 'taggit.managers.TaggableManager')
        self.assertNotIn('related_name', kwargs)
