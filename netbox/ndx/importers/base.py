import hashlib
import json
import re
from dataclasses import dataclass, field

from django.core.exceptions import ImproperlyConfigured
from django.core.serializers.json import DjangoJSONEncoder
from django.db.models.signals import post_save, pre_delete
from django.utils.translation import gettext as _

from ndx.choices import ImportRecordMatchChoices
from netbox.registry import registry
from utilities.views import register_model_view

__all__ = (
    'ImportPreview',
    'ImportResult',
    'ImportSkipped',
    'Importer',
    'get_importer',
    'get_importers',
    'register_core_importers',
    'register_importer',
)

ENTRY_TYPE_RE = re.compile(r'^[a-z][a-z0-9_.-]*$')


class ImportSkipped(Exception):
    """
    Raised by an Importer to skip a catalog entry without treating it as a failure.
    """


@dataclass
class ImportResult:
    """
    The outcome of importing a single catalog entry.
    """
    ndx_id: str
    entry_type: str = ''
    name: str = ''
    success: bool = False
    created: bool = False
    skipped: bool = False
    object: object = None
    message: str = ''
    errors: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    component_errors: list = field(default_factory=list)
    image_errors: list = field(default_factory=list)
    # How the object was matched to the catalog entry, and whether this import linked them
    match_method: str = ''
    matched: bool = False
    # Existing objects which match the entry equally well
    candidates: list = field(default_factory=list)
    # Fields whose local values differ from the catalog and were kept
    conflicts: list = field(default_factory=list)
    # Changes to the component templates of an existing object, and templates which were not imported
    templates_added: list = field(default_factory=list)
    templates_updated: list = field(default_factory=list)
    templates_renamed: list = field(default_factory=list)
    templates_removed: list = field(default_factory=list)
    notes: list = field(default_factory=list)
    # Additional enrichment and import record field values derived by the importer
    enrichment_fields: dict = field(default_factory=dict)
    record_fields: dict = field(default_factory=dict)

    def discard_changes(self):
        """
        Clear the changes recorded for an import which has been rolled back.
        """
        self.created = self.matched = False
        self.match_method = ''
        self.conflicts = []
        self.templates_added, self.templates_updated, self.templates_renamed, self.templates_removed = [], [], [], []
        self.notes, self.warnings, self.component_errors = [], [], []
        self.enrichment_fields, self.record_fields = {}, {}

    @property
    def status(self):
        if self.success:
            return 'created' if self.created else 'updated'
        return 'skipped' if self.skipped else 'failed'

    def serialize(self):
        """
        Return a JSON-serializable representation of the result.
        """
        obj = self.object
        return {
            'ndx_id': self.ndx_id,
            'entry_type': self.entry_type,
            'name': self.name,
            'status': self.status,
            'object_type': f'{obj._meta.app_label}.{obj._meta.model_name}' if obj else None,
            'object_id': obj.pk if obj else None,
            'message': self.message,
            'match_method': self.match_method or None,
            'candidates': [{'id': obj.pk, 'display': str(obj)} for obj in self.candidates],
            'conflicts': self.conflicts,
            'errors': self.errors,
            'warnings': self.warnings,
            'component_errors': self.component_errors,
            'image_errors': self.image_errors,
            'notes': self.notes,
            'templates_added': self.templates_added,
            'templates_updated': self.templates_updated,
            'templates_renamed': self.templates_renamed,
            'templates_removed': self.templates_removed,
        }


@dataclass
class ImportPreview:
    """
    The effect of importing a catalog entry.
    """
    match: object
    # FieldStates comparing the matched object with the catalog
    states: list = field(default_factory=list)
    # The catalog's values for the fields of a new object
    values: dict = field(default_factory=dict)
    # TemplateActions for the object's component templates, and a summary for a matched object by component type
    templates: list = field(default_factory=list)
    components: list = field(default_factory=list)
    # The matched object's model name, if it is one of the entry's former names
    former_name: str = ''
    # The number of objects (e.g. devices) which use the matched object
    usage: int = 0
    # Whether the entry's manufacturer exists locally
    manufacturer_exists: bool = True
    # A fingerprint of the preview, with which to detect a change before a reviewed import is submitted
    hash: str = ''

    @property
    def differs(self):
        return [state for state in self.states if state.differs]

    @property
    def undecided(self):
        return [state for state in self.states if state.status == state.CHANGED]

    @property
    def writes(self):
        return [state for state in self.states if state.write]

    def count_templates(self, action):
        return sum(component[action] for component in self.components)

    def get_hash(self, component_data=None):
        """
        Return a fingerprint of the object, field values, and template actions which were reviewed, along with the
        catalog's component data.
        """
        match = self.match
        payload = {
            'object': getattr(match.obj, 'pk', None),
            'owned': match.owned,
            'tracked_object': getattr(match.record, 'object_id', None),
            'manufacturer': getattr(match.manufacturer, 'pk', None),
            'values': self.values,
            'fields': [
                (state.name, state.current, state.catalog, state.status, state.blocked_by) for state in self.states
            ],
            'templates': [(action.key, action.action, action.name, action.existing) for action in self.templates],
            'component_data': component_data or {},
        }
        return hashlib.sha256(
            json.dumps(payload, sort_keys=True, cls=DjangoJSONEncoder).encode()
        ).hexdigest()[:16]


