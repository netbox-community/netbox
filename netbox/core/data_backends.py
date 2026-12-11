import logging
import os
import re
import tempfile
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from urllib.parse import urlparse

from django import forms
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.utils.translation import gettext_lazy as _

from netbox.data_backends import DataBackend, register_data_backend
from utilities.constants import HTTP_PROXY_SUPPORTED_SCHEMAS, HTTP_PROXY_SUPPORTED_SOCK_SCHEMAS
from utilities.proxy import resolve_proxies
from utilities.socks import ProxyPoolManager

from .exceptions import SyncError

__all__ = (
    'GitBackend',
    'LocalBackend',
    'S3Backend',
    'url_has_embedded_credentials',
)

logger = logging.getLogger('netbox.data_backends')


def url_has_embedded_credentials(url):
    """
    Check if a URL contains embedded credentials (username in the URL).

    URLs like 'https://user@bitbucket.org/...' have embedded credentials.
    This is used to avoid passing explicit credentials to dulwich when the
    URL already contains them, which would cause authentication conflicts.
    """
    parsed = urlparse(url)
    return bool(parsed.username)


@register_data_backend()
class LocalBackend(DataBackend):
    name = 'local'
    label = _('Local')
    is_local = True

    @contextmanager
    def fetch(self):
        logger.debug("Data source type is local; skipping fetch")

        yield self.get_local_path(self.url)


@register_data_backend()
class GitBackend(DataBackend):
    name = 'git'
    label = 'Git'
    parameters = {
        'username': forms.CharField(
            required=False,
            label=_('Username'),
            widget=forms.TextInput(attrs={'class': 'form-control'}),
            help_text=_("Only used for cloning with HTTP(S)"),
        ),
        'password': forms.CharField(
            required=False,
            label=_('Password'),
            widget=forms.TextInput(attrs={'class': 'form-control'}),
            help_text=_("Only used for cloning with HTTP(S)"),
        ),
        'branch': forms.CharField(
            required=False,
            label=_('Branch'),
            widget=forms.TextInput(attrs={'class': 'form-control'})
        )
    }
    sensitive_parameters = ['password']

    def init_config(self):
        from dulwich.config import ConfigDict

        # Initialize backend config
        config = ConfigDict()
        self.socks_proxy = None

        # Apply HTTP proxy (if configured)
        proxies = resolve_proxies(url=self.url, context={'client': self}) or {}
        if proxy := proxies.get(self.url_scheme):
            if urlparse(proxy).scheme not in HTTP_PROXY_SUPPORTED_SCHEMAS:
                raise ImproperlyConfigured(f"Unsupported Git DataSource proxy scheme: {urlparse(proxy).scheme}")

            if self.url_scheme in ('http', 'https'):
                config.set("http", "proxy", proxy)
                if urlparse(proxy).scheme in HTTP_PROXY_SUPPORTED_SOCK_SCHEMAS:
                    self.socks_proxy = proxy

        return config

    @classmethod
    def get_local_path(cls, url):
        # Classify the URL as dulwich does when cloning, but without touching the filesystem: file:// URLs and plain
        # paths are local, while any other scheme and scp-style URLs (e.g. git@host:path) are remote
        parsed = urlparse(url)
        if parsed.scheme == 'file':
            return parsed.path
        if ':' in url:
            return None
        return url

    def _check_local_repo_paths(self, repo_path):
        """
        Raise SyncError if a local repository reads git data from outside DATA_SOURCE_LOCAL_PATHS, e.g. via a .git
        file, a common directory, alternates or a symbolic link within any of these.
        """
        from dulwich.errors import NotGitRepository
        from dulwich.repo import Repo

        from core.models.data import local_path_is_permitted, resolve_local_path_roots

        try:
            repo = Repo(repo_path)
        except NotGitRepository:
            # Leave e.g. a bundle file or a missing repository to the clone
            return
        with repo:
            paths = [repo.controldir(), repo.commondir()]
            stores = [repo.object_store]
            seen = set()
            while stores:
                store = stores.pop()
                if (store_path := os.path.realpath(store.path)) in seen:
                    continue
                seen.add(store_path)
                paths.append(store_path)
                stores.extend(store.alternates)

        roots = resolve_local_path_roots()

        def check(path):
            if not local_path_is_permitted(path, roots):
                raise SyncError(
                    _("Repository data at {path} is not within a permitted directory.").format(path=path)
                )

        def walk_error(e):
            # Fail closed on a directory which can't be listed, since git can still open objects within it by name
            if not isinstance(e, FileNotFoundError):
                raise SyncError(
                    _("Unable to check repository data at {path}: {error}").format(path=e.filename, error=e.strerror)
                )

        # Check each directory and every symbolic link within it, descending into linked directories once each
        pending = [os.path.realpath(path) for path in paths]
        walked = set()
        while pending:
            if (top := pending.pop()) in walked:
                continue
            walked.add(top)
            check(top)
            for dirpath, dirnames, filenames in os.walk(top, onerror=walk_error):
                for name in dirnames + filenames:
                    if os.path.islink(path := os.path.join(dirpath, name)):
                        check(path)
                        if os.path.isdir(path):
                            pending.append(os.path.realpath(path))

    @contextmanager
    def fetch(self):
        from dulwich import porcelain

        if settings.DATA_SOURCE_LOCAL_PATHS is not None and (repo_path := self.get_local_path(self.url)) is not None:
            self._check_local_repo_paths(repo_path)

        local_path = tempfile.TemporaryDirectory()

        clone_args = {
            "branch": self.params.get('branch'),
            "config": self.config,
            "errstream": porcelain.NoneStream(),
        }

        # check if using socks for proxy - if so need to use custom pool_manager
        if self.socks_proxy:
            clone_args['pool_manager'] = ProxyPoolManager(self.socks_proxy)

        if self.url_scheme in ('http', 'https'):
            # Only pass explicit credentials if URL doesn't already contain embedded username
            # to avoid credential conflicts (see #20902)
            if not url_has_embedded_credentials(self.url) and self.params.get('username'):
                clone_args.update(
                    {
                        "username": self.params.get('username'),
                        "password": self.params.get('password'),
                    }
                )
        if self.url_scheme:
            clone_args["quiet"] = True
            clone_args["depth"] = 1

        logger.debug(f"Cloning git repo: {self.url}")
        try:
            porcelain.clone(self.url, local_path.name, **clone_args)
        except BaseException as e:
            raise SyncError(_("Fetching remote data failed ({name}): {error}").format(name=type(e).__name__, error=e))

        yield local_path.name

        local_path.cleanup()

    def get_revision(self, local_path):
        from dulwich.repo import Repo

        with Repo(local_path) as repo:
            commit = repo[repo.head()]
            return {
                'revision': commit.id.decode('utf-8'),
                'message': commit.message.decode('utf-8', errors='replace').strip(),
                'author': commit.author.decode('utf-8', errors='replace'),
                'time': datetime.fromtimestamp(commit.author_time, tz=UTC),
            }


