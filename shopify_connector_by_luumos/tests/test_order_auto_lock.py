# -*- coding: utf-8 -*-
"""Finished orders lock themselves.

Two per-instance switches on the Lock Periods tab put a cancelled order, or an
order whose every item came back, behind the same write gate as a lock period.
Both ship OFF. "Fully returned" is counted per line the way the return flow
counts it, service lines never block it, and it only starts once no
transfer of the order is still open.

The same change makes lock periods retroactive: a period created after the
order was saved now reaches it.
"""
from datetime import date, datetime

from odoo.exceptions import UserError
from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestLuumosShopifyOrderAutoLock(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Auto Lock Test Shop',
            'company_id': cls.env.company.id,
            'luumos_shopify_shop_domain': 'auto-lock-test.myshopify.com',
            'luumos_shopify_currency_code': 'CHF',
        })
        cls.partner = cls.env['res.partner'].create({'name': 'Lena Meier'})
        cls.other_partner = cls.env['res.partner'].create({'name': 'Mia Keller'})
        cls.product = cls.env['product.product'].create({
            'name': 'Merino Wool Beanie', 'type': 'consu', 'list_price': 27.66,
        })
        cls.shipping = cls.env['product.product'].create({
            'name': 'Shipping', 'type': 'service', 'list_price': 7.0,
        })

    def _order(self, qty=1, shipping=False):
        lines = [(0, 0, {'product_id': self.product.id, 'product_uom_qty': qty,
                         'price_unit': 27.66})]
        if shipping:
            lines.append((0, 0, {'product_id': self.shipping.id,
                                 'product_uom_qty': 1, 'price_unit': 7.0}))
        order = self.env['sale.order'].create({
            'partner_id': self.partner.id,
            'luumos_shopify_instance_id': self.instance.id,
            'order_line': lines,
        })
        order.action_confirm()
        # action_confirm stamps date_order with now; pin it afterwards.
        order.with_context(luumos_shopify_bypass_lock=True).write(
            {'date_order': datetime(2026, 9, 15, 14, 30)})
        return order

    def _deliver(self, order):
        for picking in order.picking_ids.filtered(
                lambda p: p.state not in ('done', 'cancel')):
            picking.action_assign()
            for move in picking.move_ids:
                move.quantity = move.product_uom_qty
                move.picked = True
            picking.with_context(skip_backorder=True, skip_sms=True).button_validate()

    def _return(self, order, qty=1):
        self.env['sale.order.line'].with_context(skip_procurement=True).create({
            'order_id': order.id, 'product_id': self.product.id,
            'product_uom_qty': -qty, 'price_unit': 27.66,
        })

    def _edit(self, order):
        order.write({'partner_id': self.other_partner.id})

    # ------------------------------------------------------------------ #
    #  Cancelled                                                          #
    # ------------------------------------------------------------------ #

    def test_cancelled_order_stays_open_while_the_switch_is_off(self):
        order = self._order()
        order._action_cancel()
        self.assertFalse(order.luumos_shopify_is_locked)
        self._edit(order)

    def test_cancelled_order_locks_when_the_switch_is_on(self):
        self.instance.luumos_shopify_lock_cancelled_orders = True
        order = self._order()
        self.assertFalse(order.luumos_shopify_is_locked, 'a live order is never locked')
        order._action_cancel()
        self.assertTrue(order.luumos_shopify_is_locked)
        self.assertEqual(order.luumos_shopify_lock_reason, 'cancelled')
        with self.assertRaisesRegex(UserError, 'cancelled and locked'):
            self._edit(order)

    def test_set_to_quotation_unlocks_a_cancelled_order(self):
        self.instance.luumos_shopify_lock_cancelled_orders = True
        order = self._order()
        order._action_cancel()
        order.action_draft()
        self.assertFalse(order.luumos_shopify_is_locked)
        self._edit(order)

    def test_switching_on_reaches_orders_cancelled_earlier(self):
        order = self._order()
        order._action_cancel()
        self.instance.luumos_shopify_lock_cancelled_orders = True
        self.assertTrue(order.luumos_shopify_is_locked)
        self.instance.luumos_shopify_lock_cancelled_orders = False
        self.assertFalse(order.luumos_shopify_is_locked)

    # ------------------------------------------------------------------ #
    #  Fully returned                                                     #
    # ------------------------------------------------------------------ #

    def test_fully_returned_order_locks(self):
        self.instance.luumos_shopify_lock_returned_orders = True
        order = self._order(shipping=True)
        self._deliver(order)
        self._return(order)
        self.assertTrue(order.luumos_shopify_is_locked,
                        'the shipping line is not goods and must not block the lock')
        self.assertEqual(order.luumos_shopify_lock_reason, 'returned')
        with self.assertRaisesRegex(UserError, 'fully returned and locked'):
            self._edit(order)

    def test_partial_return_stays_open(self):
        """Qty 2, one unit back: counted per line, not as a boolean."""
        self.instance.luumos_shopify_lock_returned_orders = True
        order = self._order(qty=2)
        self._deliver(order)
        self._return(order, qty=1)
        self.assertFalse(order.luumos_shopify_is_locked)
        self._return(order, qty=1)
        self.assertTrue(order.luumos_shopify_is_locked)

    def test_an_open_transfer_holds_the_lock_back(self):
        self.instance.luumos_shopify_lock_returned_orders = True
        order = self._order()
        self._return(order)
        self.assertFalse(order.luumos_shopify_is_locked, 'the delivery is still open')
        self._deliver(order)
        self.assertTrue(order.luumos_shopify_is_locked)

    def test_returned_order_stays_open_while_the_switch_is_off(self):
        order = self._order()
        self._deliver(order)
        self._return(order)
        self.assertFalse(order.luumos_shopify_is_locked)
        self.instance.luumos_shopify_lock_returned_orders = True
        self.assertTrue(order.luumos_shopify_is_locked)

    def test_connector_bypass_still_writes(self):
        self.instance.luumos_shopify_lock_returned_orders = True
        order = self._order()
        self._deliver(order)
        self._return(order)
        order.with_context(luumos_shopify_bypass_lock=True).write(
            {'partner_id': self.other_partner.id})
        self.assertEqual(order.partner_id, self.other_partner)

    # ------------------------------------------------------------------ #
    #  Lock periods                                                       #
    # ------------------------------------------------------------------ #

    def test_a_period_created_later_reaches_the_order(self):
        order = self._order()
        self.assertFalse(order.luumos_shopify_is_locked)
        period = self.env['luumos.shopify.lock.period'].create({
            'luumos_shopify_instance_id': self.instance.id, 'name': 'Sept closing',
            'date_from': date(2026, 9, 1), 'date_to': date(2026, 9, 30),
        })
        self.assertTrue(order.luumos_shopify_is_locked)
        self.assertEqual(order.luumos_shopify_lock_reason, 'period')
        with self.assertRaisesRegex(UserError, 'lock period'):
            self._edit(order)
        period.active = False
        self.assertFalse(order.luumos_shopify_is_locked)

    def test_the_last_day_of_a_period_is_inside_it(self):
        """The old domain compared a datetime with a date: 14:30 on the last
        day fell outside the period."""
        order = self._order()
        self.env['luumos.shopify.lock.period'].create({
            'luumos_shopify_instance_id': self.instance.id,
            'date_from': date(2026, 9, 1), 'date_to': date(2026, 9, 15),
        })
        self.assertTrue(order.luumos_shopify_is_locked)

    def test_a_period_wins_over_cancelled(self):
        self.instance.luumos_shopify_lock_cancelled_orders = True
        order = self._order()
        order._action_cancel()
        self.env['luumos.shopify.lock.period'].create({
            'luumos_shopify_instance_id': self.instance.id,
            'date_from': date(2026, 9, 1), 'date_to': date(2026, 9, 30),
        })
        self.assertEqual(order.luumos_shopify_lock_reason, 'period')
