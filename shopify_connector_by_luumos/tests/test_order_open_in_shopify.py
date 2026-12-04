# -*- coding: utf-8 -*-
"""The sale order "Shopify" smart button opens the order in the admin."""
from odoo.exceptions import UserError
from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestShpfyOrderOpenInShopify(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.instance = cls.env['shpfy.instance'].create({
            'name': 'Open Button Shop',
            'company_id': cls.env.company.id,
            'shpfy_shop_domain': 'open-button.myshopify.com',
            'shpfy_currency_code': 'CHF',
            'state': 'active',
        })
        cls.partner = cls.env['res.partner'].create({'name': 'Open Button Customer'})

    def _order(self, **vals):
        return self.env['sale.order'].create(dict({'partner_id': self.partner.id}, **vals))

    def test_url_built_from_gid(self):
        order = self._order(
            shpfy_instance_id=self.instance.id,
            shpfy_external_id='gid://shopify/Order/6123456789012',
        )
        self.assertTrue(order.shpfy_show_open_in_shopify)
        action = order.action_shpfy_open_in_shopify()
        self.assertEqual(action['type'], 'ir.actions.act_url')
        self.assertEqual(action['target'], 'new')
        self.assertEqual(
            action['url'],
            'https://open-button.myshopify.com/admin/orders/6123456789012')

    def test_unlinked_order_hidden_and_refused(self):
        order = self._order()
        self.assertFalse(order.shpfy_show_open_in_shopify)
        with self.assertRaises(UserError):
            order.action_shpfy_open_in_shopify()
