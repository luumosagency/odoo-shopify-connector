# -*- coding: utf-8 -*-
"""Unit tests for the pre-validation fulfillment-order location move.

No network: the instance's ``_luumos_shopify_get_client`` is patched to a fake client
whose ``execute`` dispatches on the query string (fulfillment-orders fetch vs
``fulfillmentOrderMove``) and returns canned Admin GraphQL responses. We assert:

* changing the source LOCATION on a mapped, un-validated, un-fulfilled picking
  that carries a fulfillment order enqueues a location-move line AND the handler
  moves the FO to the Shopify location the new location maps to,
* changing the OPERATION TYPE (picking_type_id) triggers the same mirror,
* a picking already fulfilled on Shopify (``luumos_shopify_fulfillment_id``) never
  enqueues a move (a created Fulfillment closes its FO — unmovable),
* a location with no ``luumos.shopify.location.mapping`` is a CLEAN skip (no line, the
  picking write itself never raises),
* the handler is idempotent — when the FO already sits at the target location it
  makes no ``fulfillmentOrderMove`` call,
* ``fulfillmentOrderMove`` userErrors dead-letter the line (never the picking),
* a PARTIAL move — Shopify could only move what the destination location stocks —
  is REPORTED on the picking and in ``luumos.shopify.log`` instead of passing silently,
  and each move is re-pointed at whichever fulfillment order now holds it,
* before the move, every line item the destination does NOT stock is activated
  there (``inventoryActivate`` seeded with the mapping's export figure) so the
  move is whole; stocked items are never touched; an activation error stops the
  move and fails the line.
"""
from odoo.tests import TransactionCase, tagged

from odoo.addons.shopify_connector_by_luumos.services.graphql_ops.fulfillment import (
    FULFILLMENT_ORDER_MOVE,
    FULFILLMENT_ORDER_STOCK_AT_LOCATION,
    FULFILLMENT_ORDERS_QUERY,
)
from odoo.addons.shopify_connector_by_luumos.services.graphql_ops.stock import INVENTORY_ACTIVATE
from .sale_link import sale_line_for

ORDER_GID = 'gid://shopify/Order/5019999999999'
FO_GID = 'gid://shopify/FulfillmentOrder/6019999999999'
FOLI_GID = 'gid://shopify/FulfillmentOrderLineItem/7019999999999'
VARIANT_GID = 'gid://shopify/ProductVariant/45019999999999'
LOCATION_GID_OLD = 'gid://shopify/Location/100'
LOCATION_GID_NEW = 'gid://shopify/Location/200'
# A PARTIAL move mints a NEW fulfillment order for the items that could move and
# leaves the rest on the original one.
FO_GID_MOVED = 'gid://shopify/FulfillmentOrder/6019999999998'
FOLI_GID_MOVED = 'gid://shopify/FulfillmentOrderLineItem/7019999999998'
FOLI_GID_STRANDED = 'gid://shopify/FulfillmentOrderLineItem/7019999999997'
VARIANT_GID_2 = 'gid://shopify/ProductVariant/45019999999998'
ITEM_GID = 'gid://shopify/InventoryItem/55019999999999'
ITEM_GID_2 = 'gid://shopify/InventoryItem/55019999999998'


class _FakeClient:
    """Records executed (query, variables) and returns canned responses."""

    def __init__(self, fo_response, move_response=None, stock_response=None,
                 activate_response=None):
        self._fo_response = fo_response
        self._move_response = move_response or {}
        # Default: the destination stocks everything, so no activation happens
        # and the tests that predate activation keep their exact call shape.
        self._stock_response = stock_response or _stock_response()
        self._activate_response = activate_response or _activate_response()
        self.calls = []

    def execute(self, query, variables=None, **kwargs):
        self.calls.append((query, variables))
        if 'fulfillmentOrderMove' in query:
            return self._move_response
        if 'inventoryActivate' in query:
            return self._activate_response
        if 'luumosShopifyFulfillmentOrderStockAtLocation' in query:
            return self._stock_response
        return self._fo_response