class Importer:
    """
    Base class for importing a type of NDX catalog entry as a NetBox object. Subclasses must define entry_type
    (the catalog's `type` value), model, and label, and implement find_existing() (or resolve()) and import_entry().
    """
    entry_type = None
    model = None
    label = None

    def get_name(self, entry):
        """
        Return a human-friendly name for the catalog entry.
        """
        return ' '.join(filter(None, (entry.get('manufacturer'), entry.get('model'))))

    def find_existing(self, entry):
        """
        Return the existing object which corresponds to the catalog entry, if any. Must not write to the database.
        """
        raise NotImplementedError

    def resolve(self, entry, target=None):
        """
        Return a Match for the existing object (if any) which the catalog entry should update: `target` if given (an
        object chosen by the user), the object tracked by the entry's import record, or else the object returned by
        find_existing(). Must not write to the database.
        """
        from .matching import Match, get_ndx_id
        from .metadata import get_import_record, get_other_record, get_tracked_object

        ndx_id = get_ndx_id(entry)
        match = Match(record=get_import_record(ndx_id))
        if target is not None:
            match.obj, match.method = target, ImportRecordMatchChoices.MATCH_MANUAL
        elif tracked := get_tracked_object(self, ndx_id):
            match.obj = tracked
        elif existing := self.find_existing(entry):
            match.obj, match.method = existing, ImportRecordMatchChoices.MATCH_EXACT
        if match.obj is None:
            return match
        if match.linked:
            match.method = match.record.match_method
        elif other := get_other_record(match.obj, ndx_id):
            return Match(record=match.record, blocked_object=match.obj, blocked=_(
                "{object} is already tracked by catalog entry {ndx_id}."
            ).format(object=match.obj, ndx_id=other.ndx_id))
        return match

    def get_managed_fields(self, entry):
        """
        Return the names of the fields whose values the catalog entry provides, and for which a local value may be
        kept in place of the catalog's.
        """
        return set()

    def get_required_permissions(self, entry, instance):
        """
        Return the permissions a user needs to import the entry. `instance` is the existing object, if any.
        """
        app_label, model_name = self.model._meta.app_label, self.model._meta.model_name
        action = 'change' if instance else 'add'
        return {f'{app_label}.{action}_{model_name}'}

    def import_entry(self, entry, match, user, result, choices=None):
        """
        Create the object for a catalog entry, or update the matched object (match.obj), and return it. `choices` maps
        the names of managed fields to FieldChoices. Called within a database transaction. Raise ImportSkipped to skip
        the entry, or ValidationError if it cannot be imported.
        """
        raise NotImplementedError

    def preview(self, entry, target=None, choices=None):
        """
        Return an ImportPreview describing the effect of importing the catalog entry. Must not write to the database.
        """
        return ImportPreview(match=self.resolve(entry, target=target))

    def post_import(self, obj, entry, user, client, result):
        """
        Perform any work which follows a successful import, outside the database transaction (e.g. fetching images).
        """
        pass


def register_importer(cls):
    """
    Register an Importer subclass. Can be used as a decorator.
    """
    if not issubclass(cls, Importer):
        raise ImproperlyConfigured(f"{cls.__name__} must be a subclass of ndx.importers.Importer.")
    instance = cls()
    for attr in ('entry_type', 'model', 'label'):
        if not getattr(instance, attr):
            raise ImproperlyConfigured(f"{cls.__name__} must define a '{attr}' attribute.")
    if not ENTRY_TYPE_RE.fullmatch(instance.entry_type):
        raise ImproperlyConfigured(
            f"Invalid entry type {instance.entry_type!r}: must be lowercase, start with a letter, and use only "
            f"letters, digits, hyphens, underscores, and periods."
        )
    if instance.entry_type in registry['ndx_importers']:
        raise ImproperlyConfigured(f"An importer for {instance.entry_type} has already been registered!")
    registry['ndx_importers'][instance.entry_type] = instance

    # Delete import records along with the objects they track, and update their conflicts when the objects change
    from ndx.signals import delete_import_records, update_import_record_conflicts
    pre_delete.connect(
        delete_import_records,
        sender=instance.model,
        dispatch_uid=f'ndx_delete_import_records_{instance.model._meta.label_lower}',
    )
    post_save.connect(
        update_import_record_conflicts,
        sender=instance.model,
        dispatch_uid=f'ndx_update_import_record_conflicts_{instance.model._meta.label_lower}',
    )

    # Display the import record of each object in a tab (which is shared by all importers of the model)
    model_views = registry['views'].get(instance.model._meta.app_label, {}).get(instance.model._meta.model_name, ())
    if not any(view['name'] == 'ndx' for view in model_views):
        register_model_view(instance.model, 'ndx', path='ndx', kwargs={'model': instance.model})(
            'ndx.views.ObjectImportRecordView'
        )

    return cls


def get_importer(entry_type):
    """
    Return the registered Importer for a catalog entry type, or None.
    """
    return registry['ndx_importers'].get(entry_type)


def get_importers():
    """
    Return all registered Importers, keyed by entry type.
    """
    return dict(registry['ndx_importers'])


def register_core_importers():
    """
    Register the importers for NetBox's built-in object types.
    """
    from . import dcim  # noqa: F401
