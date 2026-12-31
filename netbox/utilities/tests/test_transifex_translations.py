import importlib.util
import json
import tempfile
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, patch

from django.conf import settings
from django.test import SimpleTestCase

SCRIPT_PATH = Path(settings.BASE_DIR).parent / 'scripts' / 'transifex_translations.py'

spec = importlib.util.spec_from_file_location('transifex_translations', SCRIPT_PATH)
transifex = importlib.util.module_from_spec(spec)
spec.loader.exec_module(transifex)


class ValidationTestCase(SimpleTestCase):

    def test_valid_translations(self):
        for source, translation in (
            ('Deleted {count} objects', '{count} Objekte gelöscht'),
            ('%(name)s is 100% full', '%(name)s ist 100% voll'),
            ('<b>Note:</b> see <a href="/x">this</a><br>', '<a href="/x">Dies</a> <b>beachten</b><br>'),
        ):
            with self.subTest(source=source):
                self.assertIsNone(transifex.validate_translation(source, translation))

    def test_invalid_translations(self):
        for source, translation in (
            ('Name', None),
            ('Name', ' '),
            ('Deleted {count} objects', '{anzahl} Objekte gelöscht'),
            ('Deleted {count} objects', '{count} Objekte gelöscht {'),
            ('%(name)s is full', '%(name)s ist 100 % voll'),
            ('<b>Name</b>', 'Name'),
            ('<b><i>Name</i></b>', '<b><i>Name</b></i>'),
            ('Name\n', 'Name'),
        ):
            with self.subTest(translation=translation):
                self.assertIsNotNone(transifex.validate_translation(source, translation))

    def test_singular_form_may_match_either_source_form(self):
        source = {'one': 'One object deleted', 'other': '{count} objects deleted'}
        self.assertIsNone(transifex.validate_form(source, 'one', 'Ein Objekt gelöscht'))
        self.assertIsNone(transifex.validate_form(source, 'one', '{count} Objekt gelöscht'))
        self.assertIsNotNone(transifex.validate_form(source, 'other', 'Objekte gelöscht'))

    def test_check_format(self):
        singular = ('', '{count} object', None)
        plural = ('Context', '{count} object', '{count} objects')
        flags = {singular: ['python-brace-format'], plural: ['python-brace-format']}
        self.assertEqual(transifex.check_format({
            singular: {'other': '{count} "Objekt"'},
            plural: {'one': '{count} Objekt', 'other': '{count} Objekte'},
        }, flags), '')
        self.assertIn('brace format', transifex.check_format({singular: {'other': '{count} {'}}, flags))


class CommandTestCase(SimpleTestCase):
    string = {
        'string_hash': 'abc',
        'strings': {'one': '{count} object', 'other': '{count} objects'},
        'context': '',
        'developer_comment': None,
        'occurrences': 'foo.py:1',
        'pluralized': True,
    }
    source_strings = {('', '{count} object', '{count} objects'): ['python-brace-format']}

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'strings.json'

        for target, kwargs in (
            ('read_source_strings', {'return_value': self.source_strings}),
            ('STATS_RETRY_INTERVAL', {'new': 0}),
        ):
            patcher = patch.object(transifex, target, **kwargs)
            patcher.start()
            self.addCleanup(patcher.stop)

        self.client = Mock()
        self.client.get_source_strings.return_value = set(self.source_strings)
        self.client.get_untranslated_strings.return_value = {'abc': self.string}
        self.client.get_plural_forms.return_value = ['one', 'other']
        self.client.get_language_stats.return_value = self.get_stats(0)

    @staticmethod
    def get_stats(count):
        return {'en': {'untranslated_strings': 1}, 'de': {'untranslated_strings': count}}

    def run_command(self, command):
        with redirect_stdout(StringIO()):
            return command(self.client, self.path)

    def write_translation(self, **forms):
        self.path.write_text(json.dumps([{
            'hash': 'abc',
            'source': self.string['strings'],
            'context': '',
            'translations': {'de': forms},
        }]))

    def test_read_source_strings(self):
        path = self.path.with_suffix('.po')
        path.write_text(
            '#, fuzzy\nmsgid ""\nmsgstr "Language: en\\n"\n\n'
            '#: foo.py:1\n#, python-format\nmsgctxt "Unit"\nmsgid ""\n"Long \\"%s\\" "\n"string"\nmsgstr ""\n\n'
            'msgid "Item"\nmsgid_plural "Items"\nmsgstr[0] ""\nmsgstr[1] ""\n\n'
            '#~ msgid "Obsolete"\n#~ msgstr ""\n'
        )
        # Bypass the patched function
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.assertEqual(module.read_source_strings(path), {
            ('Unit', 'Long "%s" string', None): ['python-format'],
            ('', 'Item', 'Items'): [],
        })

    def test_export(self):
        self.client.get_language_stats.return_value = self.get_stats(1)
        self.assertEqual(self.run_command(transifex.export_strings), 0)
        entry = json.loads(self.path.read_text())[0]
        self.assertEqual(entry['hash'], 'abc')
        self.assertEqual(entry['translations'], {'de': {'one': None, 'other': None}})

    def test_export_rejects_stale_source(self):
        """Different source strings are detected even when their number is the same."""
        self.client.get_source_strings.return_value = {('', 'Old string', None)}
        self.assertEqual(self.run_command(transifex.export_strings), 1)
        self.assertFalse(self.path.exists())

    def test_upload(self):
        self.write_translation(one='{count} Objekt', other='{count} Objekte')
        self.assertEqual(self.run_command(transifex.upload_strings), 0)
        self.client.upload.assert_called_once_with('de', {'abc': {'one': '{count} Objekt', 'other': '{count} Objekte'}})

    def test_upload_skips_translated_strings(self):
        self.client.get_untranslated_strings.return_value = {}
        self.write_translation(one='{count} Objekt', other='{count} Objekte')
        self.assertEqual(self.run_command(transifex.upload_strings), 0)
        self.client.upload.assert_called_once_with('de', {})

    def test_upload_rejects_invalid_translation(self):
        self.write_translation(one='{count} Objekt', other='Objekte')
        self.assertEqual(self.run_command(transifex.upload_strings), 1)
        self.client.upload.assert_not_called()

    def test_upload_waits_for_stats(self):
        self.write_translation(one='{count} Objekt', other='{count} Objekte')
        self.client.get_language_stats.side_effect = [self.get_stats(1), self.get_stats(0)]
        self.assertEqual(self.run_command(transifex.upload_strings), 0)

    def test_upload_reports_remaining_strings(self):
        self.write_translation(one='{count} Objekt', other='{count} Objekte')
        self.client.get_language_stats.return_value = self.get_stats(1)
        self.assertEqual(self.run_command(transifex.upload_strings), 1)
