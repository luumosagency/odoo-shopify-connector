# -*- coding: utf-8 -*-
"""Shopify fulfillment queue — outbound CREATE + tracking.

The delivery-side counterpart of the order handler. When an Odoo outgoing
picking is validated (``done``), ``stock.picking._luumos_shopify_enqueue_fulfillment``
enqueues one *outbound* line per picking; this model's ``_process_outbound``
turns that into a Shopify ``fulfillmentCreateV2`` and writes the tracking back.

Business rules:

* Resolve target — the picking's ``sale.order`` → order GID via
  ``luumos.shopify.external.id`` ('order'). No order mapping ⇒ nothing to fulfil on
  Shopify (the picking predates the sync); we log + no-op, never raise.
* Fulfillment orders — the Admin API fulfils *fulfillment-order line items*, not
  order line items. We fetch the order's open ``FulfillmentOrder``s
  (``FULFILLMENT_ORDERS_QUERY``) and match each Odoo move to a
  ``FulfillmentOrderLineItem`` by variant GID → SKU, capping the fulfilled
  quantity at the FO line's ``remainingQuantity`` (this is what makes *partial*
  pickings correct — we only ship what this picking actually moved, up to what
  the FO still owes).
* Tracking — number from ``picking.carrier_tracking_ref``; company from the
  carrier's ``luumos_shopify_carrier_name`` (fallback to the Odoo carrier name); url from
  ``picking.carrier_tracking_url`` or the carrier's
  ``luumos_shopify_tracking_url_template`` ({tracking_number} substituted).
* notifyCustomer — from the instance's ``luumos_shopify_notify_customer`` switch.
* Idempotency — a picking that already carries a ``luumos_shopify_fulfillment_id`` is
  skipped (the enqueue hook already filters these, but the handler re-checks so
  a re-run of a stuck line never double-fulfils).
* Write-back — the fulfillment GID lands on the picking (``luumos_shopify_fulfillment_id``)
  and in ``luumos.shopify.external.id`` ('fulfillment'); the matched FO GID is stored on
  the picking (``luumos_shopify_fulfillment_order_id``) for the split path.
"""
import hashlib
import json
import logging

from psycopg2 import OperationalError

from odoo import _, fields, models

from ...services.graphql_ops.fulfillment import (
    FULFILLMENT_BY_GID,
    FULFILLMENT_CREATE,
    FULFILLMENT_ORDER_MOVE,
    FULFILLMENT_ORDER_STOCK_AT_LOCATION,
    FULFILLMENT_ORDERS_QUERY,
)
from ...services.graphql_ops.stock import INVENTORY_ACTIVATE

_logger = logging.getLogger(__name__)


class LuumosShopifyFulfillmentQueue(models.Model):
    _name = 'luumos.shopify.fulfillment.queue'
    _inherit = 'luumos.shopify.queue.header.mixin'
    _description = 'Shopify Fulfillment Queue'

    line_ids = fields.One2many('luumos.shopify.fulfillment.queue.line', 'luumos_shopify_queue_id', string='Lines')


