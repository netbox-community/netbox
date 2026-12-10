from django.core.exceptions import ImproperlyConfigured

__all__ = (
    'IncompatiblePluginError',
    'JobFailed',
    'LocalPathNotPermitted',
    'SyncError',
)


class IncompatiblePluginError(ImproperlyConfigured):
    pass


class JobFailed(Exception):
    pass


class LocalPathNotPermitted(Exception):
    pass


class SyncError(Exception):
    pass
