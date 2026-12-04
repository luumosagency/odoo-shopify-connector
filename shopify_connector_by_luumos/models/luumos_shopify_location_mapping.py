# -*- coding: utf-8 -*-
import logging
import math

from odoo import _, api, fields, models
from odoo.exceptions import ValidationError

_logger = logging.getLogger(__name__)


class ShopifyLocationMapping(models.Model):
    _name = 'luumos.shopify.location.mapping'
    _description = 'Shopify Location ↔ Odoo Warehouse Mapping'
    _order = 'luumos_shopify_instance_id, sequence, id'
    _rec_name = 'luumos_shopify_location_name'

    luumos_shopify_instance_id = fields.Many2one(
        'luumos.shopify.instance', string='Store', required=True, ondelete='cascade', index=True,
    )
    sequence = fields.Integer(default=10)
    active = fields.Boolean(default=True)

    luumos_shopify_location_id = fields.Char(
        required=True, index=True,
        help='Shopify Location GID (gid://shopify/Location/...).',
    )
    luumos_shopify_location_name = fields.Char(string='Shopify Location Name')

    warehouse_id = fields.Many2one(
        'stock.warehouse',
        help='Odoo warehouse that fulfills from this Shopify location. '
             'Required for export_stock and inventory-level webhook handling. '
             'Multiple Shopify locations may map to the same warehouse '
             '(e.g. retail pickup + returns desk + main fulfillment all run '
             'from the same physical Odoo warehouse).',
    )
    stock_location_id = fields.Many2one(
        'stock.location',
        help='Optional: specific stock location inside the warehouse used for this mapping. '
             'Defaults to the warehouse lot_stock_id.',
    )
    return_location_id = fields.Many2one(
        'stock.location',
        help='Where return pickings for this Shopify location should be received.',
    )

    is_return_receipt = fields.Boolean(
        string='Return Receipt Location', default=False,
        help='Marks this mapping as a designated return-receipt destination.',
    )
    export_stock = fields.Boolean(
        string='Export Stock', default=True,
        help='Push stock-on-hand changes from Odoo to Shopify for this location.',
    )
    import_inventory_levels = fields.Boolean(
        string='Import Inventory Levels', default=False,
        help='Listen to inventory_levels webhooks for this location. '
             'NOTE: inbound stock (Shopify -> Odoo) is hard-disabled in the '
             'stock queue because Odoo is the stock master, so ticking '
             'this has no effect on on-hand today; it defaults off to reflect '
             'that. See LuumosShopifyStockQueueLine._LUUMOS_SHOPIFY_INBOUND_STOCK_DISABLED.',
    )

    luumos_shopify_last_stock_export = fields.Datetime(
        string='Last Stock Export', readonly=True, copy=False,
        help='When a stock export last pushed this location. The wizard\'s '
             'Changed Since mode starts here when no date is given, so '
             'consecutive runs pick up where the previous one stopped. It sits on '
             'the mapping rather than the store because the export is per '
             'location.',
    )

    luumos_shopify_last_stock_check_at = fields.Datetime(
        string='Stock Compared At', readonly=True, copy=False)
    luumos_shopify_last_stock_check_summary = fields.Char(
        string='Stock Comparison', readonly=True, copy=False,
        help='Result of the last "Compare Stock per Location" run for this '
             'location: Odoo\'s exported figure against Shopify\'s available '
             'quantity. The rows that differ are in the CSV on the store '
             'chatter.')

    _sql_constraints = [
        ('luumos_shopify_location_uniq',
         'unique(luumos_shopify_instance_id, luumos_shopify_location_id)',
         'A mapping for this Shopify location already exists for this instance.'),
    ]

    @api.model
    def _luumos_shopify_location_within(self, location, target):
        """True when ``location`` is ``target`` or a descendant of it.

        Uses the materialised ``parent_path`` (slash-delimited) Odoo maintains on
        stock.location for fast ancestry checks — mirrors
        ``stock.quant._luumos_shopify_location_matches_mapping``.
        """
        if not location or not target:
            return False
        if location == target:
            return True
        if location.parent_path and target.parent_path:
            return location.parent_path.startswith(target.parent_path)
        return False

    def _luumos_shopify_export_stock_location(self):
        """The Odoo stock.location this mapping exports on-hand from.

        ``stock_location_id`` when the operator pinned one, else the warehouse's
        main stock location. Empty when the mapping has neither — a mapping for
        a Shopify location the merchant does not stock from (a pop-up store, a partner
        shop) legitimately has no warehouse.
        """
        self.ensure_one()
        if self.stock_location_id:
            return self.stock_location_id
        if self.warehouse_id:
            return self.warehouse_id.lot_stock_id
        return self.env['stock.location'].browse()

    def _luumos_shopify_export_quantity(self, variant):
        """On-hand for ``variant`` at this mapping's location — the number to push.

        THE single definition of "what Shopify's inventory level for this
        location should say", shared by the inventory-adjustment hook, the
        Sync Stock gear action, the Manual Operation wizard and the outbound
        handler itself, so all four can never disagree.

        It is the whole location SUBTREE, not one quant: a variant can hold
        several quants in the same location (lots, packages, owners, child
        locations like WH/Stock/A1), while Shopify's inventory level is a
        single number per location. The adjustment hook used to push the
        adjusted quant's own figure, which hid every other quant's stock from
        the storefront.

        WHICH figure is the instance's own choice:
        ``luumos_shopify_stock_field`` — Free To Use (the default), On Hand, or Forecasted. Reading it here rather than at each
        call site keeps the four callers in step.

        ``None`` when the mapping has no stock location, so callers can tell
        "nothing to say" apart from a genuine zero.
        """
        self.ensure_one()
        if not variant:
            return None
        return self._luumos_shopify_export_quantities(variant).get(variant.id)

    def _luumos_shopify_export_quantities(self, variants):
        """``_luumos_shopify_export_quantity`` for many variants at once:
        ``{variant id: quantity}``, read in one batch per chunk. Empty when the
        mapping has no stock location or the instance's figure is unknown."""
        self.ensure_one()
        location = self._luumos_shopify_export_stock_location()
        if not location or not variants:
            return {}
        figure = self.luumos_shopify_instance_id.luumos_shopify_stock_field or 'free_qty'
        if figure not in variants._fields:
            # A figure the instance names but this Odoo does not have. Never
            # publish a guess: say nothing and let the caller skip the variant.
            _logger.warning(
                'shopify_connector_by_luumos: instance %s exports "%s", which product.product '
                'does not provide — nothing published for %d variant(s).',
                self.luumos_shopify_instance_id.display_name, figure, len(variants))
            return {}
        quantities = {}
        for start in range(0, len(variants), 1000):
            chunk = variants[start:start + 1000].with_context(location=location.id)
            for variant in chunk:
                # Shopify's inventory levels are whole units, and a partial unit
                # must round DOWN — never toward zero — or a storefront offers
                # stock that cannot be picked (and `free_qty` can be negative).
                quantities[variant.id] = int(math.floor(variant[figure]))
        return quantities

    @api.model
    def _luumos_shopify_resolve_location_gid(self, instance, location):
        """Resolve a stock.location → the Shopify Location GID that fulfils from it.

        Given a picking's *source* location (``stock.picking.location_id``), find
        the active ``luumos.shopify.location.mapping`` of ``instance`` that sources from it
        and return its ``luumos_shopify_location_id`` (GID), or ``False`` when nothing maps.

        Resolution order (most specific first):
          1. A mapping whose ``stock_location_id`` is the location or an ancestor
             of it (the operator pinned an exact source location).
          2. A mapping whose ``warehouse_id`` equals the location's warehouse
             (the common case — a delivery ships from ``WH/Stock``).
          3. A mapping whose ``warehouse_id.lot_stock_id`` is an ancestor of the
             location.
        Ties are broken by ``sequence, id`` (the model's default order), so the
        operator can make one mapping win when several share a warehouse.

        NOTE (ambiguity): a warehouse may legitimately map to several Shopify
        locations (retail pickup + returns desk + main fulfilment). Steps 2/3 then
        pick the lowest-``sequence`` mapping; there is no per-operation-type signal
        to disambiguate further, so pin the intended source via
        ``stock_location_id`` (step 1) when a warehouse fans out to many
        locations.
        """
        if not instance or not location:
            return False
        mapping = self._luumos_shopify_resolve_mapping_for_location(instance, location)
        return mapping.luumos_shopify_location_id if mapping else False

    @api.model
    def _luumos_shopify_resolve_mapping_for_location(self, instance, location):
        """Return the ``luumos.shopify.location.mapping`` that fulfils from ``location``.

        The record-returning core of ``_luumos_shopify_resolve_location_gid`` (see there for
        the resolution order + ambiguity notes). Empty recordset when nothing maps.
        """
        if not instance or not location:
            return self.browse()
        mappings = self.search([
            ('luumos_shopify_instance_id', '=', instance.id),
            ('active', '=', True),
            ('luumos_shopify_location_id', '!=', False),
        ])  # default _order = luumos_shopify_instance_id, sequence, id
        # 1) Exact / ancestor stock_location_id match — the most specific signal.
        for mapping in mappings:
            if mapping.stock_location_id and self._luumos_shopify_location_within(
                    location, mapping.stock_location_id):
                return mapping
        warehouse = location.warehouse_id
        # 2) Warehouse identity (the common WH/Stock delivery).
        if warehouse:
            for mapping in mappings:
                if not mapping.stock_location_id and mapping.warehouse_id == warehouse:
                    return mapping
        # 3) Warehouse lot_stock_id ancestor fallback.
        for mapping in mappings:
            if (not mapping.stock_location_id and mapping.warehouse_id
                    and self._luumos_shopify_location_within(
                        location, mapping.warehouse_id.lot_stock_id)):
                return mapping
        return self.browse()

    @api.constrains('warehouse_id', 'stock_location_id')
    def _luumos_shopify_check_stock_location(self):
        for rec in self:
            if rec.stock_location_id and rec.warehouse_id:
                if rec.stock_location_id.warehouse_id != rec.warehouse_id:
                    raise ValidationError(
                        _('Stock location %s does not belong to warehouse %s.')
                        % (rec.stock_location_id.display_name, rec.warehouse_id.display_name)
                    )

    def _luumos_shopify_match_fulfillment_orders(self, instance, pickings, nodes):
        """Pair pickings with fulfillment orders by assigned Shopify location.

        Only reached when an order has several open FOs or several open
        deliveries (split shipments, multi-location). Each picking's SOURCE
        location resolves to a Shopify Location GID through
        ``_luumos_shopify_resolve_location_gid``; an FO assigned to that same location
        claims it. Whatever is left over is paired in order, so nothing is silently
        dropped — a wrong-but-present GID still beats no GID, and the next
        fulfillment sync re-resolves it.
        """
        remaining = list(nodes)
        pairs = []
        for picking in pickings:
            if not remaining:
                break
            wanted = self._luumos_shopify_resolve_location_gid(instance, picking.location_id)
            match = None
            if wanted:
                match = next(
                    (fo for fo in remaining
                     if (((fo.get('assignedLocation') or {}).get('location') or {})
                         .get('id')) == wanted),
                    None,
                )
            if match is None:
                match = remaining[0]
            remaining.remove(match)
            pairs.append((picking, match['id']))
        return pairs
