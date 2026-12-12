import os
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from unittest import skipIf
from unittest.mock import patch

from django.test import TestCase, override_settings

from core.data_backends import GitBackend, LocalBackend, S3Backend, url_has_embedded_credentials
from core.exceptions import SyncError
from netbox.data_backends import data_backend_is_allowed, get_allowed_data_backend_choices, get_data_backend_choices

try:
    import dulwich  # noqa: F401
    DULWICH_AVAILABLE = True
except ImportError:
    DULWICH_AVAILABLE = False


class AllowedDataBackendsTestCase(TestCase):

    def test_all_backends_allowed_by_default(self):
        for name in ('local', 'git', 'amazon-s3'):
            self.assertTrue(data_backend_is_allowed(name))
        self.assertEqual(get_allowed_data_backend_choices(), get_data_backend_choices())

    @override_settings(ALLOWED_DATA_BACKENDS=['local'])
    def test_only_listed_backends_allowed(self):
        self.assertTrue(data_backend_is_allowed('local'))
        self.assertFalse(data_backend_is_allowed('git'))
        self.assertEqual([choice[0] for choice in get_allowed_data_backend_choices()], [None, 'local'])

        # Unfiltered choices still include every registered backend
        self.assertIn('git', [choice[0] for choice in get_data_backend_choices()])

    @override_settings(ALLOWED_DATA_BACKENDS=[])
    def test_empty_list_allows_no_backends(self):
        self.assertFalse(data_backend_is_allowed('local'))
        self.assertEqual([choice[0] for choice in get_allowed_data_backend_choices()], [None])


class URLEmbeddedCredentialsTestCase(TestCase):
    def test_url_with_embedded_username(self):
        self.assertTrue(url_has_embedded_credentials('https://myuser@bitbucket.org/workspace/repo.git'))

    def test_url_without_embedded_username(self):
        self.assertFalse(url_has_embedded_credentials('https://bitbucket.org/workspace/repo.git'))

    def test_url_with_username_and_password(self):
        self.assertTrue(url_has_embedded_credentials('https://user:pass@bitbucket.org/workspace/repo.git'))

    def test_various_providers_with_embedded_username(self):
        urls = [
            'https://user@bitbucket.org/workspace/repo.git',
            'https://user@github.com/owner/repo.git',
            'https://deploy-key@gitlab.com/group/project.git',
            'http://user@internal-git.example.com/repo.git',
        ]
        for url in urls:
            with self.subTest(url=url):
                self.assertTrue(url_has_embedded_credentials(url))

    def test_various_providers_without_embedded_username(self):
        """Various Git providers without embedded usernames."""
        urls = [
            'https://bitbucket.org/workspace/repo.git',
            'https://github.com/owner/repo.git',
            'https://gitlab.com/group/project.git',
            'http://internal-git.example.com/repo.git',
        ]
        for url in urls:
            with self.subTest(url=url):
                self.assertFalse(url_has_embedded_credentials(url))

    def test_ssh_url(self):
        # git@host:path format doesn't parse as having a username in the traditional sense
        self.assertFalse(url_has_embedded_credentials('git@github.com:owner/repo.git'))

    def test_file_url(self):
        self.assertFalse(url_has_embedded_credentials('file:///path/to/repo'))


@skipIf(not DULWICH_AVAILABLE, "dulwich is not installed")
class GitBackendCredentialIntegrationTestCase(TestCase):
    """
    Integration tests that verify GitBackend correctly applies credential logic.

    These tests require dulwich to be installed and verify the full integration
    of the credential handling in GitBackend.fetch().
    """

    def _get_clone_kwargs(self, url, **params):
        from core.data_backends import GitBackend

        backend = GitBackend(url=url, **params)

        with patch('dulwich.porcelain.clone') as mock_clone, \
             patch('dulwich.porcelain.NoneStream'):
            try:
                with backend.fetch():
                    pass
            except Exception:
                pass

            if mock_clone.called:
                return mock_clone.call_args.kwargs
            return {}

    def test_url_with_embedded_username_skips_explicit_credentials(self):
        kwargs = self._get_clone_kwargs(
            url='https://myuser@bitbucket.org/workspace/repo.git',
            username='myuser',
            password='my-api-key'
        )

        self.assertEqual(kwargs.get('username'), None)
        self.assertEqual(kwargs.get('password'), None)

    def test_url_without_embedded_username_passes_explicit_credentials(self):
        kwargs = self._get_clone_kwargs(
            url='https://bitbucket.org/workspace/repo.git',
            username='myuser',
            password='my-api-key'
        )

        self.assertEqual(kwargs.get('username'), 'myuser')
        self.assertEqual(kwargs.get('password'), 'my-api-key')

    def test_url_with_embedded_username_no_explicit_credentials(self):
        kwargs = self._get_clone_kwargs(
            url='https://myuser@bitbucket.org/workspace/repo.git'
        )

        self.assertEqual(kwargs.get('username'), None)
        self.assertEqual(kwargs.get('password'), None)

    def test_public_repo_no_credentials(self):
        kwargs = self._get_clone_kwargs(
            url='https://github.com/public/repo.git'
        )

        self.assertEqual(kwargs.get('username'), None)
        self.assertEqual(kwargs.get('password'), None)


