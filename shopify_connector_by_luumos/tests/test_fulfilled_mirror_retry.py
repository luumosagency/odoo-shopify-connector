# -*- coding: utf-8 -*-
"""Hourly retry of deliveries Shopify already shows as fulfilled.

A sale in the shop arrives already fulfilled: the import stamps the Shopify
fulfillment on the delivery, then validates it in a savepoint. When such a
validation hits a database timeout, the delivery stays open with only a log
line. ``stock.picking._luumos_shopify_cron_retry_fulfilled_mirror``
retries them and gives CC a To-Do after three failed tries.
"""
from unittest.mock import patch

from odoo.tests import TransactionCase, tagged

ORDER_GID = 'gid://shopify/Order/9911000001'
LINE_GID = 'gid://shopify/LineItem/9911000002'
FULFILLMENT_GID = 'gid://shopify/Fulfillment/9911000003'


@tagged('post_install', '-at_install')
class TestFulfilledMirrorRetry(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Mirror Retry Test Shop',
            'company_id': cls.env.company.id,
            'luumos_shopify_shop_domain': 'mirror-retry.myshopify.com',
            'luumos_shopify_currency_code': 'CHF',
        })
        cls.partner = cls.env['res.partner'].create({'name': 'Shop Buyer'})
        cls.product = cls.env['product.product'].create({
            'name': 'Shop Shoe',
            'type': 'consu',
            'invoice_policy': 'order',
        })
        cls.Picking = cls.env['stock.picking']
        cls.instance_cls = type(cls.env['luumos.shopify.instance'])

    def _stuck_delivery(self, stamp=True):
        """A confirmed order whose delivery the import stamped but did not validate."""
        order = self.env['sale.order'].create({
            'partner_id': self.partner.id,
            'luumos_shopify_instance_id': self.instance.id,
            'luumos_shopify_external_id': ORDER_GID,
            'order_line': [(0, 0, {
                'product_id': self.product.id,
                'product_uom_qty': 1,
                'luumos_shopify_line_id': LINE_GID,
            })],
        })
        order.action_confirm()
        picking = order.picking_ids.filtered(lambda p: p.picking_type_code == 'outgoing')
        if stamp:
            picking.luumos_shopify_fulfillment_id = FULFILLMENT_GID
        return order, picking

    @staticmethod
    def _fulfilled_body():
        return {
            'id': ORDER_GID,
            'displayFulfillmentStatus': 'FULFILLED',
            'fulfillments': [{
                'id': FULFILLMENT_GID, 'status': 'SUCCESS',
                'fulfillmentLineItems': [{'quantity': 1, 'lineItem': {'id': LINE_GID}}],
            }],
        }

    def _todos(self, order):
        return order.activity_ids.filtered(
            lambda a: a.summary and 'Shopify already shows it as fulfilled' in a.summary)

    def test_retry_validates_stuck_delivery(self):
        # Fulfillment sync on, so a push to Shopify would show as a queue line.
        self.env['ir.config_parameter'].sudo().set_param(
            'shopify_connector_by_luumos.sync_fulfillment', 'True')
        self.instance.luumos_shopify_auto_sync_fulfillments = True
        FulfillmentLine = self.env['luumos.shopify.fulfillment.queue.line']
        lines_before = FulfillmentLine.search_count([])
        order, picking = self._stuck_delivery()
        with patch.object(self.instance_cls, '_luumos_shopify_backfill_fetch_order',
                          return_value=self._fulfilled_body()):
            self.Picking._luumos_shopify_cron_retry_fulfilled_mirror()

        self.assertEqual(picking.state, 'done')
        self.assertEqual(picking.luumos_shopify_mirror_attempts, 1)
        self.assertEqual(picking.luumos_shopify_fulfillment_id, FULFILLMENT_GID)
        self.assertEqual(FulfillmentLine.search_count([]), lines_before,
                         'the retry must not send a fulfillment to Shopify')
        self.assertFalse(self._todos(order))

    def test_failures_give_one_todo_then_stop(self):
        order, picking = self._stuck_delivery()
        with patch.object(self.instance_cls, '_luumos_shopify_backfill_fetch_order',
                          side_effect=Exception('canceling statement due to statement timeout')) as fetch:
            for _run in range(5):
                self.Picking._luumos_shopify_cron_retry_fulfilled_mirror()

        self.assertNotEqual(picking.state, 'done')
        self.assertEqual(picking.luumos_shopify_mirror_attempts, 3)
        self.assertEqual(fetch.call_count, 3, 'the retry stops after three tries')
        todos = self._todos(order)
        self.assertEqual(len(todos), 1)
        self.assertIn(picking.name, todos.note)
        self.assertIn('statement timeout', todos.note)

    def test_no_fulfilled_quantity_counts_as_failure(self):
        order, picking = self._stuck_delivery()
        body = dict(self._fulfilled_body(), fulfillments=[])
        with patch.object(self.instance_cls, '_luumos_shopify_backfill_fetch_order', return_value=body):
            self.assertFalse(picking._luumos_shopify_retry_fulfilled_mirror())

        self.assertNotEqual(picking.state, 'done')
        self.assertEqual(picking.luumos_shopify_mirror_attempts, 1)
        self.assertFalse(self._todos(order))

    def test_unstamped_delivery_is_left_alone(self):
        _order, picking = self._stuck_delivery(stamp=False)
        with patch.object(self.instance_cls, '_luumos_shopify_backfill_fetch_order') as fetch:
            found = self.Picking._luumos_shopify_cron_retry_fulfilled_mirror()

        self.assertNotIn(picking, found)
        self.assertFalse(fetch.called)
        self.assertEqual(picking.luumos_shopify_mirror_attempts, 0)
