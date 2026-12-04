# -*- coding: utf-8 -*-
"""Pay-later orders: invoiced on import, marked paid in Shopify.

An order created in Shopify with payment terms ("Due on receipt") arrives
PENDING, with no payment method and no transaction. The customer pays by bank
transfer, which is reconciled with the invoice in Odoo; Odoo then marks the
Shopify order paid. No network: the Shopify client is a fake.
"""
import json

from odoo.tests import TransactionCase, tagged

from ..services.graphql_client import ShopifyAPIError

ORDER_GID = 'gid://shopify/Order/6201234567890'
MANUAL_TXN_GID = 'gid://shopify/OrderTransaction/7701234567890'


class _FakeMarkPaidClient:
    """Answers the payment-state read and the mark-as-paid mutation."""

    def __init__(self, status='PENDING', outstanding=55.32, cancelled=False):
        self.calls = []
        self.status = status
        self.outstanding = outstanding
        self.cancelled = cancelled

    def execute(self, query, variables=None, **kwargs):
        self.calls.append((query, variables))
        money = {'amount': str(self.outstanding), 'currencyCode': 'CHF'}
        if 'orderMarkAsPaid' in query:
            self.status = 'PAID'
            return {'data': {'orderMarkAsPaid': {
                'order': {
                    'id': ORDER_GID,
                    'displayFinancialStatus': 'PAID',
                    'transactions': [{
                        'id': MANUAL_TXN_GID, 'kind': 'SALE', 'status': 'SUCCESS',
                        'gateway': 'manual',
                        'createdAt': '2026-11-19T10:00:00Z',
                        'processedAt': '2026-11-19T10:00:00Z',
                        'amountSet': {'shopMoney': money, 'presentmentMoney': money},
                    }],
                },
                'userErrors': [],
            }}}
        return {'data': {'order': {
            'id': ORDER_GID, 'name': '#9478',
            'cancelledAt': '2026-11-19T09:00:00Z' if self.cancelled else None,
            'displayFinancialStatus': self.status,
            'totalOutstandingSet': {'shopMoney': money, 'presentmentMoney': money},
        }}}

    def mutations(self):
        return [v for q, v in self.calls if 'orderMarkAsPaid' in q]


