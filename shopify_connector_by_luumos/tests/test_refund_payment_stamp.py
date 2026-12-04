# -*- coding: utf-8 -*-
"""Refund payments: registered on ADOPTED credit notes and carrying
their Shopify transaction detail.

Two defects with one shape — a credit note the connector did not BUILD was a
second-class citizen:

* Payment registration lived inside ``_luumos_shopify_build_credit_note``, so
  the Odoo-first flow (validate the portal return in Odoo → credit note posted →
  refund the order in Shopify → refund webhook arrives) mapped the refund onto
  the existing note and returned. The note stayed "not paid" forever, parking a
  phantom receivable.
* The ``account.payment`` the register wizard creates carried NO
  ``luumos_shopify_*`` fields at all, while the invoice's payments have carried the full
  transaction detail since the first import. Nothing back-filled them either,
  so every earlier credit-note payment was blank.

``_luumos_shopify_hydrate`` is monkeypatched to inline fixtures, so these run with no
network and no live client.
"""
import json

from odoo.tests import TransactionCase, tagged

from ..services.graphql_ops.refund import REFUND_HYDRATE


ORDER_GID = 'gid://shopify/Order/5019999000001'
CUSTOMER_GID = 'gid://shopify/Customer/7019999000001'
VARIANT_GID = 'gid://shopify/ProductVariant/45019999000001'
LINE_ITEM_GID = 'gid://shopify/LineItem/11120000000001'
REFUND_GID = 'gid://shopify/Refund/6019999000001'
TXN_GID = 'gid://shopify/OrderTransaction/9019999000001'
PARENT_TXN_GID = 'gid://shopify/OrderTransaction/9019999000000'
CHARGE_ID = 'ch_3QStampTest0001'
AUTH_CODE = 'AUTH-STAMP-17003'

PRICE = 42.50


def _txn(gateway, amount, seq=1, rich=True):
    node = {
        'id': TXN_GID if seq == 1 else '%s%s' % (TXN_GID[:-1], seq),
        'gateway': gateway,
        'kind': 'REFUND',
        'status': 'SUCCESS',
        'amountSet': {'shopMoney': {'amount': '%.2f' % amount, 'currencyCode': 'CHF'}},
    }
    if rich:
        node.update({
            'authorizationCode': AUTH_CODE,
            'parentTransaction': {'id': PARENT_TXN_GID},
            'receiptJson': json.dumps({'id': CHARGE_ID, 'object': 'charge'}),
        })
    return node


def _refund_line(price, qty=1):
    return {
        'quantity': qty,
        'restockType': 'RETURN',
        'restocked': True,
        'priceSet': {'shopMoney': {'amount': '%.2f' % price, 'currencyCode': 'CHF'}},
        'subtotalSet': {'shopMoney': {'amount': '%.2f' % price, 'currencyCode': 'CHF'}},
        'totalTaxSet': {'shopMoney': {'amount': '0.00', 'currencyCode': 'CHF'}},
        'lineItem': {'id': LINE_ITEM_GID, 'name': 'STAMP-1', 'sku': 'STAMP-1',
                     'variant': {'id': VARIANT_GID, 'sku': 'STAMP-1', 'barcode': None}},
    }


def _fixture(transactions, refund_lines, total):
    return {
        'id': REFUND_GID,
        'legacyResourceId': '6019999000001',
        'note': 'Stamp test',
        'createdAt': '2026-09-28T10:00:00Z',
        'order': {'id': ORDER_GID, 'legacyResourceId': '5019999000001', 'name': '#2077'},
        'totalRefundedSet': {'shopMoney': {'amount': '%.2f' % total, 'currencyCode': 'CHF'}},
        'transactions': {'nodes': transactions},
        'refundLineItems': {'nodes': refund_lines},
        'refundShippingLines': {'nodes': []},
    }


