# -*- coding: utf-8 -*-
"""Order edits after checkout (a returns/order-edit app, Shopify order edit).

* A delivery address the customer changes in Shopify moves the open
  deliveries; a delivery already at a warehouse is cancelled there and sent
  again. Warehouse already picking: the old address stays and CC gets a To-Do.
* A quantity raised or a product added in Shopify reaches the warehouse the
  same way.
* A young Shopify order is held back from the warehouse for the edit window
  (``_luumos_shopify_order_edit_held``, 15 minutes by default).

The warehouse is the fake in ``fake_warehouse``.
"""
from datetime import timedelta

from odoo import fields
from odoo.tests import tagged

from .fake_warehouse import FakeWarehouse
from .test_order_cancel import _CancelCase

OLD_ADDRESS = {
    'firstName': 'Anna', 'lastName': 'Muster', 'address1': 'Bahnhofstrasse 1',
    'zip': '8001', 'city': 'Zuerich', 'countryCodeV2': 'CH',
}
NEW_ADDRESS = {
    'firstName': 'Anna', 'lastName': 'Muster', 'address1': 'Leopoldstrasse 9',
    'zip': '80802', 'city': 'Muenchen', 'countryCodeV2': 'DE',
}


@tagged('post_install', '-at_install')
class TestLuumosShopifyOrderEdits(_CancelCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.cc_user = cls.env['res.users'].create({
            'name': 'CC order edits', 'login': 'cc_order_edits@example.com'})
        cls.env['ir.config_parameter'].sudo().set_param(
            'shopify_connector_by_luumos.cancel_activity_user_id', str(cls.cc_user.id))
        cls.Line = cls.env['luumos.shopify.order.queue.line']
        cls.bag = cls.env['product.product'].create({
            'name': 'Edit Bag', 'type': 'consu', 'is_storable': True,
            'invoice_policy': 'order', 'list_price': 20.0,
        })
        stock = cls.env.ref('stock.warehouse0').lot_stock_id
        for product in (cls.product, cls.bag):
            cls.env['stock.quant']._update_available_quantity(product, stock, 20)

    def setUp(self):
        super().setUp()
        self.wh = FakeWarehouse()

    # -- helpers --------------------------------------------------------- #

    def _order(self, status='open'):
        """A confirmed Shopify order; its delivery is at the warehouse with
        ``status`` (None: not sent yet)."""
        order, _invoice = self._make_order(invoice=False)
        self.assertTrue(self.Line._luumos_shopify_sync_shipping_address(
            order, {'shippingAddress': OLD_ADDRESS}) is False)
        picking = order.picking_ids
        self.assertEqual(len(picking), 1)
        if status:
            self.wh.send(picking, status)
        return order, picking

    def _todos(self, order):
        return order.activity_ids.filtered(lambda a: a.user_id == self.cc_user)

    # -- delivery address ------------------------------------------------ #

    def test_first_update_only_stores_the_address(self):
        order, _invoice = self._make_order(invoice=False)
        shipping = order.partner_shipping_id
        self.assertFalse(self.Line._luumos_shopify_sync_shipping_address(
            order, {'shippingAddress': NEW_ADDRESS}))
        self.assertTrue(order.luumos_shopify_shipping_address_key)
        self.assertEqual(order.partner_shipping_id, shipping)

    def test_address_change_before_the_warehouse_moves_the_delivery(self):
        order, picking = self._order(status=None)
        fiscal_position = order.fiscal_position_id
        with self.wh.running(self.env):
            self.assertTrue(self.Line._luumos_shopify_sync_shipping_address(
                order, {'shippingAddress': NEW_ADDRESS}))
        self.assertFalse(self.wh.calls)
        self.assertEqual(order.partner_shipping_id.zip, '80802')
        self.assertEqual(picking.partner_id, order.partner_shipping_id)
        self.assertEqual(order.fiscal_position_id, fiscal_position)
        self.assertEqual(order.partner_shipping_id.parent_id, self.partner)
        self.assertIn('changed the delivery address', order.message_ids[0].body)
        self.assertFalse(picking.activity_ids.filtered(
            lambda a: 'delivery address has been changed' in (a.note or '')))

    def test_same_address_again_does_nothing(self):
        order, picking = self._order()
        with self.wh.running(self.env):
            self.assertFalse(self.Line._luumos_shopify_sync_shipping_address(
                order, {'shippingAddress': dict(OLD_ADDRESS, city=' zuerich ')}))
        self.assertFalse(self.wh.calls)
        self.assertTrue(self.wh.at_warehouse(picking))

    def test_address_fixed_in_odoo_is_not_reverted(self):
        order, picking = self._order()
        order.partner_shipping_id = self.env['res.partner'].create({
            'name': 'Anna Muster', 'parent_id': self.partner.id, 'type': 'delivery',
            'street': 'Bahnhofstrasse 1a', 'zip': '8001', 'city': 'Zuerich'})
        fixed = order.partner_shipping_id
        with self.wh.running(self.env):
            self.Line._luumos_shopify_sync_shipping_address(order, {'shippingAddress': OLD_ADDRESS})
        self.assertFalse(self.wh.calls)
        self.assertEqual(order.partner_shipping_id, fixed)

    def test_address_change_at_the_warehouse_resends(self):
        order, picking = self._order()
        with self.wh.running(self.env):
            self.assertTrue(self.Line._luumos_shopify_sync_shipping_address(
                order, {'shippingAddress': NEW_ADDRESS}))
        self.assertEqual(len(self.wh.cancels()), 1)
        self.assertEqual(picking.partner_id.zip, '80802')
        self.assertEqual(self.wh.resends(), [('resend', picking.id)])
        self.assertNotEqual(picking.state, 'cancel')
        self.assertFalse(self._todos(order))

    def test_address_change_too_late_keeps_old_and_tells_cc_once(self):
        order, picking = self._order(status='picking')
        old_partner = picking.partner_id
        with self.wh.running(self.env):
            self.assertFalse(self.Line._luumos_shopify_sync_shipping_address(
                order, {'shippingAddress': NEW_ADDRESS}))
            # the same update arriving again does not stack To-Dos
            self.assertFalse(self.Line._luumos_shopify_sync_shipping_address(
                order, {'shippingAddress': NEW_ADDRESS}))
        self.assertFalse(self.wh.cancels())
        self.assertEqual(picking.partner_id, old_partner)
        self.assertEqual(order.partner_shipping_id, old_partner)
        self.assertTrue(self.wh.at_warehouse(picking))
        todos = self._todos(order)
        self.assertEqual(len(todos), 1)
        self.assertIn('warehouse', todos.summary)
        self.assertIn('80802', todos.note)

    # -- quantities and added lines --------------------------------------- #

    def test_qty_increase_at_the_warehouse_resends(self):
        order, picking = self._order()
        sol = order.order_line
        with self.wh.running(self.env):
            self.assertTrue(order._luumos_shopify_change_line_qty(
                sol, {'product_uom_qty': 2.0, 'price_unit': sol.price_unit},
                'An order edit'))
        self.assertEqual(len(self.wh.cancels()), 1)
        self.assertEqual(sol.product_uom_qty, 2.0)
        self.assertEqual(sum(picking.move_ids.mapped('product_uom_qty')), 2.0)
        self.assertEqual(self.wh.resends(), [('resend', picking.id)])

    def test_qty_increase_too_late_keeps_qty_and_tells_cc(self):
        order, picking = self._order(status='picking')
        sol = order.order_line
        with self.wh.running(self.env):
            self.assertFalse(order._luumos_shopify_change_line_qty(
                sol, {'product_uom_qty': 2.0}, 'An order edit'))
        self.assertFalse(self.wh.cancels())
        self.assertEqual(sol.product_uom_qty, 1.0)
        self.assertTrue(self.wh.at_warehouse(picking))
        todos = self._todos(order)
        self.assertEqual(len(todos), 1)
        self.assertIn('raised', todos.summary)

    def test_added_line_at_the_warehouse_resends(self):
        order, picking = self._order()
        with self.wh.running(self.env):
            self.assertTrue(order._luumos_shopify_add_lines(
                [(0, 0, {'product_id': self.bag.id, 'product_uom_qty': 1.0,
                         'price_unit': 20.0})], self.bag, 'An order edit'))
        self.assertEqual(len(self.wh.cancels()), 1)
        self.assertIn(self.bag, order.order_line.product_id)
        self.assertIn(self.bag, order.picking_ids.move_ids.product_id)
        self.assertEqual(self.wh.resends(), [('resend', picking.id)])

    def test_added_line_too_late_is_not_added(self):
        order, picking = self._order(status='picking')
        with self.wh.running(self.env):
            self.assertFalse(order._luumos_shopify_add_lines(
                [(0, 0, {'product_id': self.bag.id, 'product_uom_qty': 1.0,
                         'price_unit': 20.0})], self.bag, 'An order edit'))
        self.assertNotIn(self.bag, order.order_line.product_id)
        self.assertTrue(self.wh.at_warehouse(picking))
        todos = self._todos(order)
        self.assertEqual(len(todos), 1)
        self.assertIn('Edit Bag', todos.note)

    # -- edit hold before the warehouse --------------------------------- #

    def test_young_shopify_order_is_held_for_the_edit_window(self):
        order, picking = self._order(status=None)
        now = fields.Datetime.now()
        order.date_order = now - timedelta(minutes=5)
        self.assertTrue(picking._luumos_shopify_order_edit_held(now))
        order.date_order = now - timedelta(minutes=16)
        self.assertFalse(picking._luumos_shopify_order_edit_held(now))

    def test_edit_hold_setting(self):
        order, picking = self._order(status=None)
        Param = self.env['ir.config_parameter'].sudo()
        param = 'shopify_connector_by_luumos.order_edit_hold_minutes'
        self.assertEqual(picking._luumos_shopify_order_edit_hold_minutes(), 15)
        Param.set_param(param, '0')
        self.assertFalse(picking._luumos_shopify_order_edit_held())
        Param.set_param(param, 'garbage')
        self.assertEqual(picking._luumos_shopify_order_edit_hold_minutes(), 15)

    def test_order_not_from_shopify_is_never_held(self):
        order, picking = self._order(status=None)
        order.luumos_shopify_instance_id = False
        self.assertFalse(picking._luumos_shopify_order_edit_held(fields.Datetime.now(), 15))