@skipIf(not DULWICH_AVAILABLE, "dulwich is not installed")
class GitBackendRevisionTestCase(TestCase):

    def setUp(self):
        from dulwich import porcelain

        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.repo_path = Path(temp_dir.name)
        porcelain.init(str(self.repo_path))
        for content, message in (('one\n', b'First commit'), ('two\n', b'Second commit\n\nAdd more detail\n')):
            (self.repo_path / 'file.txt').write_text(content)
            porcelain.add(str(self.repo_path), [str(self.repo_path / 'file.txt')])
            self.commit = porcelain.commit(
                str(self.repo_path),
                message=message,
                author=b'Jane Doe <jane@example.com>',
                committer=b'John Doe <john@example.com>',
                author_timestamp=1600000000,
                author_timezone=3600,
                commit_timestamp=1700000000,
                commit_timezone=3600,
            )

    def test_get_revision(self):
        """The revision describes the head commit of the fetched clone, as of its authoring."""
        from core.data_backends import GitBackend

        backend = GitBackend(url=self.repo_path.as_uri())
        with backend.fetch() as local_path:
            revision = backend.get_revision(local_path)

        self.assertEqual(revision, {
            'revision': self.commit.decode(),
            'message': 'Second commit\n\nAdd more detail',
            'author': 'Jane Doe <jane@example.com>',
            'time': datetime(2020, 9, 13, 12, 26, 40, tzinfo=UTC),
        })


class GetLocalPathTestCase(TestCase):

    def test_local_backend(self):
        for url in ('file:///srv/data', '/srv/data'):
            with self.subTest(url=url):
                self.assertEqual(LocalBackend.get_local_path(url), '/srv/data')

    def test_git_backend_local_urls(self):
        for url in ('file:///srv/repo', '/srv/repo'):
            with self.subTest(url=url):
                self.assertEqual(GitBackend.get_local_path(url), '/srv/repo')

    def test_git_backend_remote_urls(self):
        urls = (
            'https://github.com/owner/repo.git',
            'ssh://git@github.com/owner/repo.git',
            'git@github.com:owner/repo.git',
            'example.com:owner/repo.git',
            'git://example.com/repo.git',
        )
        for url in urls:
            with self.subTest(url=url):
                self.assertIsNone(GitBackend.get_local_path(url))


