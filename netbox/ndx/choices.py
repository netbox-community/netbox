from django.utils.translation import gettext_lazy as _

from utilities.choices import Choice, ChoiceSet


class ImportRecordStatusChoices(ChoiceSet):
    """
    Whether an imported entry is current with the catalog. The catalog reports a checksum per vendor, so a changed
    checksum indicates that an entry may (rather than must) have changed.
    """
    STATUS_CURRENT = 'current'
    STATUS_CHECK_REQUIRED = 'check-required'
    STATUS_UNKNOWN = 'unknown'

    CHOICES = [
        Choice(STATUS_CURRENT, _('Current'), color='green'),
        Choice(STATUS_CHECK_REQUIRED, _('Check required'), color='orange'),
        Choice(STATUS_UNKNOWN, _('Unknown'), color='gray'),
    ]


class ImportRecordSourceChoices(ChoiceSet):
    SOURCE_COMMUNITY = 'community'
    SOURCE_NETBOX_LABS = 'netbox_labs'
    SOURCE_BOTH = 'both'

    CHOICES = [
        Choice(SOURCE_COMMUNITY, _('Community'), color='gray'),
        Choice(SOURCE_NETBOX_LABS, _('NetBox Labs'), color='green'),
        Choice(SOURCE_BOTH, _('NetBox Labs & Community'), color='green'),
    ]


class ImportRecordMatchChoices(ChoiceSet):
    """
    How an import record came to track its object.
    """
    MATCH_CREATED = 'created'
    MATCH_EXACT = 'exact'
    MATCH_NAME = 'name'
    MATCH_PART_NUMBER = 'part_number'
    # Assigned only by the netbox_ndx plugin, whose records may be copied
    MATCH_MODEL_IS_PART_NUMBER = 'model_is_part_number'
    MATCH_SLUG = 'slug'
    MATCH_MANUAL = 'manual'
    MATCH_LEGACY = 'legacy'

    CHOICES = [
        Choice(MATCH_CREATED, _('Created'), color='green'),
        Choice(MATCH_EXACT, _('Model'), color='blue'),
        Choice(MATCH_NAME, _('Model (normalized)'), color='blue'),
        Choice(MATCH_PART_NUMBER, _('Part number'), color='blue'),
        Choice(MATCH_MODEL_IS_PART_NUMBER, _('Model is part number'), color='blue'),
        Choice(MATCH_SLUG, _('Slug'), color='blue'),
        Choice(MATCH_MANUAL, _('Manual'), color='purple'),
        Choice(MATCH_LEGACY, _('Legacy'), color='gray'),
    ]


class FieldChoices(ChoiceSet):
    """
    A decision for a field whose local value differs from the catalog's.
    """
    CHOICE_LOCAL = 'local'
    CHOICE_CATALOG = 'catalog'

    CHOICES = [
        Choice(CHOICE_LOCAL, _('Keep local value')),
        Choice(CHOICE_CATALOG, _('Use catalog value')),
    ]
