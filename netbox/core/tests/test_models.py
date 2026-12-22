import tempfile
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from io import StringIO
from pathlib import Path
from unittest.mock import MagicMock, patch

from django.contrib.auth.models import AnonymousUser
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ImproperlyConfigured, ObjectDoesNotExist, ValidationError
from django.core.management import call_command
from django.db import IntegrityError, connection, transaction
from django.db.models.signals import pre_save
from django.test import TestCase, override_settings, tag
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone, translation
from django.utils.functional import Promise
from django.utils.translation import gettext
from redis.exceptions import ConnectionError as RedisConnectionError

from core.choices import (
    DataSourceStatusChoices,
    JobAccessChoices,
    JobNotificationChoices,
    JobStatusChoices,
    ObjectChangeActionChoices,
)
from core.data_backends import LocalBackend
from core.events import JOB_COMPLETED, JOB_FAILED
from core.exceptions import LocalPathNotPermitted, SyncError
from core.models import AutoSyncRecord, DataFile, DataSource, Job, ObjectType
from core.models.data import resolve_local_path_roots
from core.signals import post_sync
from dcim.models import Device, Location, Site
from extras.models import ConfigTemplate, Notification, Script
from netbox.constants import CENSOR_TOKEN, CENSOR_TOKEN_CHANGED, RQ_QUEUE_DEFAULT
from users.models import ObjectPermission, User
from utilities.querysets import RestrictedQuerySet
from utilities.rqworker import get_rq_connection
from utilities.testing import PinnedConnectionRouter


