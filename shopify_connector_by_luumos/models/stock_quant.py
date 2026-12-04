# -*- coding: utf-8 -*-
import logging

from odoo import _, api, models
from odoo.service.model import PG_CONCURRENCY_EXCEPTIONS_TO_RETRY

from .mixins.luumos_shopify_queue_constants import PRIORITY_CRON

_logger = logging.getLogger(__name__)


# Which quant writes mean "the number Shopify shows may have changed".
#
# The reason reserved_quantity matters, easy to lose: an instance exporting
# "Free To Use Quantity" (free_qty = on-hand − reserved) publishes a figure that
# reserving stock for an order really does change.
#
# The exported figure is chosen per instance
# (`luumos.shopify.instance.luumos_shopify_stock_field`), so reserved_quantity is not a standing
# flag: the hook watches it exactly when some active instance exports a
# figure that MOVES on reservation (Free To Use or Forecasted), and leaves it out
# when every instance exports plain on-hand — where a reservation changes
# nothing and watching it would only fill the queue with pushes of a number
# Shopify already holds.
#
# The config parameter `shopify_connector_by_luumos.stock_hook_watch_reserved` (Settings >
# Technical > System Parameters) still FORCES it on, for the case where the
# figure is right but the hook needs widening without a release.
# `quantity` IS the on-hand figure, so every delivery, receipt and applied
# adjustment passes through it. `inventory_quantity`,
# `inventory_quantity_set` and `inventory_diff_quantity` are deliberately
# left out. They are the INPUT fields of an adjustment — the count an
# operator has typed but not yet applied — and firing on them queues the
# pre-adjustment figure (observed: a line carrying 0 for a quant about to be set
# to 10). `_apply_inventory` below already covers the applied result, which is
# the moment that matters.
_LUUMOS_SHOPIFY_STOCK_WATCHED_FIELDS = (
    'quantity',
)
_LUUMOS_SHOPIFY_STOCK_RESERVED_FIELD = 'reserved_quantity'
_LUUMOS_SHOPIFY_STOCK_WATCH_RESERVED_PARAM = 'shopify_connector_by_luumos.stock_hook_watch_reserved'

# Set while _apply_inventory runs, so the write hook below does not enqueue the
# same work a second time for the writes that adjustment makes on the way.
_LUUMOS_SHOPIFY_STOCK_HOOK_DONE = 'luumos_shopify_stock_hook_done'