@skipIf(not DULWICH_AVAILABLE, "dulwich is not installed")
class GitBackendLocalRepoTestCase(TestCase):

    def setUp(self):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        base = Path(temp_dir.name)
        self.permitted = base / 'permitted'
        self.permitted.mkdir()
        self.outside = base / 'outside'
        self.outside.mkdir()

    def assert_repo_prohibited(self, repo_path):
        with override_settings(DATA_SOURCE_LOCAL_PATHS=[str(self.permitted)]):
            with self.assertRaisesMessage(SyncError, 'not within a permitted directory'):
                with GitBackend(str(repo_path)).fetch():
                    pass

    def test_permitted_repo(self):
        from dulwich.repo import Repo

        Repo.init(str(self.permitted / 'repo'), mkdir=True).close()
        with override_settings(DATA_SOURCE_LOCAL_PATHS=[str(self.permitted)]):
            GitBackend(str(self.permitted / 'repo'))._check_local_repo_paths(str(self.permitted / 'repo'))

    def test_gitfile_outside_permitted_paths(self):
        from dulwich.repo import Repo

        Repo.init_bare(str(self.outside / 'private.git'), mkdir=True).close()
        (self.permitted / 'repo').mkdir()
        (self.permitted / 'repo' / '.git').write_text(f'gitdir: {self.outside / "private.git"}\n')
        self.assert_repo_prohibited(self.permitted / 'repo')

    def test_alternates_outside_permitted_paths(self):
        from dulwich.repo import Repo

        Repo.init_bare(str(self.outside / 'private.git'), mkdir=True).close()
        Repo.init(str(self.permitted / 'repo'), mkdir=True).close()
        alternates = self.permitted / 'repo' / '.git' / 'objects' / 'info' / 'alternates'
        alternates.parent.mkdir(exist_ok=True)
        alternates.write_text(f'{self.outside / "private.git" / "objects"}\n')
        self.assert_repo_prohibited(self.permitted / 'repo')

    def test_symlinked_object_directory_outside_permitted_paths(self):
        import shutil

        from dulwich.repo import Repo

        Repo.init_bare(str(self.outside / 'private.git'), mkdir=True).close()
        Repo.init(str(self.permitted / 'repo'), mkdir=True).close()
        pack_dir = self.permitted / 'repo' / '.git' / 'objects' / 'pack'
        shutil.rmtree(pack_dir, ignore_errors=True)
        pack_dir.symlink_to(self.outside / 'private.git' / 'objects' / 'pack', target_is_directory=True)
        self.assert_repo_prohibited(self.permitted / 'repo')

    def test_symlinked_directory_within_permitted_paths(self):
        """A symlinked directory within the permitted paths is followed and checked in turn."""
        import shutil

        from dulwich.repo import Repo

        Repo.init(str(self.permitted / 'repo'), mkdir=True).close()
        shared = self.permitted / 'shared-pack'
        shared.mkdir()
        pack_dir = self.permitted / 'repo' / '.git' / 'objects' / 'pack'
        shutil.rmtree(pack_dir, ignore_errors=True)
        pack_dir.symlink_to(shared, target_is_directory=True)
        with override_settings(DATA_SOURCE_LOCAL_PATHS=[str(self.permitted)]):
            GitBackend(str(self.permitted / 'repo'))._check_local_repo_paths(str(self.permitted / 'repo'))

        # A symlink out of the linked directory is caught
        (shared / 'escape').symlink_to(self.outside, target_is_directory=True)
        self.assert_repo_prohibited(self.permitted / 'repo')

    @skipIf(os.geteuid() == 0, "directory permissions don't apply to root")
    def test_unlistable_directory(self):
        """A directory which can't be listed fails the check, as git can still open objects within it by name."""
        from dulwich.repo import Repo

        Repo.init(str(self.permitted / 'repo'), mkdir=True).close()
        object_dir = self.permitted / 'repo' / '.git' / 'objects' / 'ab'
        object_dir.mkdir()
        (object_dir / 'cdef').symlink_to(self.outside)
        object_dir.chmod(0o300)
        self.addCleanup(object_dir.chmod, 0o700)
        with override_settings(DATA_SOURCE_LOCAL_PATHS=[str(self.permitted)]):
            with self.assertRaisesMessage(SyncError, 'Unable to check repository data'):
                with GitBackend(str(self.permitted / 'repo')).fetch():
                    pass

    def test_not_a_repository(self):
        """Paths which aren't repositories are left to the clone."""
        with override_settings(DATA_SOURCE_LOCAL_PATHS=[str(self.permitted)]):
            GitBackend(str(self.permitted))._check_local_repo_paths(str(self.permitted / 'missing'))


class S3BackendKeyResolutionTestCase(TestCase):
    """
    Verify that S3Backend resolves object keys to local paths safely, rejecting any
    key that would write outside of the local temporary directory.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.local_root = Path(self._tmp.name).resolve()

    def test_simple_key_resolves_under_root(self):
        result = S3Backend._resolve_local_path(self.local_root, 'data/file.yaml')
        self.assertEqual(result, self.local_root / 'data' / 'file.yaml')

    def test_nested_key_resolves_under_root(self):
        result = S3Backend._resolve_local_path(self.local_root, 'a/b/c/d.txt')
        self.assertEqual(result, self.local_root / 'a' / 'b' / 'c' / 'd.txt')

    def test_absolute_key_is_contained(self):
        # A key beginning with '/' must not escape the local root
        result = S3Backend._resolve_local_path(self.local_root, '/etc/passwd')
        self.assertEqual(result, self.local_root / 'etc' / 'passwd')
        self.assertTrue(result.is_relative_to(self.local_root))

    def test_parent_traversal_is_rejected(self):
        with self.assertRaises(SyncError):
            S3Backend._resolve_local_path(self.local_root, '../escape.txt')

    def test_nested_parent_traversal_is_rejected(self):
        with self.assertRaises(SyncError):
            S3Backend._resolve_local_path(self.local_root, 'foo/../../escape.txt')

    def test_absolute_parent_traversal_is_rejected(self):
        with self.assertRaises(SyncError):
            S3Backend._resolve_local_path(self.local_root, '/../escape.txt')

    def test_empty_key_is_rejected(self):
        with self.assertRaises(SyncError):
            S3Backend._resolve_local_path(self.local_root, '')

    def test_root_key_is_rejected(self):
        with self.assertRaises(SyncError):
            S3Backend._resolve_local_path(self.local_root, '/')
