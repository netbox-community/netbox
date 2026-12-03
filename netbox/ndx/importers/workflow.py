import logging

from django.core.exceptions import ValidationError
from django.db import router, transaction
from django.utils.translation import gettext as _
from django.utils.translation import ngettext
from rq.timeouts import JobTimeoutException

from ndx.client import RATE_LIMITED, error_of, get_client
from utilities.exceptions import AbortRequest, PermissionsViolation

from .base import ImportResult, ImportSkipped, get_importer
from .metadata import get_other_record, get_tracked_object, update_enrichment, update_import_record
from .utils import UNEXPECTED_ERROR, enforce_object_permission, event_scope

__all__ = (
    'ImportAborted',
    'get_vendor_checksums',
    'import_entries',
)

logger = logging.getLogger('netbox.ndx.importers')


class ImportAborted(Exception):
    """
    Raised when an import cannot proceed (e.g. because the catalog manifest is unavailable).
    """
    def __init__(self, error):
        self.error = error
        super().__init__(error.message)


def get_vendor_checksums(client):
    """
    Return a tuple of the per-vendor checksums from the catalog manifest, and the NDXError if it couldn't be retrieved.
    Checksums are needed to detect catalog updates later. A rate-limited manifest is tolerated, as each entry reports
    its own outcome (an entry imported without a checksum has an unknown status until the catalog is next synced).
    """
    manifest = client.get_manifest()
    error = error_of(manifest)
    if error is not None and error.kind != RATE_LIMITED:
        return {}, error
    return manifest.get('vendor_checksums') or {}, None


def import_entries(ndx_ids, user, client=None, callback=None, checksums=None):
    """
    Import the given catalog entries (identified as "<vendor_slug>/<slug>") on behalf of a user. Returns a list of
    ImportResults, passing each to `callback` (if given) as it completes. Unless vendor checksums are provided, they
    are retrieved from the catalog manifest; ImportAborted is raised if it cannot be retrieved.
    """
    client = client or get_client()
    if checksums is None:
        checksums, error = get_vendor_checksums(client)
        if error is not None:
            raise ImportAborted(error)

    results = []
    for ndx_id in ndx_ids:
        result = ImportResult(ndx_id=ndx_id)
        try:
            import_entry(result, user, client, checksums)
        except JobTimeoutException:
            # Report an entry which was committed before the job timed out
            if result.success:
                result.warnings.append(_("Post-import processing was interrupted."))
                if callback is not None:
                    callback(result)
            raise
        results.append(result)
        if callback is not None:
            callback(result)
    return results


def import_entry(result, user, client, checksums):
    """
    Import a single catalog entry, recording its outcome on the given ImportResult.
    """
    ndx_id = result.ndx_id
    vendor_slug, _sep, slug = ndx_id.partition('/')
    if not vendor_slug or not slug or '/' in slug:
        result.errors.append(_("Invalid NDX ID"))
        return result

    entry = client.get_entry(vendor_slug, slug)
    if error := error_of(entry):
        result.errors.append(str(error.message))
        return result

    # The catalog treats an entry with no type as a device type
    result.entry_type = entry.get('type') or 'device-type'
    importer = get_importer(result.entry_type)
    if importer is None:
        result.errors.append(_("Unsupported entry type: {type}").format(type=result.entry_type))
        return result
    result.name = importer.get_name(entry)

    # Prefer the object already tracked for this entry, which may have been modified locally
    instance = get_tracked_object(importer, ndx_id) or importer.find_existing(entry)
    if instance is not None and (other := get_other_record(instance, ndx_id)):
        result.skipped = True
        result.message = _("Skipped: {object} is already tracked by catalog entry {ndx_id}.").format(
            object=instance, ndx_id=other.ndx_id
        )
        return result
    if not user.has_perms(importer.get_required_permissions(entry, instance)):
        result.errors.append(_("Permission denied"))
        return result

    model = importer.model
    # Events queued by an entry which is rolled back are discarded, while those of other entries are retained
    with event_scope() as events:
        try:
            with transaction.atomic(using=router.db_for_write(model)):
                # An existing object must be permitted to change both before and after it is updated
                if instance is not None:
                    enforce_object_permission(instance, user, 'change')

                obj = importer.import_entry(entry, instance, user, result)

                # Enforce object-level permissions
                enforce_object_permission(obj, user, 'change' if instance else 'add')

                record = update_import_record(obj, ndx_id, entry, checksums, result)
                update_enrichment(record, entry, result)

        except ImportSkipped as e:
            events.discard()
            result.skipped = True
            result.message = _("Skipped: {reason}").format(reason=e)
            return result
        except PermissionsViolation:
            events.discard()
            result.errors.append(_("Permission denied"))
            return result
        except (AbortRequest, ValidationError) as e:
            events.discard()
            result.errors.extend(getattr(e, 'messages', None) or [str(e)])
            return result
        except JobTimeoutException:
            raise
        except Exception:
            events.discard()
            # Details of an unexpected error are logged, but not reported
            logger.exception(f"Failed to import {ndx_id}")
            result.errors.append(UNEXPECTED_ERROR)
            return result

    result.success = True
    result.created = instance is None
    result.object = obj
    if result.component_errors:
        count = len(result.component_errors)
        if result.created:
            message = ngettext(
                "Created {name} with {count} component error", "Created {name} with {count} component errors", count
            )
        else:
            message = ngettext(
                "Updated {name} with {count} component error", "Updated {name} with {count} component errors", count
            )
        result.message = message.format(name=result.name, count=count)
    else:
        result.message = (_("Created {name}") if result.created else _("Updated {name}")).format(name=result.name)

    # Remote fetches (e.g. images) happen after the object has been committed, so a failure is reported but does not
    # undo the import
    try:
        importer.post_import(obj, entry, user, client, result)
    except JobTimeoutException:
        raise
    except Exception:
        logger.exception(f"Post-import processing failed for {ndx_id}")
        result.warnings.append(_("Post-import processing failed. {error}").format(error=UNEXPECTED_ERROR))

    return result
