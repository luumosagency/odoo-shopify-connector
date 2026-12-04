# -*- coding: utf-8 -*-
"""Each move must name its own Shopify fulfillment-order line item.

Holding the fulfillment order at PICKING level only meant every consumer that
needs a per-move ``FulfillmentOrderLineItem`` id — the ``fulfillmentOrderSplit``
mirror, the fulfillment export — re-fetched the order's fulfillment orders and
re-guessed the mapping by variant GID → SKU on *every* call, and skipped whatever
it could not match without saying so. A skipped move under-splits the transfer:
Odoo moves units to the backorder while Shopify keeps them on the original
fulfillment order, and nothing in the log admits it.

The pair therefore lives on the move, and the split *refuses* to run without
it. These tests cover that: derive the mapping once, store it, prefer it, and
name the moves that could not be placed.

No network: ``_luumos_shopify_get_client`` is patched to a fake dispatching on the query.
"""
from odoo.tests import TransactionCase, tagged
from .sale_link import sale_line_for

ORDER_GID = 'gid://shopify/Order/5099999999999'
FO_A = 'gid://shopify/FulfillmentOrder/6099999999991'
FO_SHIPPED = 'gid://shopify/FulfillmentOrder/6099999999992'
FO_REMAINING = 'gid://shopify/FulfillmentOrder/6099999999993'
FOLI_1 = 'gid://shopify/FulfillmentOrderLineItem/7099999999991'
FOLI_2 = 'gid://shopify/FulfillmentOrderLineItem/7099999999992'
FOLI_NEW_SHIPPED = 'gid://shopify/FulfillmentOrderLineItem/7099999999998'
FOLI_NEW_REMAINING = 'gid://shopify/FulfillmentOrderLineItem/7099999999999'
VARIANT_1 = 'gid://shopify/ProductVariant/45099999999991'
VARIANT_2 = 'gid://shopify/ProductVariant/45099999999992'
LOC = 'gid://shopify/Location/910'


def _foli(foli_id, variant_gid, sku, remaining=2, total=2):
    return {
        'id': foli_id, 'remainingQuantity': remaining, 'totalQuantity': total,
        'lineItem': {'id': 'gid://shopify/LineItem/%s' % sku, 'sku': sku,
                     'variant': {'id': variant_gid}},
    }


def _fo_node(gid, line_items, status='OPEN'):
    return {
        'id': gid, 'status': status, 'requestStatus': 'UNSUBMITTED',
        'assignedLocation': {'location': {'id': LOC, 'name': 'Loc'}},
        'lineItems': {'nodes': line_items},
    }


class _FakeClient:
    """Answers the fulfillment-orders fetch and the split mutation."""

    def __init__(self, fo_nodes, split_response=None):
        self._fo_nodes = fo_nodes
        self._split_response = split_response or {}
        self.calls = []

    def execute(self, query, variables=None, **kwargs):
        self.calls.append((query, variables))
        if 'fulfillmentOrderSplit' in query:
            return self._split_response
        return {'data': {'order': {'id': ORDER_GID, 'name': '#9301',
                                   'fulfillmentOrders': {'nodes': self._fo_nodes}}},
                'extensions': {'cost': {'actualQueryCost': 5}}}

    def fetches(self):
        return [q for q, _v in self.calls if 'fulfillmentOrders' in q]