@tagged('post_install', '-at_install')
class TestLuumosShopifyRefundPaymentStamp(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.company = cls.env.company
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Refund Stamp Test Shop',
            'company_id': cls.company.id,
            'luumos_shopify_shop_domain': 'refund-stamp-test.myshopify.com',
            'luumos_shopify_currency_code': 'CHF',
        })
        cls.Mapper = cls.env['luumos.shopify.external.id']

        cls.partner = cls.env['res.partner'].create({
            'name': 'Livia Brunner', 'email': 'livia.brunner@example.ch',
            'customer_rank': 1,
        })
        cls.Mapper._luumos_shopify_set(cls.instance, cls.partner, 'customer', CUSTOMER_GID)

        cls.product = cls.env['product.product'].create({
            'name': 'Practice Skirt - Black', 'default_code': 'STAMP-1',
            'type': 'consu', 'invoice_policy': 'order', 'list_price': PRICE,
            'taxes_id': [(6, 0, [])],
        })
        cls.Mapper._luumos_shopify_set(cls.instance, cls.product, 'variant', VARIANT_GID)

        cls.journal = cls.env['account.journal'].search(
            [('type', '=', 'bank'), ('company_id', '=', cls.company.id)], limit=1)
        cls.journal_b = cls.env['account.journal'].create({
            'name': 'Shopify PayPal (stamp)', 'type': 'bank', 'code': 'SHPSB',
            'company_id': cls.company.id,
        })
        cls.refund_queue = cls.env['luumos.shopify.refund.queue'].create({
            'luumos_shopify_instance_id': cls.instance.id,
        })

    def setUp(self):
        super().setUp()
        if not self.journal:
            self.skipTest('No bank journal on this company — accounting not configured.')

    # ------------------------------------------------------------------ #
    #  Helpers                                                            #
    # ------------------------------------------------------------------ #

    def _make_gateway(self, code, journal):
        self.env['luumos.shopify.payment.gateway'].search([
            ('luumos_shopify_instance_id', '=', self.instance.id),
            ('luumos_shopify_gateway_code', '=', code),
        ]).unlink()
        return self.env['luumos.shopify.payment.gateway'].create({
            'luumos_shopify_instance_id': self.instance.id,
            'luumos_shopify_gateway_code': code,
            'journal_id': journal.id,
        })

    def _order_with_open_credit_note(self, amount=PRICE):
        """The state the Odoo-first flow leaves behind: an order whose return was
        validated in Odoo, so a posted ``out_refund`` already hangs off it,
        unpaid — and only AFTERWARDS is the order refunded in Shopify."""
        order = self.env['sale.order'].create({
            'partner_id': self.partner.id,
            'company_id': self.company.id,
            'luumos_shopify_instance_id': self.instance.id,
            'luumos_shopify_external_id': ORDER_GID,
            'luumos_shopify_order_number': '#2077',
            'order_line': [(0, 0, {
                'product_id': self.product.id, 'name': 'Practice Skirt',
                'product_uom_qty': 1, 'price_unit': PRICE,
            })],
        })
        self.Mapper._luumos_shopify_set(self.instance, order, 'order', ORDER_GID)
        order.action_confirm()
        credit_note = self.env['account.move'].create({
            'move_type': 'out_refund',
            'partner_id': self.partner.id,
            'company_id': self.company.id,
            'invoice_date': '2026-09-27',
            'invoice_line_ids': [(0, 0, {
                'product_id': self.product.id,
                'name': 'Practice Skirt (return)',
                'quantity': 1,
                'price_unit': amount,
                'tax_ids': [(6, 0, [])],
                # Links the note to the order, exactly as Odoo's own return →
                # credit note flow does, so the connector can find it to adopt.
                'sale_line_ids': [(6, 0, order.order_line.ids)],
            })],
        })
        credit_note.action_post()
        self.assertIn(credit_note, order.invoice_ids,
                      'precondition: the credit note hangs off the order')
        self.assertTrue(credit_note.amount_residual,
                        'precondition: the credit note starts unpaid')
        return order, credit_note

    def _process(self, fixture):
        line = self.env['luumos.shopify.refund.queue.line'].create({
            'luumos_shopify_queue_id': self.refund_queue.id,
            'luumos_shopify_instance_id': self.instance.id,
            'entity_type': 'refund',
            'direction': 'inbound',
            'external_id': REFUND_GID,
            'payload': json.dumps({'body': {}}),
        })
        data = json.loads(json.dumps(fixture))
        self.patch(type(line), '_luumos_shopify_hydrate', lambda self, _d=data: _d)
        line._process_inbound()
        return line

    def _credit_note(self):
        return self.Mapper._luumos_shopify_resolve(self.instance, 'refund', REFUND_GID)

    # ------------------------------------------------------------------ #
    #  The adopted credit note gets paid                                  #
    # ------------------------------------------------------------------ #

    def test_an_adopted_credit_note_is_settled_by_the_refund(self):
        """Odoo posts the credit note first, Shopify refunds after."""
        self._make_gateway('shopify_payments', self.journal)
        order, odoo_cn = self._order_with_open_credit_note()

        self._process(_fixture([_txn('shopify_payments', PRICE)],
                               [_refund_line(PRICE)], PRICE))

        cn = self._credit_note()
        self.assertEqual(cn, odoo_cn, 'the refund adopted the existing credit note')
        self.assertEqual(len(cn.matched_payment_ids), 1,
                         'the adopted credit note gets its refund payment')
        self.assertEqual(cn.matched_payment_ids.journal_id, self.journal,
                         'routed through the gateway that sent the money back')
        self.assertIn(cn.payment_state, ('paid', 'in_payment'))
        self.assertFalse(cn.amount_residual, 'no phantom receivable left behind')

    def test_an_already_settled_adopted_note_is_not_paid_twice(self):
        """A credit note staff already settled must not collect a second payment."""
        self._make_gateway('shopify_payments', self.journal)
        order, odoo_cn = self._order_with_open_credit_note()
        self.env['account.payment.register'].with_context(
            active_model='account.move', active_ids=odoo_cn.ids,
        ).create({'journal_id': self.journal.id}).action_create_payments()
        self.assertEqual(len(odoo_cn.matched_payment_ids), 1)

        self._process(_fixture([_txn('shopify_payments', PRICE)],
                               [_refund_line(PRICE)], PRICE))

        cn = self._credit_note()
        self.assertEqual(cn, odoo_cn)
        self.assertEqual(len(cn.matched_payment_ids), 1,
                         'the residual clamp stopped a double refund payment')

    # ------------------------------------------------------------------ #
    #  The payment carries its Shopify detail                             #
    # ------------------------------------------------------------------ #

    def test_a_refund_payment_carries_its_shopify_transaction(self):
        self._make_gateway('shopify_payments', self.journal)
        order, _cn = self._order_with_open_credit_note()

        self._process(_fixture([_txn('shopify_payments', PRICE)],
                               [_refund_line(PRICE)], PRICE))

        payment = self._credit_note().matched_payment_ids
        self.assertEqual(len(payment), 1)
        self.assertEqual(payment.luumos_shopify_instance_id, self.instance)
        self.assertEqual(payment.luumos_shopify_order_id, order)
        self.assertEqual(payment.luumos_shopify_order_number, '#2077')
        self.assertEqual(payment.luumos_shopify_payment_id, TXN_GID)
        self.assertEqual(payment.luumos_shopify_gateway, 'shopify_payments')
        self.assertEqual(payment.luumos_shopify_authorization_key, AUTH_CODE)
        self.assertEqual(payment.luumos_shopify_gateway_payment_id, CHARGE_ID,
                         'the gateway charge id comes out of receiptJson')
        self.assertEqual(payment.luumos_shopify_initial_payment_id, PARENT_TXN_GID,
                         'a refund points back at the transaction it reverses')
        self.assertTrue(payment.luumos_shopify_initial_sync_date)

    def test_each_split_payment_carries_its_own_transaction(self):
        self._make_gateway('shopify_payments', self.journal)
        self._make_gateway('paypal', self.journal_b)
        order, _cn = self._order_with_open_credit_note()
        part_a, part_b = 25.00, PRICE - 25.00

        self._process(_fixture(
            [_txn('shopify_payments', part_a, seq=1), _txn('paypal', part_b, seq=2)],
            [_refund_line(PRICE)], PRICE))

        payments = self._credit_note().matched_payment_ids
        self.assertEqual(len(payments), 2)
        self.assertEqual(
            {p.luumos_shopify_gateway for p in payments}, {'shopify_payments', 'paypal'},
            'each split payment keeps the gateway that sent ITS money back')
        self.assertEqual(
            len({p.luumos_shopify_payment_id for p in payments}), 2,
            'two transactions → two distinct transaction ids, never a shared one')

    def test_a_refund_without_transactions_still_attributes_its_payment(self):
        """No itemised transactions → the fallback payment is still attributable."""
        order, _cn = self._order_with_open_credit_note()

        self._process(_fixture([], [_refund_line(PRICE)], PRICE))

        payment = self._credit_note().matched_payment_ids
        self.assertEqual(len(payment), 1)
        self.assertEqual(payment.luumos_shopify_instance_id, self.instance)
        self.assertEqual(payment.luumos_shopify_order_id, order,
                         'even with no transaction to stamp from, the order is known')

    def test_the_cancel_and_removal_flows_stamp_their_refund_payment(self):
        """The shared registrar (order cancel / item removal) stamps too."""
        self._make_gateway('shopify_payments', self.journal)
        order, credit_note = self._order_with_open_credit_note()
        credit_note.luumos_shopify_order_id = order.id

        paid = self.env['luumos.shopify.payment.match.mixin']._luumos_shopify_register_refund_payment(
            self.instance, credit_note,
            {'amount': PRICE, 'gateway': 'shopify_payments', 'gid': REFUND_GID},
            'shopify_payments', 'Shopify cancel refund',
        )

        self.assertAlmostEqual(paid, PRICE, places=2)
        payment = credit_note.matched_payment_ids
        self.assertEqual(len(payment), 1)
        self.assertEqual(payment.luumos_shopify_instance_id, self.instance)
        self.assertEqual(payment.luumos_shopify_order_id, order)
        self.assertEqual(payment.luumos_shopify_gateway, 'shopify_payments')

    def test_refund_hydrate_selects_the_transaction_detail(self):
        """Stamping is only as good as what REFUND_HYDRATE asks Shopify for."""
        for field in ('authorizationCode', 'parentTransaction', 'receiptJson'):
            self.assertIn(field, REFUND_HYDRATE,
                          'REFUND_HYDRATE must select %s to stamp it' % field)