class DataSourceTestCase(TestCase):

    def setUp(self):
        # A synced local source, used by the sync tests
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.root = Path(temp_dir.name)
        (self.root / 'a.txt').write_text('old\n')
        (self.root / 'obsolete.txt').write_text('old\n')
        self.datasource = DataSource.objects.create(name='Data Source 2', type='local', source_url=self.root.as_uri())
        self.datasource.sync()
        self.original_files = list(self.datasource.datafiles.values())
        self.last_synced = self.datasource.last_synced

        # The next sync finds one file changed, one removed and one added
        (self.root / 'a.txt').write_text('new\n')
        (self.root / 'obsolete.txt').unlink()
        (self.root / 'b.txt').write_text('new\n')

    def assert_files_unchanged(self):
        self.assertEqual(list(self.datasource.datafiles.values()), self.original_files)
        self.datasource.refresh_from_db()
        self.assertEqual(self.datasource.last_synced, self.last_synced)

    def assert_files_synced(self):
        self.assertEqual(
            dict(self.datasource.datafiles.values_list('path', 'data')),
            {'a.txt': b'new\n', 'b.txt': b'new\n'},
        )
        self.datasource.refresh_from_db()
        self.assertEqual(self.datasource.status, DataSourceStatusChoices.COMPLETED)
        self.assertGreater(self.datasource.last_synced, self.last_synced)

    def test_no_ignore_rules(self):
        ds = DataSource(ignore_rules='')
        self.assertFalse(ds._ignore('README.md'))
        self.assertFalse(ds._ignore('subdir/file.py'))

    def test_ignore_by_filename(self):
        ds = DataSource(ignore_rules='*.txt')
        self.assertTrue(ds._ignore('notes.txt'))
        self.assertTrue(ds._ignore('subdir/notes.txt'))
        self.assertFalse(ds._ignore('notes.py'))

    def test_ignore_by_subdirectory(self):
        ds = DataSource(ignore_rules='dev/*')
        self.assertTrue(ds._ignore('dev/README.md'))
        self.assertTrue(ds._ignore('dev/script.py'))
        self.assertFalse(ds._ignore('prod/script.py'))

    def test_password_added_on_create(self):
        datasource = DataSource.objects.create(
            name='Data Source 1',
            type='git',
            source_url='http://localhost/',
            parameters={
                'username': 'jeff',
                'password': 'foobar123',
            }
        )

        objectchange = datasource.to_objectchange(ObjectChangeActionChoices.ACTION_CREATE)
        self.assertIsNone(objectchange.prechange_data)
        self.assertEqual(objectchange.postchange_data['parameters']['username'], 'jeff')
        self.assertEqual(objectchange.postchange_data['parameters']['password'], CENSOR_TOKEN_CHANGED)

    def test_password_added_on_update(self):
        datasource = DataSource.objects.create(
            name='Data Source 1',
            type='git',
            source_url='http://localhost/'
        )
        datasource.snapshot()

        # Add a blank password
        datasource.parameters = {
            'username': 'jeff',
            'password': '',
        }

        objectchange = datasource.to_objectchange(ObjectChangeActionChoices.ACTION_UPDATE)
        self.assertIsNone(objectchange.prechange_data['parameters'])
        self.assertEqual(objectchange.postchange_data['parameters']['username'], 'jeff')
        self.assertEqual(objectchange.postchange_data['parameters']['password'], '')

        # Add a password
        datasource.parameters = {
            'username': 'jeff',
            'password': 'foobar123',
        }

        objectchange = datasource.to_objectchange(ObjectChangeActionChoices.ACTION_UPDATE)
        self.assertEqual(objectchange.postchange_data['parameters']['username'], 'jeff')
        self.assertEqual(objectchange.postchange_data['parameters']['password'], CENSOR_TOKEN_CHANGED)

    def test_password_changed(self):
        datasource = DataSource.objects.create(
            name='Data Source 1',
            type='git',
            source_url='http://localhost/',
            parameters={
                'username': 'jeff',
                'password': 'password1',
            }
        )
        datasource.snapshot()

        # Change the password
        datasource.parameters['password'] = 'password2'

        objectchange = datasource.to_objectchange(ObjectChangeActionChoices.ACTION_UPDATE)
        self.assertEqual(objectchange.prechange_data['parameters']['username'], 'jeff')
        self.assertEqual(objectchange.prechange_data['parameters']['password'], CENSOR_TOKEN)
        self.assertEqual(objectchange.postchange_data['parameters']['username'], 'jeff')
        self.assertEqual(objectchange.postchange_data['parameters']['password'], CENSOR_TOKEN_CHANGED)

    def test_password_removed_on_update(self):
        datasource = DataSource.objects.create(
            name='Data Source 1',
            type='git',
            source_url='http://localhost/',
            parameters={
                'username': 'jeff',
                'password': 'foobar123',
            }
        )
        datasource.snapshot()

        objectchange = datasource.to_objectchange(ObjectChangeActionChoices.ACTION_UPDATE)
        self.assertEqual(objectchange.prechange_data['parameters']['username'], 'jeff')
        self.assertEqual(objectchange.prechange_data['parameters']['password'], CENSOR_TOKEN)
        self.assertEqual(objectchange.postchange_data['parameters']['username'], 'jeff')
        self.assertEqual(objectchange.postchange_data['parameters']['password'], CENSOR_TOKEN)

        # Remove the password
        datasource.parameters['password'] = ''

        objectchange = datasource.to_objectchange(ObjectChangeActionChoices.ACTION_UPDATE)
        self.assertEqual(objectchange.prechange_data['parameters']['username'], 'jeff')
        self.assertEqual(objectchange.prechange_data['parameters']['password'], CENSOR_TOKEN)
        self.assertEqual(objectchange.postchange_data['parameters']['username'], 'jeff')
        self.assertEqual(objectchange.postchange_data['parameters']['password'], '')

    def test_password_not_modified(self):
        datasource = DataSource.objects.create(
            name='Data Source 1',
            type='git',
            source_url='http://localhost/',
            parameters={
                'username': 'username1',
                'password': 'foobar123',
            }
        )
        datasource.snapshot()

        # Remove the password
        datasource.parameters['username'] = 'username2'

        objectchange = datasource.to_objectchange(ObjectChangeActionChoices.ACTION_UPDATE)
        self.assertEqual(objectchange.prechange_data['parameters']['username'], 'username1')
        self.assertEqual(objectchange.prechange_data['parameters']['password'], CENSOR_TOKEN)
        self.assertEqual(objectchange.postchange_data['parameters']['username'], 'username2')
        self.assertEqual(objectchange.postchange_data['parameters']['password'], CENSOR_TOKEN)

    def test_sync_rolls_back_read_failure(self):
        """A sync that fails reading a new file keeps the synced files and their links."""
        obsolete = self.datasource.datafiles.get(path='obsolete.txt')
        template = ConfigTemplate.objects.create(
            name='Config Template 1',
            data_source=self.datasource,
            data_file=obsolete,
            data_path=obsolete.path,
            template_code='old\n',
            auto_sync_enabled=True,
        )
        autosync = AutoSyncRecord.objects.get(datafile=obsolete)
        (self.root / 'link.txt').symlink_to('missing.txt')

        with patch.object(post_sync, 'send') as send:
            with self.assertRaises(FileNotFoundError):
                call_command('syncdatasource', self.datasource.name, stdout=StringIO())

        self.assert_files_unchanged()
        self.assertEqual(self.datasource.status, DataSourceStatusChoices.FAILED)
        template.refresh_from_db()
        self.assertEqual(template.data_file_id, obsolete.pk)
        self.assertTrue(AutoSyncRecord.objects.filter(pk=autosync.pk, datafile=obsolete).exists())
        send.assert_not_called()

    def test_sync_follows_symlinks(self):
        """Symbolic links to files are synced by default, including those to files outside the source."""
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        (Path(outside.name) / 'secret.txt').write_text('secret\n')
        (self.root / 'outside.txt').symlink_to(Path(outside.name) / 'secret.txt')
        (self.root / 'inside.txt').symlink_to('a.txt')
        (self.root / 'subdir').symlink_to(outside.name, target_is_directory=True)

        self.datasource.sync()

        self.assertEqual(
            dict(self.datasource.datafiles.values_list('path', 'data')),
            {'a.txt': b'new\n', 'b.txt': b'new\n', 'inside.txt': b'new\n', 'outside.txt': b'secret\n'},
        )

    @override_settings(DATA_SOURCE_FOLLOW_SYMLINKS=False)
    def test_sync_ignores_symlinks(self):
        """Symbolic links are skipped when DATA_SOURCE_FOLLOW_SYMLINKS is disabled, even those with missing targets."""
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        (Path(outside.name) / 'secret.txt').write_text('secret\n')
        (self.root / 'outside.txt').symlink_to(Path(outside.name) / 'secret.txt')
        (self.root / 'inside.txt').symlink_to('a.txt')
        (self.root / 'dangling.txt').symlink_to('missing.txt')

        self.datasource.sync()

        self.assert_files_synced()

    def test_sync_removes_symlinked_files(self):
        """Files synced through symbolic links are removed once DATA_SOURCE_FOLLOW_SYMLINKS is disabled."""
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        (Path(outside.name) / 'c.txt').write_text('new\n')
        (self.root / 'link.txt').symlink_to('a.txt')
        (self.root / 'subdir').mkdir()
        (self.root / 'subdir' / 'c.txt').write_text('new\n')
        self.datasource.sync()
        self.assertEqual(
            set(self.datasource.datafiles.values_list('path', flat=True)),
            {'a.txt', 'b.txt', 'link.txt', 'subdir/c.txt'},
        )

        # Replace the directory with a symbolic link to one holding the same file
        (self.root / 'subdir' / 'c.txt').unlink()
        (self.root / 'subdir').rmdir()
        (self.root / 'subdir').symlink_to(outside.name, target_is_directory=True)
        with override_settings(DATA_SOURCE_FOLLOW_SYMLINKS=False):
            self.datasource.sync()

        self.assert_files_synced()

    def test_sync_removes_looping_symlinks(self):
        """A synced file replaced by a symbolic link to itself is removed when DATA_SOURCE_FOLLOW_SYMLINKS is off."""
        (self.root / 'loop.txt').write_text('new\n')
        self.datasource.sync()
        self.assertTrue(self.datasource.datafiles.filter(path='loop.txt').exists())

        (self.root / 'loop.txt').unlink()
        (self.root / 'loop.txt').symlink_to('loop.txt')
        with override_settings(DATA_SOURCE_FOLLOW_SYMLINKS=False):
            self.datasource.sync()

        self.assert_files_synced()

    def test_sync_rolls_back_create_failure(self):
        """A sync that fails creating its new files keeps the synced files."""
        with patch.object(RestrictedQuerySet, 'bulk_create', side_effect=IntegrityError('Simulated bulk create error')):
            with self.assertRaisesMessage(IntegrityError, 'Simulated bulk create error'):
                self.datasource.sync()

        self.assert_files_unchanged()

    def test_sync_rolls_back_backend_cleanup_failure(self):
        """A sync whose backend fails during cleanup keeps the synced files."""

        @contextmanager
        def fetch(backend):
            yield str(self.root)
            raise OSError('Simulated cleanup error')

        with patch.object(LocalBackend, 'fetch', fetch):
            with self.assertRaisesMessage(OSError, 'Simulated cleanup error'):
                self.datasource.sync()

        self.assert_files_unchanged()

    def test_sync_locks_datasource_before_reading_files(self):
        """Take the sync lock inside the transaction, before the files are read and the sync completes."""
        with CaptureQueriesContext(connection) as context:
            self.datasource.sync()

        queries = [query['sql'] for query in context.captured_queries]
        begins = [i for i, sql in enumerate(queries) if sql.startswith('SAVEPOINT')]
        locks = [i for i, sql in enumerate(queries) if 'pg_advisory_xact_lock' in sql]
        reads = [i for i, sql in enumerate(queries) if sql.startswith('SELECT') and 'FROM "core_datafile"' in sql]
        completions = [
            i for i, sql in enumerate(queries) if sql.startswith('UPDATE "core_datasource"') and "'completed'" in sql
        ]
        commits = [i for i, sql in enumerate(queries) if sql.startswith('RELEASE SAVEPOINT')]
        self.assertTrue(locks)
        self.assertLess(begins[0], locks[0])
        self.assertLess(locks[0], reads[0])
        self.assertLess(reads[0], completions[0])
        self.assertLess(completions[0], commits[0])

    def test_post_sync_failure_preserves_synced_files(self):
        """A failing post_sync receiver leaves the completed sync in place."""
        with patch.object(post_sync, 'send', side_effect=SyncError('Simulated post_sync error')):
            with self.assertRaisesMessage(SyncError, 'Simulated post_sync error'):
                self.datasource.sync()

        self.assert_files_synced()

    def test_sync_pins_datafile_queries_to_transaction_connection(self):
        """Run the data file reads, updates and deletes of a sync on its transaction's connection."""
        # Django routes a new data file's construction and validation itself
        (self.root / 'b.txt').unlink()

        with override_settings(DATABASE_ROUTERS=[PinnedConnectionRouter(DataFile)]):
            self.datasource.sync()

        self.assertEqual(dict(self.datasource.datafiles.values_list('path', 'data')), {'a.txt': b'new\n'})

    def test_sync_records_revision(self):
        """The revision reported by the backend is saved and available to post_sync receivers."""
        revision = {
            'revision': '0123456789abcdef0123456789abcdef01234567',
            'message': 'Update files',
            'author': 'Jane Doe <jane@example.com>',
            'time': datetime(2026, 1, 1, 12, 0, tzinfo=UTC),
        }
        expected = {
            'revision': revision['revision'],
            'revision_message': revision['message'],
            'revision_author': revision['author'],
            'revision_time': revision['time'],
        }
        received = {}

        def receiver(sender, instance, **kwargs):
            received.update({field: getattr(instance, field) for field in expected})

        post_sync.connect(receiver)
        self.addCleanup(post_sync.disconnect, receiver)
        with patch.object(LocalBackend, 'get_revision', return_value=revision):
            self.datasource.sync()

        self.assertEqual(received, expected)
        self.assert_files_synced()
        for field, value in expected.items():
            self.assertEqual(getattr(self.datasource, field), value)

    def test_sync_clears_revision_when_backend_reports_none(self):
        """A backend which reports no revision leaves the revision fields empty."""
        DataSource.objects.filter(pk=self.datasource.pk).update(
            revision='abc123', revision_message='Old', revision_author='Jane Doe', revision_time=timezone.now()
        )

        self.datasource.sync()

        self.assert_files_synced()
        for field in ('revision', 'revision_message', 'revision_author', 'revision_time'):
            self.assertIsNone(getattr(self.datasource, field))

    def test_sync_revision_failure_does_not_fail_sync(self):
        """An error reading the revision is logged, and the sync completes without one."""
        with patch.object(LocalBackend, 'get_revision', side_effect=ValueError('Simulated revision error')):
            with self.assertLogs('netbox.core.data', level='WARNING') as logs:
                self.datasource.sync()

        self.assertIn('Simulated revision error', logs.output[0])
        self.assert_files_synced()
        self.assertIsNone(self.datasource.revision)

    def test_sync_discards_invalid_revision(self):
        """A revision which can't be stored is logged and discarded, and the sync completes without one."""
        for revision in (['not', 'a', 'dict'], {'revision': 'abc123', 'time': 'not a time'}):
            with self.subTest(revision=revision):
                with patch.object(LocalBackend, 'get_revision', return_value=revision):
                    with self.assertLogs('netbox.core.data', level='WARNING'):
                        self.datasource.sync()

                self.assert_files_synced()
                self.assertIsNone(self.datasource.revision)

    def test_sync_strips_nul_characters_from_revision(self):
        """NUL characters, which PostgreSQL can't store, are removed from the revision values."""
        revision = {'revision': 'abc\x00123', 'message': 'Update\x00 files', 'author': 'Jane\x00 Doe'}
        with patch.object(LocalBackend, 'get_revision', return_value=revision):
            self.datasource.sync()

        self.assert_files_synced()
        self.assertEqual(self.datasource.revision, 'abc123')
        self.assertEqual(self.datasource.revision_message, 'Update files')
        self.assertEqual(self.datasource.revision_author, 'Jane Doe')

    def test_short_revision(self):
        """Only hash revisions are abbreviated."""
        for revision, expected in (
            (None, None),
            ('0123456789abcdef0123456789abcdef01234567', '0123456'),
            ('0123456789abcdef' * 4, '0123456'),
            ('release-2026-01', 'release-2026-01'),
            ('0123456789ABCDEF0123456789ABCDEF01234567', '0123456789ABCDEF0123456789ABCDEF01234567'),
        ):
            with self.subTest(revision=revision):
                self.assertEqual(DataSource(revision=revision).short_revision, expected)

    def test_sync_truncates_long_revision_values(self):
        """Revision values longer than their fields are truncated rather than failing the sync."""
        revision = {'revision': 'a' * 100, 'author': 'b' * 300}
        with patch.object(LocalBackend, 'get_revision', return_value=revision):
            self.datasource.sync()

        self.assert_files_synced()
        self.assertEqual(self.datasource.revision, 'a' * 64)
        self.assertEqual(self.datasource.revision_author, 'b' * 200)

    def test_sync_keeps_paths_repeating_source_root(self):
        """A file below a directory repeating the source root syncs under its full path."""
        # Repeat the whole root string below it, as /scripts/scripts_old does for /scripts
        nested_path = f'{self.root}_old/legacy.py'.lstrip('/')
        (self.root / nested_path).parent.mkdir(parents=True)
        (self.root / nested_path).write_text('nested\n')
        (self.root / 'legacy.py').write_text('root\n')

        self.datasource.sync()

        self.assertEqual(
            dict(self.datasource.datafiles.values_list('path', 'data')),
            {'a.txt': b'new\n', 'b.txt': b'new\n', 'legacy.py': b'root\n', nested_path: b'nested\n'},
        )

    @override_settings(ALLOWED_DATA_BACKENDS=['local'])
    def test_clean_rejects_disallowed_backend(self):
        """A data source can't be created with, or changed to, a backend excluded by ALLOWED_DATA_BACKENDS."""
        new_datasource = DataSource(name='Data Source 3', type='git', source_url='https://example.invalid/repo.git')
        with self.assertRaises(ValidationError) as cm:
            new_datasource.full_clean()
        self.assertIn('type', cm.exception.message_dict)

        self.datasource.type = 'git'
        self.datasource.source_url = 'https://example.invalid/repo.git'
        with self.assertRaises(ValidationError) as cm:
            self.datasource.full_clean()
        self.assertIn('type', cm.exception.message_dict)

    @override_settings(ALLOWED_DATA_BACKENDS=[])
    def test_clean_permits_editing_source_with_disallowed_backend(self):
        """An existing data source can still be edited after its backend is excluded by ALLOWED_DATA_BACKENDS."""
        self.datasource.enabled = False
        self.datasource.full_clean()

    @override_settings(ALLOWED_DATA_BACKENDS=[])
    def test_sync_rejects_disallowed_backend(self):
        """A data source with a backend excluded by ALLOWED_DATA_BACKENDS can't be synced."""
        self.assertFalse(self.datasource.ready_for_sync)
        with self.assertRaisesMessage(SyncError, 'backend is not enabled'):
            self.datasource.sync()
        self.assert_files_unchanged()
        self.assertEqual(self.datasource.status, DataSourceStatusChoices.COMPLETED)


