# An entry without a valid vendor and slug (which the URL can't be reversed for) is shown without a link
CATALOG_ENTRY_LINK = """
{% url 'ndx:catalog_entry' vendor_slug=record.vendor_slug slug=record.slug as entry_url %}
{% if entry_url %}<a href="{{ entry_url }}">{{ value }}</a>{% else %}{{ value }}{% endif %}
"""

CATALOG_SOURCE = """
{% if value == 'netbox_labs' or value == 'both' %}
  <span class="badge text-bg-green" title="NetBox Labs">NBL</span>
{% endif %}
{% if value != 'netbox_labs' %}
  <span class="badge text-bg-gray" title="Community">DTL</span>
{% endif %}
"""

CATALOG_ENRICHMENT = """
{% for flag, enabled in record.enrichment_flags.items %}
  {% if enabled %}<span class="badge text-bg-blue">{{ flag }}</span>{% endif %}
{% endfor %}
"""

CATALOG_IMPORTED = """
{% load i18n %}
{% if record.import_record %}
  <a href="{{ record.import_record.get_absolute_url }}">
    <i class="mdi mdi-check-bold text-success"></i>
    {% if record.import_record.status != 'current' %}
      <span class="badge text-bg-{{ record.import_record.get_status_color }}">{{ record.import_record.get_status_display }}</span>
    {% endif %}
    {% if record.import_record.conflicts %}
      <span class="badge text-bg-orange" title="{% trans "Fields whose local values differ from the catalog" %}">{{ record.import_record.conflicts|length }}</span>
    {% endif %}
  </a>
{% elif record.match.blocked %}
  <span class="badge text-bg-red" title="{{ record.match.blocked }}">{% trans "Conflict" %}</span>
{% elif record.match.ambiguous %}
  <a href="{% url 'ndx:catalog_entry_review' vendor_slug=record.vendor_slug slug=record.slug %}">
    <span class="badge text-bg-orange" title="{% trans "Several existing objects match this entry" %}">{% trans "Ambiguous" %}</span>
  </a>
{% elif record.match.obj %}
  <a href="{{ record.match.obj.get_absolute_url }}">
    <span class="badge text-bg-blue" title="{% blocktrans with object=record.match.obj method=record.match.method_label|lower %}Matches {{ object }} (by {{ method }}){% endblocktrans %}">{% trans "Matched" %}</span>
  </a>
{% elif record.match.hidden %}
  <span class="badge text-bg-blue">{% trans "Matched" %}</span>
{% endif %}
"""

IMPORT_RECORD_CONFLICTS = """
{% load i18n %}
{% if value %}
  <span class="badge text-bg-orange" title="{{ value|join:', ' }}">{{ value|length }}</span>
{% elif record.awaiting_comparison %}
  <span class="text-secondary" title="{% trans "Compared with the catalog when next imported" %}">{% trans "Not compared" %}</span>
{% endif %}
"""

PROVENANCE_SOURCE = """
{% if value|slice:":8" == "https://" or value|slice:":7" == "http://" %}
  <a href="{{ value }}" target="_blank" rel="noopener noreferrer">{{ value }}</a>
{% else %}
  {{ value|placeholder }}
{% endif %}
"""
