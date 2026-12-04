# -*- coding: utf-8 -*-
"""Order edits after checkout (AfterShip Order Edits, Shopify order edit).

* A delivery address the customer changes in Shopify moves the open
  deliveries; a delivery already at JTL is cancelled there and sent again.
  Warehouse already picking: the old address stays and CC gets a To-Do.
* A quantity raised or a product added in Shopify reaches JTL the same way.
* A Shopify order is held back from JTL for the edit window (15 minutes).

Runs against the real jtl_ffn_connector with the JTL API faked; skipped where
that module is not installed (this module does not depend on it).
"""
from datetime import timedelta

from odoo import fields
from odoo.tests import tagged

from .test_jtl_cancel_first import OUTBOUND_ID, _Resp
from .test_order_cancel import _CancelCase

from unittest.mock import patch

OLD_ADDRESS = {
    'firstName': 'Anna', 'lastName': 'Muster', 'address1': 'Bahnhofstrasse 1',
    'zip': '8001', 'city': 'Zuerich', 'countryCodeV2': 'CH',
}
NEW_ADDRESS = {
    'firstName': 'Anna', 'lastName': 'Muster', 'address1': 'Leopoldstrasse 9',
    'zip': '80802', 'city': 'Muenchen', 'countryCodeV2': 'DE',
}