class DataSourceLocalPathsTestCase(TestCase):

    def setUp(self):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.base = Path(temp_dir.name)
        self.permitted = self.base / 'permitted'
        self.root = self.permitted / 'source'
        self.root.mkdir(parents=True)
        (self.root / 'a.txt').write_text('a\n')
        self.outside = self.base / 'outside'
        self.outside.mkdir()
        (self.outside / 'secret.txt').write_text('secret\n')

    def test_clean_unrestricted_by_default(self):
        DataSource(name='Source', type='local', source_url=str(self.outside)).full_clean()

    def test_clean_permitted_path(self):
        with override_settings(DATA_SOURCE_LOCAL_PATHS=[str(self.permitted)]):
            DataSource(name='Source', type='local', source_url=self.root.as_uri()).full_clean()

    def test_clean_prohibited_paths(self):
        urls = (
            str(self.outside),
            f'{self.permitted}/../outside',
            str(self.base / 'permitted_other'),
        )
        (self.root / 'link').symlink_to(self.outside, target_is_directory=True)
        urls += (str(self.root / 'link'),)
        with override_settings(DATA_SOURCE_LOCAL_PATHS=[str(self.permitted)]):
            for url in urls:
                with self.subTest(url=url), self.assertRaises(ValidationError):
                    DataSource(name='Source', type='local', source_url=url).full_clean()

    @override_settings(DATA_SOURCE_LOCAL_PATHS=[])
    def test_clean_empty_list_prohibits_all_local_paths(self):
        with self.assertRaises(ValidationError):
            DataSource(name='Source', type='local', source_url=str(self.root)).full_clean()

    @override_settings(DATA_SOURCE_LOCAL_PATHS=[])
    def test_clean_git_backend(self):
        with self.assertRaises(ValidationError):
            DataSource(name='Source', type='git', source_url=self.root.as_uri()).full_clean()
        DataSource(name='Source', type='git', source_url='git@github.com:owner/repo.git').full_clean()

    @override_settings(DATA_SOURCE_LOCAL_PATHS=[])
    def test_path_check_does_not_initialize_backend(self):
        """The path is checked without initializing the backend, so its configuration and parameters don't matter."""
        with patch.object(LocalBackend, 'init_config', side_effect=ImproperlyConfigured) as init_config:
            datasource = DataSource(name='Source', type='local', source_url=str(self.root), parameters=['invalid'])
            self.assertFalse(datasource.ready_for_sync)
            with self.assertRaises(ValidationError):
                datasource.full_clean()
        init_config.assert_not_called()

    @override_settings(DATA_SOURCE_LOCAL_PATHS=[])
    def test_clean_invalid_url(self):
        """Path validation is skipped for an invalid URL (syncing fails instead), but other errors propagate."""
        DataSource(name='Source', type='git', source_url='https://[invalid/repo.git').full_clean()
        with patch.object(LocalBackend, 'get_local_path', side_effect=ImportError):
            with self.assertRaises(ImportError):
                DataSource(name='Source', type='local', source_url=str(self.root)).full_clean()

    @override_settings(DATA_SOURCE_LOCAL_PATHS=[])
    def test_clean_invalid_fields(self):
        """The path check is skipped for a missing URL."""
        with self.assertRaises(ValidationError) as cm:
            DataSource(name='Source', type='git', source_url='').full_clean()
        self.assertEqual(list(cm.exception.message_dict), ['source_url'])
        self.assertNotIn('permitted', str(cm.exception))

    def test_clean_disabled_source_with_prohibited_path(self):
        """A data source whose path isn't permitted can be saved only while disabled."""
        datasource = DataSource.objects.create(name='Source', type='local', source_url=str(self.outside))

        with override_settings(DATA_SOURCE_LOCAL_PATHS=[str(self.permitted)]):
            self.assertFalse(datasource.local_path_allowed)
            self.assertFalse(datasource.ready_for_sync)
            with self.assertRaises(ValidationError):
                datasource.full_clean()

            datasource.enabled = False
            datasource.full_clean()
            datasource.save()

            datasource.enabled = True
            with self.assertRaises(ValidationError):
                datasource.full_clean()

    def test_sync_prohibited_path(self):
        """An existing data source whose path is no longer permitted fails to sync."""
        datasource = DataSource.objects.create(name='Source', type='local', source_url=str(self.root))

        with override_settings(DATA_SOURCE_LOCAL_PATHS=[str(self.outside)]):
            with self.assertRaises(SyncError):
                datasource.sync()

        datasource.refresh_from_db()
        self.assertEqual(datasource.status, DataSourceStatusChoices.NEW)
        self.assertFalse(datasource.datafiles.exists())

    @override_settings(DATA_SOURCE_LOCAL_PATHS=[])
    def test_sync_invalid_url(self):
        """An invalid source URL fails the sync with a SyncError."""
        datasource = DataSource.objects.create(name='Source', type='git', source_url='https://[invalid/repo.git')

        with self.assertRaisesMessage(SyncError, 'Invalid source URL'):
            datasource.sync()

    def test_sync_symlinks(self):
        """Symlinks are followed only to files within a permitted directory."""
        (self.permitted / 'shared.txt').write_text('shared\n')
        (self.root / 'shared.txt').symlink_to(self.permitted / 'shared.txt')
        (self.root / 'secret.txt').symlink_to(self.outside / 'secret.txt')
        datasource = DataSource.objects.create(name='Source', type='local', source_url=str(self.root))

        with override_settings(DATA_SOURCE_LOCAL_PATHS=[str(self.permitted)]):
            with self.assertLogs('netbox.core.data', level='DEBUG') as logs:
                datasource.sync()

        self.assertEqual(
            dict(datasource.datafiles.values_list('path', 'data')),
            {'a.txt': b'a\n', 'shared.txt': b'shared\n'},
        )
        self.assertIn('DEBUG:netbox.core.data:Skipping secret.txt', '\n'.join(logs.output))
        self.assertIn('INFO:netbox.core.data:Skipped 1 files', '\n'.join(logs.output))

    def test_sync_skips_unreadable_outside_file(self):
        """A symlink to an outside file is skipped without opening it, so an unreadable target doesn't fail the sync."""
        (self.outside / 'secret.txt').chmod(0)
        self.addCleanup((self.outside / 'secret.txt').chmod, 0o600)
        (self.root / 'secret.txt').symlink_to(self.outside / 'secret.txt')
        datasource = DataSource.objects.create(name='Source', type='local', source_url=str(self.root))

        with override_settings(DATA_SOURCE_LOCAL_PATHS=[str(self.permitted)]):
            with patch('core.models.data.open', wraps=open, create=True) as mock_open:
                datasource.sync()

        self.assertEqual(list(datasource.datafiles.values_list('path', flat=True)), ['a.txt'])
        self.assertNotIn(str(self.root / 'secret.txt'), [call.args[0] for call in mock_open.call_args_list])

    def test_sync_removes_prohibited_symlink(self):
        """A synced file which is replaced by a symlink to a prohibited location is removed."""
        datasource = DataSource.objects.create(name='Source', type='local', source_url=str(self.root))
        datasource.sync()
        (self.root / 'a.txt').unlink()
        (self.root / 'a.txt').symlink_to(self.outside / 'secret.txt')

        with override_settings(DATA_SOURCE_LOCAL_PATHS=[str(self.permitted)]):
            with self.assertLogs('netbox.core.data', level='WARNING') as logs:
                datasource.sync()

        self.assertFalse(datasource.datafiles.exists())
        self.assertIn('Removing a.txt', logs.output[0])

    def test_refresh_from_disk_swapped_file(self):
        """A file which no longer matches its checked path when opened (e.g. swapped for a symlink) isn't read."""
        (self.root / 'b.txt').write_text('b\n')
        (self.root / 'secret.txt').symlink_to(self.outside / 'secret.txt')
        datafile = DataFile(path='secret.txt')

        with override_settings(DATA_SOURCE_LOCAL_PATHS=[str(self.permitted)]):
            roots = resolve_local_path_roots()
            # Resolve to a permitted file other than the one opened, as if the symlink were swapped back after opening
            with patch('os.path.realpath', return_value=str(self.root / 'b.txt')):
                with self.assertRaises(LocalPathNotPermitted):
                    datafile.refresh_from_disk(source_root=str(self.root), permitted_roots=roots)
        self.assertFalse(datafile.data)

    def test_sync_unrestricted_by_default(self):
        (self.root / 'secret.txt').symlink_to(self.outside / 'secret.txt')
        datasource = DataSource.objects.create(name='Source', type='local', source_url=str(self.root))

        datasource.sync()

        self.assertEqual(datasource.datafiles.get(path='secret.txt').data, b'secret\n')


