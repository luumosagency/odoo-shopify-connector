# -*- coding: utf-8 -*-
"""A refunds/create webhook body must not be read as GraphQL.

The refund queue does NOT set ``_luumos_shopify_force_full_fetch``, so ``_luumos_shopify_hydrate``
hands ``_process_inbound`` the webhook body verbatim — REST, snake_case. The
handler was written against the GraphQL shape, and three reads silently missed:

* ``refundLineItems[].lineItem.id`` — the webhook says ``line_item`` with a
  NUMERIC ``id`` and the GID in ``admin_graphql_api_id``. The refunded-quantity
  map came back EMPTY, so the reversal was never pruned and the customer was
  credited the whole invoice, shipping included (``refund_shipping_lines: []``).
* ``transactions[].amountSet`` — the webhook carries a flat ``amount`` string.
  Every transaction valued at 0.00 disabled BOTH the adopt-an-existing-note path
  (it returns early on a zero total → a SECOND credit note) and the refund
  payment registration (``amount <= 0`` → the note stays "not paid" forever).
* ``display_type`` on ``account.move.line`` is ``'product'`` for a real line, not
  False (that is ``sale.order.line``). ``filtered(lambda l: not l.display_type)``
  matched nothing, so every imported refund took the "matched no invoice lines"
  branch and was left in DRAFT.

These pin the webhook shape end to end: posted, correct total, settled.
"""
import json

from odoo.tests import TransactionCase, tagged


ORDER_ID = 5019999000002
ORDER_GID = 'gid://shopify/Order/%s' % ORDER_ID
CUSTOMER_GID = 'gid://shopify/Customer/7019999000002'
VARIANT_GID_1 = 'gid://shopify/ProductVariant/45019999000001'
VARIANT_GID_2 = 'gid://shopify/ProductVariant/45019999000002'
LINE_ITEM_ID_1 = 11120000000001
LINE_ITEM_GID_1 = 'gid://shopify/LineItem/%s' % LINE_ITEM_ID_1
LINE_ITEM_GID_2 = 'gid://shopify/LineItem/11120000000002'
REFUND_ID = 6019999000002
REFUND_GID = 'gid://shopify/Refund/%s' % REFUND_ID

PRICE_1 = 75.00
PRICE_2 = 48.00
SHIP_PRICE = 9.90


def _rest_txn(amount, gateway='shopify_payments', seq=1):
    """A refunds/create transaction: flat ``amount`` string, lowercase enums."""
    return {
        'id': 9000000000000 + seq,
        'admin_graphql_api_id': 'gid://shopify/OrderTransaction/%s' % (9000000000000 + seq),
        'order_id': ORDER_ID,
        'kind': 'refund',
        'gateway': gateway,
        'status': 'success',
        'amount': '%.2f' % amount,
        'currency': 'CHF',
    }


def _rest_refund_line(line_item_id, line_item_gid, price, qty=1):
    """A refunds/create refund_line_items entry: ``line_item``, numeric ``id``."""
    return {
        'id': 7000000000000 + (line_item_id % 1000),
        'quantity': qty,
        'line_item_id': line_item_id,
        'location_id': 1,
        'restock_type': 'return',
        'subtotal': price,
        'total_tax': 0.0,
        'subtotal_set': {'shop_money': {'amount': '%.2f' % price, 'currency_code': 'CHF'}},
        'line_item': {
            'id': line_item_id,
            'admin_graphql_api_id': line_item_gid,
            'quantity': qty,
            'price': '%.2f' % price,
        },
    }


def _rest_refund(transactions, refund_lines):
    """The webhook body Shopify POSTs on refunds/create — no GraphQL keys at all."""
    return {
        'id': REFUND_ID,
        'admin_graphql_api_id': REFUND_GID,
        'order_id': ORDER_ID,
        'created_at': '2026-09-30T14:21:07+02:00',
        'processed_at': '2026-09-30T14:21:07+02:00',
        'note': None,
        'restock': True,
        'user_id': 112233,
        'refund_line_items': refund_lines,
        'refund_shipping_lines': [],
        'order_adjustments': [],
        'transactions': transactions,
    }