@tagged('post_install', '-at_install')
class TestShpfyOrderEdits(_CancelCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        if 'jtl_outbound_inbound_id' not in cls.env['stock.picking']._fields:
            cls.skipTest(cls, 'jtl_ffn_connector is not installed')
        cls.env['jtl.connector'].search([]).write({'active': False})
        cls.jtl = cls.env['jtl.connector'].create({'name': 'JTL order edits'})
        cls.cc_user = cls.env['res.users'].create({
            'name': 'CC order edits', 'login': 'cc_order_edits@example.com'})
        cls.env['ir.config_parameter'].sudo().set_param(
            'shopify_connector_by_luumos.cancel_activity_user_id', str(cls.cc_user.id))
        cls.Line = cls.env['shpfy.order.queue.line']
        cls.bag = cls.env['product.product'].create({
            'name': 'Edit Bag', 'type': 'consu', 'is_storable': True,
            'invoice_policy': 'order', 'list_price': 20.0,
        })
        stock = cls.env.ref('stock.warehouse0').lot_stock_id
        for product in (cls.product, cls.bag):
            cls.env['stock.quant']._update_available_quantity(product, stock, 20)

    # -- helpers --------------------------------------------------------- #

    def _order(self, at_jtl=True):
        order, _invoice = self._make_order(invoice=False)
        self.assertTrue(self.Line._shpfy_sync_shipping_address(
            order, {'shippingAddress': OLD_ADDRESS}) is False)
        picking = order.picking_ids
        self.assertEqual(len(picking), 1)
        if at_jtl:
            picking.write({'jtl_sync': True, 'jtl_outbound_inbound_id': OUTBOUND_ID,
                           'jtl_sync_process': 'success'})
        return order, picking

    def _jtl(self, statuses):
        statuses = list(statuses)
        calls = []

        def fake(conn, endpoint, method="GET", payload=None, headers=None):
            calls.append((method, endpoint))
            if method == 'PUT':
                return _Resp(204)
            answer = statuses.pop(0)
            if isinstance(answer, int):
                return _Resp(answer, {'errorCode': {'code': 'X'}})
            return _Resp(200, {'status': answer})
        return patch.object(type(self.jtl), '_make_jtl_api_call', fake), calls

    @staticmethod
    def _puts(calls):
        return [c for c in calls if c[0] == 'PUT']

    def _todos(self, order):
        return order.activity_ids.filtered(lambda a: a.user_id == self.cc_user)

    # -- delivery address ------------------------------------------------ #

    def test_first_update_only_stores_the_address(self):
        order, _invoice = self._make_order(invoice=False)
        shipping = order.partner_shipping_id
        self.assertFalse(self.Line._shpfy_sync_shipping_address(
            order, {'shippingAddress': NEW_ADDRESS}))
        self.assertTrue(order.shpfy_shipping_address_key)
        self.assertEqual(order.partner_shipping_id, shipping)

    def test_address_change_before_jtl_moves_the_delivery(self):
        order, picking = self._order(at_jtl=False)
        fiscal_position = order.fiscal_position_id
        patcher, calls = self._jtl([])
        with patcher:
            self.assertTrue(self.Line._shpfy_sync_shipping_address(
                order, {'shippingAddress': NEW_ADDRESS}))
        self.assertFalse(calls)
        self.assertEqual(order.partner_shipping_id.zip, '80802')
        self.assertEqual(picking.partner_id, order.partner_shipping_id)
        self.assertEqual(order.fiscal_position_id, fiscal_position)
        self.assertEqual(order.partner_shipping_id.parent_id, self.partner)
        self.assertIn('changed the delivery address', order.message_ids[0].body)
        self.assertFalse(picking.activity_ids.filtered(
            lambda a: 'delivery address has been changed' in (a.note or '')))

    def test_same_address_again_does_nothing(self):
        order, picking = self._order()
        patcher, calls = self._jtl([])
        with patcher:
            self.assertFalse(self.Line._shpfy_sync_shipping_address(
                order, {'shippingAddress': dict(OLD_ADDRESS, city=' zuerich ')}))
        self.assertFalse(calls)
        self.assertEqual(picking.jtl_outbound_inbound_id, OUTBOUND_ID)

    def test_address_fixed_in_odoo_is_not_reverted(self):
        order, picking = self._order()
        order.partner_shipping_id = self.env['res.partner'].create({
            'name': 'Anna Muster', 'parent_id': self.partner.id, 'type': 'delivery',
            'street': 'Bahnhofstrasse 1a', 'zip': '8001', 'city': 'Zuerich'})
        fixed = order.partner_shipping_id
        patcher, calls = self._jtl([])
        with patcher:
            self.Line._shpfy_sync_shipping_address(order, {'shippingAddress': OLD_ADDRESS})
        self.assertFalse(calls)
        self.assertEqual(order.partner_shipping_id, fixed)

    def test_address_change_at_jtl_resends(self):
        order, picking = self._order()
        # precheck, then GET before PUT, PUT, GET after
        patcher, calls = self._jtl(['Acknowledged', 'Acknowledged', 'Canceled'])
        with patcher:
            self.assertTrue(self.Line._shpfy_sync_shipping_address(
                order, {'shippingAddress': NEW_ADDRESS}))
        self.assertEqual(len(self._puts(calls)), 1)
        self.assertEqual(picking.partner_id.zip, '80802')
        self.assertFalse(picking.jtl_outbound_inbound_id)
        self.assertFalse(picking.jtl_sync_process)
        self.assertNotEqual(picking.state, 'cancel')
        self.assertFalse(self._todos(order))

    def test_address_change_too_late_keeps_old_and_tells_cc_once(self):
        order, picking = self._order()
        old_partner = picking.partner_id
        patcher, calls = self._jtl(['Pickprocess'])
        with patcher:
            self.assertFalse(self.Line._shpfy_sync_shipping_address(
                order, {'shippingAddress': NEW_ADDRESS}))
            # the same update arriving again does not ask JTL or stack To-Dos
            self.assertFalse(self.Line._shpfy_sync_shipping_address(
                order, {'shippingAddress': NEW_ADDRESS}))
        self.assertFalse(self._puts(calls))
        self.assertEqual(picking.partner_id, old_partner)
        self.assertEqual(order.partner_shipping_id, old_partner)
        self.assertEqual(picking.jtl_outbound_inbound_id, OUTBOUND_ID)
        todos = self._todos(order)
        self.assertEqual(len(todos), 1)
        self.assertIn('warehouse', todos.summary)
        self.assertIn('80802', todos.note)

    # -- quantities and added lines --------------------------------------- #

    def test_qty_increase_at_jtl_resends(self):
        order, picking = self._order()
        sol = order.order_line
        patcher, calls = self._jtl(['Acknowledged', 'Canceled'])
        with patcher:
            self.assertTrue(order._shpfy_change_line_qty(
                sol, {'product_uom_qty': 2.0, 'price_unit': sol.price_unit},
                'An order edit'))
        self.assertEqual(len(self._puts(calls)), 1)
        self.assertEqual(sol.product_uom_qty, 2.0)
        self.assertEqual(sum(picking.move_ids.mapped('product_uom_qty')), 2.0)
        self.assertFalse(picking.jtl_outbound_inbound_id)

    def test_qty_increase_too_late_keeps_qty_and_tells_cc(self):
        order, picking = self._order()
        sol = order.order_line
        patcher, calls = self._jtl(['Pickprocess'])
        with patcher:
            self.assertFalse(order._shpfy_change_line_qty(
                sol, {'product_uom_qty': 2.0}, 'An order edit'))
        self.assertFalse(self._puts(calls))
        self.assertEqual(sol.product_uom_qty, 1.0)
        self.assertEqual(picking.jtl_outbound_inbound_id, OUTBOUND_ID)
        todos = self._todos(order)
        self.assertEqual(len(todos), 1)
        self.assertIn('raised', todos.summary)

    def test_added_line_at_jtl_resends(self):
        order, picking = self._order()
        patcher, calls = self._jtl(['Acknowledged', 'Canceled'])
        with patcher:
            self.assertTrue(order._shpfy_add_lines_at_jtl(
                [(0, 0, {'product_id': self.bag.id, 'product_uom_qty': 1.0,
                         'price_unit': 20.0})], self.bag, 'An order edit'))
        self.assertEqual(len(self._puts(calls)), 1)
        self.assertIn(self.bag, order.order_line.product_id)
        self.assertIn(self.bag, order.picking_ids.move_ids.product_id)
        self.assertFalse(picking.jtl_outbound_inbound_id)

    def test_added_line_too_late_is_not_added(self):
        order, picking = self._order()
        patcher, calls = self._jtl(['Pickprocess'])
        with patcher:
            self.assertFalse(order._shpfy_add_lines_at_jtl(
                [(0, 0, {'product_id': self.bag.id, 'product_uom_qty': 1.0,
                         'price_unit': 20.0})], self.bag, 'An order edit'))
        self.assertNotIn(self.bag, order.order_line.product_id)
        self.assertEqual(picking.jtl_outbound_inbound_id, OUTBOUND_ID)
        todos = self._todos(order)
        self.assertEqual(len(todos), 1)
        self.assertIn('Edit Bag', todos.note)

    # -- edit window before JTL ----------------------------------------- #

    def test_young_shopify_order_waits_for_the_edit_window(self):
        order, picking = self._order(at_jtl=False)
        self.assertEqual(picking.products_availability_state, 'available')
        self.jtl.write({
            'active': True,
            'jtl_outbound_operation_types_ids': [(6, 0, picking.picking_type_id.ids)],
            'jtl_outbound_trigger_status': picking.state,
            'outbound_sync_date': fields.Datetime.now() - timedelta(days=1),
        })
        now = fields.Datetime.now()
        order.date_order = now - timedelta(minutes=5)
        self.assertTrue(picking._jtl_order_edit_locked(now, 15))
        self.env['jtl.connector'].sync_jtl_outbound_cron()
        self.assertFalse(picking.jtl_sync_process)

        self.env['ir.config_parameter'].sudo().set_param(
            'jtl_ffn_connector.order_edit_lock_minutes', '0')
        self.assertFalse(picking._jtl_order_edit_locked())
        self.env['ir.config_parameter'].sudo().set_param(
            'jtl_ffn_connector.order_edit_lock_minutes', '15')

        order.date_order = now - timedelta(minutes=16)
        self.env['jtl.connector'].sync_jtl_outbound_cron()
        self.assertEqual(picking.jtl_sync_process, 'in_queue')

    def test_order_not_from_shopify_is_never_held(self):
        order, picking = self._order(at_jtl=False)
        order.shpfy_instance_id = False
        self.assertFalse(picking._jtl_order_edit_locked(fields.Datetime.now(), 15))