class ObjectTypeTestCase(TestCase):

    def test_create(self):
        """
        Test that an ObjectType created for a given app_label & model name will be automatically assigned to
        the appropriate ContentType.
        """
        kwargs = {
            'app_label': 'foo',
            'model': 'bar',
        }
        ct = ContentType.objects.create(**kwargs)
        ot = ObjectType.objects.create(**kwargs)
        self.assertEqual(ot.contenttype_ptr, ct)

    def test_get_by_natural_key(self):
        """
        Test that get_by_natural_key() returns the appropriate ObjectType.
        """
        self.assertEqual(
            ObjectType.objects.get_by_natural_key('dcim', 'site'),
            ObjectType.objects.get(app_label='dcim', model='site')
        )
        with self.assertRaises(ObjectDoesNotExist):
            ObjectType.objects.get_by_natural_key('foo', 'bar')

    def test_get_for_id(self):
        """
        Test that get_by_id() returns the appropriate ObjectType.
        """
        ot = ObjectType.objects.get_by_natural_key('dcim', 'site')
        self.assertEqual(
            ObjectType.objects.get_for_id(ot.pk),
            ObjectType.objects.get(pk=ot.pk)
        )
        with self.assertRaises(ObjectDoesNotExist):
            ObjectType.objects.get_for_id(0)

    def test_get_for_model(self):
        """
        Test that get_by_model() returns the appropriate ObjectType.
        """
        self.assertEqual(
            ObjectType.objects.get_for_model(Site),
            ObjectType.objects.get_by_natural_key('dcim', 'site')
        )

    def test_get_for_models(self):
        """
        Test that get_by_models() returns the appropriate ObjectType mapping.
        """
        self.assertEqual(
            ObjectType.objects.get_for_models(Site, Location, Device),
            {
                Site: ObjectType.objects.get_by_natural_key('dcim', 'site'),
                Location: ObjectType.objects.get_by_natural_key('dcim', 'location'),
                Device: ObjectType.objects.get_by_natural_key('dcim', 'device'),
            }
        )

    def test_public(self):
        """
        Test that public() returns only ObjectTypes for public models.
        """
        public_ots = ObjectType.objects.public()
        self.assertIn(ObjectType.objects.get_by_natural_key('dcim', 'site'), public_ots)
        self.assertNotIn(ObjectType.objects.get_by_natural_key('extras', 'taggeditem'), public_ots)

    def test_with_feature(self):
        """
        Test that with_feature() returns only ObjectTypes for models which support the specified feature.
        """
        bookmarks_ots = ObjectType.objects.with_feature('bookmarks')
        self.assertIn(ObjectType.objects.get_by_natural_key('dcim', 'site'), bookmarks_ots)
        self.assertNotIn(ObjectType.objects.get_by_natural_key('dcim', 'cabletermination'), bookmarks_ots)