def _stock_response(unstocked=()):
    """Both FO line items, each with (or without) a level at the destination."""
    def node(foli, line, sku, variant, item):
        return {'id': foli, 'remainingQuantity': 1, 'totalQuantity': 1,
                'lineItem': {'id': line, 'sku': sku, 'variant': {
                    'id': variant, 'inventoryItem': {
                        'id': item, 'tracked': True,
                        'inventoryLevel': (None if sku in unstocked
                                           else {'id': 'gid://shopify/InventoryLevel/1?x'})}}}}
    return {'data': {'fulfillmentOrder': {'id': FO_GID, 'status': 'OPEN', 'lineItems': {'nodes': [
        node(FOLI_GID, 'gid://shopify/LineItem/1', 'LM-SKU-1', VARIANT_GID, ITEM_GID),
        node(FOLI_GID_STRANDED, 'gid://shopify/LineItem/2', 'LM-SKU-2', VARIANT_GID_2, ITEM_GID_2),
    ]}}}, 'extensions': {'cost': {'actualQueryCost': 3}}}


def _activate_response(user_errors=None):
    return {'data': {'inventoryActivate': {
        'inventoryLevel': None if user_errors else {'id': 'gid://shopify/InventoryLevel/9?x'},
        'userErrors': user_errors or [],
    }}, 'extensions': {'cost': {'actualQueryCost': 10}}}


def _fo_response(current_location_gid=LOCATION_GID_OLD, status='OPEN'):
    return {'data': {'order': {'id': ORDER_GID, 'name': '#9101',
        'fulfillmentOrders': {'nodes': [{
            'id': FO_GID, 'status': status, 'requestStatus': 'UNSUBMITTED',
            'assignedLocation': {'location': {'id': current_location_gid, 'name': 'Loc'}},
            'lineItems': {'nodes': [{
                'id': FOLI_GID, 'remainingQuantity': 2, 'totalQuantity': 2,
                'lineItem': {'id': 'gid://shopify/LineItem/1', 'sku': 'LM-SKU-1',
                             'variant': {'id': VARIANT_GID}}}]},
        }]}}},
        'extensions': {'cost': {'actualQueryCost': 5}}}


def _move_response(user_errors=None, moved_location_gid=LOCATION_GID_NEW):
    return {'data': {'fulfillmentOrderMove': {
        'movedFulfillmentOrder': {
            'id': FO_GID, 'status': 'OPEN',
            'assignedLocation': {'location': {'id': moved_location_gid, 'name': 'NewLoc'}}},
        'originalFulfillmentOrder': {'id': FO_GID, 'status': 'OPEN'},
        'userErrors': user_errors or [],
    }}, 'extensions': {'cost': {'actualQueryCost': 7}}}


def _move_response_partial():
    """Shopify moved ONE line item and left the other on the original FO.

    This is what an operator sees as "two fulfillments in Shopify, one in Odoo":
    the destination location does not stock the second item, so the original
    fulfillment order stays OPEN holding it.
    """
    return {'data': {'fulfillmentOrderMove': {
        'movedFulfillmentOrder': {
            'id': FO_GID_MOVED, 'status': 'OPEN',
            'assignedLocation': {'location': {'id': LOCATION_GID_NEW, 'name': 'NewLoc'}},
            'lineItems': {'nodes': [{
                'id': FOLI_GID_MOVED, 'remainingQuantity': 1, 'totalQuantity': 1,
                'lineItem': {'id': 'gid://shopify/LineItem/1', 'sku': 'LM-SKU-1',
                             'variant': {'id': VARIANT_GID}}}]}},
        'originalFulfillmentOrder': {
            'id': FO_GID, 'status': 'OPEN',
            'assignedLocation': {'location': {'id': LOCATION_GID_OLD, 'name': 'Loc'}},
            'lineItems': {'nodes': [{
                'id': FOLI_GID_STRANDED, 'remainingQuantity': 1, 'totalQuantity': 1,
                'lineItem': {'id': 'gid://shopify/LineItem/2', 'sku': 'LM-SKU-2',
                             'variant': {'id': VARIANT_GID_2}}}]}},
        'userErrors': [],
    }}, 'extensions': {'cost': {'actualQueryCost': 7}}}


