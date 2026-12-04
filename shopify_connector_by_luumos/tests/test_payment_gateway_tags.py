# -*- coding: utf-8 -*-
"""Payment gateways routed by order tag.

Shopify reports `manual` for a Wallee CH order and a Festival order alike; the
order's tag decides the journal. Asserted:

* a row whose Order Tags meet the order's tags wins, matched case-insensitively,
  from a list or from Shopify's "a, b" string;
* otherwise the row without tags; a tagged row never catches an untagged order;
* two tagged rows: the lower sequence wins when an order carries both tags;
* one untagged row per code, and no tag on two rows of one code;
* every lookup site uses it: order import, split tender, refund journal.
"""
from odoo.exceptions import ValidationError
from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestLuumosShopifyPaymentGatewayTags(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Gateway Tag Test Shop',
            'company_id': cls.env.company.id,
            'luumos_shopify_shop_domain': 'gateway-tag-test.myshopify.com',
            'luumos_shopify_currency_code': 'CHF',
        })
        Tag = cls.env['crm.tag']
        cls.tag_festival = Tag.create({'name': 'Festival'})
        cls.tag_marketing = Tag.create({'name': 'Marketingkooperation'})
        cls.Gateway = cls.env['luumos.shopify.payment.gateway']
        cls.default = cls._gateway('manual', name='Wallee Ecommerce')
        cls.festival = cls._gateway('manual', tags=cls.tag_festival, sequence=5)
        cls.marketing = cls._gateway('manual', tags=cls.tag_marketing, sequence=6)

    @classmethod
    def _gateway(cls, code, tags=None, **vals):
        return cls.Gateway.create(dict({
            'luumos_shopify_instance_id': cls.instance.id,
            'luumos_shopify_gateway_code': code,
            'luumos_shopify_order_tag_ids': [(6, 0, tags.ids if tags else [])],
        }, **vals))

    def _match(self, code, tags):
        return self.Gateway._luumos_shopify_match(self.instance, code, tags)

    # ------------------------------------------------------------------ #
    #  Matching                                                           #
    # ------------------------------------------------------------------ #

    def test_tagged_row_wins_for_its_tag(self):
        self.assertEqual(self._match('manual', ['Festival']), self.festival)
        self.assertEqual(self._match('manual', ['marketingkooperation']), self.marketing)

    def test_shopify_tag_string_is_split_and_trimmed(self):
        self.assertEqual(self._match('manual', 'channable, festival '), self.festival)

    def test_untagged_row_catches_everything_else(self):
        self.assertEqual(self._match('manual', ['Amazon']), self.default)
        self.assertEqual(self._match('manual', None), self.default)
        self.assertEqual(self._match('manual', ''), self.default)

    def test_lower_sequence_wins_when_order_has_both_tags(self):
        self.assertEqual(self._match('manual', ['Marketingkooperation', 'Festival']),
                         self.festival)

    def test_tagged_row_never_catches_an_untagged_order(self):
        only_tagged = self._gateway('Sumup', tags=self.tag_festival)
        self.assertEqual(self._match('Sumup', ['Festival']), only_tagged)
        self.assertFalse(self._match('Sumup', ['Amazon']))
        self.assertFalse(self._match('Sumup', None))

    def test_inactive_and_unknown_codes_do_not_match(self):
        self.festival.active = False
        self.assertEqual(self._match('manual', ['Festival']), self.default)
        self.assertFalse(self._match('stripe', ['Festival']))
        self.assertFalse(self._match(False, ['Festival']))

    def test_code_match_stays_exact(self):
        self.assertFalse(self._match('Manual', ['Festival']))

    # ------------------------------------------------------------------ #
    #  Constraint                                                         #
    # ------------------------------------------------------------------ #

    def test_second_untagged_row_for_a_code_is_refused(self):
        with self.assertRaises(ValidationError):
            self._gateway('manual')

    def test_tag_on_two_rows_of_a_code_is_refused(self):
        with self.assertRaises(ValidationError):
            self._gateway('manual', tags=self.tag_festival)

    def test_same_tag_on_another_code_is_fine(self):
        self._gateway('no_payment_gateway', tags=self.tag_festival)
        self._gateway('no_payment_gateway')

    def test_archived_untagged_row_does_not_block_a_new_one(self):
        self.default.active = False
        self._gateway('manual')

    # ------------------------------------------------------------------ #
    #  Lookup sites                                                       #
    # ------------------------------------------------------------------ #

    def test_order_import_routes_by_body_tags(self):
        line_model = self.env['luumos.shopify.order.queue.line']
        body = {'tags': ['Festival', 'channable'],
                'transactions': [{'kind': 'SALE', 'gateway': 'manual'}]}
        vals = {}
        mapping = line_model._luumos_shopify_apply_payment_gateway(self.instance, body, vals)
        self.assertEqual(mapping, self.festival)
        self.assertEqual(vals['luumos_shopify_payment_gateway'], 'manual')
        body['tags'] = 'Amazon'
        self.assertEqual(
            line_model._luumos_shopify_apply_payment_gateway(self.instance, body, {}), self.default)

    def test_split_tender_routes_by_order_tags(self):
        partner = self.env['res.partner'].create({'name': 'Tag Test Customer'})
        order = self.env['sale.order'].create({
            'partner_id': partner.id,
            'luumos_shopify_instance_id': self.instance.id,
            'luumos_shopify_tags': 'Marketingkooperation',
        })
        self.assertEqual(order._luumos_shopify_resolve_tender_gateway(self.instance, 'manual'),
                         self.marketing)
        order.luumos_shopify_tags = False
        self.assertEqual(order._luumos_shopify_resolve_tender_gateway(self.instance, 'manual'),
                         self.default)

    def test_refund_journal_routes_by_tags(self):
        journal = self.env['account.journal'].search([('type', '=', 'cash')], limit=1)
        if not journal:
            self.skipTest('No cash journal on this company.')
        self.festival.journal_id = journal
        mixin = self.env['luumos.shopify.payment.match.mixin']
        found, _method = mixin._luumos_shopify_gateway_journal(self.instance, 'manual', 'Festival')
        self.assertEqual(found, journal)
        found, _method = mixin._luumos_shopify_gateway_journal(self.instance, 'manual', None)
        self.assertNotEqual(found, journal)