class JobTestCase(TestCase):

    def _make_job(self, user, notifications, **kwargs):
        """
        Create and return a persisted Job with the given user and notifications setting.
        """
        return Job.objects.create(
            name='Test Job',
            job_id=uuid.uuid4(),
            user=user,
            notifications=notifications,
            status=JobStatusChoices.STATUS_RUNNING,
            **kwargs,
        )

    def test_enqueue_with_parent(self):
        """
        A job enqueued with a parent records it, and the parent is not passed to the job's callable.
        """
        received = {}

        def func(**kwargs):
            received.update(kwargs)

        parent = self._make_job(None, JobNotificationChoices.NOTIFICATION_NEVER)
        job = Job.enqueue(func, name='Child Job', immediate=True, parent=parent, foo='bar')

        # The parent instance is not cached on the job, and so not pickled into its RQ payload
        self.assertFalse(Job.parent.is_cached(job))
        job.refresh_from_db()
        self.assertEqual(job.parent, parent)
        self.assertEqual(received['foo'], 'bar')
        self.assertNotIn('parent', received)

    def test_enqueue_with_classification(self):
        """
        A job enqueued with a source and a system classification records both, and passes neither to its callable.
        """
        received = {}

        def func(**kwargs):
            received.update(kwargs)

        job = Job.enqueue(func, name='Plugin Job', source='removed_plugin', is_system=False, immediate=True, foo='bar')

        job.refresh_from_db()
        self.assertEqual(job.source, 'removed_plugin')
        self.assertIs(job.is_system, False)
        self.assertEqual(received['foo'], 'bar')
        self.assertNotIn('source', received)
        self.assertNotIn('is_system', received)

    def test_enqueue_without_classification(self):
        """
        A job enqueued without a source or a system classification records both as unknown.
        """
        job = Job.enqueue(lambda **kwargs: None, name='Unclassified Job', source=None, immediate=True)

        job.refresh_from_db()
        self.assertEqual(job.source, '')
        self.assertIsNone(job.is_system)

    @patch('core.models.jobs.django_rq.get_queue')
    def test_delete_parent_retains_children(self, mock_get_queue):
        """
        Deleting a job leaves its children in place, without a parent.
        """
        parent = self._make_job(None, JobNotificationChoices.NOTIFICATION_NEVER)
        child = self._make_job(None, JobNotificationChoices.NOTIFICATION_NEVER, parent=parent)

        with self.captureOnCommitCallbacks(execute=True):
            parent.delete()

        child.refresh_from_db()
        self.assertIsNone(child.parent)
        # Only the parent's RQ job is canceled
        mock_get_queue.return_value.fetch_job.assert_called_once_with(str(parent.job_id))

    @patch('core.models.jobs.django_rq.get_queue')
    def test_terminate_after_parent_deleted(self, mock_get_queue):
        """
        A copy of a job loaded before its parent was deleted does not restore the deleted parent when saved.
        """
        parent = self._make_job(None, JobNotificationChoices.NOTIFICATION_NEVER)
        child = self._make_job(None, JobNotificationChoices.NOTIFICATION_NEVER, parent=parent)
        stale_child = Job.objects.get(pk=child.pk)

        parent.delete()
        stale_child.terminate()

        child.refresh_from_db()
        self.assertIsNone(child.parent_id)
        self.assertEqual(child.status, JobStatusChoices.STATUS_COMPLETED)

    @patch('core.models.jobs.django_rq.get_queue')
    def test_terminate_while_parent_deleted(self, mock_get_queue):
        """
        A job's parent being deleted during the save which terminates it does not fail the save.
        """
        parent = self._make_job(None, JobNotificationChoices.NOTIFICATION_NEVER)
        child = self._make_job(None, JobNotificationChoices.NOTIFICATION_NEVER, parent=parent)

        def delete_parent(sender, instance, **kwargs):
            if instance.pk == child.pk:
                Job.objects.filter(pk=parent.pk).delete()

        pre_save.connect(delete_parent, sender=Job)
        try:
            child.terminate()
        finally:
            pre_save.disconnect(delete_parent, sender=Job)

        # Foreign keys are checked at commit, which the test transaction never reaches
        connection.check_constraints(table_names=[Job._meta.db_table])
        child.refresh_from_db()
        self.assertIsNone(child.parent_id)
        self.assertEqual(child.status, JobStatusChoices.STATUS_COMPLETED)

    def test_save_does_not_query_parent(self):
        """
        Saving an existing job issues only its update, which leaves the parent unwritten.
        """
        parent = self._make_job(None, JobNotificationChoices.NOTIFICATION_NEVER)
        child = self._make_job(None, JobNotificationChoices.NOTIFICATION_NEVER, parent=parent)

        with CaptureQueriesContext(connection) as ctx:
            child.save()
            child.save(update_fields=['status'])
        job_queries = [q['sql'] for q in ctx.captured_queries if '"core_job"' in q['sql']]
        self.assertEqual(len(job_queries), 2)
        self.assertTrue(all(sql.startswith('UPDATE') and '"parent_id"' not in sql for sql in job_queries))

    @patch('core.models.jobs.get_rq_connection', MagicMock())  # 'my_custom_queue' is not in RQ_QUEUES
    @patch('core.models.jobs.django_rq.get_queue')
    def test_delete_cancels_job_from_correct_queue(self, mock_get_queue):
        """
        Test that when a job is deleted, it's canceled from the correct queue.
        """
        mock_queue = MagicMock()
        mock_rq_job = MagicMock()
        mock_queue.fetch_job.return_value = mock_rq_job
        mock_get_queue.return_value = mock_queue

        def dummy_func(**kwargs):
            pass

        # Enqueue a job with a custom queue name
        custom_queue = 'my_custom_queue'
        job = Job.enqueue(
            func=dummy_func,
            name='Test Job',
            queue_name=custom_queue
        )

        # Reset mock to clear enqueue call
        mock_get_queue.reset_mock()

        # Delete the job
        with self.captureOnCommitCallbacks(execute=True):
            job.delete()
            mock_get_queue.assert_not_called()

        # Verify the correct queue was used for cancellation
        mock_get_queue.assert_called_with(custom_queue)
        mock_queue.fetch_job.assert_called_with(str(job.job_id))
        mock_rq_job.cancel.assert_called_once()

    @patch('core.models.jobs.django_rq.get_queue')
    def test_delete_rollback_keeps_task(self, mock_get_queue):
        """Rolling back a job deletion preserves its RQ task."""
        job = self._make_job(None, JobNotificationChoices.NOTIFICATION_NEVER)
        pk = job.pk
        with self.captureOnCommitCallbacks(execute=True), transaction.atomic():
            job.delete()
            transaction.set_rollback(True)

        self.assertTrue(Job.objects.filter(pk=pk).exists())
        mock_get_queue.assert_not_called()

    @patch('core.models.jobs.django_rq.get_queue')
    def test_delete_with_deferred_fields(self, mock_get_queue):
        """Deleting a partially loaded job cancels its RQ task."""
        job_id = str(self._make_job(None, JobNotificationChoices.NOTIFICATION_NEVER).job_id)
        job = Job.objects.only('pk').get(job_id=job_id)
        with self.captureOnCommitCallbacks(execute=True):
            job.delete()

        mock_get_queue.return_value.fetch_job.assert_called_once_with(job_id)
        mock_get_queue.return_value.fetch_job.return_value.cancel.assert_called_once()

    @patch('core.models.jobs.django_rq.get_queue')
    def test_delete_logs_failed_cancellation(self, mock_get_queue):
        """A failed RQ cancellation is logged once the deletion has committed."""
        job = self._make_job(None, JobNotificationChoices.NOTIFICATION_NEVER, queue_name='my_custom_queue')
        mock_get_queue.return_value.fetch_job.return_value.cancel.side_effect = RedisConnectionError('Connection lost')
        with self.assertLogs('netbox.jobs', level='ERROR') as logs, self.captureOnCommitCallbacks(execute=True):
            job.delete()

        self.assertFalse(Job.objects.filter(job_id=job.job_id).exists())
        self.assertIn(str(job.job_id), logs.output[0])
        self.assertIn('my_custom_queue', logs.output[0])

    @patch('core.models.jobs.django_rq.get_queue')
    def test_enqueue_reuses_tasks_client(self, mock_get_queue):
        """
        Enqueued jobs share the process-wide Redis client of their queue.
        """
        def dummy_func(**kwargs):
            pass

        Job.enqueue(func=dummy_func, name='Job 1')
        Job.enqueue(func=dummy_func, name='Job 2')

        self.assertEqual(mock_get_queue.call_count, 2)
        for call in mock_get_queue.call_args_list:
            self.assertIs(call.kwargs.get('connection'), get_rq_connection(RQ_QUEUE_DEFAULT))

    @patch('core.models.jobs.job_start')
    def test_start_waiting_job(self, mock_job_start):
        """A pending or scheduled Job is claimed and marked running."""
        for status in (JobStatusChoices.STATUS_PENDING, JobStatusChoices.STATUS_SCHEDULED):
            with self.subTest(status=status):
                job = Job.objects.create(name='Test Job', job_id=uuid.uuid4(), status=status)

                self.assertTrue(job.start())

                started = job.started
                self.assertIsNotNone(started)
                self.assertEqual(job.status, JobStatusChoices.STATUS_RUNNING)
                job.refresh_from_db()
                self.assertEqual(job.status, JobStatusChoices.STATUS_RUNNING)
                self.assertEqual(job.started, started)
                mock_job_start.send.assert_called_once_with(job)
                mock_job_start.reset_mock()

    @patch('core.models.jobs.job_start')
    def test_start_deleted_job(self, mock_job_start):
        """A deleted Job is neither claimed nor re-created."""
        job = Job.objects.create(name='Test Job', job_id=uuid.uuid4())
        Job.objects.filter(pk=job.pk).delete()

        self.assertFalse(job.start())

        self.assertFalse(Job.objects.filter(pk=job.pk).exists())
        self.assertIsNone(job.started)
        mock_job_start.send.assert_not_called()

    @patch('core.models.jobs.job_start')
    def test_start_non_waiting_job(self, mock_job_start):
        """A running or terminated Job is not claimed and keeps its status."""
        for status in (JobStatusChoices.STATUS_RUNNING, *JobStatusChoices.TERMINAL_STATE_CHOICES):
            with self.subTest(status=status):
                job = Job.objects.create(name='Test Job', job_id=uuid.uuid4())
                Job.objects.filter(pk=job.pk).update(status=status)

                self.assertFalse(job.start())

                job.refresh_from_db()
                self.assertEqual(job.status, status)
                self.assertIsNone(job.started)
                mock_job_start.send.assert_not_called()

    @patch('core.models.jobs.job_start')
    def test_start_already_started_job(self, mock_job_start):
        """A waiting Job that already has a start time is not claimed."""
        job = Job.objects.create(name='Test Job', job_id=uuid.uuid4())
        started = timezone.now()
        Job.objects.filter(pk=job.pk).update(started=started)

        self.assertFalse(job.start())

        job.refresh_from_db()
        self.assertEqual(job.started, started)
        self.assertEqual(job.status, JobStatusChoices.STATUS_PENDING)
        mock_job_start.send.assert_not_called()

    @patch('core.models.jobs.job_start')
    def test_start_once(self, mock_job_start):
        """Two copies of one Job claim it only once."""
        job = Job.objects.create(name='Test Job', job_id=uuid.uuid4())
        stale_job = Job.objects.get(pk=job.pk)

        self.assertTrue(job.start())
        started = job.started
        self.assertFalse(stale_job.start())
        self.assertFalse(job.start())

        job.refresh_from_db()
        self.assertEqual(job.started, started)
        mock_job_start.send.assert_called_once_with(job)

    @patch('core.models.jobs.job_start')
    def test_start_job_id_mismatch(self, mock_job_start):
        """A stale copy cannot claim a Job whose task ID has changed."""
        job = Job.objects.create(name='Test Job', job_id=uuid.uuid4())
        stale_job = Job.objects.get(pk=job.pk)
        Job.objects.filter(pk=job.pk).update(job_id=uuid.uuid4())

        self.assertFalse(stale_job.start())

        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_PENDING)
        self.assertIsNone(job.started)
        mock_job_start.send.assert_not_called()

    @patch('core.models.jobs.job_start')
    def test_start_preserves_other_fields(self, mock_job_start):
        """Claiming a Job writes only its status and start time."""
        job = Job.objects.create(name='Test Job', job_id=uuid.uuid4())
        stale_job = Job.objects.get(pk=job.pk)
        Job.objects.filter(pk=job.pk).update(name='Renamed')

        self.assertTrue(stale_job.start())

        job.refresh_from_db()
        self.assertEqual(job.name, 'Renamed')
        self.assertEqual(job.status, JobStatusChoices.STATUS_RUNNING)

    def test_user_was_deleted_reads_write_database(self):
        """The deleted-user check reads the Job's write database, never a read replica."""
        user = User.objects.create_user(username='pinned-user')
        job = self._make_job(user, JobNotificationChoices.NOTIFICATION_NEVER)
        User.objects.filter(pk=user.pk).delete()

        with override_settings(DATABASE_ROUTERS=[PinnedConnectionRouter(User)]):
            self.assertTrue(job._user_was_deleted())

    @patch('core.models.jobs.job_end')
    def test_terminate_notification_always(self, mock_job_end):
        """
        With notifications=always, a Notification should be created for every
        terminal status (completed, failed, errored).
        """
        user = User.objects.create_user(username='notification-always')

        for status in (
            JobStatusChoices.STATUS_COMPLETED,
            JobStatusChoices.STATUS_FAILED,
            JobStatusChoices.STATUS_ERRORED,
        ):
            with self.subTest(status=status):
                job = self._make_job(user, JobNotificationChoices.NOTIFICATION_ALWAYS)
                job.terminate(status=status)
                self.assertEqual(
                    Notification.objects.filter(user=user, object_id=job.pk).count(),
                    1,
                    msg=f"Expected a notification for status={status} with notifications=always",
                )

    @patch('core.models.jobs.job_end')
    def test_terminate_notification_on_failure(self, mock_job_end):
        """
        With notifications=on_failure, a Notification should be created only for
        non-completed terminal statuses (failed, errored), not for completed.
        """
        user = User.objects.create_user(username='notification-on-failure')

        # No notification on successful completion
        job = self._make_job(user, JobNotificationChoices.NOTIFICATION_ON_FAILURE)
        job.terminate(status=JobStatusChoices.STATUS_COMPLETED)
        self.assertEqual(
            Notification.objects.filter(user=user, object_id=job.pk).count(),
            0,
            msg="Expected no notification for status=completed with notifications=on_failure",
        )

        # Notification on failure/error
        for status in (JobStatusChoices.STATUS_FAILED, JobStatusChoices.STATUS_ERRORED):
            with self.subTest(status=status):
                job = self._make_job(user, JobNotificationChoices.NOTIFICATION_ON_FAILURE)
                job.terminate(status=status)
                self.assertEqual(
                    Notification.objects.filter(user=user, object_id=job.pk).count(),
                    1,
                    msg=f"Expected a notification for status={status} with notifications=on_failure",
                )

    @patch('core.models.jobs.job_end')
    def test_terminate_notification_never(self, mock_job_end):
        """
        With notifications=never, no Notification should be created regardless
        of terminal status.
        """
        user = User.objects.create_user(username='notification-never')

        for status in (
            JobStatusChoices.STATUS_COMPLETED,
            JobStatusChoices.STATUS_FAILED,
            JobStatusChoices.STATUS_ERRORED,
        ):
            with self.subTest(status=status):
                job = self._make_job(user, JobNotificationChoices.NOTIFICATION_NEVER)
                job.terminate(status=status)
                self.assertEqual(
                    Notification.objects.filter(user=user, object_id=job.pk).count(),
                    0,
                    msg=f"Expected no notification for status={status} with notifications=never",
                )

    @patch('core.models.jobs.job_end')
    def test_terminate_updates_existing_notification(self, mock_job_end):
        """Terminating a Job re-issues its owner's existing notification as unread."""
        user = User.objects.create_user(username='notification-existing')
        datasource = DataSource.objects.create(name='Data Source 1', type='local')
        job = self._make_job(user, JobNotificationChoices.NOTIFICATION_ALWAYS, object=datasource)
        previous_time = timezone.now() - timedelta(days=1)
        notification = Notification.objects.create(user=user, object=job, event_type=JOB_FAILED, read=previous_time)
        Notification.objects.filter(pk=notification.pk).update(created=previous_time)

        job.name = 'Renamed Job'
        job.save(update_fields=('name',))
        job.terminate()

        notification.refresh_from_db()
        self.assertEqual(notification.event_type, JOB_COMPLETED)
        self.assertEqual(notification.object_repr, 'Renamed Job')
        self.assertEqual(notification.created, job.completed)
        self.assertIsNone(notification.read)
        mock_job_end.send.assert_called_once_with(job)

    @patch('core.models.jobs.job_end')
    def test_terminate_without_dispatch(self, mock_job_end):
        """Terminating without dispatch saves the outcome and leaves the notification and job_end for later."""
        user = User.objects.create_user(username='notification-deferred')
        job = self._make_job(user, JobNotificationChoices.NOTIFICATION_ON_FAILURE)

        job.terminate(status=JobStatusChoices.STATUS_FAILED, dispatch=False)

        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_FAILED)
        self.assertIsNotNone(job.completed)
        self.assertFalse(Notification.objects.filter(user=user, object_id=job.pk).exists())
        mock_job_end.send.assert_not_called()

        job._dispatch_termination()

        notification = Notification.objects.get(user=user, object_id=job.pk)
        self.assertEqual(notification.event_type, JOB_FAILED)
        mock_job_end.send.assert_called_once_with(job)

    @tag('regression')  # Ref: #23981
    @patch('core.models.jobs.job_end')
    def test_terminate_user_deleted_before_dispatch(self, mock_job_end):
        """Deferred dispatch excludes deleted users from notifications and job_end."""
        user = User.objects.create_user(username='notification-deleted-user')
        job = self._make_job(user, JobNotificationChoices.NOTIFICATION_ALWAYS)
        job.terminate(dispatch=False)
        # Simulate deletion by another process while the worker retains its cached user.
        User.objects.filter(pk=user.pk).delete()

        job._dispatch_termination()

        self.assertIsNone(job.user_id)
        self.assertFalse(Notification.objects.filter(object_id=job.pk).exists())
        mock_job_end.send.assert_called_once_with(job)

    @tag('regression')  # Ref: #23981
    @patch('core.models.jobs.job_end')
    def test_terminate_locks_user_before_job(self, mock_job_end):
        """Termination locks the user before the job to match the deletion order."""
        user = User.objects.create_user(username='job-owner')
        cases = {
            JobNotificationChoices.NOTIFICATION_ALWAYS: ['lock', 'save', 'lock'],
            JobNotificationChoices.NOTIFICATION_NEVER: ['save'],
        }
        for notifications, expected in cases.items():
            with self.subTest(notifications=notifications):
                job = self._make_job(user, notifications)
                with CaptureQueriesContext(connection) as context:
                    job.terminate()

                steps = []
                for query in context.captured_queries:
                    if query['sql'].startswith('UPDATE "core_job"'):
                        steps.append('save')
                    elif 'FROM "users_user"' in query['sql'] and query['sql'].endswith('FOR NO KEY UPDATE'):
                        steps.append('lock')
                self.assertEqual(steps, expected)

    @patch('core.models.jobs.job_end')
    def test_terminate_deleted_job(self, mock_job_end):
        """A deleted Job is not re-created on termination."""
        job = self._make_job(None, JobNotificationChoices.NOTIFICATION_NEVER)
        Job.objects.filter(pk=job.pk).delete()

        with self.assertRaises(Job.NotUpdated), transaction.atomic():
            job.terminate()

        self.assertFalse(Job.objects.filter(pk=job.pk).exists())
        mock_job_end.send.assert_not_called()

    @patch('core.models.jobs.job_end')
    def test_terminate_preserves_other_fields(self, mock_job_end):
        """Terminating a stale copy of a Job writes only its outcome, data and log."""
        job = self._make_job(None, JobNotificationChoices.NOTIFICATION_NEVER)
        stale_job = Job.objects.get(pk=job.pk)
        Job.objects.filter(pk=job.pk).update(name='Renamed')

        stale_job.terminate()

        job.refresh_from_db()
        self.assertEqual(job.name, 'Renamed')
        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)

    @patch('core.models.jobs.job_end')
    def test_execution_time_set_on_terminate(self, mock_job_end):
        """
        terminate() should set execution_time to (completed - started) for a started job.
        """
        job = self._make_job(None, JobNotificationChoices.NOTIFICATION_NEVER)
        job.started = timezone.now() - timedelta(seconds=90)
        job.save()

        job.terminate(status=JobStatusChoices.STATUS_COMPLETED)
        job.refresh_from_db()

        self.assertIsNotNone(job.execution_time)
        self.assertEqual(job.execution_time, job.completed - job.started)

    @patch('core.models.jobs.job_end')
    def test_execution_time_none_before_completion(self, mock_job_end):
        """
        A job which has not completed should have a null execution_time.
        """
        job = self._make_job(None, JobNotificationChoices.NOTIFICATION_NEVER)
        self.assertIsNone(job.execution_time)

    @patch('core.models.jobs.job_end')
    def test_execution_time_none_when_never_started(self, mock_job_end):
        """
        Terminating a job which was never started (no started timestamp) should leave
        execution_time null rather than computing a value from a missing start time.
        """
        job = self._make_job(None, JobNotificationChoices.NOTIFICATION_NEVER)
        self.assertIsNone(job.started)

        job.terminate(status=JobStatusChoices.STATUS_COMPLETED)

        self.assertIsNone(job.execution_time)

    def test_get_absolute_url(self):
        job = Job(pk=123, name='Test Job')
        self.assertEqual(job.get_absolute_url(), reverse('core:job', args=[123]))

        # Jobs for custom scripts link to the script result view
        job = Job(pk=123, name='Test Job', object_type=ObjectType.objects.get_for_model(Script), object_id=1)
        self.assertEqual(job.get_absolute_url(), reverse('extras:script_result', kwargs={'job_pk': 123}))

    @tag('regression')  # Ref: #23702
    def test_verbose_name_translation(self):
        # Meta labels are set at import, so eager gettext keeps them in DEFAULT_LANGUAGE (#23702)
        verbose_name = Job._meta.verbose_name
        self.assertIsInstance(verbose_name, Promise)
        with translation.override('nl'):
            self.assertEqual(str(verbose_name), gettext('job'))

    def test_lifetime_duration(self):
        self.assertEqual(Job(lifetime=90).lifetime_duration, timedelta(minutes=90))
        self.assertIsNone(Job().lifetime_duration)

    @patch('core.models.jobs.job_end')
    def test_terminate_sets_expiration(self, mock_job_end):
        """A finished job with a lifetime expires that long after its completion."""
        for status in JobStatusChoices.TERMINAL_STATE_CHOICES:
            with self.subTest(status=status):
                job = self._make_job(None, JobNotificationChoices.NOTIFICATION_NEVER, lifetime=60)
                job.terminate(status=status)
                job.refresh_from_db()
                self.assertEqual(job.expires, job.completed + timedelta(minutes=60))

    @patch('core.models.jobs.job_end')
    def test_terminate_without_lifetime_never_expires(self, mock_job_end):
        job = self._make_job(None, JobNotificationChoices.NOTIFICATION_NEVER)
        job.terminate()
        job.refresh_from_db()
        self.assertIsNone(job.expires)


