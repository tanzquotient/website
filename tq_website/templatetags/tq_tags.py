import base64
import hashlib
from datetime import date, datetime
from functools import cache

import shortuuid
from django import template
from django.conf import settings
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html
from plotly.offline import get_plotlyjs, get_plotlyjs_version

from utils.tables.cell import Cell

register = template.Library()


@register.inclusion_tag(filename="snippets/download.html")
def download_button(url: str, **kwargs: dict):
    return {"url": reverse(url, kwargs=kwargs)}


@register.inclusion_tag(filename="snippets/table.html")
def table(data: list, footer: int = 0):
    """Render ``data`` (header row first) as a sortable, filterable table.

    The last ``footer`` rows (e.g. totals) go into ``<tfoot>``: they stay at the
    bottom when sorting and are ignored by the filter.
    """
    if len(data) <= 1:
        return {}

    rows = data[1:]
    footer = min(footer, len(rows))
    body_rows = rows[: len(rows) - footer]
    return {
        "id": f"table_{shortuuid.uuid()}",
        "header": data[0],
        "rows": body_rows,
        "footer_rows": rows[len(rows) - footer :],
        "interactive": len(body_rows) > 1,
    }


@register.filter
def sort_key(value):
    """Value to sort a table cell by, or ``None`` to sort by its text."""
    if not isinstance(value, Cell):
        return None
    key = value.sort_key
    if isinstance(key, datetime):
        return int(key.timestamp())
    if isinstance(key, date):
        return key.toordinal()
    return key


@register.filter
def filter_date(value):
    """ISO date to filter a table cell by date range, or ``None``."""
    if not isinstance(value, Cell):
        return None
    key = value.sort_key
    if isinstance(key, datetime):
        return timezone.localtime(key).date().isoformat()
    if isinstance(key, date):
        return key.isoformat()
    return None


@register.inclusion_tag(filename="snippets/collapsible_list.html")
def collapsible_list(items: list, limit: int, item_template: str):
    limit = limit or len(items)
    return {
        "id": f"collapse_{shortuuid.uuid()}",
        "has_items": (len(items) > 0),
        "can_expand": (len(items) > limit),
        "always_visible_items": items[:limit],
        "collapsible_items": items[limit:],
        "item_template": item_template,
    }


@register.simple_tag
def settings_value(name):
    return getattr(settings, name, "")


@register.simple_tag
@cache
def plotly_js():
    # Load the plotly.js version the installed plotly package generates figures for
    integrity = base64.b64encode(hashlib.sha256(get_plotlyjs().encode()).digest())
    return format_html(
        '<script src="https://cdn.plot.ly/plotly-{}.min.js" integrity="sha256-{}" '
        'crossorigin="anonymous"></script>',
        get_plotlyjs_version(),
        integrity.decode(),
    )