@tagged('post_install', '-at_install')
class TestLuumosShopifyFulfillmentLineMapping(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.company = cls.env.company
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'FO Line Map Shop',
            'company_id': cls.company.id,
            'luumos_shopify_shop_domain': 'fo-line-map.myshopify.com',
            'luumos_shopify_currency_code': 'CHF',
        })
        cls.instance.state = 'active'
        cls.Mapper = cls.env['luumos.shopify.external.id']

        cls.warehouse = cls.env['stock.warehouse'].search(
            [('company_id', '=', cls.company.id)], limit=1)
        cls.env['luumos.shopify.location.mapping'].create({
            'luumos_shopify_instance_id': cls.instance.id,
            'luumos_shopify_location_id': LOC,
            'luumos_shopify_location_name': 'Loc',
            'warehouse_id': cls.warehouse.id,
        })

        cls.product_1 = cls.env['product.product'].create({
            'name': 'FLM Widget A', 'default_code': 'FLM-A', 'type': 'consu'})
        cls.product_2 = cls.env['product.product'].create({
            'name': 'FLM Widget B', 'default_code': 'FLM-B', 'type': 'consu'})
        cls.unsynced = cls.env['product.product'].create({
            'name': 'FLM Unsynced', 'default_code': 'FLM-X', 'type': 'consu'})
        cls.Mapper._luumos_shopify_set(cls.instance, cls.product_1, 'variant', VARIANT_1)
        cls.Mapper._luumos_shopify_set(cls.instance, cls.product_2, 'variant', VARIANT_2)
        cls.partner = cls.env['res.partner'].create({'name': 'FLM Customer'})

    # -- helpers -------------------------------------------------------- #

    def _make_order(self):
        order = self.env['sale.order'].create({
            'partner_id': self.partner.id,
            'luumos_shopify_instance_id': self.instance.id,
        })
        order.luumos_shopify_external_id = ORDER_GID
        self.Mapper._luumos_shopify_set(self.instance, order, 'order', ORDER_GID)
        return order

    def _make_picking(self, order, products_qty, fo_gid=None, backorder_of=None):
        picking_type = self.env['stock.picking.type'].search(
            [('warehouse_id', '=', self.warehouse.id), ('code', '=', 'outgoing')],
            limit=1)
        picking = self.env['stock.picking'].create({
            'partner_id': self.partner.id,
            'picking_type_id': picking_type.id,
            'location_id': self.warehouse.lot_stock_id.id,
            'location_dest_id': self.env.ref('stock.stock_location_customers').id,
            'sale_id': order.id,
            'luumos_shopify_instance_id': self.instance.id,
            'luumos_shopify_fulfillment_order_id': fo_gid or False,
            'backorder_id': backorder_of.id if backorder_of else False,
        })
        for product, qty in products_qty:
            self.env['stock.move'].create({
                'product_id': product.id,
                'product_uom_qty': qty,
                'product_uom': product.uom_id.id,
                'picking_id': picking.id,
                'location_id': picking.location_id.id,
                'location_dest_id': picking.location_dest_id.id,
                # Odoo 19 links a transfer to its order through its moves.
                'sale_line_id': sale_line_for(order, product).id,
            })
        return picking

    def _patch_client(self, client):
        self.patch(type(self.instance), '_luumos_shopify_get_client', lambda _self: client)

    def _mark_shipped(self, picking):
        """Force the moves to `done` — the export only looks at shipped moves."""
        picking.move_ids.flush_recordset()
        self.env.cr.execute(
            "UPDATE stock_move SET state = 'done' WHERE id IN %s",
            (tuple(picking.move_ids.ids),))
        picking.move_ids.invalidate_recordset(['state'])

    # -- deriving the mapping ------------------------------------------- #

    def test_resolving_the_fulfillment_order_stamps_every_move(self):
        """The earliest moment we hold the line items is where they are stored."""
        order = self._make_order()
        picking = self._make_picking(order, [(self.product_1, 2), (self.product_2, 2)])
        self._patch_client(_FakeClient([
            _fo_node(FO_A, [_foli(FOLI_1, VARIANT_1, 'FLM-A'),
                            _foli(FOLI_2, VARIANT_2, 'FLM-B')])]))

        self.assertEqual(picking._luumos_shopify_ensure_fulfillment_order(), FO_A)

        by_product = {m.product_id: m for m in picking.move_ids}
        self.assertEqual(by_product[self.product_1].luumos_shopify_fulfillment_line_id, FOLI_1)
        self.assertEqual(by_product[self.product_2].luumos_shopify_fulfillment_line_id, FOLI_2)
        self.assertEqual(by_product[self.product_1].luumos_shopify_fulfillment_order_id, FO_A)

    def test_an_unplaceable_move_is_returned_not_silently_dropped(self):
        """A move Shopify has no line item for is a reportable fact."""
        order = self._make_order()
        picking = self._make_picking(
            order, [(self.product_1, 2), (self.unsynced, 1)], fo_gid=FO_A)

        unmatched = picking._luumos_shopify_stamp_move_fulfillment_lines(
            self.instance, [_fo_node(FO_A, [_foli(FOLI_1, VARIANT_1, 'FLM-A')])])

        self.assertEqual(unmatched.product_id, self.unsynced)

    def test_two_moves_of_one_product_take_two_different_line_items(self):
        """The `used` guard is what stops one FO line answering for both moves."""
        order = self._make_order()
        picking = self._make_picking(
            order, [(self.product_1, 1), (self.product_1, 1)], fo_gid=FO_A)

        picking._luumos_shopify_stamp_move_fulfillment_lines(self.instance, [_fo_node(
            FO_A, [_foli(FOLI_1, VARIANT_1, 'FLM-A'),
                   _foli(FOLI_2, VARIANT_1, 'FLM-A')])])

        self.assertEqual(
            set(picking.move_ids.mapped('luumos_shopify_fulfillment_line_id')),
            {FOLI_1, FOLI_2})

    # -- the split mirror ----------------------------------------------- #

    def test_the_split_reads_the_stamp_instead_of_re_fetching(self):
        order = self._make_order()
        picking = self._make_picking(order, [(self.product_1, 2)], fo_gid=FO_A)
        backorder = self._make_picking(
            order, [(self.product_1, 2)], backorder_of=picking)
        backorder.move_ids.write({
            'luumos_shopify_fulfillment_order_id': FO_A,
            'luumos_shopify_fulfillment_line_id': FOLI_1,
        })
        client = _FakeClient([])
        self._patch_client(client)

        items = picking._luumos_shopify_split_line_items(self.instance, backorder)

        self.assertEqual(items, [{'id': FOLI_1, 'quantity': 2}])
        self.assertFalse(client.fetches(), 'the stamp makes the re-fetch pointless')

    def test_the_split_stamps_the_moves_it_had_to_match_by_hand(self):
        order = self._make_order()
        picking = self._make_picking(order, [(self.product_1, 2)], fo_gid=FO_A)
        backorder = self._make_picking(
            order, [(self.product_1, 2)], backorder_of=picking)
        self._patch_client(_FakeClient([
            _fo_node(FO_A, [_foli(FOLI_1, VARIANT_1, 'FLM-A')])]))

        items = picking._luumos_shopify_split_line_items(self.instance, backorder)

        self.assertEqual(items, [{'id': FOLI_1, 'quantity': 2}])
        self.assertEqual(backorder.move_ids.luumos_shopify_fulfillment_line_id, FOLI_1)

    def test_the_split_re_points_both_sides_at_the_new_line_items(self):
        """fulfillmentOrderSplit mints fresh ids; the old stamps are dead."""
        order = self._make_order()
        picking = self._make_picking(order, [(self.product_1, 1)], fo_gid=FO_A)
        picking.move_ids.write({
            'luumos_shopify_fulfillment_order_id': FO_A, 'luumos_shopify_fulfillment_line_id': FOLI_1})
        backorder = self._make_picking(
            order, [(self.product_1, 1)], backorder_of=picking)
        backorder.move_ids.write({
            'luumos_shopify_fulfillment_order_id': FO_A, 'luumos_shopify_fulfillment_line_id': FOLI_1})
        self._patch_client(_FakeClient([], split_response={
            'data': {'fulfillmentOrderSplit': {
                'fulfillmentOrderSplits': [{
                    'fulfillmentOrder': {
                        'id': FO_SHIPPED,
                        'lineItems': {'nodes': [
                            _foli(FOLI_NEW_SHIPPED, VARIANT_1, 'FLM-A', remaining=1)]}},
                    'remainingFulfillmentOrder': {
                        'id': FO_REMAINING,
                        'lineItems': {'nodes': [
                            _foli(FOLI_NEW_REMAINING, VARIANT_1, 'FLM-A', remaining=1)]}},
                }],
                'userErrors': [],
            }}, 'extensions': {'cost': {'actualQueryCost': 9}}}))

        picking._luumos_shopify_split_fulfillment_order(set())

        self.assertEqual(backorder.luumos_shopify_fulfillment_order_id, FO_REMAINING)
        self.assertEqual(
            backorder.move_ids.luumos_shopify_fulfillment_line_id, FOLI_NEW_REMAINING)
        self.assertEqual(
            picking.move_ids.luumos_shopify_fulfillment_line_id, FOLI_NEW_SHIPPED)

    # -- the fulfillment export ----------------------------------------- #

    def test_the_export_prefers_the_stamp_over_re_guessing(self):
        """Two identical variants: only the stamp says which line is which."""
        order = self._make_order()
        picking = self._make_picking(order, [(self.product_1, 1)], fo_gid=FO_A)
        picking.move_ids.write({
            'quantity': 1,
            'luumos_shopify_fulfillment_order_id': FO_A,
            'luumos_shopify_fulfillment_line_id': FOLI_2,
        })
        self._mark_shipped(picking)
        fo_nodes = [_fo_node(FO_A, [_foli(FOLI_1, VARIANT_1, 'FLM-A', remaining=1),
                                    _foli(FOLI_2, VARIANT_1, 'FLM-A', remaining=1)])]

        lines, fo_gid = self.env['luumos.shopify.fulfillment.queue.line'
                                 ]._luumos_shopify_build_fulfillment_lines(
            self.instance, picking, fo_nodes)

        self.assertEqual(fo_gid, FO_A)
        self.assertEqual(lines, [{'fulfillmentOrderId': FO_A,
                                  'fulfillmentOrderLineItems': [
                                      {'id': FOLI_2, 'quantity': 1}]}])

    def test_the_export_stamps_a_move_it_matched_by_hand(self):
        order = self._make_order()
        picking = self._make_picking(order, [(self.product_1, 1)], fo_gid=FO_A)
        picking.move_ids.write({'quantity': 1})
        self._mark_shipped(picking)
        fo_nodes = [_fo_node(FO_A, [_foli(FOLI_1, VARIANT_1, 'FLM-A', remaining=1)])]

        self.env['luumos.shopify.fulfillment.queue.line']._luumos_shopify_build_fulfillment_lines(
            self.instance, picking, fo_nodes)

        self.assertEqual(picking.move_ids.luumos_shopify_fulfillment_line_id, FOLI_1)