class JobAccessTestCase(TestCase):
    """
    Job.objects.restrict() must limit jobs to those permitted by their access class.
    """
    ALL_JOBS = {'shared', 'own', 'other', 'unowned', 'source1', 'source2', 'stale'}

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(username='user1')
        other_user = User.objects.create_user(username='user2')
        datasources = [
            DataSource.objects.create(name=f'Data Source {i}', type='local', source_url=f'file:///var/tmp/source{i}/')
            for i in (1, 2)
        ]
        datasource_type = ContentType.objects.get_for_model(DataSource)
        # An object type for a model which is no longer installed (e.g. that of a removed plugin)
        stale_type = ContentType.objects.create(app_label='removed_plugin', model='widget')

        Job.objects.bulk_create([
            Job(name=name, job_id=uuid.uuid4(), access=access, **kwargs)
            for name, access, kwargs in (
                ('shared', JobAccessChoices.ACCESS_SHARED, {}),
                ('own', JobAccessChoices.ACCESS_REQUESTER, {'user': cls.user}),
                ('other', JobAccessChoices.ACCESS_REQUESTER, {'user': other_user}),
                ('unowned', JobAccessChoices.ACCESS_REQUESTER, {}),
                ('source1', JobAccessChoices.ACCESS_OBJECT, {
                    'object_type': datasource_type, 'object_id': datasources[0].pk,
                }),
                ('source2', JobAccessChoices.ACCESS_OBJECT, {
                    'object_type': datasource_type, 'object_id': datasources[1].pk,
                }),
                ('stale', JobAccessChoices.ACCESS_OBJECT, {'object_type': stale_type, 'object_id': 1}),
            )
        ])

    def _grant(self, model, actions=('view',), constraints=None):
        permission = ObjectPermission.objects.create(
            name=f'{model._meta.model_name} {actions}', actions=list(actions), constraints=constraints
        )
        permission.users.add(self.user)
        permission.object_types.add(ObjectType.objects.get_for_model(model))

    def _visible_jobs(self, user=None, action='view'):
        # Re-fetch the user so that its permissions cache reflects any permissions granted
        user = user or User.objects.get(pk=self.user.pk)
        return set(Job.objects.restrict(user, action).values_list('name', flat=True))

    def test_superuser_can_access_all_jobs(self):
        superuser = User.objects.create_user(username='superuser', is_superuser=True)
        self.assertEqual(self._visible_jobs(superuser), self.ALL_JOBS)

    def test_no_job_permission(self):
        self._grant(DataSource)
        self.assertEqual(self._visible_jobs(), set())

    def test_requester_and_shared_jobs(self):
        self._grant(Job)
        self.assertEqual(self._visible_jobs(), {'shared', 'own'})

    def test_object_jobs_require_permission_to_view_object(self):
        self._grant(Job)
        self._grant(DataSource, constraints={'name': 'Data Source 1'})
        self.assertEqual(self._visible_jobs(), {'shared', 'own', 'source1'})

    def test_job_permission_constraints_still_apply(self):
        self._grant(Job, constraints={'name__in': ['shared', 'other', 'source1']})
        self._grant(DataSource)
        self.assertEqual(self._visible_jobs(), {'shared', 'source1'})

    def test_access_applies_to_other_actions(self):
        self._grant(Job, actions=('delete',))
        self._grant(DataSource)
        self.assertEqual(self._visible_jobs(action='delete'), {'shared', 'own', 'source1', 'source2'})

    @override_settings(EXEMPT_VIEW_PERMISSIONS=['core.job', 'core.datasource'])
    def test_exempt_view_permissions(self):
        self.assertEqual(self._visible_jobs(AnonymousUser()), {'shared', 'source1', 'source2'})
