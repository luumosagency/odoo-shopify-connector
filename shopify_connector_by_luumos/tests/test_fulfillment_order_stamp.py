# -*- coding: utf-8 -*-
"""The fulfillment-order GID must reach the delivery at import.

Every fulfillment-order mirror — ``fulfillmentOrderSplit`` when an operator
splits a transfer, ``fulfillmentOrderMove`` when they switch its operation type
or source location — is gated on the picking carrying
``luumos_shopify_fulfillment_order_id``. Until now nothing wrote that field before the
delivery was VALIDATED and pushed, so both mirrors matched nothing and failed
*silently*: an operator could split a delivery in Odoo and Shopify never heard
about it.

Two complementary fixes are covered here:

* the order import stamps every OPEN fulfillment order onto the delivery it
  feeds (matched by assigned Shopify location when an order has several), and
* ``stock.picking._luumos_shopify_ensure_fulfillment_order`` resolves one on demand, so
  deliveries that already exist self-heal the first time a mirror needs them.

No network: ``_luumos_shopify_get_client`` is patched to a fake dispatching on the query.
"""
from odoo.tests import TransactionCase, tagged

from odoo.addons.shopify_connector_by_luumos.services.graphql_ops.fulfillment import (
    FULFILLMENT_ORDER_MOVE,
    FULFILLMENT_ORDER_SPLIT,
)
from odoo.addons.shopify_connector_by_luumos.services.graphql_ops.order import ORDER_HYDRATE
from .sale_link import sale_line_for

ORDER_GID = 'gid://shopify/Order/5088888888888'
FO_A = 'gid://shopify/FulfillmentOrder/6088888888881'
FO_B = 'gid://shopify/FulfillmentOrder/6088888888882'
FO_REMAINING = 'gid://shopify/FulfillmentOrder/6088888888883'
FOLI_A = 'gid://shopify/FulfillmentOrderLineItem/7088888888881'
VARIANT_GID = 'gid://shopify/ProductVariant/45088888888888'
LOC_A = 'gid://shopify/Location/810'
LOC_B = 'gid://shopify/Location/820'


def _fo_node(gid, location_gid, status='OPEN', remaining=3, total=3):
    return {
        'id': gid, 'status': status, 'requestStatus': 'UNSUBMITTED',
        'assignedLocation': {'location': {'id': location_gid, 'name': 'Loc'}},
        'lineItems': {'nodes': [{
            'id': FOLI_A, 'remainingQuantity': remaining, 'totalQuantity': total,
            'lineItem': {'id': 'gid://shopify/LineItem/1', 'sku': 'FOS-SKU-1',
                         'variant': {'id': VARIANT_GID}},
        }]},
    }


class _FakeClient:
    """Answers the fulfillment-orders fetch and both mirror mutations."""

    def __init__(self, fo_nodes, split_response=None, move_response=None):
        self._fo_nodes = fo_nodes
        self._split_response = split_response or {}
        self._move_response = move_response or {}
        self.calls = []

    def execute(self, query, variables=None, **kwargs):
        self.calls.append((query, variables))
        if 'fulfillmentOrderSplit' in query:
            return self._split_response
        if 'fulfillmentOrderMove' in query:
            return self._move_response
        return {'data': {'order': {'id': ORDER_GID, 'name': '#9201',
                                   'fulfillmentOrders': {'nodes': self._fo_nodes}}},
                'extensions': {'cost': {'actualQueryCost': 5}}}


def _split_response():
    return {'data': {'fulfillmentOrderSplit': {
        'fulfillmentOrderSplits': [{
            'fulfillmentOrder': {'id': FO_A},
            'remainingFulfillmentOrder': {'id': FO_REMAINING},
        }],
        'userErrors': [],
    }}, 'extensions': {'cost': {'actualQueryCost': 9}}}


def _move_response():
    return {'data': {'fulfillmentOrderMove': {
        'movedFulfillmentOrder': {
            'id': FO_A, 'status': 'OPEN',
            'assignedLocation': {'location': {'id': LOC_B, 'name': 'B'}}},
        'originalFulfillmentOrder': {'id': FO_A, 'status': 'OPEN'},
        'userErrors': [],
    }}, 'extensions': {'cost': {'actualQueryCost': 7}}}


