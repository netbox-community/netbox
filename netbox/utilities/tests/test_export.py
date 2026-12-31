import csv
from io import StringIO

from django.test import override_settings, tag
from django.urls import reverse

from dcim.models import Site
from utilities.testing import TestCase


class CSVExportTestCase(TestCase):
    user_permissions = ('dcim.view_site',)

    @classmethod
    def setUpTestData(cls):
        Site.objects.create(name='Malmö åäö 東京', slug='site-1')

    @tag('regression')  # Issue #24097
    def test_byte_order_mark(self):
        """CSV exports begin with exactly one UTF-8 byte order mark, whether buffered or streamed."""
        for streaming in (False, True):
            for query in ('export', 'export=table'):
                with self.subTest(streaming=streaming, query=query), override_settings(STREAMING_EXPORTS=streaming):
                    response = self.client.get(f'{reverse("dcim:site_list")}?{query}')
                    self.assertHttpStatus(response, 200)
                    self.assertEqual(response.streaming, streaming)

                    content = response.getvalue()
                    self.assertTrue(content.startswith(b'\xef\xbb\xbf'))
                    rows = list(csv.DictReader(StringIO(content.decode('utf-8-sig'))))
                    self.assertEqual([row['Name'] for row in rows], ['Malmö åäö 東京'])
