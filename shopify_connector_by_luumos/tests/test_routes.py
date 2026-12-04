# -*- coding: utf-8 -*-
"""The HTTP endpoints live under the module's own ``/luumos_shopify/`` prefix.

Each webhook path answers an unknown shop with the controller's own
``Unknown shop`` reply (not Odoo's 404 page), the OAuth callback answers with
its own error, and the generic ``/shopify/...`` paths that other connectors
use are not taken by this module.
"""
from odoo.tests import HttpCase, tagged

WEBHOOK_PATHS = (
    '/luumos_shopify/webhook/orders/create',
    '/luumos_shopify/webhook/customers/redact',
    '/luumos_shopify/webhook/customers/data_request',
    '/luumos_shopify/webhook/shop/redact',
    '/luumos_shopify/webhook/app/uninstalled',
)
UNKNOWN_SHOP = {'X-Shopify-Shop-Domain': 'not-configured.myshopify.com'}


@tagged('post_install', '-at_install')
class TestLuumosShopifyRoutes(HttpCase):

    def _post(self, path):
        return self.url_open(path, data=b'{}', headers=UNKNOWN_SHOP)

    def test_webhook_paths_reach_the_controller(self):
        for path in WEBHOOK_PATHS:
            with self.subTest(path=path):
                response = self._post(path)
                self.assertEqual(response.status_code, 404)
                self.assertEqual(response.text, 'Unknown shop')

    def test_generic_shopify_paths_are_left_alone(self):
        for path in ('/shopify/webhook/orders/create', '/shopify/webhook/shop/redact'):
            with self.subTest(path=path):
                response = self._post(path)
                self.assertEqual(response.status_code, 404)
                self.assertNotEqual(response.text, 'Unknown shop')
        self.assertEqual(self.url_open('/shopify/oauth/callback').status_code, 404)

    def test_oauth_callback_reaches_the_controller(self):
        response = self.url_open('/luumos_shopify/oauth/callback')
        self.assertIn(response.status_code, (400, 500))
        self.assertTrue(
            'OAuth app credentials' in response.text or 'HMAC' in response.text,
            response.text[:200])

    def test_registered_webhook_url_uses_the_prefix(self):
        self.env['ir.config_parameter'].sudo().set_param('web.base.url', 'https://odoo.example.com')
        url = self.env['luumos.shopify.instance']._luumos_shopify_webhook_endpoint_url('orders/create')
        self.assertEqual(url, 'https://odoo.example.com/luumos_shopify/webhook/orders/create')