@tagged('post_install', '-at_install')
class TestLuumosShopifyOrderPayLater(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.company = cls.env.company
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Pay Later Test Shop',
            'company_id': cls.company.id,
            'luumos_shopify_shop_domain': 'pay-later-test.myshopify.com',
            'luumos_shopify_currency_code': 'CHF',
            'luumos_shopify_pay_later_sync': True,
        })
        cls.queue = cls.env['luumos.shopify.order.queue'].create({
            'luumos_shopify_instance_id': cls.instance.id,
        })
        cls.partner = cls.env['res.partner'].create({'name': 'Tanzschule Beispiel'})
        cls.product = cls.env['product.product'].create({
            'name': 'Ballroom Shoe', 'type': 'consu', 'invoice_policy': 'order',
            'list_price': 27.66, 'taxes_id': [(6, 0, [])],
        })
        cls.journal = cls.env['account.journal'].search([
            ('type', '=', 'bank'), ('company_id', '=', cls.company.id),
        ], limit=1)

    def setUp(self):
        super().setUp()
        if not self.journal:
            self.skipTest('No bank journal on this company — accounting not configured.')

    # ------------------------------------------------------------------ #
    #  Helpers                                                            #
    # ------------------------------------------------------------------ #

    def _make_order(self, pay_later=True):
        return self.env['sale.order'].create({
            'partner_id': self.partner.id,
            'company_id': self.company.id,
            'luumos_shopify_instance_id': self.instance.id,
            'luumos_shopify_external_id': ORDER_GID,
            'luumos_shopify_financial_status': 'PENDING',
            'luumos_shopify_pay_later': pay_later,
            'order_line': [(0, 0, {
                'product_id': self.product.id,
                'product_uom_qty': 2,
                'price_unit': 27.66,
                'tax_ids': [(6, 0, [])],
            })],
        })

    def _imported(self, **kw):
        """A pay-later order as the import leaves it: confirmed and invoiced."""
        order = self._make_order(**kw)
        order._luumos_shopify_apply_payment_workflow(
            self.env['luumos.shopify.payment.gateway'], 'PENDING', transactions=[])
        return order

    @staticmethod
    def _invoices(order):
        return order.invoice_ids.filtered(lambda m: m.move_type == 'out_invoice')

    def _pay(self, invoice, amount=None):
        vals = {'journal_id': self.journal.id}
        if amount is not None:
            vals['amount'] = amount
        self.env['account.payment.register'].with_context(
            active_model='account.move', active_ids=invoice.ids,
        ).create(vals).action_create_payments()

    def _mark_paid_lines(self, order):
        return self.env['luumos.shopify.order.queue.line'].search([
            ('res_model', '=', 'sale.order'), ('res_id', '=', order.id),
            ('direction', '=', 'outbound'),
            ('source_event_id', '=like', 'op:mark_paid:%'),
        ])

    def _manual_gateway(self):
        return self.env['luumos.shopify.payment.gateway'].create({
            'luumos_shopify_instance_id': self.instance.id,
            'luumos_shopify_gateway_code': 'manual',
            'auto_create_invoice': True,
            'auto_validate_picking': False,
            'journal_id': self.journal.id,
        })

    # ------------------------------------------------------------------ #
    #  Detection on import                                                #
    # ------------------------------------------------------------------ #

    def test_detects_pay_later_from_the_body(self):
        Line = self.env['luumos.shopify.order.queue.line']
        cases = [
            ({'displayFinancialStatus': 'PENDING', 'transactions': []}, True),
            ({'financial_status': 'pending', 'payment_gateway_names': []}, True),
            # A thin body cannot tell.
            ({'displayFinancialStatus': 'PENDING'}, False),
            ({'displayFinancialStatus': 'PAID', 'transactions': []}, False),
            ({'displayFinancialStatus': 'PENDING', 'transactions': [
                {'id': 'gid://shopify/OrderTransaction/1', 'kind': 'AUTHORIZATION',
                 'gateway': 'shopify_payments'}]}, False),
            ({'financial_status': 'pending',
              'payment_gateway_names': ['bank_deposit']}, False),
        ]
        for body, expected in cases:
            vals = Line._luumos_shopify_order_header_vals(self.instance, ORDER_GID, body)
            self.assertEqual(vals.get('luumos_shopify_pay_later', False), expected, body)

    # ------------------------------------------------------------------ #
    #  Invoice on import                                                  #
    # ------------------------------------------------------------------ #

    def test_pay_later_order_is_invoiced_on_import(self):
        order = self._imported()
        self.assertEqual(order.state, 'sale')
        invoice = self._invoices(order)
        self.assertEqual(len(invoice), 1)
        self.assertEqual(invoice.state, 'posted')
        self.assertEqual(invoice.payment_state, 'not_paid')

    def test_switch_off_leaves_the_order_uninvoiced(self):
        self.instance.luumos_shopify_pay_later_sync = False
        order = self._imported()
        self.assertEqual(order.state, 'sale')
        self.assertFalse(self._invoices(order))

    def test_ordinary_pending_order_is_not_invoiced(self):
        order = self._imported(pay_later=False)
        self.assertFalse(self._invoices(order))

    # ------------------------------------------------------------------ #
    #  Invoice paid in Odoo → mark paid in Shopify is queued               #
    # ------------------------------------------------------------------ #

    def test_paid_invoice_queues_the_mark_paid(self):
        order = self._imported()
        self._pay(self._invoices(order))
        line = self._mark_paid_lines(order)
        self.assertEqual(len(line), 1)
        self.assertEqual(json.loads(line.payload), {'operation': 'mark_paid'})
        self.assertEqual(line.external_id, ORDER_GID)

    def test_partial_payment_queues_nothing(self):
        order = self._imported()
        self._pay(self._invoices(order), amount=20.0)
        self.assertFalse(self._mark_paid_lines(order))

    def test_nothing_queued_when_switch_off(self):
        order = self._imported()
        self.instance.luumos_shopify_pay_later_sync = False
        self._pay(self._invoices(order))
        self.assertFalse(self._mark_paid_lines(order))

    def test_nothing_queued_when_already_paid_in_shopify(self):
        order = self._imported()
        order.luumos_shopify_financial_status = 'PAID'
        self._pay(self._invoices(order))
        self.assertFalse(self._mark_paid_lines(order))

    # ------------------------------------------------------------------ #
    #  Shopify's "manual" payment never books a second payment            #
    # ------------------------------------------------------------------ #

    def test_manual_payment_echo_books_no_payment(self):
        order = self._imported()
        invoice = self._invoices(order)
        self._pay(invoice)
        payments = invoice.matched_payment_ids
        summary = order._luumos_shopify_apply_payment_workflow(
            self._manual_gateway(), 'PAID', transactions=[])
        self.assertEqual(invoice.matched_payment_ids, payments)
        self.assertEqual(summary['payments_registered'], 0)

    def test_marked_paid_in_shopify_first_books_no_payment(self):
        """The old habit: paid in Shopify by hand before the bank reconciliation."""
        order = self._imported()
        invoice = self._invoices(order)
        summary = order._luumos_shopify_apply_payment_workflow(
            self._manual_gateway(), 'PAID', transactions=[])
        self.assertIn('pay-later-payment-booked-in-odoo', summary['skipped'])
        self.assertEqual(invoice.payment_state, 'not_paid')
        self.assertFalse(invoice.matched_payment_ids)

    # ------------------------------------------------------------------ #
    #  The outbound handler                                               #
    # ------------------------------------------------------------------ #

    def _paid_line(self):
        order = self._imported()
        self._pay(self._invoices(order))
        return order, self._mark_paid_lines(order)

    def _patch_client(self, **kwargs):
        fake = _FakeMarkPaidClient(**kwargs)
        self.patch(type(self.instance), '_luumos_shopify_get_client', lambda inst: fake)
        return fake

    def test_handler_marks_paid_and_stamps_the_transaction(self):
        order, line = self._paid_line()
        fake = self._patch_client()
        result = line._process_outbound()
        self.assertEqual(fake.mutations(), [{'input': {'id': ORDER_GID}}])
        self.assertEqual(order.luumos_shopify_financial_status, 'PAID')
        txn = self.env['luumos.shopify.order.transaction'].search([
            ('order_id', '=', order.id)])
        self.assertEqual(txn.luumos_shopify_external_id, MANUAL_TXN_GID)
        self.assertEqual(txn.luumos_shopify_gateway, 'manual')
        self.assertIn(MANUAL_TXN_GID, result['summary'])
        self.assertIn(MANUAL_TXN_GID, order.message_ids[:1].body)

    def test_handler_skips_an_order_already_paid_in_shopify(self):
        order, line = self._paid_line()
        fake = self._patch_client(status='PAID')
        result = line._process_outbound()
        self.assertFalse(fake.mutations())
        self.assertIn('already paid', result['summary'])
        self.assertEqual(order.luumos_shopify_financial_status, 'PAID')

    def test_handler_skips_a_cancelled_order(self):
        _order, line = self._paid_line()
        fake = self._patch_client(cancelled=True)
        line._process_outbound()
        self.assertFalse(fake.mutations())

    def test_handler_refuses_when_amounts_differ(self):
        _order, line = self._paid_line()
        fake = self._patch_client(outstanding=99.0)
        with self.assertRaises(ShopifyAPIError):
            line._process_outbound()
        self.assertFalse(fake.mutations())

    def test_export_re_request_does_not_take_over_the_line(self):
        order, line = self._paid_line()
        other = self.env['luumos.shopify.order.queue.line']._luumos_shopify_enqueue(
            self.instance, direction='outbound', res_model='sale.order',
            res_id=order.id, external_id=ORDER_GID, trigger_source='hook')
        self.assertNotEqual(other, line)
        self.assertEqual(json.loads(line.payload), {'operation': 'mark_paid'})
