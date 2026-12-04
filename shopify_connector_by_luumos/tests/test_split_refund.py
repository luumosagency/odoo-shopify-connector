# -*- coding: utf-8 -*-
"""Unit tests for multi-payment SPLIT refund handling.

``_luumos_shopify_hydrate`` is monkeypatched to return inline fixture dicts, so these run
with NO network / no live client. They assert the hardened rules layered on top of
the credit-note reversal:

* single-gateway full refund  → one credit note + ONE refund payment on that
  gateway's journal, invoice fully paid;
* two-gateway split refund    → one credit note + TWO payments on the two mapped
  journals, summing to the refund total;
* partial (line-detail) refund→ credit note for ONLY the refunded line's amount,
  paid in full;
* unmapped gateway            → a FALLBACK single payment on the default journal +
  a ``luumos.shopify.log`` warning (money is never dropped);
* retry (same refund GID)     → NO duplicate credit note and NO double payments.

Every queue line create first creates its queue HEADER (luumos_shopify_queue_id required).
"""
import json

from odoo.tests import TransactionCase, tagged


ORDER_GID = 'gid://shopify/Order/5009999000001'
CUSTOMER_GID = 'gid://shopify/Customer/7009999000001'
VARIANT_GID_1 = 'gid://shopify/ProductVariant/45009999000001'
VARIANT_GID_2 = 'gid://shopify/ProductVariant/45009999000002'
LINE_ITEM_GID_1 = 'gid://shopify/LineItem/11110000000001'
REFUND_GID = 'gid://shopify/Refund/6009999000001'

PRICE_1 = 27.66
PRICE_2 = 12.34


def _txn(gateway, amount, kind='REFUND', status='SUCCESS', seq=1):
    return {
        'id': 'gid://shopify/OrderTransaction/%s' % seq,
        'gateway': gateway,
        'kind': kind,
        'status': status,
        'amountSet': {'shopMoney': {'amount': '%.2f' % amount, 'currencyCode': 'CHF'}},
    }


def _refund_line(line_item_gid, variant_gid, sku, price, qty=1):
    return {
        'quantity': qty,
        'restockType': 'RETURN',
        'restocked': True,
        'location': {'id': 'gid://shopify/Location/1', 'name': 'Main'},
        'priceSet': {'shopMoney': {'amount': '%.2f' % price, 'currencyCode': 'CHF'}},
        'subtotalSet': {'shopMoney': {'amount': '%.2f' % price, 'currencyCode': 'CHF'}},
        'totalTaxSet': {'shopMoney': {'amount': '0.00', 'currencyCode': 'CHF'}},
        'lineItem': {'id': line_item_gid, 'name': sku, 'sku': sku,
                     'variant': {'id': variant_gid, 'sku': sku, 'barcode': None}},
    }


def _refund_fixture(transactions, refund_lines, total):
    return {
        'id': REFUND_GID,
        'legacyResourceId': '6009999000001',
        'note': 'Split refund test',
        'createdAt': '2026-07-10T10:00:00Z',
        'order': {'id': ORDER_GID, 'legacyResourceId': '5009999000001', 'name': '#2042'},
        'totalRefundedSet': {'shopMoney': {'amount': '%.2f' % total, 'currencyCode': 'CHF'}},
        'transactions': {'nodes': transactions},
        'refundLineItems': {'nodes': refund_lines},
        'refundShippingLines': {'nodes': []},
    }


