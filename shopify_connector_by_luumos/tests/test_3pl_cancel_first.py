# -*- coding: utf-8 -*-
"""Deliveries at an external warehouse go first.

A delivery already at a warehouse (3PL) is cancelled there before Odoo cancels
or changes it, and stays open when the warehouse is already picking. The
Shopify paths that cancel an order or change a quantity respect that: Cancel in
Shopify stops before anything changes, an import never fails on it and tells
CC instead, and Remove Items cancels at the warehouse before it cuts the moves.

The warehouse is the fake in ``fake_warehouse``, which implements the
``stock.picking._luumos_shopify_3pl_*`` extension points a bridge module would.
"""
from odoo.exceptions import UserError
from odoo.tests import tagged

from .fake_warehouse import FakeWarehouse
from .test_order_cancel import _CancelCase


@tagged('post_install', '-at_install')
class TestLuumosShopify3plCancelFirst(_CancelCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.cc_user = cls.env['res.users'].create({
            'name': 'CC Warehouse', 'login': 'cc_warehouse@example.com'})
        cls.env['ir.config_parameter'].sudo().set_param(
            'shopify_connector_by_luumos.cancel_activity_user_id', str(cls.cc_user.id))
        cls.env['ir.config_parameter'].sudo().set_param(
            'shopify_connector_by_luumos.sync_order_cancel', '1')

    def setUp(self):
        super().setUp()
        self.wh = FakeWarehouse()

    def _synced_order(self, invoice=True, status='open'):
        order, _invoice = self._make_order(invoice=invoice)
        picking = order.picking_ids
        self.assertEqual(len(picking), 1)
        self.wh.send(picking, status)
        return order, picking

    def _todos(self, order):
        return order.activity_ids.filtered(lambda a: a.user_id == self.cc_user)

    # -- without a bridge ------------------------------------------------ #

    def test_defaults_are_no_ops(self):
        order, _invoice = self._make_order()
        picking = order.picking_ids
        self.assertFalse(picking._luumos_shopify_3pl_applies())
        self.assertEqual(picking._luumos_shopify_3pl_cancel_blockers(), {})
        self.assertEqual(picking._luumos_shopify_3pl_try_cancel(), 'skipped')
        self.assertEqual(picking._luumos_shopify_3pl_skip_cancel_context(), {})
        self.assertEqual(order._luumos_shopify_3pl_release_pickings(picking)[0], 'ok')

    # -- Cancel in Shopify ---------------------------------------------- #

    def test_cancel_in_shopify_cancels_at_the_warehouse_first(self):
        order, picking = self._synced_order()
        with self.wh.running(self.env):
            self._wizard(order).action_confirm_cancel()
        self.assertEqual(len(self.wh.cancels()), 1)
        self.assertEqual(picking.state, 'cancel')
        self.assertEqual(order.state, 'cancel')
        self.assertTrue(self.env['luumos.shopify.order.cancel.queue.line'].search(
            [('res_id', '=', order.id), ('res_model', '=', 'sale.order')]))

    def test_cancel_in_shopify_too_late_changes_nothing(self):
        order, picking = self._synced_order(status='picking')
        with self.wh.running(self.env), self.assertRaisesRegex(UserError, 'return process'):
            self._wizard(order).action_confirm_cancel()
        self.assertFalse(self.wh.cancels())
        self.assertEqual(order.state, 'sale')
        self.assertNotEqual(picking.state, 'cancel')
        self.assertFalse(self.env['luumos.shopify.order.cancel.queue.line'].search(
            [('res_id', '=', order.id), ('res_model', '=', 'sale.order')]))

    def test_cancel_in_shopify_warehouse_down_changes_nothing(self):
        order, _picking = self._synced_order(status='down')
        with self.wh.running(self.env), self.assertRaisesRegex(UserError, 'try again later'):
            self._wizard(order).action_confirm_cancel()
        self.assertEqual(order.state, 'sale')
        self.assertFalse(self.wh.cancels())

    def test_delivery_not_at_the_warehouse_is_never_asked(self):
        order, _invoice = self._make_order()
        with self.wh.running(self.env):
            self._wizard(order).action_confirm_cancel()
        self.assertFalse(self.wh.calls)
        self.assertEqual(order.state, 'cancel')

    # -- Cancelled in Shopify, arriving on import ----------------------- #

    def test_shopify_cancel_too_late_keeps_order_and_tells_cc_once(self):
        order, picking = self._synced_order(status='picking')
        Line = self.env['luumos.shopify.order.queue.line']
        body = {'cancelledAt': '2026-11-23T10:00:00Z'}
        with self.wh.running(self.env):
            self.assertFalse(Line._luumos_shopify_maybe_cancel(order, body))
            self.assertFalse(Line._luumos_shopify_maybe_cancel(order, body))
        self.assertEqual(order.state, 'sale')
        self.assertNotEqual(picking.state, 'cancel')
        todos = self._todos(order)
        self.assertEqual(len(todos), 1, 'a re-import must not stack To-Dos')
        self.assertIn('warehouse', todos.summary)

    def test_shopify_cancel_in_time_cancels_at_the_warehouse(self):
        order, picking = self._synced_order()
        with self.wh.running(self.env):
            self.assertTrue(self.env['luumos.shopify.order.queue.line']._luumos_shopify_maybe_cancel(
                order, {'cancelledAt': '2026-11-23T10:00:00Z'}))
        self.assertEqual(len(self.wh.cancels()), 1)
        self.assertEqual(order.state, 'cancel')
        self.assertEqual(picking.state, 'cancel')

    def test_status_change_between_check_and_cancel_keeps_order_open(self):
        order, picking = self._synced_order()
        self.wh.later[picking.id] = 'picking'
        with self.wh.running(self.env):
            status, blocked = order._luumos_shopify_cancel_deliveries_first()
        self.assertEqual(status, 'blocked')
        self.assertEqual(blocked, {picking: 'too_late'})
        self.assertNotEqual(picking.state, 'cancel')

    # -- Quantity from Shopify ------------------------------------------- #

    def test_lower_qty_too_late_keeps_qty_and_tells_cc(self):
        order, _picking = self._synced_order(invoice=False, status='picking')
        sol = order.order_line
        with self.wh.running(self.env):
            applied = order._luumos_shopify_lower_line_qty(
                sol, {'product_uom_qty': 0.0}, 'An order edit')
        self.assertFalse(applied)
        self.assertEqual(sol.product_uom_qty, 1.0)
        self.assertEqual(len(self._todos(order)), 1)

    def test_lower_qty_in_time_releases_and_resends(self):
        order, picking = self._synced_order(invoice=False)
        sol = order.order_line
        sol.product_uom_qty = 2.0
        with self.wh.running(self.env):
            applied = order._luumos_shopify_lower_line_qty(
                sol, {'product_uom_qty': 1.0}, 'An order edit')
        self.assertTrue(applied)
        self.assertEqual(sol.product_uom_qty, 1.0)
        self.assertEqual(self.wh.cancels(), [('cancel', picking.id)])
        self.assertEqual(self.wh.resends(), [('resend', picking.id)])
        self.assertTrue(self.wh.skip_contexts, 'the bridge skip keys reach the write')

    # -- Remove Items --------------------------------------------------- #

    def _removal(self, order, qty):
        wizard = self.env['luumos.shopify.order.removal.wizard'].with_context(
            active_id=order.id, active_model='sale.order').create({})
        wizard.line_ids.write({
            'qty_to_remove': qty,
            'reason_id': self.env.ref('shopify_connector_by_luumos.reason_other').id,
        })
        return wizard

    def test_removing_everything_cancels_at_the_warehouse(self):
        """Once the removal has cancelled every move the delivery is no longer
        open, so the warehouse has to be told before, not after."""
        self.env['ir.config_parameter'].sudo().set_param(
            'shopify_connector_by_luumos.sync_order_removal', '0')
        order, picking = self._synced_order()
        wizard = self._removal(order, 1.0)
        with self.wh.running(self.env):
            wizard.action_confirm_removal()
        self.assertEqual(len(self.wh.cancels()), 1)
        self.assertEqual(order.order_line.product_uom_qty, 0.0)
        self.assertEqual(picking.state, 'cancel')
        self.assertEqual(self.wh.resends(), [('resend', picking.id)])

    def test_removal_too_late_changes_nothing(self):
        order, picking = self._synced_order(status='picking')
        wizard = self._removal(order, 1.0)
        with self.wh.running(self.env), self.assertRaisesRegex(UserError, 'return process'):
            wizard.action_confirm_removal()
        self.assertFalse(self.wh.cancels())
        self.assertEqual(order.order_line.product_uom_qty, 1.0)
        self.assertTrue(self.wh.at_warehouse(picking))