@register_data_backend()
class S3Backend(DataBackend):
    name = 'amazon-s3'
    label = 'Amazon S3'
    parameters = {
        'aws_access_key_id': forms.CharField(
            label=_('AWS access key ID'),
            widget=forms.TextInput(attrs={'class': 'form-control'})
        ),
        'aws_secret_access_key': forms.CharField(
            label=_('AWS secret access key'),
            widget=forms.TextInput(attrs={'class': 'form-control'})
        ),
    }
    sensitive_parameters = ['aws_secret_access_key']

    REGION_REGEX = r's3\.([a-z0-9-]+)\.amazonaws\.com'

    def init_config(self):
        from botocore.config import Config as Boto3Config

        # Initialize backend config
        return Boto3Config(
            proxies=resolve_proxies(url=self.url, context={'client': self}),
        )

    @contextmanager
    def fetch(self):
        import boto3

        local_path = tempfile.TemporaryDirectory()
        local_root = Path(local_path.name).resolve()

        # Initialize the S3 resource and bucket
        aws_access_key_id = self.params.get('aws_access_key_id')
        aws_secret_access_key = self.params.get('aws_secret_access_key')
        s3 = boto3.resource(
            's3',
            region_name=self._region_name,
            aws_access_key_id=aws_access_key_id,
            aws_secret_access_key=aws_secret_access_key,
            config=self.config,
            endpoint_url=self._endpoint_url
        )
        bucket = s3.Bucket(self._bucket_name)

        try:
            # Download all files within the specified path
            for obj in bucket.objects.filter(Prefix=self._remote_path):
                local_filename = self._resolve_local_path(local_root, obj.key)
                # Build local path
                local_filename.parent.mkdir(parents=True, exist_ok=True)
                bucket.download_file(obj.key, str(local_filename))

            yield local_path.name
        finally:
            local_path.cleanup()

    @staticmethod
    def _resolve_local_path(local_root, key):
        # S3 object keys are POSIX-style paths. Strip any leading separator so the key
        # joins onto the temp directory rather than replacing it, then ensure the
        # resolved destination remains within the temp directory to prevent path
        # traversal via crafted object keys.
        key_parts = PurePosixPath(key.lstrip('/')).parts
        local_filename = local_root.joinpath(*key_parts).resolve()
        if not local_filename.is_relative_to(local_root) or local_filename == local_root:
            raise SyncError(
                _("Invalid S3 object key '{key}': resolves outside of the local data directory").format(key=key)
            )
        return local_filename

    @property
    def _region_name(self):
        domain = urlparse(self.url).netloc
        if m := re.match(self.REGION_REGEX, domain):
            return m.group(1)
        return None

    @property
    def _bucket_name(self):
        url_path = urlparse(self.url).path.lstrip('/')
        return url_path.split('/')[0]

    @property
    def _endpoint_url(self):
        url_path = urlparse(self.url)
        return url_path._replace(params="", fragment="", query="", path="").geturl()

    @property
    def _remote_path(self):
        url_path = urlparse(self.url).path.lstrip('/')
        if '/' in url_path:
            return url_path.split('/', 1)[1]
        return ''
