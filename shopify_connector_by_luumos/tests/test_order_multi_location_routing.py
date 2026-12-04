# -*- coding: utf-8 -*-
"""Shopify splits an order across locations; Odoo must split the delivery.

An order whose items sit at two locations becomes two fulfillment orders in
Shopify, one per location. The import knew nothing about that: every line went
through the order's single warehouse, so two fulfillment orders arrived in Odoo
as ONE delivery and the second location's picking never existed.

The import now reads each fulfillment order's line items, resolves its assigned
location to an Odoo warehouse, and gives those lines that warehouse's delivery
route — so confirming the order produces one delivery per location.

These tests pin both the routing and the cases that must change nothing.
"""
from odoo.tests import TransactionCase, tagged

LOC_A = 'gid://shopify/Location/9010'
LOC_B = 'gid://shopify/Location/9020'
LOC_UNMAPPED = 'gid://shopify/Location/9099'
LINE_A = 'gid://shopify/LineItem/50001'
LINE_B = 'gid://shopify/LineItem/50002'
FO_A = 'gid://shopify/FulfillmentOrder/60001'
FO_B = 'gid://shopify/FulfillmentOrder/60002'


def _fo(gid, location_gid, line_gids, status='OPEN', remaining=1):
    return {
        'id': gid,
        'status': status,
        'assignedLocation': {'location': {'id': location_gid, 'name': 'Loc'}},
        'lineItems': {'nodes': [
            {'id': 'gid://shopify/FulfillmentOrderLineItem/%d' % (i + 1),
             'remainingQuantity': remaining,
             'lineItem': {'id': line_gid}}
            for i, line_gid in enumerate(line_gids)
        ]},
    }