class StockQuant(models.Model):
    _inherit = 'stock.quant'

    # Why an adjustment exported nothing, in the order the hook checks them.
    # Keyed reasons rather than free text so one log line can name every
    # variant that hit the same wall.
    _LUUMOS_SHOPIFY_STOCK_SKIP_REASONS = {
        'no_mapping': (
            'No active location mapping with Export Stock covers this stock '
            'location, so there is no Shopify location to push to. Check '
            'Shopify > Configuration > Locations.'
        ),
        'sync_off': (
            'Sync Stock is OFF in Settings > Shopify Connector. The global '
            'toggle gates every stock export; the per-instance Auto Sync '
            'Inventory flag alone is not enough.'
        ),
        'instance_inactive': (
            'The Shopify instance for this location is not active.'
        ),
        'auto_sync_off': (
            'Auto Sync Inventory is OFF on this Shopify instance (Sync '
            'Settings tab). The global Sync Stock toggle alone is not enough.'
        ),
        'no_stock_location': (
            'The location mapping has neither a stock location nor a '
            'warehouse, so there is no on-hand figure to send.'
        ),
    }

    def _luumos_shopify_location_matches_mapping(self, mapping):
        """Return True if this quant's stock.location is the source for the mapping.

        Resolution rules:
        - If mapping.stock_location_id is set: match if quant.location_id is exactly
          that location OR a descendant of it (handles nested children like
          WH/Stock/A1).
        - If not set: fall back to the warehouse's main lot_stock_id (and its
          descendants).
        """
        self.ensure_one()
        target = mapping._luumos_shopify_export_stock_location()
        if not target:
            return False
        if self.location_id == target:
            return True
        # parent_path is a slash-delimited materialised path Odoo maintains
        # on stock.location for fast ancestry checks.
        if self.location_id.parent_path and target.parent_path:
            return self.location_id.parent_path.startswith(target.parent_path)
        return False

    # ------------------------------------------------------------------ #
    #  Outbound stock export on a manual inventory adjustment    #
    # ------------------------------------------------------------------ #

    def _apply_inventory(self, date=None):
        # The context flag stops `write`'s hook from queueing the same variant
        # again for the writes this adjustment performs internally.
        quants = self.with_context(**{_LUUMOS_SHOPIFY_STOCK_HOOK_DONE: True})
        result = super(StockQuant, quants)._apply_inventory(date=date)
        self._luumos_shopify_enqueue_stock_export()
        return result

    def write(self, vals):
        """Export stock for any write that moves the figure Shopify shows.

        `_apply_inventory` alone covers only MANUAL adjustments. Validating a
        delivery or a receipt writes `quantity` on the quant directly, without
        going anywhere near `_apply_inventory`, so before this hook a shipped
        order silently left Shopify stale — proven by probe: an adjustment
        enqueued one line, a delivery moving on-hand 10 → 7 enqueued none.

        Which fields count is `_LUUMOS_SHOPIFY_STOCK_WATCHED_FIELDS` plus, when the config flag is on, the
        reserved quantity; see the note on those constants for why that one is
        a switch rather than a decision baked into the code.
        """
        result = super().write(vals)
        if self.env.context.get(_LUUMOS_SHOPIFY_STOCK_HOOK_DONE):
            return result
        if not self._luumos_shopify_stock_write_moves_the_figure(vals):
            return result
        # Best-effort: a stock move must never fail because Shopify
        # bookkeeping did.
        self._luumos_shopify_enqueue_stock_export_best_effort()
        return result

    @api.model_create_multi
    def create(self, vals_list):
        """Export stock when a NEW quant brings stock in.

        A receipt into a location where the variant has no quant yet creates
        one with ``quantity`` set instead of writing an existing one, so the
        ``write`` hook above never sees it. Without this, variants Odoo has
        received would still show 0 in Shopify.
        """
        quants = super().create(vals_list)
        if self.env.context.get(_LUUMOS_SHOPIFY_STOCK_HOOK_DONE):
            return quants
        watched = self._luumos_shopify_stock_watched_fields()
        moved = {
            (vals.get('product_id'), vals.get('location_id'))
            for vals in vals_list
            if any(vals.get(field) for field in watched)
        }
        if not moved:
            return quants
        stocked = quants.filtered(
            lambda quant: (quant.product_id.id, quant.location_id.id) in moved)
        if not stocked:
            return quants
        # Best-effort, exactly like the write hook.
        stocked._luumos_shopify_enqueue_stock_export_best_effort()
        return quants

    def _luumos_shopify_enqueue_stock_export_best_effort(self):
        """Queue the stock export; a failure is logged, never raised.

        `cr.savepoint()` flushes pending writes BEFORE it issues SAVEPOINT. The
        quant write that called us leaves its own writes pending (and the
        stored computes that depend on them, e.g. a product's on-hand), so a
        failure in that flush happened outside the savepoint: swallowing it
        left the caller's transaction aborted. That is how a concurrent update
        on product_product during an order confirm can leave orders as
        quotations with "current transaction is aborted".

        So the caller's writes are flushed first, outside the try, and their
        errors stay the caller's. A concurrency error is re-raised so the
        caller's transaction is retried, not left dead.
        """
        self.env.flush_all()
        try:
            with self.env.cr.savepoint():
                self._luumos_shopify_enqueue_stock_export()
        except PG_CONCURRENCY_EXCEPTIONS_TO_RETRY:
            raise
        except Exception:
            _logger.exception(
                'Could not queue a Shopify stock export for quants %s', self.ids)

    @api.model
    def _luumos_shopify_stock_watched_fields(self):
        """The quant fields whose change is worth telling Shopify about.

        One place, so widening the hook is one decision rather than a hunt.

        ``reserved_quantity`` is included when it can change what we publish —
        when some active instance exports Free To Use or Forecasted —
        or when the override parameter forces it. Under plain on-hand it is
        excluded, because reserving stock does not move that number.
        """
        fields_watched = set(_LUUMOS_SHOPIFY_STOCK_WATCHED_FIELDS)
        if (self._luumos_shopify_stock_reservation_is_published()
                or self._luumos_shopify_stock_watch_reserved_forced()):
            fields_watched.add(_LUUMOS_SHOPIFY_STOCK_RESERVED_FIELD)
        return fields_watched

    @api.model
    def _luumos_shopify_stock_reservation_is_published(self):
        """Does any active shop publish a figure that a reservation moves?"""
        Instance = self.env['luumos.shopify.instance'].sudo()
        sensitive = Instance.LUUMOS_SHOPIFY_RESERVATION_SENSITIVE_STOCK_FIELDS
        return bool(Instance.search_count([
            ('state', '=', 'active'),
            ('luumos_shopify_stock_field', 'in', list(sensitive)),
        ]))

    @api.model
    def _luumos_shopify_stock_watch_reserved_forced(self):
        """The override parameter, read the way Odoo parameters have to be read.

        ``get_param`` hands back a STRING, so the literal ``'False'`` and
        ``'0'`` an operator types are truthy in Python. Spell out what counts
        as off rather than trusting ``bool()``.
        """
        forced = self.env['ir.config_parameter'].sudo().get_param(
            _LUUMOS_SHOPIFY_STOCK_WATCH_RESERVED_PARAM)
        return bool(forced) and str(forced).strip().lower() not in (
            '', '0', 'false', 'no', 'off')

    @api.model
    def _luumos_shopify_stock_write_moves_the_figure(self, vals):
        return bool(set(vals or ()) & self._luumos_shopify_stock_watched_fields())

    def _luumos_shopify_enqueue_stock_export(self, trigger_source='hook'):
        """Queue one outbound stock export per (variant, Shopify location) touched.

        Called from ``_apply_inventory``, which is the single point every manual
        adjustment funnels through: the Physical Inventory "Apply" button, the
        product form's Update Quantity (auto-apply), and a stock manager
        deleting a quant.

        An adjustment that exports NOTHING is a confusing symptom:
        every gate below used to fail silently, so "I enabled stock sync and no
        queue appeared" was indistinguishable from a broken hook. Each skip now
        records WHY, once per (instance, reason), naming the variants.
        """
        Line = self.env['luumos.shopify.stock.queue.line']
        Mapping = self.env['luumos.shopify.location.mapping'].sudo()

        # Only a variant that is actually listed on Shopify can be exported:
        # the mutation sets quantities on its inventory ITEM, and a line for a
        # variant without one dead-letters in the handler.
        candidates = self.filtered(
            lambda quant: quant.location_id and quant.product_id.luumos_shopify_inventory_item_id)
        if not candidates:
            return Line.browse()

        sync_on = bool(self.env['ir.config_parameter'].sudo()
                       .get_param('shopify_connector_by_luumos.sync_stock'))
        mappings = Mapping.search([('export_stock', '=', True)])

        lines = Line.browse()
        skips = {}   # (instance, reason) -> ordered variant display names
        seen = set()  # (variant.id, mapping.id) already handled this run
        for quant in candidates:
            variant = quant.product_id
            covering = mappings.filtered(
                lambda mapping: quant._luumos_shopify_location_matches_mapping(mapping))
            if not covering:
                self._luumos_shopify_note_stock_skip(
                    skips, variant.product_tmpl_id._luumos_shopify_resolve_export_instance(),
                    variant, 'no_mapping')
                continue
            for mapping in covering:
                if (variant.id, mapping.id) in seen:
                    # A second quant of the same variant in the same location
                    # (another lot / package / child location) is the SAME work
                    # unit — the export sends the location total, not this quant.
                    continue
                seen.add((variant.id, mapping.id))
                instance = mapping.luumos_shopify_instance_id
                reason = None
                if not sync_on:
                    reason = 'sync_off'
                elif instance.state != 'active':
                    reason = 'instance_inactive'
                elif not instance.luumos_shopify_auto_sync_inventory:
                    reason = 'auto_sync_off'
                if reason:
                    self._luumos_shopify_note_stock_skip(skips, instance, variant, reason)
                    continue
                quantity = mapping._luumos_shopify_export_quantity(variant)
                if quantity is None:
                    self._luumos_shopify_note_stock_skip(
                        skips, instance, variant, 'no_stock_location')
                    continue
                location = mapping._luumos_shopify_export_stock_location()
                line = Line._luumos_shopify_enqueue(
                    instance,
                    direction='outbound',
                    res_model='product.product',
                    res_id=variant.id,
                    external_id=mapping.luumos_shopify_location_id,
                    payload={
                        'warehouse_id': mapping.warehouse_id.id,
                        'stock_location_id': location.id,
                        'available_quantity': quantity,
                    },
                    priority=PRIORITY_CRON,
                    trigger_source=trigger_source,
                )
                if line:
                    lines |= line
        self._luumos_shopify_flush_stock_skips(skips)
        return lines

    def _luumos_shopify_note_stock_skip(self, skips, instance, variant, reason):
        """Collect one "adjusted but not exported" variant under its reason."""
        names = skips.setdefault((instance, reason), [])
        name = variant.display_name
        if name not in names:
            names.append(name)

    def _luumos_shopify_flush_stock_skips(self, skips):
        """Write ONE Shopify log entry per (instance, reason) collected above.

        A skip is a configuration matter, not a failure, so it logs at
        ``warning``: the adjustment itself succeeded, it just went nowhere.
        With no resolvable instance there is nothing to hang a luumos.shopify.log on
        (the FK is required), so that case only reaches the server log.
        """
        if not skips:
            return
        Log = self.env['luumos.shopify.log'].sudo()
        for (instance, reason), names in skips.items():
            explanation = self._LUUMOS_SHOPIFY_STOCK_SKIP_REASONS.get(reason, reason)
            summary = _('Stock adjustment not exported to Shopify (%s)') % reason
            message = _(
                '%(explanation)s\n\nAdjusted variant(s): %(variants)s'
            ) % {'explanation': explanation, 'variants': ', '.join(names)}
            _logger.info('shopify stock export skipped (%s): %s', reason, ', '.join(names))
            if instance:
                Log._luumos_shopify_log(
                    instance, summary, level='warning', direction='outbound',
                    message=message,
                )
