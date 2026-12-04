# -*- coding: utf-8 -*-
"""Unit tests for the payout import + bank reconciliation.

No network: the GraphQL pagination seam ``_luumos_shopify_paginate`` is monkeypatched to
yield inline fixture nodes shaped exactly like the validated GraphQL responses
(``services/graphql_ops/payout.py``). These assert the business rules:

* a payout + its balance transactions are created idempotently (external.id
  'payout'), and re-import does not duplicate,
* the synthesised "fees" line is derived from the payout ``summary`` money bags,
* an ``account.bank.statement`` + one line per (non-zero) transaction is
  generated on the settlement journal,
* a charge line whose source order carries exactly one matching posted invoice
  auto-reconciles; an unmatched line is left for manual reconciliation.
"""
from odoo.tests import TransactionCase, tagged

# Fixture GraphQL nodes ---------------------------------------------------- #

PAYOUT_NODE = {
    'id': 'gid://shopify/ShopifyPaymentsPayout/700000001',
    'legacyResourceId': '700000001',
    'issuedAt': '2026-06-15T00:00:00Z',
    'status': 'PAID',
    'transactionType': 'DEPOSIT',
    'net': {'amount': '92.50', 'currencyCode': 'USD'},
    'summary': {
        'chargesFee': {'amount': '3.50', 'currencyCode': 'USD'},
        'refundsFee': {'amount': '0.0', 'currencyCode': 'USD'},
        'adjustmentsFee': {'amount': '0.0', 'currencyCode': 'USD'},
        'reservedFundsFee': {'amount': '0.0', 'currencyCode': 'USD'},
        'retriedPayoutsFee': {'amount': '0.0', 'currencyCode': 'USD'},
    },
}

# One charge for an order we can resolve, one adjustment (no order).
def _txn_nodes(order_gid):
    return [
        {
            'id': 'gid://shopify/ShopifyPaymentsBalanceTransaction/800000001',
            'type': 'CHARGE',
            'test': False,
            'amount': {'amount': '96.00', 'currencyCode': 'USD'},
            'fee': {'amount': '3.50', 'currencyCode': 'USD'},
            'net': {'amount': '92.50', 'currencyCode': 'USD'},
            'sourceId': '5555',
            'sourceType': 'charge',
            'sourceOrderTransactionId': '6666',
            'associatedOrder': {'id': order_gid, 'name': '#1001'},
            'associatedPayout': {'id': PAYOUT_NODE['id'], 'status': 'PAID'},
            'adjustmentReason': None,
        },
        {
            'id': 'gid://shopify/ShopifyPaymentsBalanceTransaction/800000002',
            'type': 'ADJUSTMENT',
            'test': False,
            'amount': {'amount': '-3.50', 'currencyCode': 'USD'},
            'fee': {'amount': '0.0', 'currencyCode': 'USD'},
            'net': {'amount': '-3.50', 'currencyCode': 'USD'},
            'sourceId': '7777',
            'sourceType': 'adjustment',
            'sourceOrderTransactionId': None,
            'associatedOrder': None,
            'associatedPayout': {'id': PAYOUT_NODE['id'], 'status': 'PAID'},
            'adjustmentReason': 'reserve_hold',
        },
    ]


