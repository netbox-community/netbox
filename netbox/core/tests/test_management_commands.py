import ast
import os
import shutil
import sys
import tempfile
from contextlib import chdir
from io import StringIO
from itertools import chain
from pathlib import Path
from textwrap import dedent
from types import ModuleType, SimpleNamespace
from unittest import skipUnless
from unittest.mock import MagicMock, patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.core.management.commands.makemessages import TranslatableFile
from django.test import SimpleTestCase, TestCase, override_settings, tag
from django.utils.translation import get_language, gettext, override
from django_rq import get_queue

from core.choices import DataSourceStatusChoices, JobIntervalChoices, JobStatusChoices
from core.jobs import SystemHousekeepingJob
from core.management.commands import makemessages, nbshell, upgrade
from core.management.commands.rqworker import DEFAULT_QUEUES
from dcim.ui import panels as dcim_panels
from netbox.ui import panels as netbox_panels
from users.ui import panels as users_panels
from utilities.testing import simulate_autocommit
from utilities.testing.mixins import RQQueueTestMixin


class MakeMessagesTestCase(SimpleTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.panel_modules = {}
        self.command = makemessages.Command()
        self.command.panel_modules = self.panel_modules

    def _panel_source(self, relative_path, source):
        path = self.root / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        source = (
            'from django.utils.translation import gettext_lazy as _\n'
            'from netbox.ui import attrs, panels\n' + dedent(source)
        )
        path.write_text(source, encoding='utf-8')
        module = ModuleType(f'makemessages_test_{len(self.panel_modules)}')
        sys.modules[module.__name__] = module
        self.addCleanup(sys.modules.pop, module.__name__)
        exec(compile(source, str(path), 'exec'), module.__dict__)
        self.panel_modules[path.resolve()] = module.__name__
        return path

    def _build_file(self, path, domain='django'):
        translatable = TranslatableFile(str(path.parent), path.name, str(self.root / 'locale'))
        build_file = makemessages.PanelBuildFile(self.command, domain, translatable)
        self.addCleanup(build_file.cleanup)
        return build_file

    def _generated_labels(self, build_file):
        build_file.preprocess()
        tree = ast.parse(Path(build_file.work_path).read_text(encoding='utf-8'))
        return [
            node.args[0].value for node in ast.walk(tree)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == 'gettext_noop'
        ]

    def test_declaration_names_and_source_locations(self):
        # A form feed ends a line for str.splitlines() only
        path = self._panel_source('app/ui/panels.py', '''
            def make_attribute():
                return attrs.TextAttr('cached_weight')

            class BasePanel(panels.ObjectAttributesPanel):
                name = attrs.TextAttr('name')
            \x0c
            class ChildPanel(BasePanel):
                parent_device = attrs.TextAttr(
                    'parent_bay',
                )
                total_weight = make_attribute()
                front_image: object = attrs.TextAttr('device_type.front_image')
                shipping_address = physical_address = attrs.TextAttr('address')
        ''')
        original = path.read_text(encoding='utf-8')
        build_file = self._build_file(path)

        self.assertCountEqual(self._generated_labels(build_file), [
            'Name', 'Parent device', 'Total weight', 'Front image', 'Shipping address', 'Physical address',
        ])
        generated = Path(build_file.work_path).read_text(encoding='utf-8')
        self.assertEqual(generated.count('\n'), original.count('\n'))
        self.assertEqual(path.read_text(encoding='utf-8'), original)
        build_file.cleanup()
        self.assertFalse(Path(build_file.work_path).exists())

    def test_explicit_and_attribute_class_labels(self):
        path = self._panel_source('app/ui/panels.py', '''
            class LabeledAttr(attrs.TextAttr):
                label = _('Custom default')

            class ExamplePanel(panels.ObjectAttributesPanel):
                explicit_label = attrs.TextAttr('value', label=_('Explicit label'))
                positional_label = attrs.TextAttr('value', _('Positional label'))
                class_label = LabeledAttr('value')
                class_label_none = LabeledAttr('value', label=None)
                class_label_empty = LabeledAttr('value', label='')
                color_alias = attrs.ColorAttr('value')
                coordinates_alias = attrs.GPSCoordinatesAttr()
                none_label = attrs.TextAttr('value', label=None)
                empty_label = attrs.TextAttr('value', label='')
        ''')

        self.assertCountEqual(
            self._generated_labels(self._build_file(path)),
            ['Class label empty', 'None label', 'Empty label'],
        )

    def test_extraction_uses_source_language(self):
        path = self._panel_source('app/ui/panels.py', '''
            class ExamplePanel(panels.ObjectAttributesPanel):
                name = attrs.TextAttr('name')
        ''')

        with override('nl'):
            self.assertNotEqual(gettext('Name'), 'Name')
            self.assertEqual(self._generated_labels(self._build_file(path)), ['Name'])
            self.assertEqual(get_language(), 'nl')

    def test_non_panel_classes_and_javascript_are_skipped(self):
        path = self._panel_source('app/ui/panels.py', '''
            class Unrelated:
                name = attrs.TextAttr('name')

            class ExamplePanel(panels.ObjectAttributesPanel):
                total_weight = attrs.TextAttr('total_weight')
        ''')

        self.assertEqual(self._generated_labels(self._build_file(path)), ['Total weight'])
        build_file = self._build_file(path, 'djangojs')
        self.assertEqual(self._generated_labels(build_file), [])
        self.assertEqual(build_file.work_path, str(path))

    def test_installed_app_panel_labels(self):
        command = makemessages.Command()
        self.assertEqual(command.panel_modules[Path(netbox_panels.__file__).resolve()], 'netbox.ui.panels')
        labels = []
        for module in (dcim_panels, users_panels):
            path = Path(module.__file__)
            translatable = TranslatableFile(str(path.parent), path.name, '')
            build_file = makemessages.PanelBuildFile(command, 'django', translatable)
            labels.extend(chain.from_iterable(build_file.panel_labels.values()))
        for label in ('Total weight', 'Parent device', 'Pepper id'):
            self.assertIn(label, labels)

    @skipUnless(shutil.which('xgettext'), 'GNU gettext is not installed')
    def test_command_extracts_derived_labels(self):
        path = self._panel_source('app/ui/panels.py', '''
            class ExamplePanel(panels.ObjectAttributesPanel):
                total_weight = attrs.TextAttr('cached_weight')
                explicit_label = attrs.TextAttr('value', label=_('Explicit label'))
        ''')
        original = path.read_text(encoding='utf-8')
        (self.root / 'template.html').write_text('{% load i18n %}{% translate "Template message" %}', encoding='utf-8')
        locale = self.root / 'translations'
        locale.mkdir()

        with (
            chdir(self.root),
            override_settings(LOCALE_PATHS=[str(locale)]),
            patch.object(makemessages.Command, 'panel_modules', self.panel_modules),
        ):
            call_command('makemessages', locale=['en'], verbosity=0)

        messages = (locale / 'en' / 'LC_MESSAGES' / 'django.po').read_text(encoding='utf-8')
        for label in ('Total weight', 'Explicit label', 'Template message'):
            self.assertIn(f'msgid "{label}"', messages)
        lineno = next(i for i, line in enumerate(original.splitlines(), 1) if 'total_weight =' in line)
        self.assertIn(f'#: app/ui/panels.py:{lineno}', messages)
        self.assertEqual(path.read_text(encoding='utf-8'), original)
        self.assertEqual(list(self.root.rglob('*.py.py')), [])


class MakeMigrationsTestCase(TestCase):
    @override_settings(DEVELOPER=False)
    def test_blocked_in_non_developer_mode(self):
        with self.assertRaisesMessage(CommandError, 'development purposes only'):
            call_command('makemigrations', stdout=StringIO(), stderr=StringIO())

    @override_settings(DEVELOPER=False)
    def test_check_flag_allowed_in_non_developer_mode(self):
        with patch('core.management.commands.makemigrations._Command.handle') as super_handle:
            call_command(
                'makemigrations',
                check_changes=True,
                stdout=StringIO(),
                stderr=StringIO(),
            )

        super_handle.assert_called_once()
        self.assertTrue(super_handle.call_args.kwargs['check_changes'])


class NbShellTestCase(TestCase):
    def test_color_helpers_wrap_text(self):
        self.assertIn('message', nbshell.color('green', 'message'))
        self.assertIn('message', nbshell.bright('message'))

    def test_get_models_excludes_private_models(self):
        public_model = type('PublicModel', (), {})
        private_model = type('PrivateModel', (), {'_netbox_private': True})
        app_config = SimpleNamespace(get_models=lambda: [public_model, private_model])

        self.assertEqual(nbshell.get_models(app_config), [public_model])

    def test_get_constants_returns_module_attributes(self):
        constants = SimpleNamespace(FOO='bar', ANSWER=42)

        with patch('core.management.commands.nbshell.import_string', return_value=constants):
            self.assertEqual(
                nbshell.get_constants(SimpleNamespace(name='testapp')),
                {'FOO': 'bar', 'ANSWER': 42},
            )

    def test_get_constants_handles_missing_constants_module(self):
        with patch('core.management.commands.nbshell.import_string', side_effect=ImportError):
            self.assertEqual(nbshell.get_constants(SimpleNamespace(name='testapp')), {})

    def test_executes_inline_command(self):
        namespace = {}

        with patch(
            'core.management.commands.nbshell.Command.get_namespace',
            return_value=namespace,
        ):
            call_command('nbshell', command='answer = 42')

        self.assertEqual(namespace['answer'], 42)

    def test_starts_interactive_shell_without_inline_command(self):
        namespace = {'answer': 42}

        with (
            patch('core.management.commands.nbshell.Command.get_namespace', return_value=namespace),
            patch('core.management.commands.nbshell.Command.get_banner_text', return_value='banner'),
            patch('core.management.commands.nbshell.code.interact', return_value=None) as interact,
        ):
            call_command('nbshell', stdout=StringIO())

        interact.assert_called_once_with(banner='banner', local=namespace)

    def test_get_namespace_includes_models_constants_and_helpers(self):
        class DummyModel:
            pass

        app_config = SimpleNamespace(
            name='dummyapp',
            get_models=lambda: [DummyModel],
        )
        command = nbshell.Command()
        command.django_models = {}

        with (
            patch('core.management.commands.nbshell.CORE_APPS', ('dummyapp',)),
            patch('core.management.commands.nbshell.get_installed_plugins', return_value={}),
            patch('core.management.commands.nbshell.apps.get_app_config', return_value=app_config),
            patch('core.management.commands.nbshell.get_constants', return_value={'CONSTANT': 'value'}),
        ):
            namespace = command.get_namespace()

        self.assertIs(namespace['dummyapp'].DummyModel, DummyModel)
        self.assertEqual(namespace['dummyapp'].CONSTANT, 'value')
        self.assertEqual(command.django_models['dummyapp'], ['DummyModel'])
        self.assertEqual(namespace['lsapps'], command._lsapps)
        self.assertEqual(namespace['lsmodels'], command._lsmodels)

    def test_list_apps_and_models_helpers(self):
        command = nbshell.Command()
        command.django_models = {'dcim': ['Device', 'Site']}
        app_config = SimpleNamespace(verbose_name='DCIM')

        with (
            patch('core.management.commands.nbshell.apps.get_app_config', return_value=app_config),
            patch('builtins.print') as print_,
        ):
            command._lsapps()
            command._lsmodels('dcim')

        self.assertIn(('dcim - DCIM',), [call.args for call in print_.call_args_list])
        self.assertIn(('DCIM:',), [call.args for call in print_.call_args_list])
        self.assertIn(('  dcim.Device',), [call.args for call in print_.call_args_list])
        self.assertIn(('  dcim.Site',), [call.args for call in print_.call_args_list])

    def test_list_models_reports_unknown_app(self):
        command = nbshell.Command()
        command.django_models = {}

        with patch('builtins.print') as print_:
            command._lsmodels('unknown')

        print_.assert_called_once_with('No models listed for unknown')

    def test_list_models_lists_all_apps_when_no_app_label_given(self):
        command = nbshell.Command()
        command.django_models = {'dcim': ['Device'], 'ipam': ['IPAddress']}
        app_configs = {
            'dcim': SimpleNamespace(verbose_name='DCIM'),
            'ipam': SimpleNamespace(verbose_name='IPAM'),
        }

        with (
            patch(
                'core.management.commands.nbshell.apps.get_app_config',
                side_effect=lambda label: app_configs[label],
            ),
            patch('builtins.print') as print_,
        ):
            command._lsmodels()

        printed = [call.args for call in print_.call_args_list]
        self.assertIn(('DCIM:',), printed)
        self.assertIn(('IPAM:',), printed)
        self.assertIn(('  dcim.Device',), printed)
        self.assertIn(('  ipam.IPAddress',), printed)

    def test_banner_includes_installed_plugins(self):
        with (
            patch('core.management.commands.nbshell.platform.node', return_value='netbox'),
            patch('core.management.commands.nbshell.platform.python_version', return_value='3.12.0'),
            patch('core.management.commands.nbshell.get_version', return_value='5.2.0'),
            patch('core.management.commands.nbshell.get_installed_plugins', return_value={'plugin': '1.2.3'}),
        ):
            banner = nbshell.Command.get_banner_text()

        self.assertIn('NetBox interactive shell', banner)
        self.assertIn('Plugins:', banner)
        self.assertIn('plugin', banner)


class RQWorkerTestCase(RQQueueTestMixin, TestCase):
    def test_defaults_to_all_queues_and_enables_scheduler(self):
        with (
            patch('core.management.commands.rqworker.registry', {'system_jobs': {}}),
            patch('core.management.commands.rqworker._Command.handle') as super_handle,
            self.assertLogs('netbox.rqworker', level='WARNING') as logs,
        ):
            call_command('rqworker', stdout=StringIO(), stderr=StringIO())

        super_handle.assert_called_once()
        args, kwargs = super_handle.call_args
        self.assertEqual(args, DEFAULT_QUEUES)
        self.assertTrue(kwargs['with_scheduler'])
        self.assertEqual(len(logs.output), 1)
        self.assertIn('No queues have been specified', logs.output[0])

    def test_schedules_registered_system_jobs(self):
        job = MagicMock()
        job.name = 'TestJob'

        with (
            patch('core.management.commands.rqworker.registry', {'system_jobs': {job: {'interval': 5}}}),
            patch('core.management.commands.rqworker._Command.handle') as super_handle,
        ):
            call_command('rqworker', 'high', stdout=StringIO(), stderr=StringIO())

        job.enqueue_once.assert_called_once_with(interval=5)
        super_handle.assert_called_once()
        args, kwargs = super_handle.call_args
        self.assertEqual(args, ('high',))
        self.assertTrue(kwargs['with_scheduler'])

    def test_system_jobs_must_specify_interval(self):
        job = MagicMock()
        job.name = 'TestJob'

        with patch('core.management.commands.rqworker.registry', {'system_jobs': {job: {}}}):
            with self.assertRaisesMessage(TypeError, 'System job must specify an interval'):
                call_command('rqworker', stdout=StringIO(), stderr=StringIO())

    @tag('regression')  # Ref: #23840
    def test_recovers_pending_system_job_on_startup(self):
        """Worker startup replaces a lost pending task once and restores its recurring schedule."""
        interval = JobIntervalChoices.INTERVAL_DAILY
        with self.captureOnCommitCallbacks(execute=True):
            stale = SystemHousekeepingJob.enqueue_once(interval=interval)
        queue = get_queue(stale.queue_name)
        queue.fetch_job(str(stale.job_id)).delete()

        with (
            patch(
                'core.management.commands.rqworker.registry',
                {'system_jobs': {SystemHousekeepingJob: {'interval': interval}}},
            ),
            patch('core.management.commands.rqworker._Command.handle'),
            simulate_autocommit('netbox.jobs'),
        ):
            with self.captureOnCommitCallbacks(execute=True):
                call_command('rqworker', 'default', stdout=StringIO(), stderr=StringIO())
            replacement = SystemHousekeepingJob.get_jobs().get()
            with self.captureOnCommitCallbacks(execute=True):
                call_command('rqworker', 'default', stdout=StringIO(), stderr=StringIO())

        self.assertNotEqual(replacement.pk, stale.pk)
        self.assertEqual(SystemHousekeepingJob.get_jobs().get(), replacement)
        self.assertEqual(replacement.status, JobStatusChoices.STATUS_PENDING)
        self.assertEqual(queue.job_ids, [str(replacement.job_id)])

        with self.captureOnCommitCallbacks(execute=True):
            self.run_rq_jobs('default')

        replacement.refresh_from_db()
        self.assertEqual(replacement.status, JobStatusChoices.STATUS_COMPLETED)
        successor = SystemHousekeepingJob.get_jobs().exclude(pk=replacement.pk).get()
        self.assertEqual(successor.status, JobStatusChoices.STATUS_SCHEDULED)
        self.assertEqual(successor.interval, interval)
        self.assertTrue(successor._is_rq_job_present())


class SyncDataSourceTestCase(TestCase):
    class FakeDataSource:
        def __init__(self, name):
            self.name = name
            self.pk = name
            self.type = 'local'
            self.backend_allowed = True
            self.local_path_allowed = True
            self.sync = MagicMock()

        def __str__(self):
            return self.name

        def get_status_display(self):
            return 'completed'

    class FakeQuerySet(list):
        def values(self, *fields):
            return [{field: getattr(item, field) for field in fields} for item in self]

    def test_requires_name_or_all(self):
        with self.assertRaisesMessage(CommandError, 'Must specify at least one data source'):
            call_command('syncdatasource', stdout=StringIO())

    def test_invalid_name(self):
        with patch('core.management.commands.syncdatasource.DataSource') as data_source_model:
            data_source_model.objects.filter.return_value = self.FakeQuerySet()
            with self.assertRaisesMessage(CommandError, 'Invalid data source names: nonexistent-source'):
                call_command('syncdatasource', 'nonexistent-source', stdout=StringIO())

        data_source_model.objects.filter.assert_called_once()
        self.assertEqual(
            set(data_source_model.objects.filter.call_args.kwargs['name__in']),
            {'nonexistent-source'},
        )

    def test_all_syncs_datasource(self):
        datasource = MagicMock()
        datasource.__str__.return_value = 'Test Data Source'
        datasource.get_status_display.return_value = 'completed'

        out = StringIO()

        with patch('core.management.commands.syncdatasource.DataSource') as data_source_model:
            data_source_model.objects.all.return_value = [datasource]
            call_command('syncdatasource', sync_all=True, stdout=out)

        data_source_model.objects.all.assert_called_once_with()
        datasource.sync.assert_called_once_with()
        self.assertIn('Syncing Test Data Source', out.getvalue())
        self.assertIn('completed', out.getvalue())

    def test_all_skips_disallowed_datasource(self):
        allowed = MagicMock(backend_allowed=True)
        allowed.__str__.return_value = 'source-a'
        allowed.get_status_display.return_value = 'completed'
        disallowed = MagicMock(backend_allowed=False, type='git')
        disallowed.__str__.return_value = 'source-b'
        out = StringIO()

        with patch('core.management.commands.syncdatasource.DataSource') as data_source_model:
            data_source_model.objects.all.return_value = [allowed, disallowed]
            call_command('syncdatasource', sync_all=True, stdout=out)

        allowed.sync.assert_called_once_with()
        disallowed.sync.assert_not_called()
        self.assertIn('Skipped (git backend is not enabled)', out.getvalue())

    def test_all_skips_prohibited_local_path(self):
        allowed = MagicMock(backend_allowed=True, local_path_allowed=True)
        allowed.__str__.return_value = 'source-a'
        allowed.get_status_display.return_value = 'completed'
        prohibited = MagicMock(backend_allowed=True, local_path_allowed=False)
        prohibited.__str__.return_value = 'source-b'
        out = StringIO()

        with patch('core.management.commands.syncdatasource.DataSource') as data_source_model:
            data_source_model.objects.all.return_value = [allowed, prohibited]
            call_command('syncdatasource', sync_all=True, stdout=out)

        allowed.sync.assert_called_once_with()
        prohibited.sync.assert_not_called()
        self.assertIn('Skipped (local path is not within a permitted directory)', out.getvalue())

    def test_named_prohibited_local_path_raises_error(self):
        datasource = self.FakeDataSource('source-a')
        datasource.local_path_allowed = False

        with patch('core.management.commands.syncdatasource.DataSource') as data_source_model:
            data_source_model.objects.filter.return_value = self.FakeQuerySet([datasource])
            with self.assertRaisesMessage(CommandError, 'its local path is not within a permitted directory'):
                call_command('syncdatasource', 'source-a', stdout=StringIO())

        datasource.sync.assert_not_called()

    def test_named_disallowed_datasource_raises_error(self):
        datasource = self.FakeDataSource('source-a')
        datasource.backend_allowed = False

        with patch('core.management.commands.syncdatasource.DataSource') as data_source_model:
            data_source_model.objects.filter.return_value = self.FakeQuerySet([datasource])
            with self.assertRaisesMessage(CommandError, 'the local backend is not enabled'):
                call_command('syncdatasource', 'source-a', stdout=StringIO())

        datasource.sync.assert_not_called()
        data_source_model.objects.filter.assert_called_once()  # Name lookup only; no FAILED status update

    def test_named_datasource_syncs_matching_datasource(self):
        datasource = self.FakeDataSource('source-a')
        datasources = self.FakeQuerySet([datasource])
        out = StringIO()

        with patch('core.management.commands.syncdatasource.DataSource') as data_source_model:
            data_source_model.objects.filter.return_value = datasources
            call_command('syncdatasource', 'source-a', stdout=out)

        data_source_model.objects.filter.assert_called_once()
        self.assertEqual(
            set(data_source_model.objects.filter.call_args.kwargs['name__in']),
            {'source-a'},
        )
        datasource.sync.assert_called_once_with()
        self.assertIn('[1] Syncing source-a', out.getvalue())
        self.assertIn('completed', out.getvalue())
        self.assertNotIn('Syncing 1 data sources.', out.getvalue())
        self.assertNotIn('Finished.', out.getvalue())

    def test_sync_failure_marks_datasource_failed_and_reraises(self):
        datasource = MagicMock()
        datasource.__str__.return_value = 'source-a'
        datasource.pk = 1
        datasource.sync.side_effect = RuntimeError('boom')

        with patch('core.management.commands.syncdatasource.DataSource') as data_source_model:
            data_source_model.objects.all.return_value = [datasource]

            with self.assertRaisesMessage(RuntimeError, 'boom'):
                call_command('syncdatasource', sync_all=True, stdout=StringIO())

        data_source_model.objects.filter.assert_called_once_with(pk=1)
        data_source_model.objects.filter.return_value.update.assert_called_once_with(
            status=DataSourceStatusChoices.FAILED,
        )

    def test_multiple_names_prints_summary_and_syncs_datasources(self):
        datasource_a = self.FakeDataSource('source-a')
        datasource_b = self.FakeDataSource('source-b')
        datasources = self.FakeQuerySet([datasource_a, datasource_b])
        out = StringIO()

        with patch('core.management.commands.syncdatasource.DataSource') as data_source_model:
            data_source_model.objects.filter.return_value = datasources
            call_command('syncdatasource', 'source-a', 'source-b', stdout=out)

        data_source_model.objects.filter.assert_called_once()
        self.assertEqual(
            set(data_source_model.objects.filter.call_args.kwargs['name__in']),
            {'source-a', 'source-b'},
        )
        datasource_a.sync.assert_called_once_with()
        datasource_b.sync.assert_called_once_with()
        self.assertIn('Syncing 2 data sources.', out.getvalue())
        self.assertIn('[1] Syncing source-a', out.getvalue())
        self.assertIn('[2] Syncing source-b', out.getvalue())
        self.assertIn('Finished.', out.getvalue())


class UpgradeCommandTest(TestCase):
    """The upgrade command orchestrates the application task sequence for installs and upgrades."""

    def _run(self, **kwargs):
        out = StringIO()
        with (
            patch('core.management.commands.upgrade.call_command') as cc,
            patch('core.management.commands.upgrade.subprocess.run') as sub,
        ):
            call_command('upgrade', stdout=out, **kwargs)
        return [c.args[0] for c in cc.call_args_list], cc, sub, out.getvalue()

    def test_full_sequence_order(self):
        seq, _, sub, _ = self._run()
        self.assertEqual(seq, [
            'migrate', 'trace_paths', 'rebuild_config_context_cache',
            'collectstatic', 'remove_stale_contenttypes', 'reindex', 'clearsessions',
        ])
        sub.assert_not_called()  # docs not built by default

    def test_readonly_skips_all_tasks_including_static(self):
        """--readonly prints a skip message for every task, including the three without dedicated flags."""
        seq, _, sub, out = self._run(readonly=True)
        self.assertEqual(seq, [])
        sub.assert_not_called()
        self.assertIn('Skipping database migrations.', out)
        self.assertIn('Skipping cable path check.', out)
        self.assertIn('Skipping config context cache rebuild.', out)
        self.assertIn('Skipping static file collection.', out)
        self.assertIn('Skipping stale content type removal.', out)
        self.assertIn('Skipping search index rebuild.', out)
        self.assertIn('Skipping expired session cleanup.', out)

    def test_skip_flags(self):
        seq, _, _, _ = self._run(skip_migrations=True, skip_static=True, skip_reindex=True)
        self.assertEqual(
            seq,
            ['trace_paths', 'rebuild_config_context_cache', 'remove_stale_contenttypes', 'clearsessions'],
        )

    def test_build_docs_invokes_zensical_when_sources_present(self):
        with patch('core.management.commands.upgrade._docs_source_root', return_value='/repo'):
            _, _, sub, _ = self._run(build_docs=True)
        sub.assert_called_once()
        self.assertEqual(sub.call_args.args[0], ['zensical', 'build', '-c'])

    def test_build_docs_skipped_when_sources_absent(self):
        with patch('core.management.commands.upgrade._docs_source_root', return_value=None):
            _, _, sub, _ = self._run(build_docs=True)
        sub.assert_not_called()

    def test_readonly_with_build_docs_skips_docs(self):
        with patch('core.management.commands.upgrade._docs_source_root', return_value='/repo'):
            _, _, sub, _ = self._run(readonly=True, build_docs=True)
        sub.assert_not_called()

    def test_docs_source_root_checkout_shaped(self):
        """mkdocs.yml beside the application root (checkout layout) is found."""
        with tempfile.TemporaryDirectory() as root:
            base_dir = os.path.join(root, 'netbox')
            os.mkdir(base_dir)
            open(os.path.join(root, 'mkdocs.yml'), 'w').close()
            with override_settings(BASE_DIR=base_dir):
                self.assertEqual(upgrade._docs_source_root(), root)

    def test_docs_source_root_none_when_absent(self):
        """No mkdocs.yml beside the application root returns None."""
        with tempfile.TemporaryDirectory() as root:
            base_dir = os.path.join(root, 'netbox')
            os.mkdir(base_dir)
            with override_settings(BASE_DIR=base_dir):
                self.assertIsNone(upgrade._docs_source_root())