class LuumosShopifyFulfillmentQueueLine(models.Model):
    _name = 'luumos.shopify.fulfillment.queue.line'
    _inherit = 'luumos.shopify.queue.line.mixin'
    _description = 'Shopify Fulfillment Queue Line'

    _luumos_shopify_entity_type = 'fulfillment'
    _luumos_shopify_header_model = 'luumos.shopify.fulfillment.queue'
    _luumos_shopify_sync_param = 'shopify_connector_by_luumos.sync_fulfillment'
    _luumos_shopify_purge_param = 'shopify_connector_by_luumos.shopify_fulfillment_queue_dlt'

    luumos_shopify_queue_id = fields.Many2one(
        'luumos.shopify.fulfillment.queue', required=True, ondelete='cascade', index=True,
    )

    # ------------------------------------------------------------------ #
    #  Hydrate seam                                                      #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_hydrate_query(self):
        """Return ``(query, variables)`` for a full fulfillment-by-GID fetch.

        The mixin's ``_luumos_shopify_hydrate()`` calls this whenever a
        ``fulfillments/create|update`` webhook is thin (GID only): the query
        (``services/graphql_ops/fulfillment.py:FULFILLMENT_BY_GID``) captures the
        owning ``order { id }``, the ``trackingInfo`` block and the fulfilled
        ``fulfillmentLineItems`` the inbound handler needs to reflect the
        Shopify-side fulfillment onto the matching Odoo delivery.
        """
        self.ensure_one()
        return FULFILLMENT_BY_GID, {'id': self.external_id}

    # ------------------------------------------------------------------ #
    #  Inbound handler — reconcile a Shopify-side fulfillment onto Odoo   #
    # ------------------------------------------------------------------ #

    def _process_inbound(self):
        """Reflect a Shopify-side fulfillment onto the matching Odoo delivery.

        ``fulfillments/create|update`` webhooks route here. A fulfillment can
        originate on Shopify (a 3PL, or a merchant manually fulfilling in the
        admin), in which case Odoo must catch up: mark the matching outgoing
        picking shipped (validate it) and write tracking. For a store where
        fulfillment normally originates FROM Odoo (outbound) the inbound webhook
        is the *echo* of a fulfillment Odoo itself created — that must NOT be
        re-processed.

        Flow (idempotency-first):

        1. Hydrate the fulfillment (webhook body or GID re-fetch).
        2. Resolve the fulfillment's order GID → the Odoo ``sale.order``. No order
           mapping ⇒ clean no-op (log, return ``{'actual_cost': 0}``) — the
           picking predates the sync, there is nothing to reconcile.
        3. ECHO GUARD: if the fulfillment GID already maps to a picking
           (``external.id`` 'fulfillment', or ``picking.luumos_shopify_fulfillment_id``),
           Odoo created it (outbound) OR we already reconciled it — do NOT
           re-drive a picking to done; only refresh tracking/status if changed.
        4. NEW Shopify-originated fulfillment: find the order's open outgoing
           picking, validate it (partial-safe, backorder/immediate-transfer
           wizard handled), write tracking, stamp ``luumos_shopify_fulfillment_id`` and
           record the ``external.id`` mapping.

        Returns ``{'actual_cost': <graphql cost>}`` (0 for webhook-body bodies).
        """
        self.ensure_one()
        instance = self.luumos_shopify_instance_id

        # 1) Hydrate (webhook body or GraphQL re-fetch).
        body = self._luumos_shopify_hydrate()
        if not body:
            raise ValueError(
                'Fulfillment line has neither payload body nor external_id to fetch from.')
        cost = self._luumos_shopify_cost(body)

        fulfillment_gid = self._luumos_shopify_fulfillment_gid(body)
        if not fulfillment_gid:
            raise ValueError('Fulfillment has no external id (id / admin_graphql_api_id).')

        # 2) Resolve the order mapping. No Shopify order ⇒ nothing to reconcile.
        order_gid = self._luumos_shopify_body_order_gid(body)
        order = self._luumos_shopify_resolve_order(instance, order_gid) if order_gid else False
        if not order:
            _logger.info(
                'shopify_connector_by_luumos: inbound fulfillment %s — order %s has no Odoo '
                'mapping; nothing to reconcile (no-op).',
                fulfillment_gid, order_gid or '(none)',
            )
            return {'actual_cost': cost}

        # Record what Shopify says about the shipment before deciding what to
        # do about it: a cancelled or unmatchable fulfillment is exactly the one
        # somebody will go looking for later.
        self._luumos_shopify_mirror_fulfillment_row(instance, order, body)
        # A shipping-update email may follow this fulfillment.
        self._luumos_shopify_schedule_mail_events(order)

        # 3) ECHO GUARD — this fulfillment is already reflected on a picking.
        linked = self._luumos_shopify_linked_picking(instance, fulfillment_gid, order)
        if linked:
            # Odoo created it (outbound), or we already reconciled it inbound. A
            # `fulfillments/update` is handled here too: refresh tracking/status
            # on the already-linked picking, never re-validate.
            changed = self._luumos_shopify_apply_tracking(instance, linked, body)
            self._luumos_shopify_mirror_fulfillment_row(instance, order, body, linked)
            _logger.info(
                'shopify_connector_by_luumos: inbound fulfillment %s is the echo of an '
                'existing Odoo picking %s — tracking %s (no re-validation).',
                fulfillment_gid, linked.name, 'updated' if changed else 'unchanged',
            )
            return {'actual_cost': cost}

        # A cancelled fulfillment we never mapped: reversing a delivery is out of
        # scope — log + no-op rather than drive anything to done.
        if self._luumos_shopify_fulfillment_status(body) == 'cancelled':
            _logger.info(
                'shopify_connector_by_luumos: inbound fulfillment %s is CANCELLED and not '
                'linked to any Odoo picking — no-op.', fulfillment_gid,
            )
            return {'actual_cost': cost}

        # 4) NEW Shopify-originated fulfillment → drive a picking to done.
        picking = self._luumos_shopify_pick_target_picking(order, body)
        if not picking:
            _logger.info(
                'shopify_connector_by_luumos: inbound fulfillment %s for order %s — no open '
                'outgoing picking to reflect it onto (already done/cancelled or '
                'none); no-op.', fulfillment_gid, order.name,
            )
            return {'actual_cost': cost}

        validated = self._luumos_shopify_validate_picking(instance, picking, body)
        if not validated:
            # Validation failed (logged to luumos.shopify.log) — leave the fulfillment
            # UNMAPPED so a later replay / `fulfillments/update` can retry the
            # drive-to-done rather than being short-circuited by the echo guard.
            return {'actual_cost': cost}

        # Success: stamp GID + tracking + external.id mapping.
        self._luumos_shopify_apply_tracking(instance, picking, body, fulfillment_gid=fulfillment_gid)
        self._luumos_shopify_mirror_fulfillment_row(instance, order, body, picking)
        _logger.info(
            'shopify_connector_by_luumos: reconciled Shopify fulfillment %s onto picking %s '
            '(order %s) — marked shipped + tracking written.',
            fulfillment_gid, picking.name, order.name,
        )
        return {'actual_cost': cost}

    def _luumos_shopify_mirror_fulfillment_row(self, instance, order, body, picking=False):
        """Record what Shopify says about this fulfillment, best-effort.

        An audit row must never dead-letter a fulfillment that reconciled
        cleanly, so the write runs under its own savepoint. Called
        more than once per pass on purpose: the first call catches the status,
        a later one adds the delivery once it is known, and the upsert never
        clears a link it already proved.
        """
        try:
            with self.env.cr.savepoint():
                self.env['luumos.shopify.order.fulfillment']._luumos_shopify_upsert(
                    instance, order, body, picking=picking)
        except Exception as exc:  # noqa: BLE001 - the audit trail must never break the flow.
            _logger.exception(
                'shopify_connector_by_luumos: failed to record Shopify fulfillment on '
                'order %s: %s', order.name, exc,
            )

    # ------------------------------------------------------------------ #
    #  Inbound resolution helpers                                         #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_fulfillment_gid(self, body):
        """Normalise the fulfillment GID from a GraphQL / webhook body.

        GraphQL returns ``id`` as a GID; a webhook carries ``admin_graphql_api_id``
        (GID) plus a numeric ``id``. Fall back to the line's own external_id.
        """
        gid = body.get('admin_graphql_api_id') or body.get('id')
        if isinstance(gid, str) and gid.startswith('gid://'):
            return gid
        if gid:
            return 'gid://shopify/Fulfillment/%s' % gid
        return self.external_id or False

    def _luumos_shopify_body_order_gid(self, body):
        """Resolve the owning order GID from a fulfillment body.

        GraphQL nests ``order { id }``; a webhook carries a numeric ``order_id``
        (and sometimes an ``order`` block). Build the GID from the numeric id so
        it can be matched against ``external.id`` ('order') / the denormalised
        ``sale.order.luumos_shopify_external_id`` (both GIDs).
        """
        order = body.get('order') or {}
        gid = order.get('id') or order.get('admin_graphql_api_id')
        if gid:
            return gid
        order_id = body.get('order_id')
        if order_id:
            return 'gid://shopify/Order/%s' % order_id
        return False

    def _luumos_shopify_resolve_order(self, instance, order_gid):
        """Resolve a Shopify order GID → Odoo sale.order (external.id, then denorm)."""
        if not order_gid:
            return False
        Mapper = self.env['luumos.shopify.external.id'].sudo()
        order = Mapper._luumos_shopify_resolve(instance, 'order', order_gid)
        if order and order._name == 'sale.order' and order.exists():
            return order
        order = self.env['sale.order'].sudo().search([
            ('luumos_shopify_instance_id', '=', instance.id),
            ('luumos_shopify_external_id', '=', order_gid),
        ], limit=1)
        return order or False

    def _luumos_shopify_linked_picking(self, instance, fulfillment_gid, order=False):
        """Return the picking already reflecting this fulfillment GID, or empty.

        The echo guard: ``external.id`` ('fulfillment') is authoritative; a bare
        ``picking.luumos_shopify_fulfillment_id`` (written on the outbound path before the
        mapping) is the fallback. Fulfillment GIDs are globally unique, so the
        stamp is matched instance-agnostically.

        Both are read THROUGH THE ORDER when the caller knows it. A
        delivery outlives the order it shipped — deleting an order does not
        delete its pickings, and a validated one cannot be deleted at all — so
        after a delete-and-reimport the same GID can still sit on a delivery
        that answers to nobody. Matching that one made the guard report "already
        reflected" for a fulfillment the NEW order had never seen, and its
        delivery stayed open. So: the order's own delivery wins, and a holder
        that is cancelled or orphaned is not the echo of anything.
        """
        Mapper = self.env['luumos.shopify.external.id'].sudo()
        Picking = self.env['stock.picking'].sudo()
        candidates = Picking.browse()
        resolved = Mapper._luumos_shopify_resolve(instance, 'fulfillment', fulfillment_gid)
        if resolved and resolved._name == 'stock.picking':
            candidates |= resolved
        candidates |= Picking.search([
            ('luumos_shopify_fulfillment_id', '=', fulfillment_gid),
        ])
        if order:
            own = candidates.filtered(lambda p: p.sale_id == order)
            if own:
                return own[:1]
        return candidates.filtered(
            lambda p: not Mapper._luumos_shopify_link_owner_is_dead(p, 'fulfillment'))[:1]

    def _luumos_shopify_pick_target_picking(self, order, body=None):
        """The open outgoing picking that holds the goods THIS fulfillment shipped.

        Eligible candidates are resolved by ``sale_id`` (robust to how the
        picking was created): ``outgoing``, neither ``done`` nor ``cancel``, and
        carrying no ``luumos_shopify_fulfillment_id`` — we never re-touch a delivery Odoo
        already shipped.

        Which candidate is then chosen matters. Taking the first one by id was a
        real bug: an order had been split into an L delivery and an
        M backorder, the L was validated first (so it dropped out of the
        candidates), and the returning ``fulfillments/create`` for the L was
        reflected onto the M — driving a delivery of goods that were never
        shipped to done. So match on what the fulfillment actually says:

        1. ``luumos_shopify_line_id`` — the Shopify LineItem GID we stamp on every
           imported sale order line. This is exact and is why we stamp it.
        2. variant GID / SKU, for lines that predate the stamp (orders imported before it existed).
        3. Nothing matched → **no-op**. A webhook that does nothing is always
           better than one that ships the wrong box.

        A body with no line information at all (a thin webhook we could not
        hydrate) falls back to the single candidate when there is exactly one,
        and no-ops when there are several — the ambiguity is the whole bug.
        """
        pickings = self.env['stock.picking'].sudo().search([
            ('sale_id', '=', order.id),
            ('picking_type_id.code', '=', 'outgoing'),
            ('state', 'not in', ('done', 'cancel')),
            ('luumos_shopify_fulfillment_id', '=', False),
        ], order='id asc')
        if not pickings:
            return pickings

        line_gids, variant_gids, skus = self._luumos_shopify_fulfillment_line_keys(body or {})
        if not (line_gids or variant_gids or skus):
            if len(pickings) == 1:
                return pickings
            _logger.warning(
                'shopify_connector_by_luumos: inbound fulfillment for order %s carries no '
                'line items and the order has %s open deliveries — refusing to '
                'guess which one it shipped; no-op.', order.name, len(pickings),
            )
            return pickings.browse()

        instance = self.luumos_shopify_instance_id
        best, best_score = pickings.browse(), (0, 0)
        for picking in pickings:
            score = self._luumos_shopify_picking_match_score(
                instance, picking, line_gids, variant_gids, skus)
            if score > best_score:
                best, best_score = picking, score
        if not best:
            _logger.warning(
                'shopify_connector_by_luumos: inbound fulfillment for order %s matched none '
                'of its %s open deliveries on line item / variant — the goods it '
                'shipped are not in any of them; no-op.',
                order.name, len(pickings),
            )
        return best

    def _luumos_shopify_picking_match_score(self, instance, picking, line_gids,
                                   variant_gids, skus):
        """``(exact_line_matches, variant_matches)`` for one candidate picking.

        The tuple orders naturally: any LineItem-GID match beats every
        variant/SKU match, which is what we want — the GID is the identity, the
        variant is only a fallback for lines that were never stamped.
        """
        exact = variant = 0
        for move in picking.move_ids:
            if move.state == 'cancel' or not move.product_id:
                continue
            line_gid = (move.sale_line_id.luumos_shopify_line_id
                        if 'sale_line_id' in move._fields else False)
            if line_gid and line_gid in line_gids:
                exact += 1
                continue
            move_variant = self._luumos_shopify_move_variant_gid(instance, move)
            if move_variant and move_variant in variant_gids:
                variant += 1
            elif move.product_id.default_code and move.product_id.default_code in skus:
                variant += 1
        return (exact, variant)

    @staticmethod
    def _luumos_shopify_fulfillment_line_keys(body):
        """``(line_item_gids, variant_gids, skus)`` this fulfillment shipped.

        Normalises both shapes: GraphQL nests ``fulfillmentLineItems.nodes[].
        lineItem``; a REST webhook carries a flat ``line_items`` list whose
        entries hold ``admin_graphql_api_id`` / ``id``, ``variant_id`` and
        ``sku``. Numeric ids are promoted to GIDs so they compare against what we
        stamp on the sale order line.
        """
        line_gids, variant_gids, skus = set(), set(), set()

        def _gid(value, kind):
            if not value:
                return None
            if isinstance(value, str) and value.startswith('gid://'):
                return value
            return 'gid://shopify/%s/%s' % (kind, value)

        nodes = ((body.get('fulfillmentLineItems') or {}).get('nodes')
                 if isinstance(body.get('fulfillmentLineItems'), dict) else None)
        for node in nodes or []:
            li = node.get('lineItem') or {}
            line_gids.add(_gid(li.get('id'), 'LineItem'))
            variant_gids.add(_gid((li.get('variant') or {}).get('id'), 'ProductVariant'))
            skus.add(li.get('sku'))

        for li in (body.get('line_items') or []):
            if not isinstance(li, dict):
                continue
            line_gids.add(_gid(li.get('admin_graphql_api_id') or li.get('id'), 'LineItem'))
            variant_gids.add(_gid(li.get('variant_id'), 'ProductVariant'))
            skus.add(li.get('sku'))

        return (line_gids - {None}, variant_gids - {None}, skus - {None, ''})

    def _luumos_shopify_validate_picking(self, instance, picking, body):
        """Validate the picking (mark shipped), partial-safe + failure-tolerant.

        Same steps as the payment-workflow picking step: assign, set the
        moved quantity from demand, then ``button_validate`` — processing the
        backorder / immediate-transfer wizard Odoo returns rather than leaving it
        dangling. The whole attempt runs in a SAVEPOINT so a failure rolls the
        move edits back cleanly.

        Failure policy (per the inbound brief): a genuinely transient DB
        serialization/lock error (``OperationalError``) is re-raised so the drain
        retries with backoff; any other failure is logged to ``luumos.shopify.log`` and
        swallowed (returns False) so one un-validatable delivery doesn't
        dead-letter the reconciliation line. Returns True iff the picking is
        ``done`` afterwards.
        """
        try:
            with self.env.cr.savepoint():
                picking.action_assign()
                for move in picking.move_ids:
                    if move.state in ('done', 'cancel'):
                        continue
                    if 'quantity' in move._fields and not move.quantity:
                        move.quantity = move.product_uom_qty
                    if 'picked' in move._fields:
                        move.picked = True
                result = picking.with_context(
                    skip_sms=True, luumos_shopify_skip_fulfillment_enqueue=True,
                ).button_validate()
                if isinstance(result, dict) and result.get('res_model'):
                    wizard = self.env[result['res_model']].with_context(
                        **(result.get('context') or {})
                    ).create({})
                    if hasattr(wizard, 'process'):
                        wizard.process()
        except OperationalError:
            # Transient — let the drain retry with backoff.
            raise
        except Exception as exc:  # noqa: BLE001 — never dead-letter on a stuck delivery
            _logger.exception(
                'shopify_connector_by_luumos: inbound fulfillment could not validate '
                'picking %s: %s', picking.name, exc,
            )
            self.env['luumos.shopify.log']._luumos_shopify_log(
                instance,
                summary='Inbound fulfillment: picking validation failed',
                level='error', direction='inbound', message=str(exc), job_line=self,
            )
            picking.sudo().write({
                'luumos_shopify_last_status': 'error',
                'luumos_shopify_last_status_at': fields.Datetime.now(),
                'luumos_shopify_last_error': str(exc),
            })
            return False
        return picking.state == 'done'

    def _luumos_shopify_apply_tracking(self, instance, picking, body, fulfillment_gid=None):
        """Write carrier tracking + shipped status from the fulfillment body.

        Idempotent: only writes changed tracking fields. When ``fulfillment_gid``
        is given (the new-fulfillment path) it also stamps
        ``luumos_shopify_fulfillment_id`` + the ``external.id`` ('fulfillment') mapping so
        subsequent webhooks hit the echo guard. Returns True iff anything on the
        picking actually changed.
        """
        info = self._luumos_shopify_extract_tracking(body)
        status = self._luumos_shopify_fulfillment_status(body) or 'success'
        vals = {}
        if info.get('number') and info['number'] != picking.carrier_tracking_ref:
            vals['carrier_tracking_ref'] = info['number']
        if (info.get('url') and 'carrier_tracking_url' in picking._fields
                and info['url'] != picking.carrier_tracking_url):
            vals['carrier_tracking_url'] = info['url']
        if picking.luumos_shopify_last_status != status:
            vals['luumos_shopify_last_status'] = status
        if fulfillment_gid and picking.luumos_shopify_fulfillment_id != fulfillment_gid:
            vals['luumos_shopify_fulfillment_id'] = fulfillment_gid
            vals['luumos_shopify_instance_id'] = picking.luumos_shopify_instance_id.id or instance.id

        changed = bool(vals)
        if changed:
            vals['luumos_shopify_last_status'] = status
            vals['luumos_shopify_last_status_at'] = fields.Datetime.now()
            vals['luumos_shopify_last_error'] = False
            picking.sudo().write(vals)
        if fulfillment_gid:
            self.env['luumos.shopify.external.id'].sudo()._luumos_shopify_set(
                instance, picking, 'fulfillment', fulfillment_gid)
        # We only get here once the fulfillment has been matched to this
        # picking, so even an unchanged echo is a successful reconciliation —
        # that is exactly what "last sync" means.
        picking.sudo()._luumos_shopify_stamp_sync()
        return changed

    def _luumos_shopify_extract_tracking(self, body):
        """Pull {number, url, company} from a GraphQL / webhook fulfillment body.

        GraphQL ``trackingInfo`` is a LIST of ``FulfillmentTrackingInfo``; the
        webhook shape carries scalar ``tracking_number`` / ``tracking_url`` /
        ``tracking_company`` (+ plural ``tracking_numbers`` / ``tracking_urls``).
        """
        ti = body.get('trackingInfo')
        if isinstance(ti, list):
            ti = ti[0] if ti else {}
        if isinstance(ti, dict) and ti:
            return {'number': ti.get('number'), 'url': ti.get('url'),
                    'company': ti.get('company')}
        number = body.get('tracking_number')
        if not number:
            nums = body.get('tracking_numbers') or []
            number = nums[0] if nums else None
        url = body.get('tracking_url')
        if not url:
            urls = body.get('tracking_urls') or []
            url = urls[0] if urls else None
        return {'number': number, 'url': url, 'company': body.get('tracking_company')}

    @staticmethod
    def _luumos_shopify_fulfillment_status(body):
        """Lowercased Shopify fulfillment status ('success' / 'cancelled' / …)."""
        return (body.get('status') or '').lower()

    # ------------------------------------------------------------------ #
    #  Outbound handler                                                   #
    # ------------------------------------------------------------------ #

    def _process_outbound(self):
        """Create a Shopify fulfillment (with tracking) for this line's picking.

        Resolves the picking → sale.order → order GID, fetches the order's
        fulfillment orders, builds a ``fulfillmentCreateV2`` for the moves this
        picking shipped (partial-safe), posts it and writes the fulfillment GID +
        tracking back. Returns ``{'actual_cost': <graphql cost>}``.

        A line whose payload carries ``{"op": "location_move"}`` is routed to
        ``_process_outbound_location_move`` instead — the pre-validation
        source-location / operation-type change mirror.
        """
        self.ensure_one()
        if self._luumos_shopify_payload_op() == 'location_move':
            return self._process_outbound_location_move()
        instance = self.luumos_shopify_instance_id
        Mapper = self.env['luumos.shopify.external.id'].sudo()

        picking = self._luumos_shopify_resolve_picking()
        if not picking:
            _logger.info(
                'shopify_connector_by_luumos: fulfillment line %s has no linked picking '
                '(res_model=%s res_id=%s) — nothing to fulfil.',
                self.id, self.res_model, self.res_id,
            )
            return {'actual_cost': 0}

        # Idempotency — never double-fulfil a picking that already synced.
        if picking.luumos_shopify_fulfillment_id:
            _logger.info(
                'shopify_connector_by_luumos: picking %s already fulfilled on Shopify (%s) — skipping.',
                picking.name, picking.luumos_shopify_fulfillment_id,
            )
            return {'actual_cost': 0}

        order = picking.sale_id
        order_gid = self._luumos_shopify_order_gid(instance, order)
        if not order_gid:
            # Picking predates the order sync (no external.id 'order'): there is
            # nothing on Shopify to fulfil. Log + no-op rather than raise so the
            # line completes cleanly instead of dead-lettering forever.
            _logger.info(
                'shopify_connector_by_luumos: picking %s — sale.order %s has no Shopify '
                'order mapping; skipping fulfillment.',
                picking.name, order.name if order else '(none)',
            )
            picking.sudo().write({
                'luumos_shopify_last_status': 'skipped',
                'luumos_shopify_last_status_at': fields.Datetime.now(),
                'luumos_shopify_last_error': 'No Shopify order mapping for this picking.',
            })
            return {'actual_cost': 0}

        client = instance._luumos_shopify_get_client()

        # 1) Fetch the order's open fulfillment orders + their line-item ids.
        fo_response = client.execute(FULFILLMENT_ORDERS_QUERY, {'id': order_gid})
        fo_nodes = (((fo_response.get('data') or {}).get('order') or {})
                    .get('fulfillmentOrders') or {}).get('nodes') or []
        cost = self._luumos_shopify_cost(fo_response)

        # 1b) Shopify may already have this shipment: fulfilled by another app or by
        # hand, or by us on a run whose Odoo write was lost. Adopt it instead
        # of fulfilling the order twice.
        fulfillments = self._luumos_shopify_order_fulfillments(fo_response)
        tracked = self._luumos_shopify_fulfillment_by_tracking(picking, fulfillments)
        if tracked:
            return self._luumos_shopify_adopt_fulfillment(instance, picking, tracked, cost)

        # 2) Build lineItemsByFulfillmentOrder for the moves this picking shipped.
        line_items_by_fo, matched_fo_gid = self._luumos_shopify_build_fulfillment_lines(
            instance, picking, fo_nodes)
        if not line_items_by_fo:
            # The order was fulfilled on Shopify without us. When nothing is
            # left open, exactly one fulfillment is unclaimed and this is the
            # order's only regular delivery without one, that one is this one.
            unclaimed = self._luumos_shopify_sole_unclaimed_fulfillment(
                picking, fo_nodes, fulfillments)
            if unclaimed:
                return self._luumos_shopify_adopt_fulfillment(instance, picking, unclaimed, cost)
            _logger.info(
                'shopify_connector_by_luumos: picking %s — no open fulfillment-order line '
                'items matched the shipped moves (already fulfilled on Shopify or '
                'variants unmapped); skipping.',
                picking.name,
            )
            picking.sudo().write({
                'luumos_shopify_fulfillment_order_id': matched_fo_gid or picking.luumos_shopify_fulfillment_order_id,
                'luumos_shopify_last_status': 'skipped',
                'luumos_shopify_last_status_at': fields.Datetime.now(),
                'luumos_shopify_last_error': 'No matching open fulfillment-order line items.',
            })
            return {'actual_cost': cost}

        # 3) Assemble the FulfillmentV2Input (+ tracking, notifyCustomer).
        fulfillment_input = {'lineItemsByFulfillmentOrder': line_items_by_fo}
        tracking_info = self._luumos_shopify_tracking_info(picking)
        if tracking_info:
            fulfillment_input['trackingInfo'] = tracking_info
        fulfillment_input['notifyCustomer'] = self._luumos_shopify_notify_customer(instance)

        # 4) Post it.
        create_response = client.execute(FULFILLMENT_CREATE, {'fulfillment': fulfillment_input})
        cost += self._luumos_shopify_cost(create_response)
        payload = ((create_response.get('data') or {}).get('fulfillmentCreateV2') or {})
        user_errors = payload.get('userErrors') or []
        if user_errors:
            # Surface as a (non-retryable) error so the line dead-letters with the
            # Shopify message; the client also raises on top-level `errors`, but
            # userErrors come back HTTP-200 and must be checked explicitly.
            picking.sudo().write({
                'luumos_shopify_last_error': str(user_errors),
                'luumos_shopify_last_status_at': fields.Datetime.now(),
            })
            raise ValueError(
                'Shopify fulfillmentCreateV2 userErrors for picking %s: %s'
                % (picking.name, user_errors)
            )

        fulfillment = payload.get('fulfillment') or {}
        fulfillment_gid = fulfillment.get('id')
        if not fulfillment_gid:
            raise ValueError(
                'Shopify fulfillmentCreateV2 returned no fulfillment id for picking %s.'
                % picking.name
            )

        # 5) Write-back: GID on the picking + external.id mapping + tracking status.
        picking.sudo().write({
            'luumos_shopify_instance_id': picking.luumos_shopify_instance_id.id or instance.id,
            'luumos_shopify_fulfillment_id': fulfillment_gid,
            'luumos_shopify_fulfillment_order_id': matched_fo_gid or picking.luumos_shopify_fulfillment_order_id,
            'luumos_shopify_last_status': (fulfillment.get('status') or 'success').lower(),
            'luumos_shopify_last_status_at': fields.Datetime.now(),
            'luumos_shopify_last_error': False,
        })
        Mapper._luumos_shopify_set(instance, picking, 'fulfillment', fulfillment_gid)
        if matched_fo_gid:
            Mapper._luumos_shopify_set(instance, picking, 'fulfillment_order', matched_fo_gid)
        picking._luumos_shopify_stamp_sync()
        # Shopify sends the shipping confirmation for the fulfillment we just
        # created; read it into the order chatter.
        self._luumos_shopify_schedule_mail_events(picking.sale_id)

        _logger.info(
            'shopify_connector_by_luumos: fulfilled picking %s on Shopify (fulfillment=%s, '
            '%d fulfillment-order group(s), tracking=%s)',
            picking.name, fulfillment_gid, len(line_items_by_fo),
            (tracking_info or {}).get('number') or '-',
        )
        return {'actual_cost': cost}

    # ------------------------------------------------------------------ #
    #  Outbound — move a fulfillment order to a new location     #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_payload_op(self):
        """Return this line's payload ``op`` discriminator, or ``''``.

        Fulfillment CREATE lines carry no payload; a location-move line carries
        ``{"op": "location_move"}`` so ``_process_outbound`` can route it.
        """
        self.ensure_one()
        if not self.payload:
            return ''
        try:
            data = json.loads(self.payload)
        except (ValueError, TypeError):
            return ''
        return (data or {}).get('op') or '' if isinstance(data, dict) else ''

    def _process_outbound_location_move(self):
        """Reassign the picking's OPEN fulfillment order to its new location.

        Fired by ``stock.picking._luumos_shopify_maybe_enqueue_location_move`` when a
        delivery's source location / operation type changed before validation.
        Newest-wins: we re-resolve the picking's CURRENT ``location_id`` to a
        Shopify Location GID here (not from the payload), so successive changes
        collapsed onto one queue line always move to the final location.

        Idempotency + guards (each a CLEAN no-op, never a dead-letter):
          * picking gone / not a stock.picking → no-op;
          * already fulfilled (``luumos_shopify_fulfillment_id``) or done/cancel → no-op
            (a created Fulfillment closes its FO; it cannot be moved);
          * no ``luumos_shopify_fulfillment_order_id`` → nothing to move;
          * new location unresolved by the location mapping → log + no-op;
          * order has no Shopify mapping → no-op;
          * the resolved FO is CLOSED/CANCELLED, or already at the target
            location → no-op.
        A Shopify ``userErrors`` response raises (dead-letters THIS line only,
        never the picking).
        """
        self.ensure_one()
        instance = self.luumos_shopify_instance_id
        Mapper = self.env['luumos.shopify.external.id'].sudo()

        picking = self._luumos_shopify_resolve_picking()
        if not picking:
            _logger.info(
                'shopify_connector_by_luumos: location-move line %s has no linked picking '
                '(res_model=%s res_id=%s) — nothing to move.',
                self.id, self.res_model, self.res_id,
            )
            return {'actual_cost': 0}

        # Un-shipped guard — a created Fulfillment closes its FO (unmovable).
        if picking.luumos_shopify_fulfillment_id or picking.state in ('done', 'cancel'):
            _logger.info(
                'shopify_connector_by_luumos: picking %s already fulfilled/closed (%s / %s) '
                '— fulfillment order cannot be moved; skipping.',
                picking.name, picking.luumos_shopify_fulfillment_id or '-', picking.state,
            )
            return {'actual_cost': 0}

        fo_gid = picking.luumos_shopify_fulfillment_order_id
        if not fo_gid:
            _logger.info(
                'shopify_connector_by_luumos: picking %s has no Shopify fulfillment order — '
                'nothing to move.', picking.name)
            return {'actual_cost': 0}

        # Re-resolve the CURRENT location → Shopify Location GID (newest-wins).
        # The MAPPING record is kept: it also says what the destination's stock
        # level should read when an item has to be activated there.
        mapping = self.env['luumos.shopify.location.mapping'].sudo()._luumos_shopify_resolve_mapping_for_location(
            instance, picking.location_id)
        target_gid = mapping.luumos_shopify_location_id if mapping else False
        if not target_gid:
            _logger.info(
                'shopify_connector_by_luumos: picking %s source location %s has no active '
                'luumos.shopify.location.mapping; skipping fulfillment-order move.',
                picking.name, picking.location_id.display_name)
            picking.sudo().write({
                'luumos_shopify_last_status': 'skipped',
                'luumos_shopify_last_status_at': fields.Datetime.now(),
                'luumos_shopify_last_error': 'No Shopify location mapping for the new source location.',
            })
            return {'actual_cost': 0}

        order = picking.sale_id
        order_gid = self._luumos_shopify_order_gid(instance, order)
        if not order_gid:
            _logger.info(
                'shopify_connector_by_luumos: picking %s — sale.order %s has no Shopify '
                'order mapping; skipping fulfillment-order move.',
                picking.name, order.name if order else '(none)')
            return {'actual_cost': 0}

        client = instance._luumos_shopify_get_client()

        # 1) Read the FO's current status + assigned location (idempotency).
        fo_response = client.execute(FULFILLMENT_ORDERS_QUERY, {'id': order_gid})
        fo_nodes = (((fo_response.get('data') or {}).get('order') or {})
                    .get('fulfillmentOrders') or {}).get('nodes') or []
        cost = self._luumos_shopify_cost(fo_response)
        fo_node = next((fo for fo in fo_nodes if fo.get('id') == fo_gid), None)
        if fo_node is None:
            _logger.info(
                'shopify_connector_by_luumos: picking %s — fulfillment order %s not found on '
                'order %s (already merged/closed?); skipping move.',
                picking.name, fo_gid, order_gid)
            return {'actual_cost': cost}

        status = (fo_node.get('status') or '').upper()
        if status in ('CLOSED', 'CANCELLED'):
            _logger.info(
                'shopify_connector_by_luumos: picking %s — fulfillment order %s is %s; '
                'cannot move a non-open fulfillment order. Skipping.',
                picking.name, fo_gid, status)
            return {'actual_cost': cost}

        current_gid = (((fo_node.get('assignedLocation') or {}).get('location') or {})
                       .get('id'))
        if current_gid == target_gid:
            _logger.info(
                'shopify_connector_by_luumos: picking %s — fulfillment order %s already at '
                'Shopify location %s; no move needed (idempotent skip).',
                picking.name, fo_gid, target_gid)
            return {'actual_cost': cost}

        # 2) Make the destination able to take the WHOLE fulfillment order.
        # `fulfillmentOrderMove` only moves the line items the new location
        # stocks and strands the rest on the original FO — one Odoo delivery,
        # two Shopify fulfillment orders. Activate what is missing first
        # so the move below is always whole and Shopify follows Odoo.
        cost += self._luumos_shopify_activate_unstocked_at_location(
            client, instance, picking, mapping, fo_gid)

        # 3) Move it.
        move_response = client.execute(
            FULFILLMENT_ORDER_MOVE, {'id': fo_gid, 'newLocationId': target_gid})
        cost += self._luumos_shopify_cost(move_response)
        payload = ((move_response.get('data') or {}).get('fulfillmentOrderMove') or {})
        user_errors = payload.get('userErrors') or []
        if user_errors:
            picking.sudo().write({
                'luumos_shopify_last_error': str(user_errors),
                'luumos_shopify_last_status_at': fields.Datetime.now(),
            })
            raise ValueError(
                'Shopify fulfillmentOrderMove userErrors for picking %s: %s'
                % (picking.name, user_errors))

        moved = payload.get('movedFulfillmentOrder') or {}
        original = payload.get('originalFulfillmentOrder') or {}
        moved_gid = moved.get('id') or fo_gid
        stranded = self._luumos_shopify_stranded_fo_lines(original, moved_gid, fo_gid)
        vals = {
            'luumos_shopify_instance_id': picking.luumos_shopify_instance_id.id or instance.id,
            'luumos_shopify_last_status': 'location_moved',
            'luumos_shopify_last_status_at': fields.Datetime.now(),
            'luumos_shopify_last_error': False,
        }
        # A fully-unfulfilled FO moves whole (moved == source). If Shopify handed
        # back a different FO GID — the source held items the destination cannot
        # stock, or already-fulfilled ones — repoint to the moved FO so the
        # mapping stays correct.
        if moved_gid != fo_gid:
            vals['luumos_shopify_fulfillment_order_id'] = moved_gid
        if stranded:
            # PARTIAL move: Shopify moved only what the destination location
            # stocks and left the rest on the original fulfillment order, so the
            # Shopify order now carries TWO open fulfillment orders for ONE Odoo
            # delivery — the "two fulfillments in Shopify, one in Odoo" an
            # operator sees after switching the operation type.
            #
            # We deliberately do NOT split the Odoo picking to match: the
            # operator asked for the WHOLE delivery to ship from the new
            # location, and quietly cutting it in two would hide the real cause
            # (the destination location does not stock those items). Surface it
            # instead. Validating the delivery still fulfils BOTH fulfillment
            # orders — the export groups its line items by the per-move stamp,
            # which is re-derived from both sides just below.
            vals['luumos_shopify_last_error'] = _(
                'Shopify could only move part of this delivery to the new '
                'location: %s stayed on the original fulfillment order %s '
                '(the destination location does not stock it). The Shopify '
                'order now shows two fulfillment orders for this one delivery.'
            ) % (', '.join(stranded), fo_gid)
        picking.sudo().with_context(luumos_shopify_skip_location_move=True).write(vals)
        if moved_gid != fo_gid:
            Mapper._luumos_shopify_set(instance, picking, 'fulfillment_order', moved_gid)
        picking._luumos_shopify_stamp_sync()

        # Shopify mints FRESH FulfillmentOrderLineItem ids on both sides of a
        # move, so every stamp the moves carry now names a line item that no
        # longer exists. Clear and re-derive from the payload's own nodes,
        # passing BOTH — after a partial move each move must point at whichever
        # fulfillment order actually holds it, or the export would ask the wrong
        # one to ship it.
        fresh_nodes = [node for node in (moved, original) if node.get('id')]
        if fresh_nodes:
            picking.move_ids.sudo().write({
                'luumos_shopify_fulfillment_order_id': False,
                'luumos_shopify_fulfillment_line_id': False,
            })
            picking._luumos_shopify_stamp_move_fulfillment_lines(instance, fresh_nodes)

        if stranded:
            _logger.warning(
                'shopify_connector_by_luumos: picking %s — Shopify moved only part of '
                'fulfillment order %s to location %s; %s stayed behind on %s.',
                picking.name, fo_gid, target_gid, ', '.join(stranded), fo_gid)
            try:
                with self.env.cr.savepoint():
                    self.env['luumos.shopify.log'].sudo()._luumos_shopify_log(
                        instance, picking.luumos_shopify_last_error, level='warning',
                        direction='outbound', job_line=self,
                    )
            except Exception:  # noqa: BLE001 — a log must never fail the move.
                _logger.exception('shopify_connector_by_luumos: could not write luumos.shopify.log.')

        _logger.info(
            'shopify_connector_by_luumos: moved fulfillment order %s → Shopify location %s '
            'for picking %s (order %s).',
            moved_gid, target_gid, picking.name, order.name if order else '(none)')
        return {'actual_cost': cost}

    # ------------------------------------------------------------------ #
    #  Destination stockedness                                   #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_activate_unstocked_at_location(self, client, instance, picking, mapping, fo_gid):
        """Activate every un-stocked item of ``fo_gid`` at ``mapping``'s location.

        Shopify moves only the line items the destination location stocks —
        "stocked" meaning an InventoryLevel exists there, nothing to do with
        "continue selling when out of stock". A variant the stock export never
        placed at that location (no quant at the new warehouse, so nothing was
        ever pushed) therefore stays on the original fulfillment order, and an
        operator who switched ONE delivery's operation type ends up with TWO
        fulfillment orders in Shopify.

        Reads which line items lack a level at the destination and creates it
        with ``inventoryActivate``, seeded with the mapping's own export figure
        (``_luumos_shopify_export_quantity``; ``0`` when the mapping has nothing to say)
        so the storefront shows the same number the next stock export would.
        Items already stocked there are never touched: passing ``available`` for
        one would overwrite its level. The destination is always mapping-owned
        — that is where the GID comes from — which is the same guard the stock
        queue applies before it activates anything.

        Returns the query cost. Activation ``userErrors`` raise so THIS line
        retries / dead-letters, exactly like a failed move; the move itself is
        never attempted on a destination that cannot take all of it.
        """
        self.ensure_one()
        location_gid = mapping.luumos_shopify_location_id
        response = client.execute(FULFILLMENT_ORDER_STOCK_AT_LOCATION, {
            'id': fo_gid, 'locationId': location_gid})
        cost = self._luumos_shopify_cost(response)
        fo = (response.get('data') or {}).get('fulfillmentOrder') or {}
        Mapper = self.env['luumos.shopify.external.id'].sudo()
        activated = []
        seen = set()
        for foli in ((fo.get('lineItems') or {}).get('nodes') or []):
            remaining = foli.get('remainingQuantity')
            if remaining is None:
                remaining = foli.get('totalQuantity') or 0
            if remaining <= 0:
                continue
            line_item = foli.get('lineItem') or {}
            variant = line_item.get('variant') or {}
            item = variant.get('inventoryItem') or {}
            item_gid = item.get('id')
            if not item_gid or item_gid in seen:
                continue
            seen.add(item_gid)
            if item.get('inventoryLevel'):
                continue  # stocked there already — leave its level alone
            label = line_item.get('sku') or line_item.get('id') or foli.get('id')
            product = Mapper._luumos_shopify_resolve(instance, 'variant', variant.get('id'))
            quantity = mapping._luumos_shopify_export_quantity(product) if product else None
            if quantity is None:
                quantity = 0
            result = client.execute(INVENTORY_ACTIVATE, {
                'inventoryItemId': item_gid,
                'locationId': location_gid,
                'available': quantity,
                'idempotencyKey': self._luumos_shopify_activate_idempotency_key(
                    instance, item_gid, location_gid, quantity),
            })
            cost += self._luumos_shopify_cost(result)
            data = (result.get('data') or {}).get('inventoryActivate') or {}
            user_errors = data.get('userErrors') or []
            if user_errors or not (data.get('inventoryLevel') or {}).get('id'):
                # The drain runs this handler in a savepoint, so nothing written
                # to the picking here would survive the raise: the message goes
                # on the queue line (last_error + chatter) via the exception.
                raise ValueError(
                    'Could not activate %s (%s) at the new Shopify location %s before '
                    'moving delivery %s — Shopify said: %s'
                    % (label, item_gid, mapping.luumos_shopify_location_name or location_gid,
                       picking.name, user_errors or 'no inventory level returned'))
            activated.append('%s (available %d)' % (label, quantity))
        if activated:
            summary = _(
                'Activated %(items)s at Shopify location %(location)s so the whole '
                'delivery %(picking)s could move there.'
            ) % {'items': ', '.join(activated),
                 'location': mapping.luumos_shopify_location_name or location_gid,
                 'picking': picking.name}
            _logger.info('shopify_connector_by_luumos: %s', summary)
            try:
                with self.env.cr.savepoint():
                    self.env['luumos.shopify.log'].sudo()._luumos_shopify_log(
                        instance, summary, level='info',
                        direction='outbound', job_line=self,
                    )
            except Exception:  # noqa: BLE001 — a log must never fail the move.
                _logger.exception('shopify_connector_by_luumos: could not write luumos.shopify.log.')
        return cost

    def _luumos_shopify_activate_idempotency_key(self, instance, inventory_item_id, location_gid, quantity):
        """Stable ``@idempotent`` key for one activation by THIS queue line.

        Same shape as the stock queue's: instance + item + location + figure +
        line id, so a retry of the same line is collapsed server-side while a
        later move of another delivery gets its own key.
        """
        self.ensure_one()
        components = '|'.join(str(x or '') for x in [
            instance.id, inventory_item_id, location_gid,
            'activate:%d' % quantity, 'fo-move', self.id,
        ])
        return hashlib.sha256(components.encode('utf-8')).hexdigest()

    # ------------------------------------------------------------------ #
    #  Picking / order resolution                                         #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_resolve_picking(self):
        """Return the stock.picking this line targets, or an empty recordset."""
        self.ensure_one()
        if self.res_model != 'stock.picking' or not self.res_id:
            return self.env['stock.picking'].browse()
        picking = self.env['stock.picking'].browse(self.res_id)
        return picking if picking.exists() else self.env['stock.picking'].browse()

    def _luumos_shopify_order_gid(self, instance, order):
        """Resolve the Shopify order GID for a sale.order.

        external.id ('order') first (authoritative), then the denormalised
        ``sale.order.luumos_shopify_external_id`` written by the order handler.
        """
        if not order:
            return False
        Mapper = self.env['luumos.shopify.external.id'].sudo()
        rec = Mapper.search([
            ('luumos_shopify_instance_id', '=', instance.id),
            ('res_model', '=', 'sale.order'),
            ('res_id', '=', order.id),
            ('external_type', '=', 'order'),
        ], limit=1)
        if rec:
            return rec.external_id
        return order.luumos_shopify_external_id or False

    # ------------------------------------------------------------------ #
    #  Fulfillment-order line matching (partial-safe)                     #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _luumos_shopify_stranded_fo_lines(original, moved_gid, fo_gid):
        """Labels of the line items a PARTIAL ``fulfillmentOrderMove`` left behind.

        Empty when the whole fulfillment order moved — which is the normal case
        and the only one the un-shipped guard expects. A non-empty result means
        the destination location could not take everything, so the original
        fulfillment order is still open on Shopify holding the remainder.
        """
        if moved_gid == fo_gid:
            return []
        if (original.get('status') or '').upper() in ('CLOSED', 'CANCELLED'):
            return []
        labels = []
        for foli in ((original.get('lineItems') or {}).get('nodes') or []):
            remaining = foli.get('remainingQuantity')
            if remaining is None:
                remaining = foli.get('totalQuantity') or 0
            if remaining <= 0:
                continue
            line_item = foli.get('lineItem') or {}
            labels.append(line_item.get('sku') or line_item.get('id') or foli.get('id'))
        return [label for label in labels if label]

    # ------------------------------------------------------------------ #
    #  Outbound — adopt a fulfillment Shopify already has        #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _luumos_shopify_order_fulfillments(fo_response):
        """The order's live fulfillments from the fulfillment-orders fetch."""
        order = ((fo_response or {}).get('data') or {}).get('order') or {}
        return [f for f in (order.get('fulfillments') or [])
                if f.get('id') and (f.get('status') or '').upper()
                not in ('CANCELLED', 'ERROR', 'FAILURE')]

    @staticmethod
    def _luumos_shopify_norm_tracking(number):
        return ''.join((number or '').split()).upper()

    def _luumos_shopify_fulfillment_holder(self, picking, gid):
        """The other delivery that already carries fulfillment ``gid``, if any."""
        return self.env['stock.picking'].sudo().search([
            ('luumos_shopify_fulfillment_id', '=', gid), ('id', '!=', picking.id)], limit=1)

    def _luumos_shopify_fulfillment_by_tracking(self, picking, fulfillments):
        """The fulfillment whose tracking number is this delivery's, or ``{}``."""
        tracking = self._luumos_shopify_norm_tracking(picking.carrier_tracking_ref)
        if not tracking:
            return {}
        for fulfillment in fulfillments:
            numbers = {self._luumos_shopify_norm_tracking(t.get('number'))
                       for t in (fulfillment.get('trackingInfo') or [])}
            if tracking in numbers:
                return fulfillment
        return {}

    def _luumos_shopify_sole_unclaimed_fulfillment(self, picking, fo_nodes, fulfillments):
        """The order's one fulfillment no delivery carries, when the order is
        fully fulfilled on Shopify and this is its only regular shipped delivery
        without one; else ``{}``. Replacements and exchanges never guess."""
        if picking.luumos_shopify_delivery_kind not in (False, 'standard'):
            return {}
        for fo in fo_nodes:
            if (fo.get('status') or '').upper() in ('CLOSED', 'CANCELLED'):
                continue
            if any((li.get('remainingQuantity') or 0) > 0
                   for li in ((fo.get('lineItems') or {}).get('nodes') or [])):
                return {}
        claimed = set(self.env['stock.picking'].sudo().search([
            ('luumos_shopify_fulfillment_id', 'in', [f['id'] for f in fulfillments]),
        ]).mapped('luumos_shopify_fulfillment_id'))
        unclaimed = [f for f in fulfillments if f['id'] not in claimed]
        if len(unclaimed) != 1:
            return {}
        others = picking.sale_id.picking_ids.filtered(
            lambda p: p != picking and p.picking_type_code == 'outgoing'
            and p.state == 'done' and not p.luumos_shopify_fulfillment_id)
        return {} if others else unclaimed[0]

    def _luumos_shopify_adopt_fulfillment(self, instance, picking, fulfillment, cost):
        """Link ``picking`` to a fulfillment Shopify already has — no write to
        Shopify. A fulfillment another delivery already carries is left alone
        and the line skipped: the shipment exists, it is only linked elsewhere."""
        gid = fulfillment['id']
        holder = self._luumos_shopify_fulfillment_holder(picking, gid)
        now = fields.Datetime.now()
        if holder:
            picking.sudo().write({
                'luumos_shopify_last_status': 'skipped',
                'luumos_shopify_last_status_at': now,
                'luumos_shopify_last_error': _(
                    'Shopify already has this shipment (fulfillment %(gid)s), but it '
                    'is linked to %(holder)s. Nothing was sent to Shopify.',
                    gid=gid, holder=holder.name),
            })
            _logger.info(
                'shopify_connector_by_luumos: picking %s — its shipment %s is already on '
                'Shopify, linked to %s; skipping.', picking.name, gid, holder.name)
            return {'actual_cost': cost}
        picking.sudo().write({
            'luumos_shopify_instance_id': picking.luumos_shopify_instance_id.id or instance.id,
            'luumos_shopify_fulfillment_id': gid,
            'luumos_shopify_last_status': 'adopted',
            'luumos_shopify_last_status_at': now,
            'luumos_shopify_last_error': False,
        })
        self.env['luumos.shopify.external.id'].sudo()._luumos_shopify_set(instance, picking, 'fulfillment', gid)
        picking._luumos_shopify_stamp_sync()
        _logger.info(
            'shopify_connector_by_luumos: picking %s linked to existing Shopify fulfillment %s '
            '(nothing sent to Shopify).', picking.name, gid)
        return {'actual_cost': cost}

    def _luumos_shopify_build_fulfillment_lines(self, instance, picking, fo_nodes):
        """Match Odoo moves to open FulfillmentOrderLineItems.

        Returns ``(line_items_by_fulfillment_order, first_matched_fo_gid)``:
        a list of ``{fulfillmentOrderId, fulfillmentOrderLineItems:[{id, quantity}]}``
        entries and the GID of the first fulfillment order we touched (stored on
        the picking for the split path).

        Partial-picking safety: we only ship the quantity this picking actually
        moved, capped at the FO line's ``remainingQuantity``. A move whose variant
        isn't found among the open FO lines is skipped (already fulfilled, or the
        variant isn't mapped yet) — never fabricated.

        Each match is stamped onto the move (``luumos_shopify_fulfillment_line_id``), so
        the mapping is derived once rather than re-guessed by every consumer.
        """
        # Build per-FO lookup: variant GID / SKU → {id, remaining}.
        # Track remaining-per-FO-line locally so multiple moves to the same
        # FO line (rare) don't over-request.
        remaining_by_foli = {}
        fo_lines = []  # (fo_gid, foli_id, variant_gid, sku)
        for fo in fo_nodes:
            status = (fo.get('status') or '').upper()
            # OPEN / IN_PROGRESS fulfillment orders are fulfillable; CLOSED /
            # CANCELLED / INCOMPLETE are not.
            if status in ('CLOSED', 'CANCELLED'):
                continue
            fo_gid = fo.get('id')
            for foli in ((fo.get('lineItems') or {}).get('nodes') or []):
                foli_id = foli.get('id')
                remaining = foli.get('remainingQuantity')
                if remaining is None:
                    remaining = foli.get('totalQuantity') or 0
                if not foli_id or remaining <= 0:
                    continue
                li = foli.get('lineItem') or {}
                variant_gid = (li.get('variant') or {}).get('id')
                sku = li.get('sku')
                remaining_by_foli[foli_id] = remaining
                fo_lines.append((fo_gid, foli_id, variant_gid, sku))

        by_fo = {}
        first_fo_gid = False
        for move in self._luumos_shopify_shipped_moves(picking):
            qty = int(move.quantity or move.product_qty or 0)
            if qty <= 0:
                continue
            move_sku = move.product_id.default_code
            # The line item this move is stamped with wins; a move that
            # predates the stamp falls back to matching by variant GID → SKU —
            # and gets stamped here, so the next consumer reads a fact.
            stamped = move.luumos_shopify_fulfillment_line_id
            if (stamped and move.luumos_shopify_fulfillment_order_id
                    and remaining_by_foli.get(stamped, 0) > 0):
                matched = (move.luumos_shopify_fulfillment_order_id, stamped)
            else:
                matched = self._luumos_shopify_pick_fo_line(
                    fo_lines, remaining_by_foli,
                    self._luumos_shopify_move_variant_gid(instance, move), move_sku)
            if not matched:
                _logger.info(
                    'shopify_connector_by_luumos: picking %s move %s (sku=%s) — no open '
                    'fulfillment-order line matched; skipping this move.',
                    picking.name, move.product_id.display_name, move_sku,
                )
                continue
            fo_gid, foli_id = matched
            if stamped != foli_id:
                move.sudo().write({
                    'luumos_shopify_fulfillment_order_id': fo_gid,
                    'luumos_shopify_fulfillment_line_id': foli_id,
                })
            ship_qty = min(qty, remaining_by_foli.get(foli_id, qty))
            if ship_qty <= 0:
                continue
            remaining_by_foli[foli_id] -= ship_qty
            first_fo_gid = first_fo_gid or fo_gid
            group = by_fo.setdefault(fo_gid, [])
            group.append({'id': foli_id, 'quantity': ship_qty})

        line_items_by_fo = [
            {'fulfillmentOrderId': fo_gid, 'fulfillmentOrderLineItems': items}
            for fo_gid, items in by_fo.items()
        ]
        return line_items_by_fo, first_fo_gid

    @staticmethod
    def _luumos_shopify_pick_fo_line(fo_lines, remaining_by_foli, variant_gid, sku):
        """Pick the first open FO line matching by variant GID, then SKU."""
        if variant_gid:
            for fo_gid, foli_id, v_gid, _sku in fo_lines:
                if v_gid and v_gid == variant_gid and remaining_by_foli.get(foli_id, 0) > 0:
                    return fo_gid, foli_id
        if sku:
            for fo_gid, foli_id, _v_gid, fo_sku in fo_lines:
                if fo_sku and fo_sku == sku and remaining_by_foli.get(foli_id, 0) > 0:
                    return fo_gid, foli_id
        return False

    def _luumos_shopify_shipped_moves(self, picking):
        """Return the done stock.moves that actually shipped a product.

        Skips zero-qty and non-product (service) moves — a partial picking only
        moves a subset, and we must fulfil exactly that subset.
        """
        return picking.move_ids.filtered(
            lambda m: m.state == 'done'
            and m.product_id
            and (m.quantity or m.product_qty)
        )

    def _luumos_shopify_move_variant_gid(self, instance, move):
        """Resolve the Shopify variant GID for a move's product, or False."""
        Mapper = self.env['luumos.shopify.external.id'].sudo()
        product = move.product_id
        rec = Mapper.search([
            ('luumos_shopify_instance_id', '=', instance.id),
            ('res_model', '=', 'product.product'),
            ('res_id', '=', product.id),
            ('external_type', '=', 'variant'),
        ], limit=1)
        if rec:
            return rec.external_id
        return product.luumos_shopify_external_id or False

    # ------------------------------------------------------------------ #
    #  Tracking + notify                                                  #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_tracking_info(self, picking):
        """Build the FulfillmentTrackingInput dict from the picking's carrier.

        Company from the carrier (luumos_shopify override → Odoo name), number from
        ``carrier_tracking_ref``, url from ``carrier_tracking_url`` or the
        carrier's ``luumos_shopify_tracking_url_template``. Returns ``{}`` when the picking
        carries no tracking at all (Shopify accepts a tracking-less fulfillment).
        """
        carrier = picking.carrier_id
        number = picking.carrier_tracking_ref or ''
        company = ''
        url = picking.carrier_tracking_url or ''
        if carrier:
            company = carrier.luumos_shopify_carrier_name or carrier.name or ''
            if not url and carrier.luumos_shopify_tracking_url_template and number:
                url = carrier.luumos_shopify_tracking_url_template.replace('{tracking_number}', number)

        info = {}
        if number:
            info['number'] = number
        if url:
            info['url'] = url
        if company:
            info['company'] = company
        return info

    def _luumos_shopify_notify_customer(self, instance):
        """Whether Shopify should email the customer about the shipment.

        Reads the instance switch "Email the Customer About Shipments".
        """
        return bool(instance.luumos_shopify_notify_customer)

    # ------------------------------------------------------------------ #
    #  Small helpers                                                      #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _luumos_shopify_cost(response):
        """Best-effort GraphQL actualQueryCost from a response dict."""
        cost = (((response or {}).get('extensions') or {}).get('cost') or {})
        return int(cost.get('actualQueryCost') or 0)
