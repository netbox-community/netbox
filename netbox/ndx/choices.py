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
