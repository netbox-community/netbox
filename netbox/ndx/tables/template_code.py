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
{% if record.import_record %}
  <a href="{{ record.import_record.get_absolute_url }}">
    <i class="mdi mdi-check-bold text-success"></i>
    {% if record.import_record.status != 'current' %}
      <span class="badge text-bg-{{ record.import_record.get_status_color }}">{{ record.import_record.get_status_display }}</span>
    {% endif %}
  </a>
{% endif %}
"""

PROVENANCE_SOURCE = """
{% if value|slice:":8" == "https://" or value|slice:":7" == "http://" %}
  <a href="{{ value }}" target="_blank" rel="noopener noreferrer">{{ value }}</a>
{% else %}
  {{ value|placeholder }}
{% endif %}
"""
