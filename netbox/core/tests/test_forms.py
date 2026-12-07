import uuid

from django.db import connection
from django.http import QueryDict
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from core.forms import ConfigRevisionForm, JobFilterForm
from core.models import Job


class ConfigRevisionFormTestCase(TestCase):

    def test_code_fields_render_monospace(self):
        """
        Config parameters that hold markup or code (banners, JSON) must render their
        textareas in a monospace font. See #8974 and #22889.
        """
        form = ConfigRevisionForm()
        monospace_fields = (
            'BANNER_LOGIN',
            'BANNER_MAINTENANCE',
            'BANNER_TOP',
            'BANNER_BOTTOM',
            'CUSTOM_VALIDATORS',
            'PROTECTION_RULES',
        )
        for name in monospace_fields:
            with self.subTest(field=name):
                css_classes = form[name].field.widget.attrs.get('class', '').split()
                self.assertIn('font-monospace', css_classes)


class JobFormTestCase(TestCase):

    @classmethod
    def setUpTestData(cls):
        Job.objects.bulk_create((
            Job(name='Job 1', source='netbox', job_id=uuid.uuid4()),
            Job(name='Job 2', source='netbox', job_id=uuid.uuid4()),
            Job(name='Job 3', source='removed_plugin', job_id=uuid.uuid4()),
            Job(name='Job 4', job_id=uuid.uuid4()),
        ))

    def test_filter_form_source_choices(self):
        """The source filter offers each recorded source once, and renders the selected sources."""
        form = JobFilterForm(QueryDict('source=removed_plugin'))

        self.assertEqual(
            list(form.fields['source'].choices),
            [('netbox', 'netbox'), ('removed_plugin', 'removed_plugin')]
        )
        self.assertTrue(form.is_valid(), form.errors)
        self.assertInHTML('<option value="removed_plugin" selected>removed_plugin</option>', str(form['source']))

    def test_filter_form_source_choices_query_count(self):
        """The source choices are queried once per form, however many sources are selected."""
        for sources in (['netbox'], ['netbox', 'removed_plugin']):
            with self.subTest(sources=sources):
                with CaptureQueriesContext(connection) as queries:
                    form = JobFilterForm({'source': sources})
                    self.assertTrue(form.is_valid(), form.errors)
                    str(form['source'])
                source_queries = [query for query in queries if 'FROM "core_job"' in query['sql']]
                self.assertEqual(len(source_queries), 1)
