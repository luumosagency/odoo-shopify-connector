# -*- coding: utf-8 -*-
"""Notice when a queue drain cron stops advancing, and stop it hanging.

Why it exists: a queue cron can freeze for days without anyone noticing. It
is never deactivated — ``active`` stays True the whole time and the other queue
crons keep running, so nothing looks wrong from outside. Queue lines pile up in
``pending``, every one with ``attempt`` 0: never attempted, never failed, so no
failure alert can fire. It only clears when a deploy recycles the workers.

Every drain cron in this connector has the same shape — every drain cron
runs ``_luumos_shopify_cron_drain`` over a per-line cursor — so it is open to the same
silent stall. Two defences, because they cover different halves:

* ``_luumos_shopify_check_queue_cron_health`` notices a stall that has already happened
  (a drain cron that is ``active`` but whose ``lastcall`` has gone stale) and
  writes a loud ``luumos.shopify.log`` + logger error, whatever caused it.
* ``luumos_shopify_apply_statement_timeout`` stops the most likely cause. Every Shopify
  HTTP call already carries a timeout, so the hang was almost certainly a
  Postgres lock wait inside the per-line cursor: Postgres applies no
  ``statement_timeout`` by default, so an UPDATE blocked on a row another
  transaction holds waits forever. The worker keeps the ``ir_cron`` row locked,
  the scheduler quietly skips the job every minute ("skipping locked job"), and
  only a worker restart frees it.
"""
import json
import logging

from odoo import _, api, fields, models
from odoo.service.model import PG_CONCURRENCY_EXCEPTIONS_TO_RETRY

# Plain-Python helpers live in services/ so that importing them from the queue
# mixin (loaded before luumos_shopify_instance) never drags the luumos.shopify.instance extension
# below into the registry ahead of its base model.
from ..services.statement_timeout import (  # noqa: F401 — re-exported
    LUUMOS_SHOPIFY_STATEMENT_TIMEOUT_DEFAULT,
    LUUMOS_SHOPIFY_STATEMENT_TIMEOUT_PARAM,
    _int_param,
    luumos_shopify_apply_statement_timeout,
)

_logger = logging.getLogger(__name__)

# The per-entity drain crons (all call ``_luumos_shopify_cron_drain``). The low-frequency
# housekeeping crons (purges, GC, changelog, payout, webhook reconcile) are
# deliberately absent: they are mostly inactive, run hours/days apart, and a
# stalled purge harms nobody. Only a stalled DRAIN loses data silently.
LUUMOS_SHOPIFY_WATCHED_CRON_XMLIDS = (
    "shopify_connector_by_luumos.ir_cron_luumos_shopify_drain_order",
    "shopify_connector_by_luumos.ir_cron_luumos_shopify_drain_fulfillment",
    "shopify_connector_by_luumos.ir_cron_luumos_shopify_drain_return",
    "shopify_connector_by_luumos.ir_cron_luumos_shopify_drain_refund",
    "shopify_connector_by_luumos.ir_cron_luumos_shopify_drain_payment",
    "shopify_connector_by_luumos.ir_cron_luumos_shopify_drain_stock",
    "shopify_connector_by_luumos.ir_cron_luumos_shopify_drain_product",
    "shopify_connector_by_luumos.ir_cron_luumos_shopify_drain_customer",
    "shopify_connector_by_luumos.ir_cron_luumos_shopify_drain_metafield",
    "shopify_connector_by_luumos.ir_cron_luumos_shopify_drain_order_removal",
    "shopify_connector_by_luumos.ir_cron_luumos_shopify_drain_order_replacement",
    "shopify_connector_by_luumos.ir_cron_luumos_shopify_drain_order_cancel",
    # Not a drain, but a stall loses the same way: customer cancel requests
    # sit unanswered while the warehouse ships the order.
    "shopify_connector_by_luumos.ir_cron_luumos_shopify_process_cancel_requests",
)

# How many of its own intervals a cron may miss before it counts as stalled.
# 15 × the interval, so a 1-minute cron gets ~15 min and a 5-minute cron ~75 —
# it scales by itself when an interval is retuned per entity.
LUUMOS_SHOPIFY_WATCHDOG_INTERVALS_PARAM = "shopify_connector_by_luumos.cron_watchdog_intervals"
LUUMOS_SHOPIFY_WATCHDOG_INTERVALS_DEFAULT = 15

