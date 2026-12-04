# -*- coding: utf-8 -*-
"""The payment lands in the currency the customer was charged in.

Observed case: an EUR Shopify order imported as an EUR sale order and an
EUR invoice, but the registered payment was CHF. The cause is not ours and not
visible: ``account.payment.register._compute_currency_id`` is
``journal_id.currency_id or source_currency_id or company_currency``, so a
gateway journal whose Currency is pinned wins over the invoice it is settling.
The invoice still reads paid, which is why nobody notices — but the money leg
sits in the wrong currency and an exchange difference is invented at import time.

Asserted here:

* a foreign-currency order pays in its own currency on an unpinned journal
  (the behaviour that already worked — a regression guard);
* it pays in its own currency even when the journal is pinned to CHF;
* a home-currency order is unaffected;
* a split tender settles each tender in the invoice currency;
* invoices in two currencies are left to Odoo's own per-batch handling.
"""
from odoo.tests import TransactionCase, tagged

GATEWAY_CODE = 'shopify_payments'
GIFT_CARD_CODE = 'gift_card'


@tagged('post_install', '-at_install')
class TestLuumosShopifyPaymentCurrency(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.company = cls.env.company
        cls.chf = cls.company.currency_id

        cls.eur = cls.env.ref('base.EUR')
        cls.eur.active = True
        cls.env['res.currency.rate'].create({
            'currency_id': cls.eur.id,
            'company_id': cls.company.id,
            'name': '2026-01-01',
            'rate': 1.07,
        })

        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Payment Currency Test Shop',
            'company_id': cls.company.id,
            'luumos_shopify_shop_domain': 'payment-currency-test.myshopify.com',
            'luumos_shopify_currency_code': 'CHF',
        })
        cls.partner = cls.env['res.partner'].create({
            'name': 'Amélie Rousseau',
            'email': 'amelie.rousseau@example.fr',
            'customer_rank': 1,
        })
        cls.product = cls.env['product.product'].create({
            'name': 'Latin Dance Shoe - Tan',
            'default_code': 'SHOE-TAN',
            'type': 'consu',
            'invoice_policy': 'order',
            'list_price': 120.0,
            'taxes_id': [(6, 0, [])],
        })
        cls.eur_pricelist = cls.env['product.pricelist'].create({
            'name': 'Shopify EUR',
            'currency_id': cls.eur.id,
            'company_id': cls.company.id,
        })

        cls.journal = cls.env['account.journal'].search([
            ('type', '=', 'bank'), ('company_id', '=', cls.company.id),
        ], limit=1)
        cls.journal2 = cls.env['account.journal'].search([
            ('type', '=', 'bank'), ('company_id', '=', cls.company.id),
            ('id', '!=', cls.journal.id),
        ], limit=1)

    def setUp(self):
        super().setUp()
        if not self.journal:
            self.skipTest('No bank journal on this company — accounting not configured.')

    # ------------------------------------------------------------------ #
    #  Helpers                                                            #
    # ------------------------------------------------------------------ #

    def _gateway(self, code=GATEWAY_CODE, journal=None):
        journal = journal or self.journal
        existing = self.env['luumos.shopify.payment.gateway'].search([
            ('luumos_shopify_instance_id', '=', self.instance.id),
            ('luumos_shopify_gateway_code', '=', code),
        ])
        existing.unlink()
        return self.env['luumos.shopify.payment.gateway'].create({
            'luumos_shopify_instance_id': self.instance.id,
            'luumos_shopify_gateway_code': code,
            'auto_create_invoice': True,
            'auto_validate_picking': False,
            'journal_id': journal.id,
        })

    def _order(self, pricelist=None, external_id='gid://shopify/Order/8800000001',
               price=120.0):
        vals = {
            'partner_id': self.partner.id,
            'company_id': self.company.id,
            'luumos_shopify_instance_id': self.instance.id,
            'luumos_shopify_external_id': external_id,
            'order_line': [(0, 0, {
                'product_id': self.product.id,
                'product_uom_qty': 1,
                'price_unit': price,
                'tax_ids': [(6, 0, [])],
            })],
        }
        if pricelist:
            vals['pricelist_id'] = pricelist.id
        return self.env['sale.order'].create(vals)

    def _invoice(self, order):
        return order.invoice_ids.filtered(lambda m: m.move_type == 'out_invoice')

    def _payments(self, invoice):
        invoice.invalidate_recordset(['matched_payment_ids'])
        return invoice.matched_payment_ids

    @staticmethod
    def _tender(gateway, amount, code, kind='SALE'):
        return {
            'id': 'gid://shopify/OrderTransaction/%s' % abs(hash((gateway, amount))),
            'kind': kind,
            'status': 'SUCCESS',
            'gateway': gateway,
            'amountSet': {'presentmentMoney': {'amount': str(amount),
                                               'currencyCode': code}},
        }

    # ------------------------------------------------------------------ #
    #  Single payment                                                     #
    # ------------------------------------------------------------------ #

    def test_a_euro_order_pays_in_euro(self):
        """Regression guard: an unpinned journal already did the right thing."""
        self.journal.currency_id = False
        order = self._order(pricelist=self.eur_pricelist)
        self.assertEqual(order.currency_id, self.eur)

        order._luumos_shopify_apply_payment_workflow(self._gateway(), 'PAID')

        invoice = self._invoice(order)
        payment = self._payments(invoice)
        self.assertEqual(invoice.currency_id, self.eur)
        self.assertEqual(payment.currency_id, self.eur)
        self.assertEqual(payment.amount, 120.0)

    def test_a_euro_order_pays_in_euro_on_a_journal_pinned_to_francs(self):
        """The reported bug: the journal must not redenominate."""
        self.journal.currency_id = self.chf
        order = self._order(pricelist=self.eur_pricelist,
                            external_id='gid://shopify/Order/8800000002')

        order._luumos_shopify_apply_payment_workflow(self._gateway(), 'PAID')

        invoice = self._invoice(order)
        payment = self._payments(invoice)
        self.assertEqual(invoice.currency_id, self.eur)
        self.assertEqual(
            payment.currency_id, self.eur,
            'the payment must follow the invoice, not the journal')
        self.assertEqual(payment.amount, 120.0,
                         'and carry the charged figure, not a converted one')
        self.assertEqual(invoice.amount_residual, 0.0)

    def test_a_franc_order_is_unaffected(self):
        self.journal.currency_id = False
        order = self._order(external_id='gid://shopify/Order/8800000003')
        self.assertEqual(order.currency_id, self.chf)

        order._luumos_shopify_apply_payment_workflow(self._gateway(), 'PAID')

        payment = self._payments(self._invoice(order))
        self.assertEqual(payment.currency_id, self.chf)
        self.assertEqual(payment.amount, 120.0)

    # ------------------------------------------------------------------ #
    #  Split tender                                                       #
    # ------------------------------------------------------------------ #

    def test_a_split_tender_settles_each_leg_in_euro(self):
        if not self.journal2:
            self.skipTest('No second bank journal to map the gift card to.')
        self.journal.currency_id = self.chf
        self.journal2.currency_id = self.chf
        gateway = self._gateway()
        self._gateway(code=GIFT_CARD_CODE, journal=self.journal2)
        order = self._order(pricelist=self.eur_pricelist,
                            external_id='gid://shopify/Order/8800000004')
        transactions = [
            self._tender(GIFT_CARD_CODE, 20.0, 'EUR'),
            self._tender(GATEWAY_CODE, 100.0, 'EUR'),
        ]

        order._luumos_shopify_apply_payment_workflow(gateway, 'PAID',
                                            transactions=transactions)

        invoice = self._invoice(order)
        payments = self._payments(invoice)
        self.assertEqual(len(payments), 2, 'both tenders must register')
        self.assertEqual(payments.currency_id, self.eur,
                         'every leg follows the invoice currency')
        self.assertEqual(sorted(payments.mapped('amount')), [20.0, 100.0])
        self.assertEqual(invoice.amount_residual, 0.0)

    # ------------------------------------------------------------------ #
    #  Mixed currencies are Odoo's business, not ours                     #
    # ------------------------------------------------------------------ #

    def test_two_currencies_are_left_to_odoo(self):
        """With invoices in several currencies the wizard pays each batch in its
        own currency already, so we must not pin one onto all of them."""
        order = self._order(external_id='gid://shopify/Order/8800000005')
        eur_order = self._order(pricelist=self.eur_pricelist,
                                external_id='gid://shopify/Order/8800000006')
        for rec in (order, eur_order):
            rec.action_confirm()
            rec._create_invoices()
        moves = (self._invoice(order) | self._invoice(eur_order))
        moves.action_post()

        vals = order._luumos_shopify_payment_currency_vals(moves, self.journal)

        self.assertEqual(vals, {},
                         'no currency may be forced across mixed batches')