@tagged('post_install', '-at_install')
class TestLuumosShopifyRefundWebhookShape(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.company = cls.env.company
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Refund Webhook Shape Shop',
            'company_id': cls.company.id,
            'luumos_shopify_shop_domain': 'refund-webhook-shape.myshopify.com',
            'luumos_shopify_currency_code': 'CHF',
        })
        cls.Mapper = cls.env['luumos.shopify.external.id']

        cls.partner = cls.env['res.partner'].create({
            'name': 'Ashik Vogel', 'email': 'ashik.vogel@example.ch', 'customer_rank': 1,
        })
        cls.Mapper._luumos_shopify_set(cls.instance, cls.partner, 'customer', CUSTOMER_GID)

        cls.product1 = cls.env['product.product'].create({
            'name': 'Latin Heel 7cm - Tan', 'default_code': 'LATIN-TAN-7',
            'type': 'consu', 'invoice_policy': 'order', 'list_price': PRICE_1,
            'taxes_id': [(6, 0, [])],
        })
        cls.product2 = cls.env['product.product'].create({
            'name': 'Practice Shoe - Black', 'default_code': 'PRACT-BLK',
            'type': 'consu', 'invoice_policy': 'order', 'list_price': PRICE_2,
            'taxes_id': [(6, 0, [])],
        })
        # The shipping line: a real invoice line that carries NO Shopify line-item
        # GID, so it can never be correlated to a refund line. On a goods-only
        # refund (refund_shipping_lines: []) it must be DROPPED, not credited.
        cls.shipping = cls.env['product.product'].create({
            'name': 'Shipping', 'default_code': 'SHIP',
            'type': 'service', 'invoice_policy': 'order', 'list_price': SHIP_PRICE,
            'taxes_id': [(6, 0, [])],
        })
        cls.Mapper._luumos_shopify_set(cls.instance, cls.product1, 'variant', VARIANT_GID_1)
        cls.Mapper._luumos_shopify_set(cls.instance, cls.product2, 'variant', VARIANT_GID_2)

        cls.journal = cls.env['account.journal'].search(
            [('type', '=', 'bank'), ('company_id', '=', cls.company.id)], limit=1)

        cls.refund_queue = cls.env['luumos.shopify.refund.queue'].create({
            'luumos_shopify_instance_id': cls.instance.id,
        })

    def setUp(self):
        super().setUp()
        if not self.journal:
            self.skipTest('No bank journal on this company — accounting not configured.')
        self.env['luumos.shopify.payment.gateway'].search([
            ('luumos_shopify_instance_id', '=', self.instance.id),
            ('luumos_shopify_gateway_code', '=', 'shopify_payments'),
        ]).unlink()
        self.env['luumos.shopify.payment.gateway'].create({
            'luumos_shopify_instance_id': self.instance.id,
            'luumos_shopify_gateway_code': 'shopify_payments',
            'journal_id': self.journal.id,
        })

    # ------------------------------------------------------------------ #
    #  Fixtures                                                           #
    # ------------------------------------------------------------------ #

    def _order_with_posted_invoice(self):
        """A 2-product + shipping order, confirmed, delivered, invoice posted.

        Only the product lines carry ``luumos_shopify_line_id`` — exactly as an imported
        Shopify order looks, where shipping is an Odoo-side delivery line.
        """
        order = self.env['sale.order'].create({
            'partner_id': self.partner.id,
            'company_id': self.company.id,
            'luumos_shopify_instance_id': self.instance.id,
            'luumos_shopify_external_id': ORDER_GID,
            'order_line': [
                (0, 0, {'product_id': self.product1.id, 'name': 'Latin Heel',
                        'product_uom_qty': 1, 'price_unit': PRICE_1,
                        'luumos_shopify_line_id': LINE_ITEM_GID_1}),
                (0, 0, {'product_id': self.product2.id, 'name': 'Practice Shoe',
                        'product_uom_qty': 1, 'price_unit': PRICE_2,
                        'luumos_shopify_line_id': LINE_ITEM_GID_2}),
                (0, 0, {'product_id': self.shipping.id, 'name': 'Shipping',
                        'product_uom_qty': 1, 'price_unit': SHIP_PRICE}),
            ],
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

    def _make_refund_line(self, body):
        line = self.env['luumos.shopify.refund.queue.line'].create({
            'luumos_shopify_queue_id': self.refund_queue.id,
            'luumos_shopify_instance_id': self.instance.id,
            'entity_type': 'refund',
            'direction': 'inbound',
            'external_id': REFUND_GID,
            'payload': json.dumps({'body': body}),
        })
        # What the mixin really does for this queue: hand back the webhook body.
        data = json.loads(json.dumps(body))
        self.patch(type(line), '_luumos_shopify_hydrate', lambda self, _d=data: _d)
        return line

    def _credit_note(self):
        return self.Mapper._luumos_shopify_resolve(self.instance, 'refund', REFUND_GID)

    # ------------------------------------------------------------------ #
    #  Bug 1 — the credit note was left in draft                          #
    # ------------------------------------------------------------------ #

    def test_webhook_refund_is_posted_and_settled(self):
        self._order_with_posted_invoice()
        line = self._make_refund_line(_rest_refund(
            transactions=[_rest_txn(PRICE_1)],
            refund_lines=[_rest_refund_line(LINE_ITEM_ID_1, LINE_ITEM_GID_1, PRICE_1)],
        ))
        line._process_inbound()

        cn = self._credit_note()
        self.assertTrue(cn, 'the webhook body must yield a credit note')
        self.assertEqual(cn.move_type, 'out_refund')
        self.assertEqual(cn.state, 'posted',
                         'a webhook-borne refund must not be left in draft')
        self.assertEqual(len(cn.matched_payment_ids), 1,
                         'the flat REST transaction amount must register a payment')
        self.assertAlmostEqual(sum(cn.matched_payment_ids.mapped('amount')),
                               PRICE_1, places=2)
        self.assertEqual(cn.matched_payment_ids.journal_id, self.journal,
                         'the mapped gateway journal is used')
        self.assertFalse(cn.amount_residual, 'credit note fully settled')

    # ------------------------------------------------------------------ #
    #  Bug 2 — the whole invoice was credited, shipping included          #
    # ------------------------------------------------------------------ #

    def test_webhook_refund_credits_only_the_returned_line(self):
        _order, invoice = self._order_with_posted_invoice()
        self.assertAlmostEqual(invoice.amount_total, PRICE_1 + PRICE_2 + SHIP_PRICE,
                               places=2, msg='fixture sanity: 3-line invoice')
        line = self._make_refund_line(_rest_refund(
            transactions=[_rest_txn(PRICE_1)],
            refund_lines=[_rest_refund_line(LINE_ITEM_ID_1, LINE_ITEM_GID_1, PRICE_1)],
        ))
        line._process_inbound()

        cn = self._credit_note()
        self.assertAlmostEqual(
            cn.amount_total, PRICE_1, places=2,
            msg='only the refunded line is credited — not the whole invoice')
        products = cn.invoice_line_ids.filtered(
            lambda l: l.display_type == 'product').mapped('product_id')
        self.assertEqual(products, self.product1)
        self.assertNotIn(self.shipping, products,
                         'refund_shipping_lines was empty — shipping is not refunded')

    # ------------------------------------------------------------------ #
    #  Bug 3 — an existing Odoo credit note was duplicated, never paid    #
    # ------------------------------------------------------------------ #

    def test_webhook_refund_adopts_the_existing_credit_note(self):
        """Odoo issues the CN first, Shopify refunds afterwards.

        The zero-valued transaction amount made ``_luumos_shopify_refund_total`` return 0,
        so the adopt path bailed out and a SECOND (draft) credit note was minted
        while the real, posted one stayed unpaid.
        """
        order, invoice = self._order_with_posted_invoice()

        # A posted credit note already exists for the returned line (portal return
        # validated in Odoo), not yet tied to any Shopify refund.
        reversal = self.env['account.move.reversal'].with_context(
            active_model='account.move', active_ids=invoice.ids,
            check_move_validity=False,
        ).create({'reason': 'Return RET/0001', 'journal_id': invoice.journal_id.id})
        reversal.reverse_moves()
        staff_cn = reversal.new_move_ids
        staff_cn.invoice_line_ids.filtered(
            lambda l: l.display_type == 'product' and l.product_id != self.product1
        ).with_context(check_move_validity=False).unlink()
        staff_cn.with_context(check_move_validity=False).action_post()
        self.assertAlmostEqual(staff_cn.amount_total, PRICE_1, places=2)
        self.assertFalse(staff_cn.matched_payment_ids, 'starts unpaid')

        line = self._make_refund_line(_rest_refund(
            transactions=[_rest_txn(PRICE_1)],
            refund_lines=[_rest_refund_line(LINE_ITEM_ID_1, LINE_ITEM_GID_1, PRICE_1)],
        ))
        line._process_inbound()

        self.assertEqual(self._credit_note(), staff_cn,
                         'the refund adopts the credit note Odoo already issued')
        credit_notes = order.invoice_ids.filtered(lambda m: m.move_type == 'out_refund')
        self.assertEqual(len(credit_notes), 1,
                         'no second credit note for money already credited')
        self.assertEqual(staff_cn.luumos_shopify_refund_id, REFUND_GID)
        self.assertFalse(staff_cn.amount_residual,
                         'the adopted credit note is settled by the Shopify refund')

    # ------------------------------------------------------------------ #
    #  Monetary-only webhook refund (no line breakdown)                   #
    # ------------------------------------------------------------------ #

    def test_webhook_monetary_only_refund_credits_the_amount(self):
        """A goodwill refund carries transactions but no refund_line_items."""
        self._order_with_posted_invoice()
        line = self._make_refund_line(_rest_refund(
            transactions=[_rest_txn(20.00)],
            refund_lines=[],
        ))
        line._process_inbound()

        cn = self._credit_note()
        self.assertEqual(cn.state, 'posted')
        self.assertAlmostEqual(cn.amount_total, 20.00, places=2,
                               msg='credit only the money Shopify returned')
        self.assertFalse(cn.amount_residual)