@tagged('post_install', '-at_install')
class TestLuumosShopifyMultiLocationRouting(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.company = cls.env.company
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Routing Test Shop',
            'company_id': cls.company.id,
            'luumos_shopify_shop_domain': 'routing-test.myshopify.com',
            'luumos_shopify_currency_code': 'CHF',
        })
        cls.wh_a = cls.env['stock.warehouse'].search(
            [('company_id', '=', cls.company.id)], limit=1)
        cls.wh_b = cls.env['stock.warehouse'].create({
            'name': 'Routing Second WH', 'code': 'RTG', 'company_id': cls.company.id,
        })
        for warehouse, gid in ((cls.wh_a, LOC_A), (cls.wh_b, LOC_B)):
            cls.env['luumos.shopify.location.mapping'].create({
                'luumos_shopify_instance_id': cls.instance.id,
                'luumos_shopify_location_id': gid,
                'luumos_shopify_location_name': 'Loc %s' % warehouse.code,
                'warehouse_id': warehouse.id,
            })
        cls.partner = cls.env['res.partner'].create({'name': 'Routing Customer'})
        cls.product_a = cls.env['product.product'].create({
            'name': 'Routing Widget A', 'type': 'consu', 'list_price': 10.0,
        })
        cls.product_b = cls.env['product.product'].create({
            'name': 'Routing Widget B', 'type': 'consu', 'list_price': 20.0,
        })
        cls.Queue = cls.env['luumos.shopify.order.queue.line']

    # -- helpers -------------------------------------------------------- #

    def _order(self):
        """A freshly imported order: two lines, both on the default warehouse."""
        return self.env['sale.order'].create({
            'partner_id': self.partner.id,
            'luumos_shopify_instance_id': self.instance.id,
            'warehouse_id': self.wh_a.id,
            'order_line': [
                (0, 0, {'product_id': self.product_a.id, 'product_uom_qty': 1,
                        'luumos_shopify_line_id': LINE_A}),
                (0, 0, {'product_id': self.product_b.id, 'product_uom_qty': 1,
                        'luumos_shopify_line_id': LINE_B}),
            ],
        })

    def _route(self, order, nodes):
        self.Queue._luumos_shopify_route_lines_by_location(
            self.instance, order, {'fulfillmentOrders': {'nodes': nodes}})

    def _logs(self):
        return self.env['luumos.shopify.log'].search(
            [('luumos_shopify_instance_id', '=', self.instance.id)], order='id desc')

    # -- the split ------------------------------------------------------ #

    def test_a_split_order_is_routed_to_both_warehouses(self):
        order = self._order()
        line_a, line_b = order.order_line
        self.assertEqual(line_a.warehouse_id, self.wh_a)
        self.assertEqual(line_b.warehouse_id, self.wh_a)

        self._route(order, [_fo(FO_A, LOC_A, [LINE_A]),
                            _fo(FO_B, LOC_B, [LINE_B])])

        self.assertEqual(line_a.warehouse_id, self.wh_a,
                         'the line Shopify keeps at the main location does not move')
        self.assertEqual(line_b.warehouse_id, self.wh_b)
        self.assertEqual(line_b.route_ids, self.wh_b.delivery_route_id)
        self.assertFalse(line_a.route_ids, 'nothing is written on a line that stays')

    def test_confirming_a_split_order_creates_one_delivery_per_location(self):
        order = self._order()
        self._route(order, [_fo(FO_A, LOC_A, [LINE_A]),
                            _fo(FO_B, LOC_B, [LINE_B])])

        order.action_confirm()

        warehouses = order.picking_ids.mapped('picking_type_id.warehouse_id')
        self.assertEqual(len(order.picking_ids), 2,
                         'two Shopify fulfillment orders, two Odoo deliveries')
        self.assertEqual(warehouses, self.wh_a | self.wh_b)

    def test_each_delivery_carries_its_own_fulfillment_order(self):
        """End to end: split, confirm, then stamp — no delivery is left blank.

        This is the whole point of the split. Pairing happens by assigned
        location in `_luumos_shopify_match_fulfillment_orders`, which could only ever
        stamp one of the two fulfillment orders while Odoo had one delivery.
        """
        order = self._order()
        nodes = [_fo(FO_A, LOC_A, [LINE_A]), _fo(FO_B, LOC_B, [LINE_B])]
        self._route(order, nodes)
        order.action_confirm()

        self.Queue._luumos_shopify_stamp_fulfillment_orders(
            self.instance, order, {'fulfillmentOrders': {'nodes': nodes}})

        stamped = {
            p.picking_type_id.warehouse_id: p.luumos_shopify_fulfillment_order_id
            for p in order.picking_ids
        }
        self.assertEqual(stamped, {self.wh_a: FO_A, self.wh_b: FO_B})

    # -- the cases that must change nothing ----------------------------- #

    def test_a_single_fulfillment_order_leaves_the_order_alone(self):
        order = self._order()
        self._route(order, [_fo(FO_A, LOC_A, [LINE_A, LINE_B])])
        self.assertFalse(order.order_line.mapped('route_ids'))
        order.action_confirm()
        self.assertEqual(len(order.picking_ids), 1)

    def test_two_fulfillment_orders_at_one_location_stay_one_delivery(self):
        """Shopify splits for other reasons too — only a second WAREHOUSE counts."""
        order = self._order()
        self._route(order, [_fo(FO_A, LOC_A, [LINE_A]),
                            _fo(FO_B, LOC_A, [LINE_B])])
        self.assertFalse(order.order_line.mapped('route_ids'))
        order.action_confirm()
        self.assertEqual(len(order.picking_ids), 1)

    def test_a_closed_fulfillment_order_is_not_routed(self):
        order = self._order()
        self._route(order, [_fo(FO_A, LOC_A, [LINE_A]),
                            _fo(FO_B, LOC_B, [LINE_B], status='CLOSED')])
        self.assertFalse(order.order_line.mapped('route_ids'))

    def test_an_unmapped_location_falls_back_and_says_so(self):
        order = self._order()
        before = len(self._logs())

        self._route(order, [_fo(FO_A, LOC_A, [LINE_A]),
                            _fo(FO_B, LOC_UNMAPPED, [LINE_B])])

        self.assertFalse(order.order_line.mapped('route_ids'),
                         'with nowhere to ship from, the lines stay put')
        logs = self._logs()
        self.assertEqual(len(logs), before + 1)
        self.assertEqual(logs[0].level, 'warning')
        self.assertIn(LOC_UNMAPPED, logs[0].message)
        self.assertIn(self.wh_a.display_name, logs[0].message)

    def test_a_line_already_on_the_target_warehouse_is_not_rewritten(self):
        """Re-running the routing is a no-op, the way a re-sync needs it to be."""
        order = self._order()
        nodes = [_fo(FO_A, LOC_A, [LINE_A]), _fo(FO_B, LOC_B, [LINE_B])]
        self._route(order, nodes)
        route = order.order_line[1].route_ids
        self._route(order, nodes)
        self.assertEqual(order.order_line[1].route_ids, route)

    def test_a_malformed_body_never_breaks_the_import(self):
        """Self-guarded: the order is imported either way."""
        order = self._order()
        self._route(order, [{'id': FO_A, 'status': 'OPEN', 'lineItems': 'nonsense'},
                            {'id': FO_B, 'status': 'OPEN', 'assignedLocation': None}])
        self.assertFalse(order.order_line.mapped('route_ids'))
