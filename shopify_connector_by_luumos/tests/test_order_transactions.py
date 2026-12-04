# -*- coding: utf-8 -*-
"""Unit tests for Shopify's transactions on the order.

The connector hydrated ``Order.transactions`` and used them only to stamp one
``account.payment``, so Shopify's own account of the order — what it took, what
it refunded, and whether each has actually gone through — survived nowhere in
Odoo. The order now keeps that list. These tests pin the mirror
and its rules:

* one row per Shopify transaction, with Shopify's kind, status and money,
* a re-import UPDATES the row (a refund going pending → success) rather than
  adding a second,
* a thin body with no ``transactions`` key leaves the rows alone,
* a payment link once proved is never cleared by a later import,
* an enum value Shopify adds later lands blank instead of failing the import.
"""
import json
import os
from datetime import datetime

from odoo.tests import TransactionCase, tagged

FIXTURE_DIR = os.path.join(os.path.dirname(__file__), 'fixtures')

ORDER_GID = 'gid://shopify/Order/5001234567890'
CUSTOMER_GID = 'gid://shopify/Customer/7001234567890'
VARIANT_GID_1 = 'gid://shopify/ProductVariant/45001234567890'
VARIANT_GID_2 = 'gid://shopify/ProductVariant/45001234567891'

SALE_TXN_GID = 'gid://shopify/OrderTransaction/6000000000001'
REFUND_TXN_GID = 'gid://shopify/OrderTransaction/6000000000002'


def _load_order():
    with open(os.path.join(FIXTURE_DIR, 'order_with_line_items.json'), encoding='utf-8') as fh:
        return json.load(fh)['data']['order']


def _transactions(refund_status='PENDING'):
    """A real-world shape: a settled sale, a pending refund."""
    return [
        {
            'id': SALE_TXN_GID,
            'gateway': 'shopify_payments',
            'kind': 'SALE',
            'status': 'SUCCESS',
            'createdAt': '2026-10-11T08:25:48Z',
            'processedAt': '2026-10-11T08:25:49Z',
            'paymentId': 'rC7Ud5iQBABeAuuazrwTgA2cE',
            'receiptJson': '{"id": "ch_3QabcdEFGH"}',
            'amountSet': {
                'presentmentMoney': {'amount': '140.90', 'currencyCode': 'EUR'},
                'shopMoney': {'amount': '131.20', 'currencyCode': 'CHF'},
            },
        },
        {
            'id': REFUND_TXN_GID,
            'gateway': 'shopify_payments',
            'kind': 'REFUND',
            'status': refund_status,
            'createdAt': '2026-10-13T10:00:31Z',
            'paymentId': 'z4jmE3W3zQU7xPRW4GC3TCa',
            'amountSet': {
                'presentmentMoney': {'amount': '140.90', 'currencyCode': 'EUR'},
            },
        },
    ]


