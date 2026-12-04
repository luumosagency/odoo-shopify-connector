# -*- coding: utf-8 -*-
"""Unit tests for the order risk / fraud gate.

Network-free: the recorded order fixture (PAID / shopify_payments) is loaded and a
Shopify ``risk`` block is injected, then driven through the order queue whose
``_luumos_shopify_hydrate`` is patched to the fixture. Risk policy asserted:

* risky order (recommendation != accept) → imported + CONFIRMED but NO invoice /
  payment, and ``luumos_shopify_risk_level`` / ``luumos_shopify_risk_recommendation`` populated;
* non-risky order (recommendation ACCEPT) → the payment workflow runs exactly as
  before (invoice posted + payment registered), with the risk fields still set;
* an order with no risk block behaves exactly as today (baseline preserved);
* ``_luumos_shopify_is_risky()`` folds accept / none / empty → not risky, everything else →
  risky.
"""
import json
import os

from psycopg2 import errors as pg_errors

from odoo.tests import TransactionCase, tagged

FIXTURE_DIR = os.path.join(os.path.dirname(__file__), 'fixtures')

ORDER_GID = 'gid://shopify/Order/5001234567890'
CUSTOMER_GID = 'gid://shopify/Customer/7001234567890'
VARIANT_GID_1 = 'gid://shopify/ProductVariant/45001234567890'
VARIANT_GID_2 = 'gid://shopify/ProductVariant/45001234567891'
GATEWAY_CODE = 'shopify_payments'


def _load_order():
    """Load the recorded order fixture, returning the inner `order` dict."""
    with open(os.path.join(FIXTURE_DIR, 'order_with_line_items.json'), encoding='utf-8') as fh:
        return json.load(fh)['data']['order']


def _order_with_risk(recommendation, levels):
    """Deep-copy the fixture and inject a GraphQL `risk` (OrderRiskSummary) block."""
    order = json.loads(json.dumps(_load_order()))
    order['risk'] = {
        'recommendation': recommendation,
        'assessments': [
            {'riskLevel': lv, 'facts': [{'description': 'fact %s' % lv}]}
            for lv in levels
        ],
    }
    return order


