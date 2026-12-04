# -*- coding: utf-8 -*-
"""The sale order "Shopify" smart button opens the order in the admin."""
from odoo.exceptions import UserError
from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestLuumosShopifyOrderOpenInShopify(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Open Button Shop',
            'company_id': cls.env.company.id,
            'luumos_shopify_shop_domain': 'open-button.myshopify.com',
            'luumos_shopify_currency_code': 'CHF',
            'state': 'active',
        })
        cls.partner = cls.env['res.partner'].create({'name': 'Open Button Customer'})

    def _order(self, **vals):
        return self.env['sale.order'].create(dict({'partner_id': self.partner.id}, **vals))

    def test_url_built_from_gid(self):
        order = self._order(
            luumos_shopify_instance_id=self.instance.id,
            luumos_shopify_external_id='gid://shopify/Order/6123456789012',
        )
        self.assertTrue(order.luumos_shopify_show_open_in_shopify)
        action = order.action_luumos_shopify_open_in_shopify()
        self.assertEqual(action['type'], 'ir.actions.act_url')
        self.assertEqual(action['target'], 'new')
        self.assertEqual(
            action['url'],
            'https://open-button.myshopify.com/admin/orders/6123456789012')

    def test_unlinked_order_hidden_and_refused(self):
        order = self._order()
        self.assertFalse(order.luumos_shopify_show_open_in_shopify)
        with self.assertRaises(UserError):
            order.action_luumos_shopify_open_in_shopify()