@tagged('post_install', '-at_install')
class TestLuumosShopifyOrderTransactions(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.company = cls.env.company
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Order Transaction Test Shop',
            'company_id': cls.company.id,
            'luumos_shopify_shop_domain': 'order-txn-test.myshopify.com',
            'luumos_shopify_currency_code': 'CHF',
        })
        cls.queue = cls.env['luumos.shopify.order.queue'].create({
            'luumos_shopify_instance_id': cls.instance.id,
        })
        cls.Mapper = cls.env['luumos.shopify.external.id']
        cls.Txn = cls.env['luumos.shopify.order.transaction']

        cls.partner = cls.env['res.partner'].create({
            'name': 'Transaction Customer',
            'email': 'txn.customer@example.ch',
            'customer_rank': 1,
        })
        cls.Mapper._luumos_shopify_set(cls.instance, cls.partner, 'customer', CUSTOMER_GID)

        cls.tax = cls.env['account.tax'].create({
            'name': 'CH VAT 8.1% (txn test)',
            'amount': 8.1,
            'amount_type': 'percent',
            'type_tax_use': 'sale',
            'price_include_override': 'tax_excluded',
            'company_id': cls.company.id,
        })
        cls.product1 = cls.env['product.product'].create({
            'name': 'Txn Beanie - Charcoal',
            'default_code': 'TXN-BEANIE-CHR',
            'type': 'consu',
            'invoice_policy': 'order',
            'list_price': 27.66,
            'taxes_id': [(6, 0, cls.tax.ids)],
        })
        cls.product2 = cls.env['product.product'].create({
            'name': 'Txn Beanie - Oatmeal',
            'default_code': 'TXN-BEANIE-OAT',
            'type': 'consu',
            'invoice_policy': 'order',
            'list_price': 27.66,
            'taxes_id': [(6, 0, cls.tax.ids)],
        })
        cls.Mapper._luumos_shopify_set(cls.instance, cls.product1, 'variant', VARIANT_GID_1)
        cls.Mapper._luumos_shopify_set(cls.instance, cls.product2, 'variant', VARIANT_GID_2)

    # ---- helpers -------------------------------------------------------- #

    def _make_line(self, txns=None, drop_txns=False):
        data = json.loads(json.dumps(_load_order()))
        if drop_txns:
            data.pop('transactions', None)
        elif txns is not None:
            data['transactions'] = txns
        line = self.env['luumos.shopify.order.queue.line'].create({
            'luumos_shopify_queue_id': self.queue.id,
            'luumos_shopify_instance_id': self.instance.id,
            'entity_type': 'order',
            'direction': 'inbound',
            'external_id': ORDER_GID,
            'payload': json.dumps({'body': {}}),
        })
        self.patch(type(line), '_luumos_shopify_hydrate', lambda self, _d=data: _d)
        return line

    def _import(self, **kwargs):
        self._make_line(**kwargs)._process_inbound()
        return self.Mapper._luumos_shopify_resolve(self.instance, 'order', ORDER_GID)

    def _rows(self, order):
        return self.Txn.search([('order_id', '=', order.id)])

    def _row(self, order, gid):
        return self.Txn.search([('order_id', '=', order.id),
                                ('luumos_shopify_external_id', '=', gid)])

    # ------------------------------------------------------------------ #
    #  CREATE                                                            #
    # ------------------------------------------------------------------ #

    def test_each_shopify_transaction_becomes_a_row(self):
        """Shopify's own account of the order lands on the order."""
        order = self._import(txns=_transactions())
        self.assertEqual(len(self._rows(order)), 2)

        sale = self._row(order, SALE_TXN_GID)
        self.assertEqual(sale.kind, 'sale')
        self.assertEqual(sale.status, 'success')
        self.assertEqual(sale.luumos_shopify_gateway, 'shopify_payments')
        self.assertEqual(sale.luumos_shopify_payment_name, 'rC7Ud5iQBABeAuuazrwTgA2cE')
        self.assertEqual(sale.luumos_shopify_gateway_payment_id, 'ch_3QabcdEFGH')
        self.assertEqual(sale.luumos_shopify_created_at, datetime(2026, 10, 11, 8, 25, 48))
        self.assertEqual(sale.luumos_shopify_processed_at, datetime(2026, 10, 11, 8, 25, 49))

        refund = self._row(order, REFUND_TXN_GID)
        self.assertEqual(refund.kind, 'refund')
        self.assertEqual(refund.status, 'pending',
                         'a refund Shopify has not settled must not read as done')

    def test_the_amount_is_what_the_customer_was_charged(self):
        """Presentment money wins over Shopify's own conversion."""
        order = self._import(txns=_transactions())
        sale = self._row(order, SALE_TXN_GID)
        self.assertEqual(sale.amount, 140.90)
        self.assertEqual(sale.currency_id.name, 'EUR')

    def test_the_newest_transaction_is_listed_first(self):
        """The refund people are chasing sits at the top of the list.

        Read from the database rather than from the create-time cache, which is
        how the form renders the list.
        """
        order = self._import(txns=_transactions())
        order.invalidate_recordset(['luumos_shopify_transaction_ids'])
        self.assertEqual(order.luumos_shopify_transaction_ids[0].luumos_shopify_external_id,
                         REFUND_TXN_GID)

    def test_an_order_with_no_transactions_gets_no_rows(self):
        order = self._import(txns=[])
        self.assertFalse(self._rows(order))

    def test_an_unknown_enum_value_does_not_break_the_import(self):
        """A kind Shopify adds later lands blank rather than failing the line."""
        txns = _transactions()
        txns[0]['kind'] = 'SOMETHING_SHOPIFY_ADDED'
        order = self._import(txns=txns)
        self.assertEqual(self._row(order, SALE_TXN_GID).kind, False)
        self.assertEqual(self._row(order, SALE_TXN_GID).status, 'success',
                         'the rest of the row is still recorded')

    # ------------------------------------------------------------------ #
    #  UPDATE                                                            #
    # ------------------------------------------------------------------ #

    def test_a_settled_refund_updates_its_own_row(self):
        """pending → success updates the row; it does not add a second."""
        order = self._import(txns=_transactions())
        self.assertEqual(self._row(order, REFUND_TXN_GID).status, 'pending')

        order = self._import(txns=_transactions(refund_status='SUCCESS'))
        self.assertEqual(len(self._rows(order)), 2, 'still two transactions')
        self.assertEqual(self._row(order, REFUND_TXN_GID).status, 'success')

    def test_a_thin_body_without_transactions_leaves_the_rows_alone(self):
        """No `transactions` key is a thin webhook, not "there are none"."""
        order = self._import(txns=_transactions())
        self.assertEqual(len(self._rows(order)), 2)

        order = self._import(drop_txns=True)
        self.assertEqual(len(self._rows(order)), 2)

    def test_a_proved_payment_link_is_never_cleared(self):
        """A later body that matches no payment must not erase the link."""
        order = self._import(txns=_transactions())
        payment = self.env['account.payment'].create({
            'amount': 140.90,
            'payment_type': 'inbound',
            'partner_type': 'customer',
            'partner_id': self.partner.id,
        })
        sale = self._row(order, SALE_TXN_GID)
        sale.payment_id = payment

        order = self._import(txns=_transactions(refund_status='SUCCESS'))
        self.assertEqual(self._row(order, SALE_TXN_GID).payment_id, payment)