@tagged('post_install', '-at_install')
class TestLuumosShopifyPayout(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Payout Test Shop',
            'company_id': cls.env.company.id,
            'luumos_shopify_shop_domain': 'payout-test.myshopify.com',
        })
        cls.Payout = cls.env['luumos.shopify.payout']
        cls.Mapper = cls.env['luumos.shopify.external.id']
        cls.usd = cls.env['res.currency'].with_context(active_test=False).search(
            [('name', '=', 'USD')], limit=1)

        # A settlement (bank) journal + config param so generate_bank_statement
        # has somewhere to post.
        cls.journal = cls.env['account.journal'].create({
            'name': 'Shopify Settlement',
            'type': 'bank',
            'code': 'SHPPO',
            'company_id': cls.env.company.id,
        })
        cls.env['ir.config_parameter'].sudo().set_param(
            'shopify_connector_by_luumos.settlement_journal_id', str(cls.journal.id))

        cls.order_gid = 'gid://shopify/Order/900000001'

    # -- helpers ---------------------------------------------------------- #

    def _patch_pagination(self, txn_nodes):
        """Patch _luumos_shopify_paginate to yield the payout node then the txn nodes."""
        payout_nodes = [PAYOUT_NODE]

        def fake_paginate(self2, client, query, connection_key,
                          variables=None, page_size=100, max_pages=200):
            if connection_key == 'payouts':
                return iter(payout_nodes)
            return iter(txn_nodes)

        self.patch(type(self.Payout), '_luumos_shopify_paginate', fake_paginate)
        # Neutralise the live client construction (fake_paginate ignores client).
        self.patch(type(self.instance), '_luumos_shopify_get_client', lambda self2: object())

    def _make_order(self, name='SO-PAYOUT', with_invoice=False):
        partner = self.env['res.partner'].create({'name': 'Payout Buyer'})
        product = self.env['product.product'].create({
            'name': 'Payout Test Item', 'type': 'service',
            'list_price': 96.0, 'invoice_policy': 'order'})
        order = self.env['sale.order'].create({
            'partner_id': partner.id,
            'luumos_shopify_instance_id': self.instance.id,
            'luumos_shopify_external_id': self.order_gid,
            'order_line': [(0, 0, {
                'product_id': product.id,
                'product_uom_qty': 1,
                'price_unit': 96.0,
                'tax_ids': [(6, 0, [])],
            })],
        })
        self.Mapper._luumos_shopify_set(self.instance, order, 'order', self.order_gid)
        if with_invoice:
            order.action_confirm()
            invoice = order._create_invoices()
            invoice.action_post()
        return order

    # -- tests ------------------------------------------------------------ #

    def test_import_creates_payout_and_transactions(self):
        """Import creates the payout, its txn lines, and the fees line."""
        self._make_order()
        self._patch_pagination(_txn_nodes(self.order_gid))

        payouts = self.Payout._luumos_shopify_import_payouts_for_instance(
            self.instance, days=30, auto_generate=False)

        self.assertEqual(len(payouts), 1)
        payout = payouts
        self.assertEqual(payout.payout_reference_id, '700000001')
        self.assertEqual(payout.payout_status, 'paid')
        self.assertAlmostEqual(payout.amount, 92.50, places=2)

        # external.id mapping written for idempotency.
        mapped = self.Mapper._luumos_shopify_resolve(
            self.instance, 'payout', PAYOUT_NODE['id'])
        self.assertEqual(mapped, payout)

        # 2 real transactions + 1 synthesised fees line.
        types = payout.transaction_ids.mapped('transaction_type')
        self.assertIn('charge', types)
        self.assertIn('adjustment', types)
        self.assertIn('fees', types)
        fees = payout.transaction_ids.filtered(
            lambda t: t.transaction_type == 'fees')
        self.assertAlmostEqual(fees.amount, -3.50, places=2,
                               msg='fees line synthesised from summary, negative')

        # Charge line resolved its order.
        charge = payout.transaction_ids.filtered(
            lambda t: t.transaction_type == 'charge')
        self.assertEqual(charge.order_id.luumos_shopify_external_id, self.order_gid)

    def test_reimport_is_idempotent(self):
        """A second import does not duplicate the payout or its lines."""
        self._make_order()
        self._patch_pagination(_txn_nodes(self.order_gid))

        first = self.Payout._luumos_shopify_import_payouts_for_instance(
            self.instance, days=30, auto_generate=False)
        line_count = len(first.transaction_ids)

        second = self.Payout._luumos_shopify_import_payouts_for_instance(
            self.instance, days=30, auto_generate=False)

        self.assertEqual(first, second, 'same payout resolved, not duplicated')
        self.assertEqual(len(second.transaction_ids), line_count,
                         'no duplicate transaction lines on re-import')
        self.assertEqual(
            self.Payout.search_count([
                ('luumos_shopify_instance_id', '=', self.instance.id),
                ('payout_reference_id', '=', '700000001')]),
            1)

    def test_generate_bank_statement(self):
        """Statement + one line per non-zero transaction on the journal."""
        self._make_order()
        self._patch_pagination(_txn_nodes(self.order_gid))
        payout = self.Payout._luumos_shopify_import_payouts_for_instance(
            self.instance, days=30, auto_generate=False)

        payout.generate_bank_statement()

        self.assertEqual(payout.state, 'generated')
        self.assertTrue(payout.statement_id)
        self.assertEqual(payout.statement_id.journal_id, self.journal)
        # 3 lines: charge + adjustment + fees (all non-zero).
        self.assertEqual(len(payout.statement_id.line_ids), 3)
        # Each transaction points at its statement line.
        self.assertTrue(all(t.statement_line_id
                            for t in payout.transaction_ids
                            if abs(t.amount) > 0))

    def test_generate_requires_settlement_journal(self):
        """Missing settlement journal raises a clear UserError."""
        from odoo.exceptions import UserError
        self.env['ir.config_parameter'].sudo().set_param(
            'shopify_connector_by_luumos.settlement_journal_id', '')
        self._patch_pagination(_txn_nodes(self.order_gid))
        payout = self.Payout._luumos_shopify_import_payouts_for_instance(
            self.instance, days=30, auto_generate=False)
        with self.assertRaises(UserError):
            payout.generate_bank_statement()

    def test_process_reconciles_matching_charge(self):
        """A charge line matching a single posted invoice reconciles; the
        unmatched adjustment line is left for manual reconciliation."""
        order = self._make_order(with_invoice=True)
        invoice = order.invoice_ids
        self.assertEqual(len(invoice), 1)
        self.assertEqual(invoice.state, 'posted')
        self.assertAlmostEqual(invoice.amount_total, 96.0, places=2)

        self._patch_pagination(_txn_nodes(self.order_gid))
        payout = self.Payout._luumos_shopify_import_payouts_for_instance(
            self.instance, days=30, auto_generate=False)
        payout.generate_bank_statement()

        payout.process_bank_statement()

        charge = payout.transaction_ids.filtered(
            lambda t: t.transaction_type == 'charge')
        adjustment = payout.transaction_ids.filtered(
            lambda t: t.transaction_type == 'adjustment')
        self.assertTrue(charge.statement_line_id.is_reconciled,
                        'charge line auto-reconciled against its invoice')
        self.assertFalse(adjustment.statement_line_id.is_reconciled,
                         'adjustment (non-order) line left for manual handling')
        self.assertEqual(payout.state, 'partially_processed')
