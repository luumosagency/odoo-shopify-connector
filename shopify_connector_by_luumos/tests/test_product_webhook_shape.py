# -*- coding: utf-8 -*-
"""A products/* webhook body must not be read as GraphQL.

Shopify delivers products/create and products/update with a REST-shaped body.
The import handler is written against the GraphQL shape, and the two only
partly coincide — which is what made this hard to see:

* ``media`` / ``images`` are LISTS in the webhook body and ``{nodes: [...]}``
  in GraphQL, so the image step raised "'list' object has no attribute 'get'"
  and dead-lettered the line;
* ``published_at`` was read as ``publishedAt`` — silently False;
* a variant's ``inventory_item_id`` was read as ``inventoryItem.id`` — silently
  not stored, and that is the field the whole stock export keys on.

The line now hydrates over GraphQL and reads one shape only. These tests pin
that, and pin the media reader's shape tolerance as the second line of defence.
"""
import json

from odoo.tests import TransactionCase, tagged

PRODUCT_GID = 'gid://shopify/Product/11000000000442'
VARIANT_GID = 'gid://shopify/ProductVariant/54000000000626'
INVENTORY_GID = 'gid://shopify/InventoryItem/56000000000810'

# A real body shape Shopify delivered, trimmed to the keys
# the handler touches. `media` and `images` as LISTS are the crash.
WEBHOOK_BODY = {
    'admin_graphql_api_id': PRODUCT_GID,
    'id': 11000000000442,
    'handle': 'short-sleeve-t-shirt',
    'title': 'Short Sleeve T-Shirt',
    'status': 'active',
    'published_at': '2026-09-29T12:29:48+02:00',
    'tags': 'spo-cs-disabled, spo-default',
    'variants': [{
        'admin_graphql_api_id': VARIANT_GID,
        'id': 54000000000626,
        'sku': 'SST001',
        'barcode': 'SST001',
        'inventory_item_id': 56000000000810,
    }],
    'images': [{'id': 74000000000186, 'src': 'https://cdn.example/x.webp'}],
    'media': [{'id': 62000000000306, 'media_content_type': 'IMAGE'}],
}

# What the GraphQL hydrate answers for the same product.
GRAPHQL_PRODUCT = {
    'id': PRODUCT_GID,
    'title': 'Short Sleeve T-Shirt',
    'handle': 'short-sleeve-t-shirt',
    'status': 'ACTIVE',
    'publishedAt': '2026-09-29T10:29:48Z',
    'tags': ['spo-cs-disabled', 'spo-default'],
    'featuredMedia': {'id': 'gid://shopify/MediaImage/1'},
    'media': {'nodes': []},
    'variants': {'nodes': [{
        'id': VARIANT_GID,
        'sku': 'SST001',
        'barcode': 'SST001',
        'inventoryItem': {'id': INVENTORY_GID},
        'media': {'nodes': []},
    }]},
}


class _FakeProductClient:
    def __init__(self):
        self.calls = []

    def execute(self, query, variables=None, **kwargs):
        self.calls.append((query, variables))
        return {'data': {'product': GRAPHQL_PRODUCT}}


@tagged('post_install', '-at_install')
class TestLuumosShopifyProductWebhookShape(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Webhook Shape Shop',
            'company_id': cls.env.company.id,
            'luumos_shopify_shop_domain': 'webhook-shape.myshopify.com',
            'state': 'active',
        })
        cls.queue = cls.env['luumos.shopify.product.queue'].create({
            'luumos_shopify_instance_id': cls.instance.id,
        })
        # An Odoo variant carrying the webhook's SKU, so the import binds.
        cls.template = cls.env['product.template'].create({
            'name': 'Local T-Shirt', 'type': 'consu',
        })
        cls.template.product_variant_ids.default_code = 'SST001'

    def _make_line(self):
        return self.env['luumos.shopify.product.queue.line'].create({
            'luumos_shopify_queue_id': self.queue.id,
            'luumos_shopify_instance_id': self.instance.id,
            'entity_type': 'product',
            'direction': 'inbound',
            'external_id': PRODUCT_GID,
            'payload': json.dumps({'topic': 'products/update', 'body': WEBHOOK_BODY}),
        })

    def _patch_client(self):
        fake = _FakeProductClient()
        self.patch(type(self.instance), '_luumos_shopify_get_client', lambda inst: fake)
        return fake

    # -- the hydrate decision --------------------------------------------- #

    def test_a_webhook_body_is_never_read_as_the_entity(self):
        line = self._make_line()
        self.assertTrue(line._luumos_shopify_force_full_fetch)
        fake = self._patch_client()
        data = line._luumos_shopify_hydrate()
        # It went to Shopify rather than trusting the REST body.
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(fake.calls[0][1], {'id': PRODUCT_GID})
        self.assertEqual(data['id'], PRODUCT_GID)
        self.assertIn('nodes', data['variants'])

    def test_the_import_no_longer_raises_on_the_webhook_shape(self):
        line = self._make_line()
        self._patch_client()
        result = line._process_inbound()
        self.assertTrue(result['summary'])

    def test_the_inventory_item_gid_is_stored(self):
        # Without this the variant can never export its stock (the stock
        # export keys on luumos_shopify_inventory_item_id).
        line = self._make_line()
        self._patch_client()
        line._process_inbound()
        variant = self.env['product.product'].search(
            [('default_code', '=', 'SST001')], limit=1)
        self.assertEqual(variant.luumos_shopify_external_id, VARIANT_GID)
        self.assertEqual(variant.luumos_shopify_inventory_item_id, INVENTORY_GID)

    def test_the_published_date_is_stored(self):
        line = self._make_line()
        self._patch_client()
        line._process_inbound()
        template = self.env['product.template'].search(
            [('luumos_shopify_external_id', '=', PRODUCT_GID)], limit=1)
        self.assertTrue(template.luumos_shopify_published_at)

    def test_a_deleted_product_says_so(self):
        line = self._make_line()
        fake = self._patch_client()
        self.patch(type(self.instance), '_luumos_shopify_get_client',
                   lambda inst: type('C', (), {
                       'execute': lambda s, q, v=None, **k: {'data': {'product': None}},
                   })())
        with self.assertRaises(ValueError) as caught:
            line._process_inbound()
        self.assertIn('may have been deleted', str(caught.exception))
        self.assertIn(PRODUCT_GID, str(caught.exception))
        self.assertEqual(len(fake.calls), 0)

    # -- the media reader's shape tolerance -------------------------------- #

    def test_a_rest_shaped_media_list_is_read_not_crashed_on(self):
        line = self._make_line()
        self.assertEqual(
            line._luumos_shopify_media_nodes(WEBHOOK_BODY),
            [{'id': 62000000000306, 'media_content_type': 'IMAGE'}])

    def test_a_graphql_media_container_is_read(self):
        line = self._make_line()
        self.assertEqual(
            line._luumos_shopify_media_nodes({'media': {'nodes': [{'id': 'a'}]}}),
            [{'id': 'a'}])

    def test_an_unexpected_media_shape_is_no_images_not_an_error(self):
        line = self._make_line()
        self.assertEqual(line._luumos_shopify_media_nodes({'media': 'oops'}), [])
        self.assertEqual(line._luumos_shopify_media_nodes({}), [])
        self.assertEqual(line._luumos_shopify_media_nodes(None), [])
        self.assertEqual(line._luumos_shopify_media_nodes([]), [])

    def test_the_image_step_survives_a_rest_body(self):
        # The exact call that raised "'list' object has no attribute 'get'".
        line = self._make_line()
        line._luumos_shopify_sync_images(self.template, WEBHOOK_BODY)
