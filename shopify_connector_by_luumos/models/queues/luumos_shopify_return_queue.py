# -*- coding: utf-8 -*-
"""Shopify return queue — the whole return leg, both directions.

ONE queue carries the return leg end to end, the way Orders and Fulfillments
already do: Shopify → Odoo on ``direction == 'inbound'`` (this file) and
Odoo → Shopify on ``outbound`` (``luumos_shopify_return_sync_queue.py``, which extends
this same model). The mixin dispatches on ``direction``, so a second model
bought nothing but a second menu, a second cron and a second sync toggle for
two halves of one flow (18.0.2.71.0).

The INBOUND half, below: a Shopify ``Return`` → an Odoo return picking.

A Shopify ``Return`` is a customer's request to send delivered items back. This
handler maps it to an Odoo INCOMING transfer (return picking) receiving the
returned goods into the mapped return location
(``luumos.shopify.location.mapping.return_location_id``), one move per returned
fulfillment line item.

Business rules:

* Idempotency-first — resolve the ORDER via ``luumos.shopify.external.id`` ('order'), dedup
  the RETURN via ``luumos.shopify.external.id`` ('return') before creating a picking.
  Replaying a return line never spawns a second picking.
* Location — the destination is ``return_location_id`` on the instance's
  ``luumos.shopify.location.mapping``. We prefer a mapping flagged ``is_return_receipt``; else the first with a
  ``return_location_id`` set. Absent → RETRYABLE raise (config not done yet).
* Product resolution — each return line carries the original ``LineItem`` →
  ``variant`` GID / SKU / barcode. We resolve to a ``product.product`` exactly the
  way the order handler does (external.id → SKU → barcode); an unresolved variant
  RAISES retryable so the line self-heals once product sync catches up.
* The picking is left in ``assigned`` (not auto-validated) so the warehouse team
  confirms physical receipt — matching how returns are received in practice.
* Outbound-leg ids — each move keeps the ``ReturnLineItem`` GID it was built
  from, the origin ``LineItem`` GID and a (non-functional) pointer to the sale
  line that sold the goods. Shopify's ``returnProcess`` / ``returnClose``
  address a return LINE, so without these the connector could only IMPORT
  returns, never close them.
"""
import logging

from odoo import _, fields, models

from ...services.graphql_ops.returns import RETURN_HYDRATE

_logger = logging.getLogger(__name__)


class LuumosShopifyReturnQueue(models.Model):
    _name = 'luumos.shopify.return.queue'
    _inherit = 'luumos.shopify.queue.header.mixin'
    _description = 'Shopify Return Queue'

    line_ids = fields.One2many('luumos.shopify.return.queue.line', 'luumos_shopify_queue_id', string='Lines')