@tagged('post_install', '-at_install')
class TestLuumosShopifySplitRefund(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.company = cls.env.company
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Split Refund Test Shop',
            'company_id': cls.company.id,
            'luumos_shopify_shop_domain': 'split-refund-test.myshopify.com',
            'luumos_shopify_currency_code': 'CHF',
        })
        cls.Mapper = cls.env['luumos.shopify.external.id']

        cls.partner = cls.env['res.partner'].create({
            'name': 'Nora Keller', 'email': 'nora.keller@example.ch', 'customer_rank': 1,
        })
        cls.Mapper._luumos_shopify_set(cls.instance, cls.partner, 'customer', CUSTOMER_GID)

        cls.product1 = cls.env['product.product'].create({
            'name': 'Merino Wool Beanie - Charcoal', 'default_code': 'BEANIE-CHR',
            'type': 'consu', 'invoice_policy': 'order', 'list_price': PRICE_1,
            'taxes_id': [(6, 0, [])],
        })
        cls.product2 = cls.env['product.product'].create({
            'name': 'Merino Wool Beanie - Oatmeal', 'default_code': 'BEANIE-OAT',
            'type': 'consu', 'invoice_policy': 'order', 'list_price': PRICE_2,
            'taxes_id': [(6, 0, [])],
        })
        cls.Mapper._luumos_shopify_set(cls.instance, cls.product1, 'variant', VARIANT_GID_1)
        cls.Mapper._luumos_shopify_set(cls.instance, cls.product2, 'variant', VARIANT_GID_2)

        # Two distinct bank journals so a split routes to two visibly different rows.
        cls.journal_a = cls.env['account.journal'].search(
            [('type', '=', 'bank'), ('company_id', '=', cls.company.id)], limit=1)
        cls.journal_b = cls.env['account.journal'].create({
            'name': 'Shopify PayPal', 'type': 'bank', 'code': 'SHPPB',
            'company_id': cls.company.id,
        })

        cls.refund_queue = cls.env['luumos.shopify.refund.queue'].create({
            'luumos_shopify_instance_id': cls.instance.id,
        })

    def setUp(self):
        super().setUp()
        if not self.journal_a:
            self.skipTest('No bank journal on this company — accounting not configured.')

    # ------------------------------------------------------------------ #
    #  Helpers                                                            #
    # ------------------------------------------------------------------ #

    def _make_gateway(self, code, journal):
        existing = self.env['luumos.shopify.payment.gateway'].search([
            ('luumos_shopify_instance_id', '=', self.instance.id),
            ('luumos_shopify_gateway_code', '=', code),
        ])
        existing.unlink()
        return self.env['luumos.shopify.payment.gateway'].create({
            'luumos_shopify_instance_id': self.instance.id,
            'luumos_shopify_gateway_code': code,
            'journal_id': journal.id,
        })

    def _order_with_posted_invoice(self, two_lines=False):
        lines = [(0, 0, {
            'product_id': self.product1.id, 'name': 'Beanie CHR',
            'product_uom_qty': 1, 'price_unit': PRICE_1,
        })]
        if two_lines:
            lines.append((0, 0, {
                'product_id': self.product2.id, 'name': 'Beanie OAT',
                'product_uom_qty': 1, 'price_unit': PRICE_2,
            }))
        order = self.env['sale.order'].create({
            'partner_id': self.partner.id,
            'company_id': self.company.id,
            'luumos_shopify_instance_id': self.instance.id,
            'luumos_shopify_external_id': ORDER_GID,
            'order_line': lines,
        })
        self.Mapper._luumos_shopify_set(self.instance, order, 'order', ORDER_GID)
        order.action_confirm()
        for line in order.order_line:
            line.qty_delivered = line.product_uom_qty
        invoice = order._create_invoices()
        invoice.action_post()
        self._pay(invoice)
        return order, invoice

    def _pay(self, invoice):
        """Collect the invoice — Shopify only refunds money it actually took.

        Without this the credit note posts against an OPEN invoice and nets it
        off: residual 0.0, payment_state 'paid', nothing left to refund. So the
        payment step correctly registered nothing and these assertions failed on
        a fixture gap, not on the code. Paying the invoice first reproduces the
        real sequence — customer pays, then Shopify refunds.
        """
        wizard = self.env['account.payment.register'].with_context(
            active_model='account.move', active_ids=invoice.ids,
        ).create({})
        wizard.action_create_payments()
        invoice.invalidate_recordset(['amount_residual', 'payment_state'])
        self.assertIn(invoice.payment_state, ('paid', 'in_payment'),
                      'fixture sanity: the invoice must be settled before a refund')
        return invoice

    def _make_refund_line(self, fixture, external_id=REFUND_GID):
        line = self.env['luumos.shopify.refund.queue.line'].create({
            'luumos_shopify_queue_id': self.refund_queue.id,
            'luumos_shopify_instance_id': self.instance.id,
            'entity_type': 'refund',
            'direction': 'inbound',
            'external_id': external_id,
            'payload': json.dumps({'body': {}}),
        })
        data = json.loads(json.dumps(fixture))
        self.patch(type(line), '_luumos_shopify_hydrate', lambda self, _d=data: _d)
        return line

    def _credit_note(self):
        return self.Mapper._luumos_shopify_resolve(self.instance, 'refund', REFUND_GID)

    # ------------------------------------------------------------------ #
    #  Single-gateway full refund                                        #
    # ------------------------------------------------------------------ #

    def test_single_gateway_full_refund_one_payment(self):
        self._make_gateway('shopify_payments', self.journal_a)
        self._order_with_posted_invoice()
        fixture = _refund_fixture(
            transactions=[_txn('shopify_payments', PRICE_1)],
            refund_lines=[_refund_line(LINE_ITEM_GID_1, VARIANT_GID_1, 'BEANIE-CHR', PRICE_1)],
            total=PRICE_1,
        )
        line = self._make_refund_line(fixture)
        line._process_inbound()

        cn = self._credit_note()
        self.assertEqual(cn.move_type, 'out_refund')
        self.assertEqual(cn.state, 'posted')
        payments = cn.matched_payment_ids
        self.assertEqual(len(payments), 1, 'one gateway → one refund payment')
        self.assertEqual(payments.journal_id, self.journal_a)
        self.assertAlmostEqual(sum(payments.mapped('amount')), PRICE_1, places=2)
        self.assertIn(cn.payment_state, ('paid', 'in_payment'))
        self.assertFalse(cn.amount_residual, 'credit note fully paid')

    # ------------------------------------------------------------------ #
    #  Two-gateway split refund                                          #
    # ------------------------------------------------------------------ #

    def test_two_gateway_split_two_payments(self):
        self._make_gateway('shopify_payments', self.journal_a)
        self._make_gateway('paypal', self.journal_b)
        self._order_with_posted_invoice()
        part_a, part_b = 15.00, PRICE_1 - 15.00  # 12.66
        fixture = _refund_fixture(
            transactions=[
                _txn('shopify_payments', part_a, seq=1),
                _txn('paypal', part_b, seq=2),
            ],
            refund_lines=[_refund_line(LINE_ITEM_GID_1, VARIANT_GID_1, 'BEANIE-CHR', PRICE_1)],
            total=PRICE_1,
        )
        line = self._make_refund_line(fixture)
        line._process_inbound()

        cn = self._credit_note()
        payments = cn.matched_payment_ids
        self.assertEqual(len(payments), 2, 'two gateways → two refund payments')
        self.assertEqual(payments.journal_id, self.journal_a | self.journal_b,
                         'the two payments land on the two mapped journals')
        self.assertAlmostEqual(sum(payments.mapped('amount')), PRICE_1, places=2,
                               msg='the split payments sum to the refund total')
        by_journal = {p.journal_id.id: p.amount for p in payments}
        self.assertAlmostEqual(by_journal[self.journal_a.id], part_a, places=2)
        self.assertAlmostEqual(by_journal[self.journal_b.id], part_b, places=2)
        self.assertFalse(cn.amount_residual, 'credit note fully paid across the split')

    # ------------------------------------------------------------------ #
    #  Partial (line-detail) refund                                      #
    # ------------------------------------------------------------------ #

    def test_partial_refund_credits_only_refunded_line(self):
        self._make_gateway('shopify_payments', self.journal_a)
        self._order_with_posted_invoice(two_lines=True)  # invoice total = PRICE_1 + PRICE_2
        # Refund ONLY line 1.
        fixture = _refund_fixture(
            transactions=[_txn('shopify_payments', PRICE_1)],
            refund_lines=[_refund_line(LINE_ITEM_GID_1, VARIANT_GID_1, 'BEANIE-CHR', PRICE_1)],
            total=PRICE_1,
        )
        # Prune correlates by product via the refund line's variant GID (product1
        # is pre-mapped to VARIANT_GID_1 in setUp), so line 2 is dropped.
        line = self._make_refund_line(fixture)
        line._process_inbound()

        cn = self._credit_note()
        # Only the refunded line's amount is credited (not the full 2-line invoice).
        self.assertAlmostEqual(cn.amount_total, PRICE_1, places=2,
                               msg='partial refund credits only the refunded amount')
        payments = cn.matched_payment_ids
        self.assertEqual(len(payments), 1)
        self.assertAlmostEqual(sum(payments.mapped('amount')), PRICE_1, places=2)
        self.assertFalse(cn.amount_residual)

    # ------------------------------------------------------------------ #
    #  Unmapped gateway → fallback single payment + warning              #
    # ------------------------------------------------------------------ #

    def test_unmapped_gateway_falls_back_and_logs(self):
        # No gateway mapping rows created at all → 'klarna' is unmapped.
        self._order_with_posted_invoice()
        fixture = _refund_fixture(
            transactions=[_txn('klarna', PRICE_1)],
            refund_lines=[_refund_line(LINE_ITEM_GID_1, VARIANT_GID_1, 'BEANIE-CHR', PRICE_1)],
            total=PRICE_1,
        )
        line = self._make_refund_line(fixture)
        line._process_inbound()

        cn = self._credit_note()
        payments = cn.matched_payment_ids
        self.assertEqual(len(payments), 1, 'unmapped gateway still registers one payment')
        self.assertAlmostEqual(sum(payments.mapped('amount')), PRICE_1, places=2,
                               msg='money is never silently dropped')
        self.assertFalse(cn.amount_residual)
        warn = self.env['luumos.shopify.log'].search([
            ('luumos_shopify_instance_id', '=', self.instance.id),
            ('level', '=', 'warning'),
            ('summary', 'ilike', 'unmapped'),
        ])
        self.assertTrue(warn, 'an unmapped gateway must log a warning')

    # ------------------------------------------------------------------ #
    #  Idempotency — retried refund webhook                              #
    # ------------------------------------------------------------------ #

    def test_retry_same_refund_no_duplicate(self):
        self._make_gateway('shopify_payments', self.journal_a)
        order, _inv = self._order_with_posted_invoice()
        fixture = _refund_fixture(
            transactions=[_txn('shopify_payments', PRICE_1)],
            refund_lines=[_refund_line(LINE_ITEM_GID_1, VARIANT_GID_1, 'BEANIE-CHR', PRICE_1)],
            total=PRICE_1,
        )
        line = self._make_refund_line(fixture)
        line._process_inbound()
        cn_first = self._credit_note()
        payments_first = cn_first.matched_payment_ids

        # Replay the SAME refund GID (Shopify retries the webhook).
        line._process_inbound()
        cn_again = self._credit_note()
        self.assertEqual(cn_first, cn_again, 'replay must not mint a second credit note')

        credit_notes = order.invoice_ids.filtered(lambda m: m.move_type == 'out_refund')
        self.assertEqual(len(credit_notes), 1, 'exactly one credit note after retry')
        self.assertEqual(cn_again.matched_payment_ids, payments_first,
                         'replay must not register a second payment')
        self.assertAlmostEqual(sum(cn_again.matched_payment_ids.mapped('amount')),
                               PRICE_1, places=2)
