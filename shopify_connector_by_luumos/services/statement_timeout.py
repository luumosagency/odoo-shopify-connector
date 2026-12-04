# -*- coding: utf-8 -*-
"""Per-transaction ``statement_timeout`` for the queue drain cursors.

Plain Python on purpose — NO model classes live here. It is imported by
``models/mixins/luumos_shopify_queue_line_mixin.py``, which ``models/__init__.py``
imports BEFORE ``luumos_shopify_instance``. When this helper lived in
``models/luumos_shopify_cron_health.py`` (which also carries an ``_inherit =
"luumos.shopify.instance"`` extension) that import pulled the extension class into the
registry ahead of the base model, and every database with the connector
installed failed to load with "Model 'luumos.shopify.instance' does not exist in
registry". Keep this module free of ``models.Model`` subclasses.

Rationale for the timeout itself: see ``models/luumos_shopify_cron_health.py``.
"""
import logging

_logger = logging.getLogger(__name__)

# Ceiling on any single statement inside queue processing. Generous next to real
# work — the longest legitimate queue statement is far under a second — and
# decisive next to six days. 0 (or negative) disables it, an escape hatch for a
# one-off long migration or backfill.
LUUMOS_SHOPIFY_STATEMENT_TIMEOUT_PARAM = "shopify_connector_by_luumos.queue_statement_timeout_ms"
LUUMOS_SHOPIFY_STATEMENT_TIMEOUT_DEFAULT = 60000


def _int_param(env, key, default):
    """Read an int ``ir.config_parameter``, falling back loudly, never raising."""
    raw = env["ir.config_parameter"].sudo().get_param(key, default)
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        _logger.warning(
            "shopify_connector_by_luumos: %s is %r, which is not a whole number — "
            "falling back to %s.", key, raw, default,
        )
        return int(default)


def luumos_shopify_apply_statement_timeout(cr, env):
    """Bound every statement on ``cr`` for the current transaction.

    ``SET LOCAL`` rather than ``SET``: these cursors are handed back to a pool,
    and a session-level timeout would silently leak onto whatever ran next.

    Interpolated, not parametrised, because Postgres does not accept bind
    parameters in ``SET`` — the value is forced through ``int()`` first, so
    there is nothing to inject.
    """
    timeout_ms = _int_param(
        env, LUUMOS_SHOPIFY_STATEMENT_TIMEOUT_PARAM, LUUMOS_SHOPIFY_STATEMENT_TIMEOUT_DEFAULT)
    if timeout_ms <= 0:
        return
    try:
        cr.execute("SET LOCAL statement_timeout = %d" % timeout_ms)
    except Exception:
        # Never let a hardening measure be the thing that breaks the cron.
        _logger.exception(
            "shopify_connector_by_luumos: could not set statement_timeout on the queue cursor.")
