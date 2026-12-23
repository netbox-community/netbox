from django.conf import settings

__all__ = (
    'can_change',
    'can_import',
    'can_view',
    'get_web_url',
    'is_enabled',
    'normalize',
)


def is_enabled():
    """
    Return True if the NDX integration has been configured and outbound requests are permitted.
    """
    return bool(settings.NDX_API_TOKEN) and not settings.ISOLATED_DEPLOYMENT


def get_web_url():
    """
    Return the base URL of the NDX web portal, derived from the configured API URL.
    """
    url = settings.NDX_API_URL.rstrip('/')
    return url.removesuffix('/api/v1')


def can_import(user):
    """
    Return True if the user may create or modify any type of object which can be imported from the catalog. The
    permissions required for each entry are checked when it is imported.
    """
    from .importers import get_importers

    return any(
        user.has_perm(f'{importer.model._meta.app_label}.{action}_{importer.model._meta.model_name}')
        for importer in get_importers().values()
        for action in ('add', 'change')
    )


def can_view(user, obj):
    """
    Return True if the user's object-level permissions permit viewing the given object.
    """
    return type(obj).objects.restrict(user, 'view').filter(pk=obj.pk).exists()


def can_change(user, obj):
    """
    Return True if the user's object-level permissions permit changing the given object.
    """
    return type(obj).objects.restrict(user, 'change').filter(pk=obj.pk).exists()


def normalize(value):
    """
    Return a string lowercased, with whitespace trimmed and collapsed.
    """
    return ' '.join(str(value or '').split()).lower()
