import logging

from django.core.exceptions import ValidationError
from django.db import router, transaction
from django.utils.translation import gettext as _
from django.utils.translation import ngettext
from rq.timeouts import JobTimeoutException

from ndx.choices import ImportRecordMatchChoices
from ndx.client import NOT_FOUND, RATE_LIMITED, error_of, get_client, renew_rate_limit_budget
from ndx.constants import REPLACEMENT_MAX_DEPTH
from ndx.models import ImportRecord
from ndx.signals import importing
from utilities.exceptions import AbortRequest, PermissionsViolation

from .base import ImportResult, ImportSkipped, get_importer
from .matching import redact_match
from .metadata import acknowledge_retired_entry, get_import_record, update_enrichment, update_import_record
from .utils import UNEXPECTED_ERROR, enforce_object_permission, event_scope

__all__ = (
    'ImportAborted',
    'entry_is_retired',
    'get_successor_ids',
    'get_vendor_checksums',
    'import_entries',
    'parse_ndx_id',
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


def import_entries(ndx_ids, user, client=None, callback=None, checksums=None, target=None, choices=None):
    """
    Import the given catalog entries (identified as "<vendor_slug>/<slug>") on behalf of a user. Returns a list of
    ImportResults, passing each to `callback` (if given) as it completes. Unless vendor checksums are provided, they
    are retrieved from the catalog manifest; ImportAborted is raised if it cannot be retrieved. `target` (an existing
    object to link to) and `choices` (a mapping of field names to FieldChoices) apply to every entry.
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
            # Each entry may wait for rate limits to reset for up to the full budget (if any)
            with renew_rate_limit_budget():
                import_entry(result, user, client, checksums, target=target, choices=choices)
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


def parse_ndx_id(ndx_id):
    """
    Return the vendor slug and slug of a catalog entry, or None if the NDX ID is invalid.
    """
    vendor_slug, _sep, slug = ndx_id.partition('/')
    if not vendor_slug or not slug or '/' in slug:
        return None
    return vendor_slug, slug


def import_entry(result, user, client, checksums, target=None, choices=None):
    """
    Import a single catalog entry, recording its outcome on the given ImportResult.
    """
    if (parsed := parse_ndx_id(result.ndx_id)) is None:
        result.errors.append(_("Invalid NDX ID"))
        return result

    entry = client.get_entry(*parsed)
    if error := error_of(entry):
        result.errors.append(str(error.message))
        return result

    if entry_is_retired(entry):
        return import_successor(result, entry, user, client, checksums, target, choices)
    return import_fetched_entry(result, entry, result.ndx_id, user, client, checksums, target, choices)


def import_fetched_entry(result, entry, ndx_id, user, client, checksums, target=None, choices=None,
                         post_import=True):
    """
    Import a catalog entry which has been retrieved from the catalog. Post-import processing (which must happen outside
    any database transaction) is skipped if `post_import` is False.
    """
    # The catalog treats an entry with no type as a device type
    result.entry_type = entry.get('type') or 'device-type'
    importer = get_importer(result.entry_type)
    if importer is None:
        result.errors.append(_("Unsupported entry type: {type}").format(type=result.entry_type))
        return result
    result.name = importer.get_name(entry)

    match = importer.resolve(entry, target=target)
    # Objects which the user may not view are not identified
    candidates = redact_match(match, user)
    if match.blocked:
        result.skipped = True
        result.message = _("Skipped: {reason}").format(reason=match.blocked)
        return result
    if match.ambiguous:
        result.skipped = True
        result.candidates = candidates
        result.message = _(
            "Skipped: several existing {object_types} match this entry. Review the entry to select one."
        ).format(object_types=importer.model._meta.verbose_name_plural)
        return result

    instance = match.obj
    if missing := [
        perm for perm in sorted(importer.get_required_permissions(entry, instance)) if not user.has_perm(perm)
    ]:
        result.errors.append(_("Permission denied (requires {permissions})").format(permissions=', '.join(missing)))
        return result

    model = importer.model
    # Events queued by an entry which is rolled back are discarded, while those of other entries are retained
    with event_scope() as events, importing():
        try:
            with transaction.atomic(using=router.db_for_write(model)):
                # An existing object must be permitted to change both before and after it is updated
                if instance is not None:
                    enforce_object_permission(instance, user, 'change')

                result.created = instance is None
                obj = importer.import_entry(entry, match, user, result, choices=choices)

                # Enforce object-level permissions
                enforce_object_permission(obj, user, 'change' if instance else 'add')

                if result.created:
                    result.match_method = ImportRecordMatchChoices.MATCH_CREATED
                else:
                    result.match_method = match.method
                    result.matched = not match.linked
                record = update_import_record(obj, ndx_id, entry, checksums, result)
                update_enrichment(record, entry, result)

        except ImportSkipped as e:
            events.discard()
            result.discard_changes()
            result.skipped = True
            result.message = _("Skipped: {reason}").format(reason=e)
            return result
        except PermissionsViolation:
            events.discard()
            result.discard_changes()
            result.errors.append(_("Permission denied"))
            return result
        except (AbortRequest, ValidationError) as e:
            events.discard()
            result.discard_changes()
            result.errors.extend(getattr(e, 'messages', None) or [str(e)])
            return result
        except JobTimeoutException:
            raise
        except Exception:
            events.discard()
            result.discard_changes()
            # Details of an unexpected error are logged, but not reported
            logger.exception(f"Failed to import {ndx_id}")
            result.errors.append(UNEXPECTED_ERROR)
            return result

    result.success = True
    result.object = obj
    result.message = get_result_message(result, obj)

    if post_import:
        run_post_import(importer, entry, user, client, result)
    return result


def run_post_import(importer, entry, user, client, result):
    """
    Perform an importer's post-import processing for a successfully imported entry.
    """
    # Remote fetches (e.g. images) happen after the object has been committed, so a failure is reported but does not
    # undo the import
    try:
        importer.post_import(result.object, entry, user, client, result)
    except JobTimeoutException:
        raise
    except Exception:
        logger.exception(f"Post-import processing failed for {result.ndx_id}")
        result.warnings.append(_("Post-import processing failed. {error}").format(error=UNEXPECTED_ERROR))


def get_result_message(result, obj):
    """
    Return a summary of a successful import.
    """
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
        messages = [message.format(name=result.name, count=count)]
    else:
        messages = [(_("Created {name}") if result.created else _("Updated {name}")).format(name=result.name)]

    if result.matched:
        method = dict(ImportRecordMatchChoices).get(result.match_method, result.match_method)
        messages.append(_("Matched to {object} ({method}).").format(object=obj, method=method))
    if count := len(result.conflicts):
        messages.append(ngettext(
            "Kept the local value of {count} field which differs from the catalog.",
            "Kept the local values of {count} fields which differ from the catalog.",
            count
        ).format(count=count))
    for templates, message in (
        (result.templates_added, _("Added {count} component template(s).")),
        (result.templates_updated, _("Updated {count} component template(s).")),
        (result.templates_renamed, _("Renamed {count} component template(s).")),
        (result.templates_removed, _("Removed {count} component template(s) replaced by the catalog.")),
    ):
        if templates:
            messages.append(message.format(count=len(templates)))
    if len(messages) > 1:
        # End the summary as a sentence when others follow it
        messages[0] = f'{messages[0]}.'
    return ' '.join(str(message) for message in messages)


#
# Retired entries
#

def entry_is_retired(entry):
    """
    Return True if a catalog entry has been retired (and possibly replaced by another entry).
    """
    return bool(entry.get('superseded_by') or entry.get('superseded_by_any') or entry.get('retired'))


def get_successor_ids(entry):
    """
    Return the NDX IDs of the entries which have replaced a retired catalog entry.
    """
    slugs = [entry['superseded_by']] if entry.get('superseded_by') else entry.get('superseded_by_any') or []
    return [f"{entry.get('vendor_slug') or ''}/{slug}" for slug in slugs if isinstance(slug, str) and slug]


class RollBack(Exception):
    """
    Raised to roll back the transaction of an import which failed.
    """


def import_successor(result, entry, user, client, checksums, target=None, choices=None):
    """
    Import the entry which has replaced a retired catalog entry, moving the retired entry's import record (if any) to
    the replacement. A retired entry without a single replacement is skipped, as is one imported with a target or field
    choices (which apply to the retired entry rather than its replacement). Failure to retrieve the replacement is an
    error, unless the catalog doesn't have it.
    """
    ndx_id = result.ndx_id
    result.entry_type = entry.get('type') or 'device-type'
    result.name = ' '.join(filter(None, (entry.get('manufacturer'), entry.get('model'))))
    result.skipped = True

    successor_slug = entry.get('superseded_by')
    if not successor_slug:
        if successors := get_successor_ids(entry):
            result.message = _(
                "Skipped: {ndx_id} has been replaced in the catalog by several entries ({successors}). Import the "
                "appropriate entry instead."
            ).format(ndx_id=ndx_id, successors=', '.join(successors))
        else:
            result.message = _("Skipped: {ndx_id} has been retired from the catalog.").format(ndx_id=ndx_id)
        acknowledge_retired_entry(ndx_id, checksums, user)
        return result

    vendor_slug = entry.get('vendor_slug') or ''
    successor_id = f'{vendor_slug}/{successor_slug}'
    successor = client.get_entry(vendor_slug, successor_slug)
    # The replacement may have since been replaced itself
    followed = {ndx_id, successor_id}
    while successor.get('superseded_by') and len(followed) <= REPLACEMENT_MAX_DEPTH:
        next_id = next(iter(get_successor_ids(successor)), None)
        if next_id is None or next_id in followed:
            break
        followed.add(next_id)
        successor_id = next_id
        successor = client.get_entry(vendor_slug, successor['superseded_by'])
    if successor and entry_is_retired(successor):
        result.message = _(
            "Skipped: {ndx_id} has been replaced in the catalog by {successor}, which has itself been retired."
        ).format(ndx_id=ndx_id, successor=successor_id)
        acknowledge_retired_entry(ndx_id, checksums, user)
        return result
    if (error := error_of(successor)) and error.kind != NOT_FOUND:
        result.skipped = False
        result.errors.append(_(
            "{ndx_id} has been replaced in the catalog by {successor}, which could not be retrieved: {error}"
        ).format(ndx_id=ndx_id, successor=successor_id, error=error.message))
        return result
    if not successor:
        result.message = _(
            "Skipped: {ndx_id} has been replaced in the catalog by {successor}, which could not be retrieved."
        ).format(ndx_id=ndx_id, successor=successor_id)
        return result
    # An import record cannot be moved to an entry of another type or vendor
    if (successor.get('type') or 'device-type') != result.entry_type or successor.get('vendor_slug') != vendor_slug:
        result.message = _(
            "Skipped: {ndx_id} has been replaced in the catalog by {successor}, which is of a different type or vendor."
        ).format(ndx_id=ndx_id, successor=successor_id)
        acknowledge_retired_entry(ndx_id, checksums, user)
        return result
    # A target or field choices were decided by reviewing the retired entry, not its replacement
    if target is not None or choices:
        result.message = _(
            "Skipped: {ndx_id} has been replaced in the catalog by {successor}. Review {successor} instead."
        ).format(ndx_id=ndx_id, successor=successor_id)
        return result

    # The object tracked by the retired entry can't be updated if the replacement already tracks another
    if get_import_record(ndx_id) is not None and get_import_record(successor_id) is not None:
        result.message = _(
            "Skipped: {ndx_id} has been replaced in the catalog by {successor}, which has been imported separately."
        ).format(ndx_id=ndx_id, successor=successor_id)
        acknowledge_retired_entry(ndx_id, checksums, user)
        return result

    result.skipped = False
    with event_scope() as events:
        try:
            with transaction.atomic(using=router.db_for_write(ImportRecord)):
                move_import_record(ndx_id, successor_id, vendor_slug)
                import_fetched_entry(
                    result, successor, successor_id, user, client, checksums, target, choices, post_import=False
                )
                # A skipped import retains the move, while a failed one is rolled back
                if not (result.success or result.skipped):
                    raise RollBack()
        except RollBack:
            events.discard()
            return result
    if result.success:
        run_post_import(get_importer(result.entry_type), successor, user, client, result)
    if result.message:
        result.message = _("{message} (Catalog entry {ndx_id} has been replaced by {successor}.)").format(
            message=result.message, ndx_id=ndx_id, successor=successor_id
        )
    return result


def move_import_record(ndx_id, successor_id, vendor_slug):
    """
    Move the import record (if any) of a retired catalog entry to its replacement, unless the replacement has its own
    record.
    """
    record = ImportRecord.objects.filter(ndx_id=ndx_id).first()
    if record is None or ImportRecord.objects.filter(ndx_id=successor_id).exists():
        return
    record.snapshot()
    record.ndx_id = successor_id
    record.vendor_slug = vendor_slug
    record.full_clean()
    record.save()