class LuumosShopifyReturnQueueLine(models.Model):
    _name = 'luumos.shopify.return.queue.line'
    _inherit = 'luumos.shopify.queue.line.mixin'
    _description = 'Shopify Return Queue Line'

    _luumos_shopify_entity_type = 'return'
    _luumos_shopify_header_model = 'luumos.shopify.return.queue'
    _luumos_shopify_sync_param = 'shopify_connector_by_luumos.sync_return'
    _luumos_shopify_purge_param = 'shopify_connector_by_luumos.shopify_return_queue_dlt'
    _luumos_shopify_drain_cron = 'shopify_connector_by_luumos.ir_cron_luumos_shopify_drain_return'
    # "Sync Returns" gates the import only. Returns going TO Shopify follow the
    # instance's outbound return switches, checked when the line is queued;
    # the global toggle used to hold them as well, so a return queued with the
    # import off never left.
    _luumos_shopify_toggle_gates_inbound_only = True

    luumos_shopify_queue_id = fields.Many2one(
        'luumos.shopify.return.queue', required=True, ondelete='cascade', index=True,
    )

    # ------------------------------------------------------------------ #
    #  Hydrate seam                                                       #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_hydrate_query(self):
        """Return ``(query, variables)`` for a full return-by-GID fetch."""
        self.ensure_one()
        return RETURN_HYDRATE, {'id': self.external_id}

    # ------------------------------------------------------------------ #
    #  Inbound handler                                                    #
    # ------------------------------------------------------------------ #

    def _process_inbound(self):
        """Import a Shopify return → an Odoo return picking.

        Idempotency-first: resolve the order via ``external.id`` ('order'), dedup
        the return via ``external.id`` ('return'). Creates an incoming transfer
        into the mapped return location, one move per return line.

        Returns ``res_model``/``res_id`` for the return picking alongside the
        cost, so the line ends up LINKED to it.
        """
        self.ensure_one()
        instance = self.luumos_shopify_instance_id
        Mapper = self.env['luumos.shopify.external.id'].sudo()

        body = self._luumos_shopify_hydrate()
        if not body:
            raise ValueError('Return line has neither payload body nor external_id to fetch from.')

        return_gid = (body.get('admin_graphql_api_id') or body.get('id') or self.external_id)
        if not return_gid:
            raise ValueError('Return has no external id (admin_graphql_api_id / id).')

        # --- Idempotency: already imported this return? ---
        existing = Mapper._luumos_shopify_resolve(instance, 'return', return_gid)
        if existing and existing.exists():
            # The picking is built once; the STATUS keeps moving. A
            # `returns/update` carrying REQUESTED -> CLOSED lands here and
            # nowhere else, so the mirror is refreshed before the early return
            # rather than after it.
            self._luumos_shopify_mirror_return(
                instance, body, order=existing.sale_id, picking=existing)
            _logger.info('shopify_connector_by_luumos: return %s already mapped to %s — skipping.',
                         return_gid, existing.display_name)
            return {'actual_cost': self._luumos_shopify_hydrate_cost(body),
                    'res_model': existing._name, 'res_id': existing.id}

        # --- Resolve the parent order (retryable if not yet imported). ---
        order = self._luumos_shopify_resolve_return_order(instance, body)

        # --- Build the return picking into the mapped return location. ---
        picking = self._luumos_shopify_build_return_picking(instance, order, body, return_gid)

        Mapper._luumos_shopify_set(instance, picking, 'return', return_gid)
        picking._luumos_shopify_stamp_sync()
        self._luumos_shopify_mirror_return(instance, body, order=order, picking=picking)

        _logger.info(
            'shopify_connector_by_luumos: created return picking %s (%d moves) from Shopify return %s on order %s',
            picking.name, len(picking.move_ids), return_gid, order.name,
        )
        return {'actual_cost': self._luumos_shopify_hydrate_cost(body),
                'res_model': 'stock.picking', 'res_id': picking.id}

    def _luumos_shopify_mirror_return(self, instance, body, order=False, picking=False):
        """Record what Shopify says about this return, best-effort.

        An audit row must never dead-letter a return that imported cleanly, so
        the write runs under its own savepoint — a failure here leaves the
        picking and the mapping exactly as they were.
        """
        if not order:
            return
        try:
            with self.env.cr.savepoint():
                self.env['luumos.shopify.order.return']._luumos_shopify_upsert(
                    instance, order, body, picking=picking)
        except Exception as exc:  # noqa: BLE001 - the audit trail must never break the flow.
            _logger.exception(
                'shopify_connector_by_luumos: failed to record Shopify return on order %s: %s',
                order.name, exc,
            )

    # ------------------------------------------------------------------ #
    #  Order + location resolution                                        #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_resolve_return_order(self, instance, body):
        """Resolve the sale.order a return belongs to via external.id ('order')."""
        Mapper = self.env['luumos.shopify.external.id'].sudo()
        order_block = body.get('order') or {}
        order_ref = (order_block.get('id') or order_block.get('admin_graphql_api_id')
                     or body.get('order_id'))
        if not order_ref:
            raise ValueError('Return %s carries no parent order id.' % (body.get('id')))
        # Return webhooks are REST-shaped: order_id is NUMERIC, but the map keys on
        # the Admin GID — normalise so the lookup hits.
        order_gid = self._luumos_shopify_as_gid(order_ref, 'Order')

        order = Mapper._luumos_shopify_resolve(instance, 'order', order_gid)
        if not order:
            order = self.env['sale.order'].sudo().search([
                ('luumos_shopify_instance_id', '=', instance.id),
                ('luumos_shopify_external_id', '=', order_gid),
            ], limit=1)
        if not order or not order.exists():
            raise ValueError(
                'Return %s references order %s which is not yet imported/linked — '
                'retrying so the picking self-heals once the order lands.'
                % (body.get('id'), order_gid)
            )
        return order

    def _luumos_shopify_resolve_return_location(self, instance):
        """Return the ``stock.location`` return pickings are received into.

        Precedence:
        1. A ``luumos.shopify.location.mapping`` flagged ``is_return_receipt`` with a
           ``return_location_id`` set.
        2. The first active mapping with a ``return_location_id`` set.

        Absent → RETRYABLE raise: the operator hasn't configured a return location
        yet, and the line should re-run once they do rather than dead-letter.
        """
        Mapping = self.env['luumos.shopify.location.mapping'].sudo()
        mapping = Mapping.search([
            ('luumos_shopify_instance_id', '=', instance.id),
            ('is_return_receipt', '=', True),
            ('return_location_id', '!=', False),
        ], limit=1)
        if not mapping:
            mapping = Mapping.search([
                ('luumos_shopify_instance_id', '=', instance.id),
                ('return_location_id', '!=', False),
            ], limit=1)
        if not mapping or not mapping.return_location_id:
            raise ValueError(
                'No return location configured for instance %s — set '
                'return_location_id on a luumos.shopify.location.mapping (ideally one flagged '
                'is_return_receipt). Retrying so the picking self-heals once mapped.'
                % instance.display_name
            )
        return mapping.return_location_id

    # ------------------------------------------------------------------ #
    #  Picking construction                                               #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_build_return_picking(self, instance, order, body, return_gid):
        """Create an incoming transfer receiving the returned goods.

        Source = customer location (goods coming back from the customer);
        destination = the mapped return location. One ``stock.move`` per return
        line item, product resolved via external.id → SKU → barcode.
        """
        dest_location = self._luumos_shopify_resolve_return_location(instance)
        warehouse = dest_location.warehouse_id or self._luumos_shopify_pick_warehouse(instance, order)
        picking_type = self._luumos_shopify_return_picking_type(warehouse, dest_location)
        src_location = self._luumos_shopify_customer_location(order, picking_type)

        move_cmds = []
        return_items = []
        claimed_sol_ids = set()
        for node in self._luumos_shopify_return_line_nodes(body):
            product = self._luumos_shopify_resolve_return_product(instance, node)  # raises if unresolved
            qty = float(node.get('quantity') or 0.0) or 1.0
            # The ids the OUTBOUND leg needs. Stamped here because this
            # is the only place that ever sees them: the hydrate already fetches
            # returnLineItems.nodes.id, and before this we read it to pick the
            # product and then dropped it, leaving returnProcess / returnClose
            # with nothing to address.
            origin_line_gid = self._luumos_shopify_return_origin_line_gid(node)
            sale_line = self._luumos_shopify_resolve_return_sale_line(
                order, origin_line_gid, product, claimed_sol_ids)
            if sale_line:
                claimed_sol_ids.add(sale_line.id)
            move_cmds.append((0, 0, {
                'product_id': product.id,
                'product_uom_qty': qty,
                'product_uom': product.uom_id.id,
                'location_id': src_location.id,
                'location_dest_id': dest_location.id,
                'luumos_shopify_return_line_id': node.get('id') or False,
                'luumos_shopify_line_id': origin_line_gid or False,
                'luumos_shopify_return_sale_line_id': sale_line.id if sale_line else False,
                # Odoo 19 links a transfer to its order through its moves'
                # sale lines. Never to_refund: an incoming move only feeds
                # qty_delivered (and re-opens invoicing) when it is.
                'sale_line_id': sale_line.id if sale_line else False,
                'to_refund': False,
            }))
            return_items.append({
                'product': product,
                'quantity': qty,
                'return_line_gid': node.get('id') or '',
                'return_gid': return_gid,
                'reason': node.get('returnReason') or '',
            })

        if not move_cmds:
            raise ValueError(
                'Return %s has no resolvable return line items — nothing to receive.' % return_gid
            )

        picking_vals = {
            'picking_type_id': picking_type.id,
            'location_id': src_location.id,
            'location_dest_id': dest_location.id,
            'partner_id': order.partner_shipping_id.id or order.partner_id.id,
            'origin': _('Shopify return %s (%s)') % (
                body.get('name') or return_gid, order.name),
            'sale_id': order.id,
            'company_id': (instance.company_id.id or order.company_id.id or self.env.company.id),
            'luumos_shopify_instance_id': instance.id,
            'luumos_shopify_return_id': return_gid,
            'move_ids': move_cmds,
        }
        picking = self.env['stock.picking'].sudo().create(picking_vals)
        # Reserve what's coming back so the picking is actionable; never auto-done
        # — the warehouse confirms physical receipt.
        try:
            with self.env.cr.savepoint():
                picking.action_confirm()
                picking.action_assign()
        except Exception as exc:  # pragma: no cover - defensive; keep the picking
            _logger.info('shopify_connector_by_luumos: return picking %s confirm/assign deferred: %s',
                         picking.name, exc)

        self._luumos_shopify_create_return_credit_lines(instance, order, return_items)
        return picking

    def _luumos_shopify_create_return_credit_lines(self, instance, order, return_items):
        """Mint the negative sale lines the credit note will be raised from.

        A return picking on its own is an unfinished return: the goods are back
        in stock but nothing credits the customer, and the outbound close payload
        is built by walking credit note line -> sale line -> ReturnLineItem GID,
        so without these lines there is nothing for it to walk.

        Gated per instance (``luumos_shopify_return_creates_credit_lines``) because
        another module may already mint them for that shop, and two creators would double-credit the customer. Never
        raises: the goods are received either way, and a credit line that could
        not be created is a bookkeeping gap for a human, not a reason to fail the
        receipt and retry the whole import.
        """
        if not instance.luumos_shopify_return_creates_credit_lines or not return_items:
            return self.env['sale.order.line']
        try:
            with self.env.cr.savepoint():
                lines = order.sudo()._luumos_shopify_create_return_lines(return_items)
        except Exception as exc:  # pragma: no cover - defensive; keep the picking
            _logger.warning(
                'shopify_connector_by_luumos: return credit lines on %s failed (%s) — the '
                'return picking stands, the credit lines need a human.',
                order.name, exc)
            return self.env['sale.order.line']
        if lines:
            _logger.info('shopify_connector_by_luumos: created %d return credit line(s) on %s',
                         len(lines), order.name)
        return lines

    def _luumos_shopify_return_picking_type(self, warehouse, dest_location):
        """Resolve an incoming picking type for the return.

        Prefer the warehouse's incoming type; fall back to any incoming type whose
        default destination is compatible, then the first incoming type available.
        """
        PickingType = self.env['stock.picking.type'].sudo()
        if warehouse and warehouse.in_type_id:
            return warehouse.in_type_id
        pt = PickingType.search([
            ('code', '=', 'incoming'),
            ('warehouse_id.company_id', '=', (dest_location.company_id.id or self.env.company.id)),
        ], limit=1)
        if not pt:
            pt = PickingType.search([('code', '=', 'incoming')], limit=1)
        if not pt:
            raise ValueError('No incoming picking type available to receive the return.')
        return pt

    def _luumos_shopify_pick_warehouse(self, instance, order):
        """Best-effort warehouse for the return (order's, else instance default)."""
        if order.warehouse_id:
            return order.warehouse_id
        Warehouse = self.env['stock.warehouse'].sudo()
        return Warehouse.search([
            ('company_id', '=', (instance.company_id.id or self.env.company.id)),
        ], limit=1)

    def _luumos_shopify_customer_location(self, order, picking_type):
        """Source location for a return = the customer location.

        Prefer the partner's property customer location; else the company's
        generic customer location; else the picking type's configured source.
        """
        customer_loc = order.partner_id.property_stock_customer
        if customer_loc:
            return customer_loc
        Location = self.env['stock.location'].sudo()
        generic = Location.search([('usage', '=', 'customer')], limit=1)
        if generic:
            return generic
        return picking_type.default_location_src_id

    def _luumos_shopify_resolve_return_product(self, instance, node):
        """Resolve a return line item to a product.product.

        Same precedence as the order handler: external.id ('variant') → SKU
        (default_code) → barcode. Unresolved → RETRYABLE raise (no placeholder).
        """
        Mapper = self.env['luumos.shopify.external.id'].sudo()
        Product = self.env['product.product'].sudo()

        line_item = ((node.get('fulfillmentLineItem') or {}).get('lineItem')
                     or node.get('lineItem') or {})
        variant = line_item.get('variant') or {}
        variant_gid = variant.get('id') or variant.get('admin_graphql_api_id')

        product = False
        if variant_gid:
            product = Mapper._luumos_shopify_resolve(instance, 'variant', variant_gid)
        if not product:
            sku = variant.get('sku') or line_item.get('sku')
            if sku:
                product = Product.search([('default_code', '=', sku)], limit=1)
        if not product:
            barcode = variant.get('barcode')
            if barcode:
                product = Product.search([('barcode', '=', barcode)], limit=1)

        if not product or not product.exists():
            raise ValueError(
                'Unresolved Shopify variant %s (sku=%s) on return line "%s" — product '
                'not yet imported/linked. Retrying so the line self-heals once product '
                'sync catches up.'
                % (variant_gid, variant.get('sku') or line_item.get('sku'), line_item.get('name'))
            )
        return product

    # ------------------------------------------------------------------ #
    #  Outbound-leg id resolution                                #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _luumos_shopify_return_origin_line_gid(node):
        """GID of the ORIGINAL order LineItem a return line came from.

        The hydrate nests it as ``fulfillmentLineItem.lineItem.id``; REST-shaped
        webhook payloads flatten it to ``lineItem``/``line_item``. Returns '' when
        the payload carries neither — a return line with no traceable origin line
        is still a valid receipt, it just cannot be joined back to a sale line.
        """
        line_item = ((node.get('fulfillmentLineItem') or {}).get('lineItem')
                     or node.get('lineItem') or node.get('line_item') or {})
        return line_item.get('id') or line_item.get('admin_graphql_api_id') or ''

    def _luumos_shopify_resolve_return_sale_line(self, order, origin_line_gid, product,
                                        claimed_sol_ids=()):
        """Best-effort ``sale.order.line`` the returned goods were sold on.

        Precedence: the order line stamped with the same Shopify LineItem GID,
        then the first not-yet-claimed line for the same product. ``claimed_sol_ids``
        stops two return lines of the same product from both pointing at the first
        matching sale line — Shopify splits a 2-unit line into two ReturnLineItems
        when the customer returns them under different reasons.

        NEVER raises: the id is a convenience for the outbound leg, not a
        precondition for receiving the goods. An unmatched line keeps its raw
        ``luumos_shopify_line_id`` so the line-id backfill can repair it later.
        """
        lines = order.order_line.filtered(lambda l: not l.display_type)
        if origin_line_gid:
            match = lines.filtered(lambda l: l.luumos_shopify_line_id == origin_line_gid)
            if match:
                return match[0]
        match = lines.filtered(
            lambda l: l.product_id == product and l.id not in claimed_sol_ids)
        return match[0] if match else self.env['sale.order.line']

    # ------------------------------------------------------------------ #
    #  Payload normalisation helpers                                      #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _luumos_shopify_return_line_nodes(body):
        items = body.get('returnLineItems')
        if isinstance(items, dict):
            return items.get('nodes') or []
        if isinstance(items, list):
            return items
        return body.get('return_line_items') or []

    @staticmethod
    def _luumos_shopify_hydrate_cost(data):
        cost = ((data.get('extensions') or {}).get('cost') or {}) if isinstance(data, dict) else {}
        return int(cost.get('actualQueryCost') or 0)