@tagged('post_install', '-at_install')
class TestLuumosShopifyFulfillmentOrderStamp(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.company = cls.env.company
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'FO Stamp Test Shop',
            'company_id': cls.company.id,
            'luumos_shopify_shop_domain': 'fo-stamp-test.myshopify.com',
            'luumos_shopify_currency_code': 'CHF',
            # Flows are off on a new instance (2.98.0); this suite mirrors deliveries.
            'luumos_shopify_auto_sync_fulfillments': True,
        })
        cls.instance.state = 'active'
        cls.env['ir.config_parameter'].sudo().set_param(
            'shopify_connector_by_luumos.sync_fulfillment', '1')
        cls.Mapper = cls.env['luumos.shopify.external.id']

        cls.wh_a = cls.env['stock.warehouse'].search(
            [('company_id', '=', cls.company.id)], limit=1)
        cls.wh_b = cls.env['stock.warehouse'].create({
            'name': 'FOS Second WH', 'code': 'FOS', 'company_id': cls.company.id,
        })
        for warehouse, gid in ((cls.wh_a, LOC_A), (cls.wh_b, LOC_B)):
            cls.env['luumos.shopify.location.mapping'].create({
                'luumos_shopify_instance_id': cls.instance.id,
                'luumos_shopify_location_id': gid,
                'luumos_shopify_location_name': 'Loc %s' % warehouse.code,
                'warehouse_id': warehouse.id,
            })

        cls.product = cls.env['product.product'].create({
            'name': 'FOS Widget', 'default_code': 'FOS-SKU-1', 'type': 'consu',
        })
        cls.Mapper._luumos_shopify_set(cls.instance, cls.product, 'variant', VARIANT_GID)
        cls.partner = cls.env['res.partner'].create({'name': 'FOS Customer'})

    # -- helpers -------------------------------------------------------- #

    def _make_order(self):
        order = self.env['sale.order'].create({
            'partner_id': self.partner.id,
            'luumos_shopify_instance_id': self.instance.id,
        })
        order.luumos_shopify_external_id = ORDER_GID
        self.Mapper._luumos_shopify_set(self.instance, order, 'order', ORDER_GID)
        return order

    def _make_picking(self, order, warehouse=None, qty=3):
        warehouse = warehouse or self.wh_a
        picking_type = self.env['stock.picking.type'].search(
            [('warehouse_id', '=', warehouse.id), ('code', '=', 'outgoing')], limit=1)
        picking = self.env['stock.picking'].create({
            'partner_id': self.partner.id,
            'picking_type_id': picking_type.id,
            'location_id': warehouse.lot_stock_id.id,
            'location_dest_id': self.env.ref('stock.stock_location_customers').id,
            'sale_id': order.id,
        })
        move = self.env['stock.move'].create({
            'product_id': self.product.id,
            'product_uom_qty': qty,
            'product_uom': self.product.uom_id.id,
            'picking_id': picking.id,
            'location_id': picking.location_id.id,
            'location_dest_id': picking.location_dest_id.id,
            # Odoo 19 links a transfer to its order through its moves.
            'sale_line_id': sale_line_for(order, self.product).id,
        })
        return picking, move

    def _patch_client(self, client):
        self.patch(type(self.instance), '_luumos_shopify_get_client', lambda _self: client)

    def _stamp(self, order, nodes):
        self.env['luumos.shopify.order.queue.line']._luumos_shopify_stamp_fulfillment_orders(
            self.instance, order, {'fulfillmentOrders': {'nodes': nodes}})

    # -- the import stamp ----------------------------------------------- #

    def test_import_stamps_the_fulfillment_order_on_the_delivery(self):
        order = self._make_order()
        picking, _move = self._make_picking(order)
        self.assertFalse(picking.luumos_shopify_fulfillment_order_id)

        self._stamp(order, [_fo_node(FO_A, LOC_A)])

        self.assertEqual(picking.luumos_shopify_fulfillment_order_id, FO_A)
        self.assertEqual(
            self.Mapper._luumos_shopify_resolve(self.instance, 'fulfillment_order', FO_A),
            picking)

    def test_the_import_stamps_the_delivery_sync_dates(self):
        """An UNFULFILLED order gets no Fulfillment — the FO landing is its sync.

        Without this the Shopify tab showed a delivery that plainly carried a
        fulfillment order and yet had never been synced.
        """
        order = self._make_order()
        picking, _move = self._make_picking(order)
        self.assertFalse(picking.luumos_shopify_initial_sync_date)

        self._stamp(order, [_fo_node(FO_A, LOC_A)])

        self.assertTrue(picking.luumos_shopify_initial_sync_date)
        self.assertTrue(picking.luumos_shopify_last_sync_date)

    def test_a_later_sync_never_moves_the_initial_date(self):
        order = self._make_order()
        picking, _move = self._make_picking(order)
        self._stamp(order, [_fo_node(FO_A, LOC_A)])
        first = picking.luumos_shopify_initial_sync_date

        picking.sudo()._luumos_shopify_stamp_sync()

        self.assertEqual(picking.luumos_shopify_initial_sync_date, first,
                         'initial sync is written once and never again')

    def test_resolving_a_gid_on_demand_stamps_the_sync_dates(self):
        order = self._make_order()
        picking, _move = self._make_picking(order)
        self._patch_client(_FakeClient([_fo_node(FO_A, LOC_A)]))

        picking._luumos_shopify_ensure_fulfillment_order()

        self.assertTrue(picking.luumos_shopify_initial_sync_date)
        self.assertTrue(picking.luumos_shopify_last_sync_date)

    def test_a_closed_fulfillment_order_is_never_stamped(self):
        """A CLOSED FO is already fulfilled — it can be neither split nor moved."""
        order = self._make_order()
        picking, _move = self._make_picking(order)

        self._stamp(order, [_fo_node(FO_A, LOC_A, status='CLOSED')])

        self.assertFalse(picking.luumos_shopify_fulfillment_order_id)

    def test_two_locations_are_matched_through_the_location_mapping(self):
        """A multi-location order pairs each delivery with its own location's FO."""
        order = self._make_order()
        picking_a, _ma = self._make_picking(order, warehouse=self.wh_a)
        picking_b, _mb = self._make_picking(order, warehouse=self.wh_b)

        # Deliberately offered in the reverse order: the pairing is by location,
        # not by position.
        self._stamp(order, [_fo_node(FO_B, LOC_B), _fo_node(FO_A, LOC_A)])

        self.assertEqual(picking_a.luumos_shopify_fulfillment_order_id, FO_A)
        self.assertEqual(picking_b.luumos_shopify_fulfillment_order_id, FO_B)

    def test_an_existing_gid_is_never_overwritten(self):
        """A split gave this delivery a more specific FO — the stamp must not undo it."""
        order = self._make_order()
        picking, _move = self._make_picking(order)
        picking.luumos_shopify_fulfillment_order_id = FO_REMAINING

        self._stamp(order, [_fo_node(FO_A, LOC_A)])

        self.assertEqual(picking.luumos_shopify_fulfillment_order_id, FO_REMAINING)

    def test_order_hydrate_asks_shopify_for_the_fulfillment_orders(self):
        """Without this field on the import query there is nothing to stamp."""
        self.assertIn('fulfillmentOrders', ORDER_HYDRATE)

    # -- the lazy resolver ---------------------------------------------- #

    def test_a_delivery_without_a_gid_resolves_one_on_demand(self):
        order = self._make_order()
        picking, _move = self._make_picking(order)
        client = _FakeClient([_fo_node(FO_A, LOC_A)])
        self._patch_client(client)

        self.assertEqual(picking._luumos_shopify_ensure_fulfillment_order(), FO_A)
        self.assertEqual(picking.luumos_shopify_fulfillment_order_id, FO_A)

        # Stored ⇒ the second call costs no round trip.
        calls_before = len(client.calls)
        self.assertEqual(picking._luumos_shopify_ensure_fulfillment_order(), FO_A)
        self.assertEqual(len(client.calls), calls_before)

    def test_the_resolver_never_hands_two_deliveries_the_same_gid(self):
        order = self._make_order()
        picking_a, _ma = self._make_picking(order, warehouse=self.wh_a)
        picking_b, _mb = self._make_picking(order, warehouse=self.wh_b)
        picking_a.luumos_shopify_fulfillment_order_id = FO_A
        client = _FakeClient([_fo_node(FO_A, LOC_A), _fo_node(FO_B, LOC_B)])
        self._patch_client(client)

        self.assertEqual(picking_b._luumos_shopify_ensure_fulfillment_order(), FO_B)

    # -- the two mirrors the operator actually uses ---------------------- #

    def test_splitting_a_delivery_that_was_never_stamped_still_mirrors(self):
        """Regression: the split produced no fulfillmentOrderSplit at all."""
        order = self._make_order()
        picking, move = self._make_picking(order, qty=3)
        picking.action_confirm()
        move.quantity = 1  # ship 1 of 3 ⇒ the remaining 2 go to a backorder
        move.picked = True
        client = _FakeClient([_fo_node(FO_A, LOC_A)], split_response=_split_response())
        self._patch_client(client)

        picking.action_split_transfer()

        self.assertIn(FULFILLMENT_ORDER_SPLIT, [q for q, _v in client.calls],
                      'the split was mirrored on Shopify')
        backorder = picking.backorder_ids
        self.assertTrue(backorder, 'Odoo still created the backorder')
        self.assertEqual(backorder.luumos_shopify_fulfillment_order_id, FO_REMAINING)

    def test_switching_the_operation_type_without_a_gid_still_moves(self):
        order = self._make_order()
        picking, _move = self._make_picking(order, warehouse=self.wh_a)
        client = _FakeClient([_fo_node(FO_A, LOC_A)], move_response=_move_response())
        self._patch_client(client)

        wh_b_out = self.env['stock.picking.type'].search(
            [('warehouse_id', '=', self.wh_b.id), ('code', '=', 'outgoing')], limit=1)
        picking.write({'picking_type_id': wh_b_out.id,
                       'location_id': self.wh_b.lot_stock_id.id})

        lines = self.env['luumos.shopify.fulfillment.queue.line'].search([
            ('res_model', '=', 'stock.picking'),
            ('res_id', '=', picking.id),
            ('direction', '=', 'outbound'),
            ('external_id', '=', FO_A),
        ])
        self.assertEqual(len(lines), 1, 'the location move was enqueued')

        lines._process_outbound()

        move_calls = [v for q, v in client.calls if q == FULFILLMENT_ORDER_MOVE]
        self.assertEqual(move_calls, [{'id': FO_A, 'newLocationId': LOC_B}])