@tagged('post_install', '-at_install')
class TestLuumosShopifyOrderRisk(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.company = cls.env.company
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Order Risk Test Shop',
            'company_id': cls.company.id,
            'luumos_shopify_shop_domain': 'order-risk-test.myshopify.com',
            'luumos_shopify_currency_code': 'CHF',
        })
        # Queue lines require a header (luumos_shopify_queue_id is required=True).
        cls.queue = cls.env['luumos.shopify.order.queue'].create({
            'luumos_shopify_instance_id': cls.instance.id,
        })
        cls.Mapper = cls.env['luumos.shopify.external.id']

        cls.partner = cls.env['res.partner'].create({
            'name': 'Lena Meier',
            'email': 'lena.meier@example.ch',
            'customer_rank': 1,
        })
        cls.Mapper._luumos_shopify_set(cls.instance, cls.partner, 'customer', CUSTOMER_GID)

        # Invoice-policy "order" so `_create_invoices()` works without a delivery.
        cls.product = cls.env['product.product'].create({
            'name': 'Merino Wool Beanie - Charcoal',
            'default_code': 'BEANIE-CHR',
            'type': 'consu',
            'invoice_policy': 'order',
            'list_price': 27.66,
            'taxes_id': [(6, 0, [])],
        })
        cls.product2 = cls.env['product.product'].create({
            'name': 'Merino Wool Beanie - Oatmeal',
            'default_code': 'BEANIE-OAT',
            'type': 'consu',
            'invoice_policy': 'order',
            'list_price': 27.66,
            'taxes_id': [(6, 0, [])],
        })
        cls.Mapper._luumos_shopify_set(cls.instance, cls.product, 'variant', VARIANT_GID_1)
        cls.Mapper._luumos_shopify_set(cls.instance, cls.product2, 'variant', VARIANT_GID_2)

        cls.journal = cls.env['account.journal'].search([
            ('type', '=', 'bank'), ('company_id', '=', cls.company.id),
        ], limit=1)
        cls.method_line = cls.journal.inbound_payment_method_line_ids[:1]

    def setUp(self):
        super().setUp()
        if not self.journal:
            self.skipTest('No bank journal on this company — accounting not configured.')

    # ------------------------------------------------------------------ #
    #  Helpers                                                            #
    # ------------------------------------------------------------------ #

    def _make_gateway(self, **overrides):
        vals = {
            'luumos_shopify_instance_id': self.instance.id,
            'luumos_shopify_gateway_code': GATEWAY_CODE,
            'auto_create_invoice': True,
            'auto_validate_picking': False,
            'journal_id': self.journal.id,
            'payment_method_line_id': self.method_line.id if self.method_line else False,
        }
        vals.update(overrides)
        existing = self.env['luumos.shopify.payment.gateway'].search([
            ('luumos_shopify_instance_id', '=', self.instance.id),
            ('luumos_shopify_gateway_code', '=', vals['luumos_shopify_gateway_code']),
        ])
        existing.unlink()
        return self.env['luumos.shopify.payment.gateway'].create(vals)

    def _make_queue_line(self, fixture, external_id=ORDER_GID):
        """Inbound order line whose hydrate is patched to the fixture dict."""
        line = self.env['luumos.shopify.order.queue.line'].create({
            'luumos_shopify_queue_id': self.queue.id,
            'luumos_shopify_instance_id': self.instance.id,
            'entity_type': 'order',
            'direction': 'inbound',
            'external_id': external_id,
            'payload': json.dumps({'body': {}}),
        })
        data = json.loads(json.dumps(fixture))
        self.patch(type(line), '_luumos_shopify_hydrate', lambda self, _d=data: _d)
        return line

    def _imported_order(self):
        return self.env['sale.order'].search([
            ('luumos_shopify_instance_id', '=', self.instance.id),
            ('luumos_shopify_external_id', '=', ORDER_GID),
        ], limit=1)

    @staticmethod
    def _customer_invoices(order):
        return order.invoice_ids.filtered(lambda m: m.move_type == 'out_invoice')

    # ------------------------------------------------------------------ #
    #  Risky order → confirmed, NO invoice/payment, risk fields set       #
    # ------------------------------------------------------------------ #

    def test_risky_order_is_confirmed_but_held(self):
        self._make_gateway()
        line = self._make_queue_line(_order_with_risk('INVESTIGATE', ['HIGH', 'LOW']))

        line._process_inbound()

        order = self._imported_order()
        self.assertTrue(order, 'risky order should still be imported')
        self.assertEqual(order.state, 'sale', 'risky order must still be confirmed')
        self.assertFalse(self._customer_invoices(order),
                         'risky order must NOT be invoiced')
        # Risk fields populated: recommendation lowercased, level = most severe.
        self.assertEqual(order.luumos_shopify_risk_recommendation, 'investigate')
        self.assertEqual(order.luumos_shopify_risk_level, 'high')
        self.assertTrue(order._luumos_shopify_is_risky())

    def test_risky_cancel_recommendation_is_held(self):
        self._make_gateway()
        line = self._make_queue_line(_order_with_risk('CANCEL', ['HIGH']))

        line._process_inbound()

        order = self._imported_order()
        self.assertEqual(order.state, 'sale')
        self.assertFalse(self._customer_invoices(order))
        self.assertEqual(order.luumos_shopify_risk_recommendation, 'cancel')

    # ------------------------------------------------------------------ #
    #  Non-risky (ACCEPT) → workflow runs exactly as before               #
    # ------------------------------------------------------------------ #

    def test_accept_recommendation_runs_workflow(self):
        self._make_gateway()
        line = self._make_queue_line(_order_with_risk('ACCEPT', ['LOW']))

        line._process_inbound()

        order = self._imported_order()
        self.assertEqual(order.state, 'sale')
        invoices = self._customer_invoices(order)
        self.assertEqual(len(invoices), 1, 'accepted order should be invoiced')
        self.assertEqual(invoices.state, 'posted')
        self.assertIn(invoices.payment_state, ('paid', 'in_payment'))
        # Risk fields still populated for an accepted order.
        self.assertEqual(order.luumos_shopify_risk_recommendation, 'accept')
        self.assertEqual(order.luumos_shopify_risk_level, 'low')
        self.assertFalse(order._luumos_shopify_is_risky())

    # ------------------------------------------------------------------ #
    #  No risk block → baseline behaviour preserved exactly               #
    # ------------------------------------------------------------------ #

    def test_no_risk_block_behaves_as_before(self):
        self._make_gateway()
        line = self._make_queue_line(_load_order())  # fixture carries no `risk`.

        line._process_inbound()

        order = self._imported_order()
        self.assertEqual(order.state, 'sale')
        invoices = self._customer_invoices(order)
        self.assertEqual(len(invoices), 1)
        self.assertEqual(invoices.state, 'posted')
        self.assertIn(invoices.payment_state, ('paid', 'in_payment'))
        self.assertFalse(order.luumos_shopify_risk_recommendation)
        self.assertFalse(order._luumos_shopify_is_risky())

    # ------------------------------------------------------------------ #
    #  _luumos_shopify_is_risky folding                                            #
    # ------------------------------------------------------------------ #

    def test_is_risky_folding(self):
        order = self.env['sale.order'].create({
            'partner_id': self.partner.id,
            'company_id': self.company.id,
            'luumos_shopify_instance_id': self.instance.id,
        })
        for recommendation, expected in [
            ('accept', False), ('ACCEPT', False),
            ('none', False), ('NONE', False), ('', False), (False, False),
            ('investigate', True), ('INVESTIGATE', True), ('cancel', True),
        ]:
            order.luumos_shopify_risk_recommendation = recommendation
            self.assertEqual(
                order._luumos_shopify_is_risky(), expected,
                'recommendation %r should map to is_risky=%s' % (recommendation, expected),
            )

    # ------------------------------------------------------------------ #
    #  Hold text tells the truth about the confirm               #
    # ------------------------------------------------------------------ #

    def _risky_order(self):
        return self.env['sale.order'].create({
            'partner_id': self.partner.id,
            'company_id': self.company.id,
            'luumos_shopify_instance_id': self.instance.id,
            'luumos_shopify_risk_level': 'high',
            'luumos_shopify_risk_recommendation': 'investigate',
            'order_line': [(0, 0, {
                'product_id': self.product.id,
                'product_uom_qty': 1,
                'price_unit': 27.66,
                'tax_ids': [(6, 0, [])],
            })],
        })

    def _hold_texts(self, order):
        logs = self.env['luumos.shopify.log'].search([
            ('luumos_shopify_instance_id', '=', self.instance.id),
            ('summary', 'ilike', order.name),
            ('summary', 'ilike', 'RISKY'),
        ])
        notes = order.message_ids.filtered(lambda m: 'RISKY' in (m.body or ''))
        return ' '.join(logs.mapped('summary')), ' '.join(notes.mapped('body'))

    def test_risky_hold_says_draft_when_confirm_fails(self):
        order = self._risky_order()

        def _boom(self):
            raise ValueError('simulated confirm failure')

        self.patch(type(order), 'action_confirm', _boom)
        summary = order._luumos_shopify_hold_risky_for_review()

        self.assertEqual(order.state, 'draft')
        self.assertFalse(summary['confirmed'])
        log_text, note_text = self._hold_texts(order)
        self.assertIn('still a draft', log_text)
        self.assertNotIn('confirmed and HELD', log_text)
        self.assertIn('still a draft', note_text)
        self.assertNotIn('has been confirmed', note_text)

    def test_risky_hold_says_confirmed_when_confirm_works(self):
        order = self._risky_order()

        summary = order._luumos_shopify_hold_risky_for_review()

        self.assertEqual(order.state, 'sale')
        self.assertTrue(summary['confirmed'])
        log_text, note_text = self._hold_texts(order)
        self.assertIn('confirmed and HELD', log_text)
        self.assertIn('has been confirmed', note_text)
        self.assertNotIn('still a draft', note_text)

    def test_risky_hold_serialization_failure_propagates(self):
        order = self._risky_order()

        def _busy(self):
            raise pg_errors.SerializationFailure(
                'could not serialize access due to concurrent update')

        self.patch(type(order), 'action_confirm', _busy)
        with self.assertRaises(pg_errors.SerializationFailure):
            order._luumos_shopify_hold_risky_for_review()
