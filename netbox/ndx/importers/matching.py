"""
Resolve NDX catalog entries to existing DCIM objects.

An entry is matched to the object its import record tracks or, failing that, to an existing object of its
manufacturer with the same model name (exactly, then ignoring case and whitespace), one of the entry's former model
names, the same part number, or the same slug. The first rule to match exactly one object wins; a rule which matches
several objects ends the search. An object tracked by another entry is never matched.
"""
from dataclasses import dataclass, field

from django.contrib.contenttypes.models import ContentType
from django.db.models import F, Func, Q, Value
from django.db.models.functions import Lower, Upper
from django.utils.translation import gettext as _

from ndx.choices import ImportRecordMatchChoices
from ndx.utils import can_view, normalize

__all__ = (
    'Match',
    'get_aliases',
    'get_former_name',
    'get_ndx_id',
    'redact_match',
    'resolve_entries',
    'resolve_entry',
)

# The maximum number of candidates reported for an ambiguous match
MAX_CANDIDATES = 10

# Whitespace as matched by str.split(), which includes the no-break space (unlike PostgreSQL's \s and trim())
SQL_WHITESPACE = '[[:space:] ]'


@dataclass
class Match:
    """
    The existing object (if any) which a catalog entry resolves to.
    """
    obj: object = None
    method: str = ''
    # The import record of the catalog entry, if any
    record: object = None
    manufacturer: object = None
    # Objects which match equally well
    candidates: list = field(default_factory=list)
    # The reason the entry can be neither matched nor imported as a new object, and the object (if any) responsible
    blocked: str = ''
    blocked_object: object = None
    # The former model name by which the object was matched
    alias: str = ''
    # Whether the matched object has been omitted because the user may not view it
    hidden: bool = False

    @property
    def ambiguous(self):
        return bool(self.candidates)

    @property
    def method_label(self):
        return dict(ImportRecordMatchChoices).get(self.method, self.method)

    @property
    def linked(self):
        """
        True if the matched object is already tracked by the entry's import record.
        """
        return (
            self.obj is not None and self.record is not None and
            self.record.object_type_id == ContentType.objects.get_for_model(self.obj).pk and
            self.record.object_id == self.obj.pk
        )

    @property
    def tracking(self):
        """
        The import record whose catalog values and pinned fields apply to the matched object. (An object newly linked
        to an entry does not inherit the record of the object it replaces.)
        """
        return self.record if self.linked else None

    @property
    def owned(self):
        """
        True if the catalog owns the object's component templates: it was (or will be) created by the import.
        """
        if self.obj is None:
            return True
        return self.linked and self.record.is_owned


def _sql_trim(expression):
    return Func(
        expression, Value(f'^{SQL_WHITESPACE}+|{SQL_WHITESPACE}+$'), Value(''), Value('g'), function='REGEXP_REPLACE'
    )


def _sql_normalize(expression):
    return Lower(_sql_trim(
        Func(expression, Value(f'{SQL_WHITESPACE}+'), Value(' '), Value('g'), function='REGEXP_REPLACE')
    ))


def _has_field(model, name):
    return any(f.name == name for f in model._meta.concrete_fields)


def _get_keys(entry):
    model = (entry.get('model') or '').strip()
    return model, str(entry.get('part_number') or '').strip(), entry.get('slug') or ''


def get_ndx_id(entry):
    return f"{entry.get('vendor_slug') or ''}/{entry.get('slug') or ''}"


def get_aliases(entry):
    """
    Return the former model names of a catalog entry, excluding its current name.
    """
    seen = {normalize(entry.get('model'))}
    aliases = []
    for alias in entry.get('model_aliases') or []:
        if not isinstance(alias, str) or not (alias := alias.strip()) or normalize(alias) in seen:
            continue
        seen.add(normalize(alias))
        aliases.append(alias)
    return aliases


def get_former_name(obj, entry):
    """
    Return the object's model name if it is one of the catalog entry's former names, or an empty string.
    """
    if obj is None or normalize(obj.model) == normalize(entry.get('model')):
        return ''
    if any(normalize(obj.model) == normalize(alias) for alias in get_aliases(entry)):
        return obj.model
    return ''


def _get_rules(model, entry):
    """
    Yield a tuple of the match method, predicate, and matched alias (if any) for each matching rule, in order.
    """
    name, part_number, slug = _get_keys(entry)
    if name:
        yield ImportRecordMatchChoices.MATCH_EXACT, (lambda obj: obj.model == name), ''
        yield ImportRecordMatchChoices.MATCH_NAME, (lambda obj: normalize(obj.model) == normalize(name)), ''
    for alias in get_aliases(entry):
        yield ImportRecordMatchChoices.MATCH_EXACT, (lambda obj, a=alias: obj.model == a), alias
        yield ImportRecordMatchChoices.MATCH_NAME, (lambda obj, a=alias: normalize(obj.model) == normalize(a)), alias
    if part_number and _has_field(model, 'part_number'):
        yield ImportRecordMatchChoices.MATCH_PART_NUMBER, (
            lambda obj: (obj.part_number or '').strip().lower() == part_number.lower()
        ), ''
    if slug and _has_field(model, 'slug'):
        yield ImportRecordMatchChoices.MATCH_SLUG, (lambda obj: obj.slug == slug), ''


