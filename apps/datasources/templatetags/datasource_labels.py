"""Presentation of the timestamp in a data source status badge."""

import re

from django import template
from django.utils.html import format_html

register = template.Library()
# Keep this presentation pattern in sync with dsBadge in datasource-editor.js.
_CHECK_TIMESTAMP = re.compile(r"(Last confirmed at|Failed at) (\d{4}-\d{2}-\d{2}) (\d{2}:\d{2} \S+)")


@register.filter
def datasource_status_label(label):
    match = _CHECK_TIMESTAMP.fullmatch(label)
    if not match:
        return label
    return format_html(
        '<span>{} <span class="ds-status-part">{}</span> <span class="ds-status-part">{}</span></span>',
        *match.groups(),
    )
