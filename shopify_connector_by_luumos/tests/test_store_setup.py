# -*- coding: utf-8 -*-
"""Adding a store and getting it running.

* Whatever form of the store address a merchant pastes ends up as
  ``my-shop.myshopify.com``; anything that is not a Shopify address is
  refused with a message that says where to find the right one.
* Add a Store creates the store and goes to Shopify's approval page in the
  same tab, or creates it unconnected when the Shopify app is not set up yet.
* The setup checklist reads every step from the store's real state.
"""
from odoo.exceptions import UserError, ValidationError
from odoo.tests import TransactionCase, tagged

from ..models.luumos_shopify_instance import (
    LUUMOS_SHOPIFY_SETUP_STEPS, luumos_shopify_normalize_shop_domain,
)

PARAM = 'shopify_connector_by_luumos.%s'


@tagged('post_install', '-at_install')
class TestLuumosShopifyStoreSetup(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.Param = cls.env['ir.config_parameter'].sudo()
        cls.Store = cls.env['luumos.shopify.instance']
        cls.Wizard = cls.env['luumos.shopify.store.add.wizard']
        for key in ('sync_order', 'sync_fulfillment', 'sync_stock', 'sync_product',
                    'sync_customer'):
            cls.Param.set_param(PARAM % key, False)
        cls.Param.set_param('web.base.url', 'https://odoo.example.com')

    def _app(self, ready=True):
        self.Param.set_param(PARAM % 'oauth_client_id', 'client-id' if ready else False)
        self.Param.set_param(PARAM % 'oauth_client_secret', 'client-secret' if ready else False)

    # -- the store address ------------------------------------------------- #

    def test_every_form_of_the_address_becomes_the_myshopify_domain(self):
        for pasted in ('my-shop', 'My-Shop.myshopify.com', ' my-shop.myshopify.com ',
                       'https://my-shop.myshopify.com/', 'https://my-shop.myshopify.com/admin/orders',
                       'admin.shopify.com/store/my-shop',
                       'https://admin.shopify.com/store/my-shop/products?x=1'):
            self.assertEqual(luumos_shopify_normalize_shop_domain(pasted),
                             'my-shop.myshopify.com', pasted)

    def test_a_store_saves_the_cleaned_address(self):
        store = self.Store.create({'name': 'Clean', 'luumos_shopify_shop_domain':
                                   'https://Clean-Shop.myshopify.com/'})
        self.assertEqual(store.luumos_shopify_shop_domain, 'clean-shop.myshopify.com')
        store.luumos_shopify_shop_domain = 'admin.shopify.com/store/renamed-shop'
        self.assertEqual(store.luumos_shopify_shop_domain, 'renamed-shop.myshopify.com')

    def test_a_storefront_domain_is_refused(self):
        with self.assertRaisesRegex(ValidationError, 'myshopify.com'):
            self.Store.create({'name': 'Custom', 'luumos_shopify_shop_domain': 'www.my-shop.ch'})

    # -- Add a Store ------------------------------------------------------- #

    def test_add_and_connect_goes_to_shopify_in_the_same_tab(self):
        self._app()
        wizard = self.Wizard.create({'shop_address': 'https://dance-floor.myshopify.com/'})
        self.assertTrue(wizard.app_ready)
        action = wizard.action_add_and_connect()
        store = self.Store.search([('luumos_shopify_shop_domain', '=', 'dance-floor.myshopify.com')])
        self.assertEqual(store.name, 'Dance Floor')
        self.assertEqual(store.state, 'pending_install')
        self.assertEqual(action['type'], 'ir.actions.act_url')
        self.assertEqual(action['target'], 'self')
        self.assertTrue(action['url'].startswith(
            'https://dance-floor.myshopify.com/admin/oauth/authorize?client_id=client-id'))

    def test_without_the_app_the_store_is_added_unconnected(self):
        self._app(ready=False)
        wizard = self.Wizard.create({'shop_address': 'quiet-shop', 'name': 'Quiet'})
        self.assertFalse(wizard.app_ready)
        with self.assertRaises(UserError):
            wizard.action_add_and_connect()
        action = self.Wizard.create({'shop_address': 'quiet-shop', 'name': 'Quiet'}).action_add_only()
        store = self.Store.browse(action['res_id'])
        self.assertEqual((store.name, store.luumos_shopify_shop_domain),
                         ('Quiet', 'quiet-shop.myshopify.com'))

    def test_a_store_cannot_be_added_twice(self):
        self.Wizard.create({'shop_address': 'twice-shop'}).action_add_only()
        with self.assertRaisesRegex(UserError, 'already added'):
            self.Wizard.create({'shop_address': 'twice-shop.myshopify.com'}).action_add_only()

    def test_a_wrong_address_is_explained(self):
        with self.assertRaisesRegex(UserError, 'Settings > Domains'):
            self.Wizard.create({'shop_address': 'www.my-shop.ch'}).action_add_only()

    # -- setup checklist --------------------------------------------------- #

    def test_the_checklist_follows_the_store(self):
        self._app(ready=False)
        store = self.Store.create({'name': 'Steps', 'luumos_shopify_shop_domain': 'steps-shop'})

        def done():
            store.invalidate_recordset()
            return {step for step in LUUMOS_SHOPIFY_SETUP_STEPS
                    if store[f'luumos_shopify_setup_{step}']}

        self.assertEqual(done(), set())
        self.assertEqual(store.luumos_shopify_setup_progress, '0 of 7 done')

        self._app()
        store.state = 'active'
        self.assertEqual(done(), {'app', 'connected'})

        mapping = self.env['luumos.shopify.location.mapping'].create({
            'luumos_shopify_instance_id': store.id,
            'luumos_shopify_location_id': 'gid://shopify/Location/1',
        })
        self.assertNotIn('locations', done())
        mapping.warehouse_id = self.env['stock.warehouse'].search(
            [('company_id', '=', self.env.company.id)], limit=1)
        self.assertIn('locations', done())

        gateway = self.env['luumos.shopify.payment.gateway'].create({
            'luumos_shopify_instance_id': store.id,
            'luumos_shopify_gateway_code': 'shopify_payments',
        })
        self.assertNotIn('payments', done())
        gateway.journal_id = self.env['account.journal'].search(
            [('type', 'in', ('bank', 'cash')), ('company_id', '=', self.env.company.id)], limit=1)
        self.assertIn('payments', done())

        product = self.env['product.product'].create({'name': 'Practice Shoe'})
        self.env['luumos.shopify.external.id'].create({
            'luumos_shopify_instance_id': store.id,
            'res_model': 'product.product',
            'res_id': product.id,
            'external_id': 'gid://shopify/ProductVariant/7',
            'external_type': 'variant',
        })
        self.assertIn('products', done())

        self.Param.set_param(PARAM % 'sync_order', 'True')
        self.assertIn('syncs', done())

        self.env['luumos.shopify.webhook.subscription'].create({
            'luumos_shopify_instance_id': store.id,
            'topic': 'ORDERS_CREATE',
            'endpoint_url': 'https://odoo.example.com/luumos_shopify/webhook/orders_create',
            'is_active': True,
        })
        self.assertEqual(done(), set(LUUMOS_SHOPIFY_SETUP_STEPS))
        self.assertTrue(store.luumos_shopify_setup_complete)
        self.assertEqual(store.luumos_shopify_setup_progress, '7 of 7 done')

    def test_a_store_not_saved_yet_has_an_empty_checklist(self):
        draft = self.Store.new({'name': 'Draft'})
        self.assertFalse(draft.luumos_shopify_setup_products)
        self.assertFalse(draft.luumos_shopify_setup_complete)