def _get_candidates(model, manufacturer, entries):
    """
    Return the objects of a manufacturer which any matching rule may select for the given entries.
    """
    names, part_numbers, slugs = set(), set(), set()
    for entry in entries:
        name, part_number, slug = _get_keys(entry)
        if name:
            names.add(normalize(name))
        names.update(normalize(alias) for alias in get_aliases(entry))
        if part_number:
            part_numbers.add(part_number.upper())
        if slug:
            slugs.add(slug)

    # Each annotation must normalize values as its rule's predicate does
    queryset = model.objects.filter(manufacturer=manufacturer).annotate(_ndx_name=_sql_normalize(F('model')))
    query = Q(_ndx_name__in=names)
    if _has_field(model, 'part_number'):
        queryset = queryset.annotate(_ndx_part_number_upper=Upper(_sql_trim(F('part_number'))))
        query |= Q(_ndx_part_number_upper__in=part_numbers)
    if _has_field(model, 'slug'):
        query |= Q(slug__in=slugs)
    return list(queryset.filter(query).order_by('pk'))


def resolve_entries(model, entries, target=None):
    """
    Resolve each catalog entry to a Match, using a fixed number of queries per manufacturer. A `target` is an object
    chosen by the user, which is matched unless it is tracked by a different entry.
    """
    from ndx.models import ImportRecord

    from .utils import find_manufacturer

    object_type = ContentType.objects.get_for_model(model)
    ndx_ids = [get_ndx_id(entry) for entry in entries]
    records = {record.ndx_id: record for record in ImportRecord.objects.filter(ndx_id__in=ndx_ids)}
    tracked_pks = [record.object_id for record in records.values() if record.object_type_id == object_type.pk]
    tracked = model.objects.in_bulk(tracked_pks) if tracked_pks else {}

    manufacturers = {}
    for entry in entries:
        if (name := entry.get('manufacturer') or '') and name not in manufacturers:
            manufacturers[name] = find_manufacturer(name)
    groups = {}
    for entry in entries:
        if (manufacturer := manufacturers.get(entry.get('manufacturer') or '')) is not None:
            groups.setdefault(manufacturer.pk, (manufacturer, []))[1].append(entry)
    candidates = {pk: _get_candidates(model, manufacturer, group) for pk, (manufacturer, group) in groups.items()}

    # Identify the entries (if any) which track each candidate
    candidate_pks = {obj.pk for objects in candidates.values() for obj in objects}
    if target is not None:
        candidate_pks.add(target.pk)
    owners = dict(
        ImportRecord.objects.filter(object_type=object_type, object_id__in=candidate_pks).values_list(
            'object_id', 'ndx_id'
        )
    ) if candidate_pks else {}

    matches = []
    for entry, ndx_id in zip(entries, ndx_ids):
        manufacturer = manufacturers.get(entry.get('manufacturer') or '')
        matches.append(_resolve(
            model, entry, ndx_id, records.get(ndx_id), manufacturer, tracked,
            candidates.get(getattr(manufacturer, 'pk', None), []), owners, target
        ))
    return matches


def _resolve(model, entry, ndx_id, record, manufacturer, tracked, candidates, owners, target):
    object_type = ContentType.objects.get_for_model(model)

    if target is not None:
        owner = owners.get(target.pk)
        if owner is not None and owner != ndx_id:
            return Match(record=record, manufacturer=manufacturer, blocked_object=target, blocked=_(
                "{object} is already tracked by catalog entry {ndx_id}."
            ).format(object=target, ndx_id=owner))
        if owner is None:
            return Match(
                obj=target, method=ImportRecordMatchChoices.MATCH_MANUAL, record=record,
                manufacturer=target.manufacturer
            )
        # The object already tracked by the entry
        return Match(obj=target, method=record.match_method, record=record, manufacturer=target.manufacturer)

    if record is not None and record.object_type_id == object_type.pk and (obj := tracked.get(record.object_id)):
        return Match(obj=obj, method=record.match_method, record=record, manufacturer=obj.manufacturer)

    if manufacturer is None:
        return Match(record=record)

    available = [obj for obj in candidates if owners.get(obj.pk) in (None, ndx_id)]
    for method, predicate, alias in _get_rules(model, entry):
        if matched := [obj for obj in available if predicate(obj)]:
            if len(matched) == 1:
                return Match(obj=matched[0], method=method, record=record, manufacturer=manufacturer, alias=alias)
            return Match(
                method=method, record=record, manufacturer=manufacturer, candidates=matched[:MAX_CANDIDATES],
                alias=alias
            )

    # A new object can't be created if an object tracked by another entry has the same model name or slug
    name, _part_number, slug = _get_keys(entry)
    for obj in candidates:
        if obj.model == name or (_has_field(model, 'slug') and obj.slug == slug):
            return Match(record=record, manufacturer=manufacturer, blocked_object=obj, blocked=_(
                "{object} has the same model name or slug, and is tracked by catalog entry {ndx_id}."
            ).format(object=obj, ndx_id=owners.get(obj.pk)))
    return Match(record=record, manufacturer=manufacturer)


def redact_match(match, user):
    """
    Remove any object which the user may not view from the reason a Match is blocked, and from its candidates. Returns
    the candidates which the user may view.
    """
    if match.blocked_object is not None and not can_view(user, match.blocked_object):
        match.blocked = _("The entry conflicts with an existing object which you do not have permission to view.")
        match.blocked_object = None
    return [obj for obj in match.candidates if can_view(user, obj)]


def resolve_entry(model, entry, target=None):
    """
    Resolve a single catalog entry to a Match.
    """
    return resolve_entries(model, [entry], target=target)[0]