@tagged('post_install', '-at_install')
class TestLuumosShopifyLocationMove(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.company = cls.env.company
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Location Move Test Shop',
            'company_id': cls.company.id,
            'luumos_shopify_shop_domain': 'location-move-test.myshopify.com',
            'luumos_shopify_currency_code': 'CHF',
            # Flows are off on a new instance (2.98.0); this suite mirrors deliveries.
            'luumos_shopify_auto_sync_fulfillments': True,
        })
        # The write-hook path resolves the instance via _luumos_shopify_resolve_instance,
        # which only returns an ACTIVE instance.
        cls.instance.state = 'active'
        cls.env['ir.config_parameter'].sudo().set_param(
            'shopify_connector_by_luumos.sync_fulfillment', '1')
        cls.Mapper = cls.env['luumos.shopify.external.id']

        # Two warehouses = two fulfilling locations. WH2 maps to the NEW Shopify
        # location; the default WH is intentionally left unmapped so a change TO
        # WH is the "unmapped location" case.
        cls.wh_default = cls.env['stock.warehouse'].search(
            [('company_id', '=', cls.company.id)], limit=1)
        cls.wh2 = cls.env['stock.warehouse'].create({
            'name': 'LM Second WH', 'code': 'LM2',
            'company_id': cls.company.id,
        })
        cls.env['luumos.shopify.location.mapping'].create({
            'luumos_shopify_instance_id': cls.instance.id,
            'luumos_shopify_location_id': LOCATION_GID_NEW,
            'luumos_shopify_location_name': 'New Location',
            'warehouse_id': cls.wh2.id,
        })

        cls.product = cls.env['product.product'].create({
            'name': 'LM Widget', 'default_code': 'LM-SKU-1', 'type': 'consu',
        })
        cls.Mapper._luumos_shopify_set(cls.instance, cls.product, 'variant', VARIANT_GID)
        cls.product2 = cls.env['product.product'].create({
            'name': 'LM Widget 2', 'default_code': 'LM-SKU-2', 'type': 'consu',
        })
        cls.Mapper._luumos_shopify_set(cls.instance, cls.product2, 'variant', VARIANT_GID_2)
        cls.partner = cls.env['res.partner'].create({'name': 'LM Customer'})

    # -- helpers -------------------------------------------------------- #

    def _make_order(self):
        order = self.env['sale.order'].create({
            'partner_id': self.partner.id,
            'luumos_shopify_instance_id': self.instance.id,
        })
        order.luumos_shopify_external_id = ORDER_GID
        self.Mapper._luumos_shopify_set(self.instance, order, 'order', ORDER_GID)
        return order

    def _make_picking(self, order, fulfilled=False):
        """A draft outgoing delivery already mapped to a Shopify fulfillment order.

        Starts at the DEFAULT warehouse's stock (unmapped); tests then write the
        source location to WH2's stock (mapped → LOCATION_GID_NEW).
        """
        picking_type = self.env.ref('stock.picking_type_out')
        picking = self.env['stock.picking'].create({
            'partner_id': self.partner.id,
            'picking_type_id': picking_type.id,
            'location_id': self.wh_default.lot_stock_id.id,
            'location_dest_id': self.env.ref('stock.stock_location_customers').id,
            'sale_id': order.id,
        })
        # Set the Shopify linkage WITHOUT touching location_id/picking_type_id so
        # the write hook does not fire during setup.
        vals = {'luumos_shopify_instance_id': self.instance.id,
                'luumos_shopify_fulfillment_order_id': FO_GID}
        if fulfilled:
            vals['luumos_shopify_fulfillment_id'] = 'gid://shopify/Fulfillment/existing'
        picking.write(vals)
        return picking

    def _add_moves(self, picking):
        """One move per product, so the FO ↔ move stamps have something to hold."""
        order = picking.sale_id
        for product in (self.product, self.product2):
            self.env['stock.move'].create({
                'product_id': product.id,
                'product_uom_qty': 1,
                'product_uom': product.uom_id.id,
                'picking_id': picking.id,
                'location_id': picking.location_id.id,
                'location_dest_id': picking.location_dest_id.id,
                # Odoo 19 links a transfer to its order through its moves.
                'sale_line_id': sale_line_for(order, product).id,
            })
        return picking.move_ids

    def _patch_client(self, client):
        self.patch(type(self.instance), '_luumos_shopify_get_client', lambda _self: client)

    def _move_lines(self, picking):
        return self.env['luumos.shopify.fulfillment.queue.line'].search([
            ('res_model', '=', 'stock.picking'),
            ('res_id', '=', picking.id),
            ('entity_type', '=', 'fulfillment'),
            ('direction', '=', 'outbound'),
            ('external_id', '=', FO_GID),
        ])

    # -- tests ---------------------------------------------------------- #

    def test_location_change_enqueues_and_moves(self):
        order = self._make_order()
        picking = self._make_picking(order)
        client = _FakeClient(_fo_response(), _move_response())
        self._patch_client(client)

        # Change the source location to the mapped WH2 stock.
        picking.write({'location_id': self.wh2.lot_stock_id.id})

        lines = self._move_lines(picking)
        self.assertEqual(len(lines), 1, 'exactly one location-move line enqueued')
        self.assertEqual(lines.direction, 'outbound')

        result = lines._process_outbound()
        self.assertIn('actual_cost', result)

        move_calls = [v for q, v in client.calls if q == FULFILLMENT_ORDER_MOVE]
        self.assertEqual(len(move_calls), 1, 'exactly one fulfillmentOrderMove')
        self.assertEqual(move_calls[0],
                         {'id': FO_GID, 'newLocationId': LOCATION_GID_NEW})
        self.assertEqual(picking.luumos_shopify_last_status, 'location_moved')

    def test_operation_type_change_triggers_move(self):
        """Changing picking_type_id (operation type) fires the same mirror."""
        order = self._make_order()
        picking = self._make_picking(order)
        client = _FakeClient(_fo_response(), _move_response())
        self._patch_client(client)

        # An operation-type change that also carries the new source location
        # (as the Odoo onchange does) — WH2's operations point at WH2 stock.
        wh2_out = self.env['stock.picking.type'].search([
            ('warehouse_id', '=', self.wh2.id), ('code', '=', 'outgoing')], limit=1)
        picking.write({'picking_type_id': wh2_out.id,
                       'location_id': self.wh2.lot_stock_id.id})

        lines = self._move_lines(picking)
        self.assertEqual(len(lines), 1, 'operation-type change enqueued a move')
        lines._process_outbound()
        self.assertIn(FULFILLMENT_ORDER_MOVE, [q for q, _v in client.calls])

    def test_fulfilled_picking_does_not_move(self):
        """A picking already fulfilled on Shopify never enqueues a move."""
        order = self._make_order()
        picking = self._make_picking(order, fulfilled=True)
        client = _FakeClient(_fo_response(), _move_response())
        self._patch_client(client)

        picking.write({'location_id': self.wh2.lot_stock_id.id})

        self.assertFalse(self._move_lines(picking),
                         'no move line for an already-fulfilled picking')

    def test_unmapped_location_is_clean_skip(self):
        """Changing to a location with no mapping enqueues nothing and never raises."""
        order = self._make_order()
        picking = self._make_picking(order)
        client = _FakeClient(_fo_response(), _move_response())
        self._patch_client(client)

        # Move BACK to the default warehouse's stock — which has no mapping.
        picking.write({'location_id': self.wh_default.lot_stock_id.id})

        self.assertFalse(self._move_lines(picking),
                         'unmapped source location → no move line (clean skip)')

    # ------------------------------------------------------------------ #
    #  A skipped mirror is visible, not silent                   #
    # ------------------------------------------------------------------ #

    def _logs(self):
        return self.env['luumos.shopify.log'].search([
            ('luumos_shopify_instance_id', '=', self.instance.id),
        ])

    def test_an_unmapped_location_says_so_on_the_delivery(self):
        """A clean skip is not a silent one.

        The skip went to the server log only, so an operator who switched the
        operation type could not tell a mirrored change from one Shopify never
        heard about.
        """
        order = self._make_order()
        picking = self._make_picking(order)
        self._patch_client(_FakeClient(_fo_response(), _move_response()))
        logs_before = self._logs()

        picking.write({'location_id': self.wh_default.lot_stock_id.id})

        self.assertFalse(self._move_lines(picking), 'still a clean skip')
        self.assertEqual(picking.luumos_shopify_last_status, 'location_move_skipped')
        self.assertIn(self.wh_default.lot_stock_id.display_name,
                      picking.luumos_shopify_last_error or '')
        self.assertIn('Mappings', picking.luumos_shopify_last_error or '',
                      'the note must say where to add the mapping')
        self.assertTrue(picking.luumos_shopify_last_status_at)
        self.assertTrue(self._logs() - logs_before,
                        'the skip is also on luumos.shopify.log')

    def test_fulfillment_auto_sync_off_says_so_on_the_delivery(self):
        """Auto-sync off is a configuration answer, not a mystery."""
        order = self._make_order()
        picking = self._make_picking(order)
        self._patch_client(_FakeClient(_fo_response(), _move_response()))
        self.instance.luumos_shopify_auto_sync_fulfillments = False

        picking.write({'location_id': self.wh2.lot_stock_id.id})

        self.assertFalse(self._move_lines(picking))
        self.assertEqual(picking.luumos_shopify_last_status, 'location_move_skipped')
        self.assertIn('"Send Fulfillments" is off', picking.luumos_shopify_last_error or '')

    def test_a_mirrored_switch_leaves_no_skip_note(self):
        """The note must not fire on the path that DOES mirror."""
        order = self._make_order()
        picking = self._make_picking(order)
        self._patch_client(_FakeClient(_fo_response(), _move_response()))

        picking.write({'location_id': self.wh2.lot_stock_id.id})

        self.assertEqual(len(self._move_lines(picking)), 1)
        self.assertNotEqual(picking.luumos_shopify_last_status, 'location_move_skipped')

    def test_handler_idempotent_when_already_at_target(self):
        """When the FO already sits at the target location, no move call is made."""
        order = self._make_order()
        picking = self._make_picking(order)
        # FO already at the NEW location.
        client = _FakeClient(_fo_response(current_location_gid=LOCATION_GID_NEW),
                             _move_response())
        self._patch_client(client)

        picking.write({'location_id': self.wh2.lot_stock_id.id})
        lines = self._move_lines(picking)
        self.assertEqual(len(lines), 1)

        lines._process_outbound()
        self.assertNotIn(FULFILLMENT_ORDER_MOVE, [q for q, _v in client.calls],
                         'no move when the FO is already at the target location')

    def test_closed_fo_is_skipped(self):
        """A CLOSED/CANCELLED fulfillment order cannot be moved — clean skip."""
        order = self._make_order()
        picking = self._make_picking(order)
        client = _FakeClient(_fo_response(status='CLOSED'), _move_response())
        self._patch_client(client)

        picking.write({'location_id': self.wh2.lot_stock_id.id})
        lines = self._move_lines(picking)
        lines._process_outbound()
        self.assertNotIn(FULFILLMENT_ORDER_MOVE, [q for q, _v in client.calls])

    def test_user_errors_raise(self):
        order = self._make_order()
        picking = self._make_picking(order)
        client = _FakeClient(
            _fo_response(),
            _move_response(user_errors=[{'field': ['id'], 'message': 'boom'}]))
        self._patch_client(client)

        picking.write({'location_id': self.wh2.lot_stock_id.id})
        lines = self._move_lines(picking)
        with self.assertRaises(Exception):
            lines._process_outbound()
        # The FO GID on the picking is untouched by a failed move.
        self.assertEqual(picking.luumos_shopify_fulfillment_order_id, FO_GID)

    # -- partial move ------------------------------------------ #

    def test_a_partial_move_reports_what_stayed_behind(self):
        """Shopify moving only part of the FO must never pass silently."""
        order = self._make_order()
        picking = self._make_picking(order)
        self._add_moves(picking)
        client = _FakeClient(_fo_response(), _move_response_partial())
        self._patch_client(client)

        picking.write({'location_id': self.wh2.lot_stock_id.id})
        self._move_lines(picking)._process_outbound()

        self.assertTrue(picking.luumos_shopify_last_error,
                        'a partial move is reported on the picking')
        self.assertIn('LM-SKU-2', picking.luumos_shopify_last_error,
                      'the error names what stayed on the original FO')
        self.assertIn(FO_GID, picking.luumos_shopify_last_error)
        log = self.env['luumos.shopify.log'].search([
            ('luumos_shopify_instance_id', '=', self.instance.id),
        ], order='id desc', limit=1)
        self.assertTrue(log, 'the partial move is written to the instance log')
        self.assertIn('LM-SKU-2', log.summary or '')

    def test_a_whole_move_reports_no_leftover(self):
        """The normal case — the whole FO moves — stays error-free."""
        order = self._make_order()
        picking = self._make_picking(order)
        self._add_moves(picking)
        client = _FakeClient(_fo_response(), _move_response())
        self._patch_client(client)

        picking.write({'location_id': self.wh2.lot_stock_id.id})
        self._move_lines(picking)._process_outbound()

        self.assertFalse(picking.luumos_shopify_last_error,
                         'a whole move leaves nothing behind to report')

    def test_a_partial_move_repoints_each_move_at_its_fulfillment_order(self):
        """After a split the stamps must name the FO that actually holds each move."""
        order = self._make_order()
        picking = self._make_picking(order)
        moves = self._add_moves(picking)
        # Pre-existing stamps from before the move: both on the original FO.
        moves.write({'luumos_shopify_fulfillment_order_id': FO_GID,
                     'luumos_shopify_fulfillment_line_id': FOLI_GID})
        client = _FakeClient(_fo_response(), _move_response_partial())
        self._patch_client(client)

        picking.write({'location_id': self.wh2.lot_stock_id.id})
        self._move_lines(picking)._process_outbound()

        moved_move = moves.filtered(lambda m: m.product_id == self.product)
        stranded_move = moves.filtered(lambda m: m.product_id == self.product2)
        self.assertEqual(moved_move.luumos_shopify_fulfillment_order_id, FO_GID_MOVED)
        self.assertEqual(moved_move.luumos_shopify_fulfillment_line_id, FOLI_GID_MOVED,
                         'the moved item points at the line item Shopify minted')
        self.assertEqual(stranded_move.luumos_shopify_fulfillment_order_id, FO_GID,
                         'the item left behind still points at the original FO')
        self.assertEqual(stranded_move.luumos_shopify_fulfillment_line_id, FOLI_GID_STRANDED)

    # -- the destination is made whole before the move ---------- #

    def _stock_at(self, product, quantity):
        """Put ``quantity`` of a storable ``product`` on hand at WH2's stock."""
        product.is_storable = True
        self.env['stock.quant']._update_available_quantity(
            product, self.wh2.lot_stock_id, quantity)

    def test_an_unstocked_item_is_activated_at_the_destination_before_the_move(self):
        """One switched delivery must become one moved fulfillment order.

        Shopify only moves what the new location stocks; a variant the stock
        export never placed there would stay behind. So the un-stocked item is
        activated at the destination first — seeded with the mapping's export
        figure — and only then is the move sent.
        """
        order = self._make_order()
        picking = self._make_picking(order)
        self._add_moves(picking)
        self._stock_at(self.product2, 5)
        client = _FakeClient(_fo_response(), _move_response(),
                             stock_response=_stock_response(unstocked=('LM-SKU-2',)))
        self._patch_client(client)

        picking.write({'location_id': self.wh2.lot_stock_id.id})
        self._move_lines(picking)._process_outbound()

        queries = [q for q, _v in client.calls]
        self.assertEqual(queries.count(INVENTORY_ACTIVATE), 1,
                         'exactly the un-stocked item is activated')
        activate = next(v for q, v in client.calls if q == INVENTORY_ACTIVATE)
        self.assertEqual(activate['inventoryItemId'], ITEM_GID_2)
        self.assertEqual(activate['locationId'], LOCATION_GID_NEW)
        self.assertEqual(activate['available'], 5,
                         "seeded with the mapping's export figure for WH2")
        self.assertTrue(activate['idempotencyKey'])
        stock_q = next(v for q, v in client.calls if q == FULFILLMENT_ORDER_STOCK_AT_LOCATION)
        self.assertEqual(stock_q, {'id': FO_GID, 'locationId': LOCATION_GID_NEW})
        self.assertLess(queries.index(INVENTORY_ACTIVATE), queries.index(FULFILLMENT_ORDER_MOVE),
                        'activation happens BEFORE the move')
        self.assertEqual(queries.count(FULFILLMENT_ORDER_MOVE), 1)
        self.assertEqual(picking.luumos_shopify_last_status, 'location_moved')
        self.assertFalse(picking.luumos_shopify_last_error)
        log = self.env['luumos.shopify.log'].search([
            ('luumos_shopify_instance_id', '=', self.instance.id)], order='id desc', limit=1)
        self.assertIn('LM-SKU-2', log.summary or '', 'the activation is on the instance log')

    def test_a_stocked_item_is_never_activated(self):
        """Passing `available` for a stocked item would overwrite its level."""
        order = self._make_order()
        picking = self._make_picking(order)
        self._add_moves(picking)
        client = _FakeClient(_fo_response(), _move_response())  # all stocked
        self._patch_client(client)

        picking.write({'location_id': self.wh2.lot_stock_id.id})
        self._move_lines(picking)._process_outbound()

        queries = [q for q, _v in client.calls]
        self.assertIn(FULFILLMENT_ORDER_STOCK_AT_LOCATION, queries,
                      'the destination IS checked')
        self.assertNotIn(INVENTORY_ACTIVATE, queries,
                         'nothing to activate when everything is stocked')
        self.assertEqual(queries.count(FULFILLMENT_ORDER_MOVE), 1)

    def test_an_unstocked_item_without_odoo_stock_is_activated_at_zero(self):
        """No quant at the new warehouse → the level is created at 0, not skipped."""
        order = self._make_order()
        picking = self._make_picking(order)
        self._add_moves(picking)
        client = _FakeClient(_fo_response(), _move_response(),
                             stock_response=_stock_response(unstocked=('LM-SKU-1', 'LM-SKU-2')))
        self._patch_client(client)

        picking.write({'location_id': self.wh2.lot_stock_id.id})
        self._move_lines(picking)._process_outbound()

        activates = [v for q, v in client.calls if q == INVENTORY_ACTIVATE]
        self.assertEqual({a['inventoryItemId'] for a in activates}, {ITEM_GID, ITEM_GID_2})
        self.assertEqual({a['available'] for a in activates}, {0})
        self.assertEqual(picking.luumos_shopify_last_status, 'location_moved')

    def test_an_activation_error_stops_the_move_and_fails_the_line(self):
        """Never move onto a destination that cannot take the whole delivery."""
        order = self._make_order()
        picking = self._make_picking(order)
        self._add_moves(picking)
        client = _FakeClient(
            _fo_response(), _move_response(),
            stock_response=_stock_response(unstocked=('LM-SKU-2',)),
            activate_response=_activate_response(
                user_errors=[{'field': ['locationId'], 'message': 'Location not found'}]))
        self._patch_client(client)

        picking.write({'location_id': self.wh2.lot_stock_id.id})
        # The drain savepoints each handler, so the error's only durable home is
        # the queue line's last_error — which is built from the exception text.
        with self.assertRaises(ValueError) as caught:
            self._move_lines(picking)._process_outbound()

        queries = [q for q, _v in client.calls]
        self.assertNotIn(FULFILLMENT_ORDER_MOVE, queries, 'no move after a failed activation')
        self.assertEqual(picking.luumos_shopify_fulfillment_order_id, FO_GID)
        self.assertIn('LM-SKU-2', str(caught.exception), 'the error names the SKU')
        self.assertIn('Location not found', str(caught.exception), "and Shopify's message")
