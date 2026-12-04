# -*- coding: utf-8 -*-
"""Shopify ISO-8601 timestamps → naive UTC, the one place that does it.

Four call sites used to carry the same idiom::

    fields.Datetime.to_datetime(value.replace('Z', '').split('+')[0])

and all four were wrong in the same two ways. Odoo's ``to_datetime`` only
accepts ``'%Y-%m-%d %H:%M:%S'``, so the ``T`` separator Shopify always sends
made it raise — and every caller swallowed the exception and stored False. And
where the value carried an offset (``+02:00``), stripping it labelled a local
time as UTC, so a value that HAD parsed would have been two hours out.

The result was silent: ``product.template.luumos_shopify_published_at``,
``sale.order``'s Shopify timestamps and the payout dates were simply never
written, and nothing anywhere said so.
"""
from datetime import date, datetime, timezone


def luumos_shopify_parse_datetime(value):
    """Parse a Shopify timestamp to a naive UTC ``datetime``, or False.

    Accepts what Shopify actually sends — ``2026-09-29T10:29:48Z``,
    ``2026-09-29T12:29:48+02:00``, ``2026-09-29T10:29:48``, a bare
    ``2026-09-29``, and Odoo's own ``2026-09-29 10:29:48`` — plus a
    ``datetime``/``date`` that has already been parsed, so a caller can pass a
    value through twice without thinking about it.

    An offset-aware value is CONVERTED to UTC, not stripped: ``12:29:48+02:00``
    is ``10:29:48`` UTC, and the old idiom stored ``12:29:48``. Anything
    unparseable answers False rather than raising — a timestamp is never worth
    failing an import over, but it must not be quietly invented either.
    """
    if not value:
        return False
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, date):
        return datetime(value.year, value.month, value.day)
    else:
        try:
            parsed = datetime.fromisoformat(str(value).strip().replace('Z', '+00:00'))
        except (TypeError, ValueError):
            return False
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


def luumos_shopify_parse_date(value):
    """The same, reduced to a ``date`` — or False."""
    parsed = luumos_shopify_parse_datetime(value)
    return parsed.date() if parsed else False
