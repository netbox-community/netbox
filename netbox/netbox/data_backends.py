from contextlib import contextmanager
from urllib.parse import urlparse

from django.conf import settings

from netbox.registry import registry
from utilities.choices import Choice

__all__ = (
    'DataBackend',
    'data_backend_is_allowed',
    'get_allowed_data_backend_choices',
    'get_data_backend_choices',
    'register_data_backend',
)


class DataBackend:
    """
    A data backend represents a specific system of record for data, such as a git repository or Amazon S3 bucket.

    Attributes:
        name: The identifier under which this backend will be registered in NetBox
        label: The human-friendly name for this backend
        is_local: A boolean indicating whether this backend accesses local data
        parameters: A dictionary mapping configuration form field names to their classes
        sensitive_parameters: An iterable of field names for which the values should not be displayed to the user
    """
    is_local = False
    parameters = {}
    sensitive_parameters = []

    # Prevent Django's template engine from calling the backend
    # class when referenced via DataSource.backend_class
    do_not_call_in_templates = True

    def __init__(self, url, **kwargs):
        self.url = url
        self.params = kwargs
        self.config = self.init_config()

    def init_config(self):
        """
        A hook to initialize the instance's configuration. The data returned by this method is assigned to the
        instance's `config` attribute upon initialization, which can be referenced by the `fetch()` method.
        """
        return

    @property
    def url_scheme(self):
        return urlparse(self.url).scheme.lower()

    @classmethod
    def get_local_path(cls, url):
        """
        Return the local filesystem path from which this backend reads the given URL, or None if the URL is remote.
        This path is validated against DATA_SOURCE_LOCAL_PATHS. Backends which can read local paths should override
        this as needed. A backend with `is_local` set must yield this path from `fetch()`, as its files are read in
        place.
        """
        if cls.is_local:
            return urlparse(url).path
        return None

    @contextmanager
    def fetch(self):
        """
        A context manager which performs the following:

        1. Handles all setup and synchronization
        2. Yields the local path at which data has been replicated
        3. Performs any necessary cleanup
        """
        raise NotImplementedError()

    def get_revision(self, local_path):
        """
        Return a dictionary describing the revision of the data fetched to `local_path`, or None if the backend has no
        concept of revisions. Called during synchronization while the fetched data is still present at `local_path`.

        The dictionary may include any of the following keys:

        - `revision`: A unique identifier for the revision, such as a commit hash (max 64 characters)
        - `message`: A message describing the revision
        - `author`: The author of the revision (max 200 characters)
        - `time`: A timezone-aware datetime indicating when the revision was made
        """
        return


def get_data_backend_choices():
    return [
        (None, '---------'),
        *[
            Choice(name, cls.label) for name, cls in registry['data_backends'].items()
        ]
    ]


def get_allowed_data_backend_choices():
    """
    Return choices for only those registered backends permitted by ALLOWED_DATA_BACKENDS.
    """
    return [
        (None, '---------'),
        *[
            Choice(name, cls.label) for name, cls in registry['data_backends'].items()
            if data_backend_is_allowed(name)
        ]
    ]


def data_backend_is_allowed(name):
    """
    Return True if the named backend is permitted by ALLOWED_DATA_BACKENDS (all backends are permitted if unset).
    """
    allowed = settings.ALLOWED_DATA_BACKENDS
    return allowed is None or name in allowed


def register_data_backend():
    """
    Decorator for registering a DataBackend class.
    """
    def _wrapper(cls):
        registry['data_backends'][cls.name] = cls
        return cls

    return _wrapper
