from contextlib import contextmanager
from contextvars import ContextVar

from django.contrib.contenttypes.models import ContentType

__all__ = (
    'delete_import_records',
    'importing',
    'update_import_record_conflicts',
)

# Set while a catalog entry is being imported
_importing = ContextVar('ndx_importing', default=False)


@contextmanager
def importing():
    """
    Indicate that a catalog entry is being imported (and that its import record will be updated accordingly).
    """
    token = _importing.set(True)
    try:
        yield
    finally:
        _importing.reset(token)


def delete_import_records(sender, instance, using, **kwargs):
    """
    Delete the import record (and by extension its enrichment and provenance) for an object being deleted. Connected
    to the pre_delete signal of each model for which an importer is registered.
    """
    from .models import ImportRecord

    records = ImportRecord.objects.using(using).filter(
        object_type=ContentType.objects.get_for_model(instance),
        object_id=instance.pk,
    )
    # Delete individually so that each deletion is change-logged
    for record in records:
        record.delete(using=using)


def update_import_record_conflicts(sender, instance, using, raw=False, **kwargs):
    """
    Update the conflicts recorded on the import record of an object which has been modified locally. Connected to the
    post_save signal of each model for which an importer is registered.
    """
    from .models import ImportRecord

    if raw or _importing.get():
        return
    records = ImportRecord.objects.using(using).filter(
        object_type=ContentType.objects.get_for_model(instance),
        object_id=instance.pk,
    )
    for record in records:
        if (conflicts := record.get_conflicts(instance)) != record.conflicts:
            record.snapshot()
            record.conflicts = conflicts
            record.save(using=using, update_fields=['conflicts', 'last_updated'])