# Floor under the computed threshold, so a fast cron can never be called stalled
# over a blip — a worker restart or a slow batch legitimately costs a few min.
LUUMOS_SHOPIFY_WATCHDOG_MIN_SECONDS = 600

# Which stall each cron has already been alerted for: {cron_id: lastcall}.
# Keyed on the frozen ``lastcall`` so one incident produces one notification,
# while a *second, later* freeze of the same cron still alerts.
LUUMOS_SHOPIFY_WATCHDOG_STATE_PARAM = "shopify_connector_by_luumos.cron_watchdog_alerted"

# Throttle for the piggy-backed check (see ``_luumos_shopify_watchdog_tick``).
LUUMOS_SHOPIFY_WATCHDOG_LAST_TICK_PARAM = "shopify_connector_by_luumos.cron_watchdog_last_tick"

_INTERVAL_SECONDS = {
    "minutes": 60,
    "hours": 3600,
    "days": 86400,
    "weeks": 604800,
    "months": 2592000,
}


class LuumosShopifyInstance(models.Model):
    _inherit = "luumos.shopify.instance"

    @api.model
    def _luumos_shopify_cron_stall_threshold(self, cron):
        """Seconds of silence after which ``cron`` counts as stalled."""
        seconds = _INTERVAL_SECONDS.get(cron.interval_type, 60) * max(
            cron.interval_number or 1, 1)
        intervals = max(_int_param(
            self.env,
            LUUMOS_SHOPIFY_WATCHDOG_INTERVALS_PARAM,
            LUUMOS_SHOPIFY_WATCHDOG_INTERVALS_DEFAULT,
        ), 2)
        return max(seconds * intervals, LUUMOS_SHOPIFY_WATCHDOG_MIN_SECONDS)

    @api.model
    def _luumos_shopify_watchdog_alert(self, summary, message, level):
        """Surface a watchdog event: logger + one ``luumos.shopify.log`` per active shop.

        A stall is system-wide, not tied to one shop, but ``luumos.shopify.log`` requires
        an instance — so we attach the same alert to every active instance,
        which is where the operator reviews Logs. With no active instance there
        is nothing draining anyway, so the logger line alone is enough.
        """
        instances = self.sudo().search([("state", "=", "active")])
        for instance in instances:
            try:
                with self.env.cr.savepoint():
                    self.env["luumos.shopify.log"].sudo()._luumos_shopify_log(
                        instance, summary, level=level, direction="inbound",
                        message=message,
                    )
            except Exception:  # noqa: BLE001 — logging must never break the tick.
                _logger.exception(
                    "shopify_connector_by_luumos: could not write cron-watchdog luumos.shopify.log.")

    @api.model
    def _luumos_shopify_check_queue_cron_health(self):
        """Alert on any watched drain cron that is active but not advancing.

        Deliberately reads ``lastcall`` and not the queue backlog: a stalled
        cron leaves lines that were *never attempted*, so backlog size alone
        cannot tell "the cron is dead" from "the cron is busy". ``lastcall`` can.
        """
        params = self.env["ir.config_parameter"].sudo()
        try:
            alerted = json.loads(params.get_param(LUUMOS_SHOPIFY_WATCHDOG_STATE_PARAM) or "{}")
        except ValueError:
            alerted = {}
        if not isinstance(alerted, dict):
            alerted = {}

        now = fields.Datetime.now()
        still_alerted = {}
        for xmlid in LUUMOS_SHOPIFY_WATCHED_CRON_XMLIDS:
            # sudo: the piggy-backed tick can run under whatever user the queue
            # cron is set to, and ir.cron is admin-only to read.
            cron = self.env.ref(xmlid, raise_if_not_found=False)
            if not cron:
                continue
            cron = cron.sudo()
            key = str(cron.id)
            previous = alerted.get(key)
            if not cron.active:
                # Switched off on purpose is not a stall. Drop any standing
                # incident so re-enabling it starts from a clean slate.
                continue
            # A cron that has never run has no ``lastcall`` — a fresh install or
            # a cron only just enabled. Nothing to compare against yet.
            if not cron.lastcall:
                continue
            silent_for = (now - cron.lastcall).total_seconds()
            threshold = self._luumos_shopify_cron_stall_threshold(cron)
            if silent_for < threshold:
                if previous:
                    _logger.info(
                        "shopify_connector_by_luumos watchdog: %s is advancing again "
                        "(last call %s).", cron.name, cron.lastcall)
                    self._luumos_shopify_watchdog_alert(
                        _("%(cron)s is advancing again — last call %(lastcall)s. "
                          "Anything the queue accumulated while it was stalled "
                          "will drain on the next few runs.")
                        % {"cron": cron.name, "lastcall": cron.lastcall},
                        None, "info",
                    )
                continue

            # Still stalled. Keep the incident open either way, so recovery is
            # reported once, but only alert the first time we see this stall.
            still_alerted[key] = fields.Datetime.to_string(cron.lastcall)
            if previous == still_alerted[key]:
                continue
            minutes = int(silent_for // 60)
            _logger.error(
                "shopify_connector_by_luumos watchdog: %s has not advanced for %s "
                "minute(s) (lastcall %s, threshold %s min). Queue lines are "
                "piling up unattempted.", cron.name, minutes, cron.lastcall,
                int(threshold // 60))
            self._luumos_shopify_watchdog_alert(
                _("%(cron)s stalled — no run for %(minutes)s minute(s)") % {
                    "cron": cron.name, "minutes": minutes},
                _("%(cron)s is enabled but has not run for %(minutes)s minute(s) "
                  "(last call %(lastcall)s; it should run every "
                  "%(interval)s %(unit)s).\n\n"
                  "Queue lines are accumulating without ever being attempted, so "
                  "no other alert can fire for them. Typical cause: a worker hung "
                  "holding the cron's row lock, the scheduler skipped the job silently every "
                  "minute, and only recycling the workers freed it.\n\n"
                  "Check for a long-running query on this database; restarting "
                  "the Odoo workers clears it.") % {
                    "cron": cron.name,
                    "minutes": minutes,
                    "lastcall": cron.lastcall,
                    "interval": cron.interval_number,
                    "unit": cron.interval_type,
                },
                "error",
            )

        params.set_param(LUUMOS_SHOPIFY_WATCHDOG_STATE_PARAM, json.dumps(still_alerted))
        return True

    @api.model
    def _luumos_shopify_watchdog_tick(self):
        """Throttled check, called from each drain cron as it does its work.

        The watchdog has to survive being the frozen thing. Its own cron could
        hang exactly like any other, so every healthy drain cron carries the
        check instead — if one drain stalls the others report it. There is no
        dedicated watchdog cron on purpose: a cron cannot watch itself.

        Costs one ``ir.config_parameter`` read per cron tick in the common case;
        the real work runs at most once per ``LUUMOS_SHOPIFY_WATCHDOG_MIN_SECONDS``.
        """
        params = self.env["ir.config_parameter"].sudo()
        now = fields.Datetime.now()
        last_tick = params.get_param(LUUMOS_SHOPIFY_WATCHDOG_LAST_TICK_PARAM)
        if last_tick:
            try:
                elapsed = (now - fields.Datetime.to_datetime(last_tick)).total_seconds()
            except (TypeError, ValueError):
                elapsed = None
            if elapsed is not None and elapsed < LUUMOS_SHOPIFY_WATCHDOG_MIN_SECONDS:
                return False
        # The savepoint below flushes on entry, outside its own protection.
        # Flush the caller's pending writes first, so a conflict on THEM is
        # raised to the caller and never charged to the watchdog.
        self.env.flush_all()
        try:
            # A watchdog that can break the cron it rides on is worse than no
            # watchdog: swallow everything and keep the queue draining. The tick
            # stamp is written INSIDE the savepoint: every drain writes
            # that one parameter, and a concurrent update on it outside the
            # savepoint aborted the drain's whole transaction.
            with self.env.cr.savepoint():
                params.set_param(
                    LUUMOS_SHOPIFY_WATCHDOG_LAST_TICK_PARAM, fields.Datetime.to_string(now))
                self._luumos_shopify_check_queue_cron_health()
        except PG_CONCURRENCY_EXCEPTIONS_TO_RETRY:
            # Two drains started together and the other one wrote the tick
            # first: it runs the check, this one skips it. Normal, not an error.
            _logger.info(
                "shopify_connector_by_luumos: watchdog tick taken by a concurrent cron; skipped.")
            return False
        except Exception:
            _logger.exception(
                "shopify_connector_by_luumos: watchdog tick failed; queue run continues.")
        return True
