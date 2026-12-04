# -*- coding: utf-8 -*-
"""Deliveries at JTL go first.

jtl_ffn_connector cancels a JTL-synced delivery at JTL before Odoo cancels it
and keeps it open when the warehouse is already picking. The Shopify paths that cancel
an order or lower a quantity must respect that: Cancel in Shopify stops before
anything changes, an import never fails on it and tells CC instead, and Remove
Items cancels the outbound before it cuts the moves.

Runs against the real jtl_ffn_connector with the JTL API faked; skipped where
that module is not installed (this module does not depend on it).
"""
import json
from unittest.mock import patch

from odoo.exceptions import UserError
from odoo.tests import tagged

from .test_order_cancel import _CancelCase

OUTBOUND_ID = 'OUT-SHPF-19352'


class _Resp:
    def __init__(self, status, payload=None):
        self.status_code = status
        self._payload = payload
        self.content = json.dumps(payload).encode() if payload is not None else b''
        self.text = self.content.decode()

    def json(self):
        return self._payload


@tagged('post_install', '-at_install')
class TestShpfyJtlCancelFirst(_CancelCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        if 'jtl_outbound_inbound_id' not in cls.env['stock.picking']._fields:
            cls.skipTest(cls, 'jtl_ffn_connector is not installed')
        cls.env['jtl.connector'].search([]).write({'active': False})
        cls.jtl = cls.env['jtl.connector'].create({'name': 'JTL T19352 Shopify'})
        cls.cc_user = cls.env['res.users'].create({
            'name': 'CC T19352', 'login': 'cc_t19352@example.com'})
        cls.env['ir.config_parameter'].sudo().set_param(
            'shopify_connector_by_luumos.cancel_activity_user_id', str(cls.cc_user.id))
        cls.env['ir.config_parameter'].sudo().set_param(
            'shopify_connector_by_luumos.sync_order_cancel', '1')

    def _synced_order(self, invoice=True):
        order, invoice_move = self._make_order(invoice=invoice)
        picking = order.picking_ids
        self.assertEqual(len(picking), 1)
        picking.write({'jtl_sync': True, 'jtl_outbound_inbound_id': OUTBOUND_ID,
                       'jtl_sync_process': 'success'})
        return order, picking

    def _jtl(self, statuses, put=None):
        """Fake JTL: GETs answer ``statuses`` in turn (a status name, or an
        HTTP code), a PUT answers ``put``. Returns (patcher, calls)."""
        statuses = list(statuses)
        calls = []

        def fake(conn, endpoint, method="GET", payload=None, headers=None):
            calls.append((method, endpoint))
            if method == 'PUT':
                return put or _Resp(204)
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

    # -- Cancel in Shopify ---------------------------------------------- #

    def test_cancel_in_shopify_cancels_at_jtl_first(self):
        order, picking = self._synced_order()
        patcher, calls = self._jtl(['Acknowledged', 'Acknowledged', 'Canceled'])
        with patcher:
            self._wizard(order).action_confirm_cancel()
        self.assertEqual(len(self._puts(calls)), 1)
        self.assertEqual(picking.state, 'cancel')
        self.assertEqual(order.state, 'cancel')
        self.assertTrue(self.env['shpfy.order.cancel.queue.line'].search(
            [('res_id', '=', order.id), ('res_model', '=', 'sale.order')]))

    def test_cancel_in_shopify_too_late_changes_nothing(self):
        order, picking = self._synced_order()
        patcher, calls = self._jtl(['Pickprocess'])
        with patcher, self.assertRaisesRegex(UserError, 'return process'):
            self._wizard(order).action_confirm_cancel()
        self.assertFalse(self._puts(calls))
        self.assertEqual(order.state, 'sale')
        self.assertNotEqual(picking.state, 'cancel')
        self.assertFalse(self.env['shpfy.order.cancel.queue.line'].search(
            [('res_id', '=', order.id), ('res_model', '=', 'sale.order')]))

    def test_cancel_in_shopify_jtl_down_changes_nothing(self):
        order, picking = self._synced_order()
        patcher, calls = self._jtl([503])
        with patcher, self.assertRaisesRegex(UserError, 'try again later'):
            self._wizard(order).action_confirm_cancel()
        self.assertEqual(order.state, 'sale')
        self.assertFalse(self._puts(calls))

    def test_unsynced_delivery_never_calls_jtl(self):
        order, _invoice = self._make_order()
        patcher, calls = self._jtl([])
        with patcher:
            self._wizard(order).action_confirm_cancel()
        self.assertFalse(calls)
        self.assertEqual(order.state, 'cancel')

    # -- Cancelled in Shopify, arriving on import ----------------------- #

    def test_shopify_cancel_too_late_keeps_order_and_tells_cc_once(self):
        order, picking = self._synced_order()
        Line = self.env['shpfy.order.queue.line']
        body = {'cancelledAt': '2026-11-23T10:00:00Z'}
        patcher, _calls = self._jtl(['Pickprocess', 'Pickprocess'])
        with patcher:
            self.assertFalse(Line._shpfy_maybe_cancel(order, body))
            self.assertFalse(Line._shpfy_maybe_cancel(order, body))
        self.assertEqual(order.state, 'sale')
        self.assertNotEqual(picking.state, 'cancel')
        todos = self._todos(order)
        self.assertEqual(len(todos), 1, 'a re-import must not stack To-Dos')
        self.assertIn('warehouse', todos.summary)

    def test_shopify_cancel_in_time_cancels_at_jtl(self):
        order, picking = self._synced_order()
        patcher, calls = self._jtl(['Pending', 'Pending', 'Canceled'])
        with patcher:
            self.assertTrue(self.env['shpfy.order.queue.line']._shpfy_maybe_cancel(
                order, {'cancelledAt': '2026-11-23T10:00:00Z'}))
        self.assertEqual(len(self._puts(calls)), 1)
        self.assertEqual(order.state, 'cancel')
        self.assertEqual(picking.state, 'cancel')

    # -- Lower quantity from Shopify ------------------------------------ #

    def test_lower_qty_too_late_keeps_qty_and_tells_cc(self):
        order, picking = self._synced_order(invoice=False)
        sol = order.order_line
        patcher, _calls = self._jtl(['Pickprocess'])
        with patcher:
            applied = order._shpfy_lower_line_qty(
                sol, {'product_uom_qty': 0.0}, 'An order edit')
        self.assertFalse(applied)
        self.assertEqual(sol.product_uom_qty, 1.0)
        self.assertEqual(len(self._todos(order)), 1)

    # -- Remove Items --------------------------------------------------- #

    def _removal(self, order, qty):
        wizard = self.env['shpfy.order.removal.wizard'].with_context(
            active_id=order.id, active_model='sale.order').create({})
        wizard.line_ids.write({
            'qty_to_remove': qty,
            'reason_id': self.env.ref('shopify_connector_by_luumos.reason_other').id,
        })
        return wizard

    def test_removing_everything_cancels_the_outbound(self):
        """The bug: the removal cancelled every move first, the delivery was
        no longer open, and the JTL outbound was never cancelled."""
        self.env['ir.config_parameter'].sudo().set_param(
            'shopify_connector_by_luumos.sync_order_removal', '0')
        order, picking = self._synced_order()
        wizard = self._removal(order, 1.0)
        patcher, calls = self._jtl(['Acknowledged', 'Acknowledged', 'Canceled'])
        with patcher:
            wizard.action_confirm_removal()
        self.assertEqual(len(self._puts(calls)), 1)
        self.assertEqual(order.order_line.product_uom_qty, 0.0)
        self.assertEqual(picking.state, 'cancel')
        self.assertFalse(picking.jtl_outbound_inbound_id)

    def test_removal_too_late_changes_nothing(self):
        order, picking = self._synced_order()
        wizard = self._removal(order, 1.0)
        patcher, calls = self._jtl(['Shipped'])
        with patcher, self.assertRaisesRegex(UserError, 'return process'):
            wizard.action_confirm_removal()
        self.assertFalse(self._puts(calls))
        self.assertEqual(order.order_line.product_uom_qty, 1.0)
        self.assertEqual(picking.jtl_outbound_inbound_id, OUTBOUND_ID)
