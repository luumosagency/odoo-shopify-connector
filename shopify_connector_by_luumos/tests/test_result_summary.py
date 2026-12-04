# -*- coding: utf-8 -*-
"""Result-summary framework tests — network-free.

Asserts that a processed queue line records a human-readable
``luumos_shopify_result_summary``:

* product IMPORT — always an UPDATE (the import never creates a product); a
  run that changes the title spells out the field-level old→new diff
  (``title "Test Product BBB" → "Test Product BB"``); an unchanged re-import
  yields no spurious ``→`` diff;
* product export — a CREATE lists the created variants; a follow-up UPDATE with
  a variant price change reflects the pushed price;
* stock export — "Set available = N …";
* GENERIC fallback — a handler that returns only ``actual_cost`` (dict) or a
  bare int still gets a synthesised "<verb> <entity> <ref>" note.

Every client is a fake recording stub, so the handlers run end-to-end without a
live Shopify client (mirrors tests/test_product_export.py + test_stock_export.py).
"""
import json

from odoo.tests import TransactionCase, tagged


class _FakeProductClient:
    """Answers productSet / publications / publishablePublish from a canned node."""

    def __init__(self, product):
        self.product = product

    def execute(self, query, variables=None):
        if 'productSet' in query:
            return {'data': {'productSet': {'product': self.product, 'userErrors': []}}}
        if 'publications' in query:
            return {'data': {'publications': {'nodes': [{
                'id': 'gid://shopify/Publication/1',
                'name': 'Online Store',
                'catalog': {'title': 'Online Store'},
            }]}}}
        if 'publishablePublish' in query:
            return {'data': {'publishablePublish': {'userErrors': []}}}
        return {'data': {}}


class _FakeStockClient:
    """Answers inventorySetQuantities with a canned success."""

    def execute(self, query, variables=None, **kwargs):
        return {'data': {'inventorySetQuantities': {
            'inventoryAdjustmentGroup': {'createdAt': '2026-08-06T00:00:00Z',
                                         'reason': 'correction'},
            'userErrors': [],
        }}}


@tagged('post_install', '-at_install')
class TestLuumosShopifyResultSummary(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Summary Test Shop',
            'company_id': cls.env.company.id,
            'luumos_shopify_shop_domain': 'summary-test.myshopify.com',
            'state': 'active',
        })
        cls.template = cls.env['product.template'].create({
            'name': 'Summary Tote',
            'list_price': 50.0,
            'luumos_shopify_status': 'active',
        })
        cls.template.product_variant_ids.default_code = 'TOTE-1'

    def _product_node(self):
        """A productSet.product reflecting the seeded mono-variant template."""
        variant = self.template.product_variant_ids[:1]
        return {
            'id': 'gid://shopify/Product/555',
            'handle': 'summary-tote',
            'status': 'ACTIVE',
            'publishedAt': None,
            'variants': {'nodes': [{
                'id': 'gid://shopify/ProductVariant/777',
                'sku': variant.default_code,
                'selectedOptions': [],
                'inventoryItem': {'id': 'gid://shopify/InventoryItem/888',
                                  'sku': variant.default_code},
                'media': {'nodes': []},
            }]},
            'media': {'nodes': []},
        }

    def _product_line(self, external_id=None):
        queue = self.env['luumos.shopify.product.queue'].create({
            'luumos_shopify_instance_id': self.instance.id,
        })
        return self.env['luumos.shopify.product.queue.line'].create({
            'luumos_shopify_queue_id': queue.id,
            'luumos_shopify_instance_id': self.instance.id,
            'entity_type': 'product',
            'direction': 'outbound',
            'res_model': 'product.template',
            'res_id': self.template.id,
            'external_id': external_id or None,
        })

    # -- product import fixtures --------------------------------------- #

    def _import_body(self, title, tags=None, handle='test-product-bb'):
        """A thin products webhook body (GraphQL-shaped) for the import path."""
        return {
            'admin_graphql_api_id': 'gid://shopify/Product/9001',
            'title': title,
            'handle': handle,
            'status': 'ACTIVE',
            'tags': tags or [],
            'variants': {'nodes': [{
                'id': 'gid://shopify/ProductVariant/9101',
                'sku': 'TP-IMP-1',
                'inventoryItem': {'id': 'gid://shopify/InventoryItem/9201'},
            }]},
        }

    def _patch_product_hydrate(self):
        """Feed the fixture body straight back as the hydrated entity.

        A product line never reads a products/* webhook body — it
        fetches by GID over GraphQL, because the REST-shaped body silently
        misparsed. This suite is about result summaries, not hydration, so
        short-circuit the fetch the same way `test_product_import` does.
        """
        Line = self.env['luumos.shopify.product.queue.line']
        self.patch(type(Line), '_luumos_shopify_hydrate',
                   lambda line: json.loads(line.payload)['body'])

    def _product_import_line(self, body, topic='products/update'):
        queue = self.env['luumos.shopify.product.queue'].create({
            'luumos_shopify_instance_id': self.instance.id,
        })
        return self.env['luumos.shopify.product.queue.line'].create({
            'luumos_shopify_queue_id': queue.id,
            'luumos_shopify_instance_id': self.instance.id,
            'entity_type': 'product',
            'direction': 'inbound',
            'external_id': body.get('admin_graphql_api_id'),
            'payload': json.dumps({'topic': topic, 'body': body}),
        })

    # -- tests --------------------------------------------------------- #

    def test_product_import_field_diff(self):
        """The reporter's exact case: a title change is reported as an
        old→new field diff, and an unchanged re-import shows no spurious diff."""
        self._patch_product_hydrate()
        # The import never creates: seed the Odoo product the
        # body's variant SKU will match, so the first run is an update too.
        # Seed the Shopify-owned fields at the values the body carries, so the
        # baseline run has genuinely nothing to diff — otherwise it reports the
        # legitimate '' → 'active' / '' → 'test-product-bb' fills and the
        # "no spurious arrow" assertion below would be testing the wrong thing.
        seed = self.env['product.product'].create({
            'name': 'Test Product BBB',
            'default_code': 'TP-IMP-1',
        })
        seed.product_tmpl_id.write({
            'luumos_shopify_handle': 'test-product-bb',
            'luumos_shopify_status': 'active',
        })
        line = self._product_import_line(self._import_body('Test Product BBB'))
        line._luumos_shopify_mark_done(line._luumos_shopify_process())
        self.assertIn('Updated product "Test Product BBB"', line.luumos_shopify_result_summary)
        self.assertNotIn('→', line.luumos_shopify_result_summary)

        # Second import UPDATES the title BBB -> BB — the reporter's ask.
        line2 = self._product_import_line(self._import_body('Test Product BB'))
        line2._luumos_shopify_mark_done(line2._luumos_shopify_process())
        self.assertIn('Updated product "Test Product BB"', line2.luumos_shopify_result_summary)
        self.assertIn('title "Test Product BBB" → "Test Product BB"',
                      line2.luumos_shopify_result_summary)

        # Third import is IDENTICAL to the second → no spurious field diff.
        line3 = self._product_import_line(self._import_body('Test Product BB'))
        line3._luumos_shopify_mark_done(line3._luumos_shopify_process())
        self.assertIn('Updated product "Test Product BB"', line3.luumos_shopify_result_summary)
        self.assertNotIn('→', line3.luumos_shopify_result_summary)

    def test_product_export_create_then_update_price(self):
        """CREATE lists the new variant; a follow-up UPDATE after a price change
        reflects the pushed price on the SAME variant."""
        fake = _FakeProductClient(self._product_node())
        self.patch(type(self.instance), '_luumos_shopify_get_client', lambda inst: fake)

        # CREATE — no external id yet.
        line = self._product_line()
        line._luumos_shopify_mark_done(line._luumos_shopify_process())
        self.assertIn('Created product "Summary Tote"', line.luumos_shopify_result_summary)
        self.assertIn('new variant TOTE-1 created', line.luumos_shopify_result_summary)

        # UPDATE — the variant now carries a Shopify GID; change price 50 -> 55.
        self.template.list_price = 55.0
        line2 = self._product_line(external_id='gid://shopify/Product/555')
        line2._luumos_shopify_mark_done(line2._luumos_shopify_process())
        self.assertIn('Updated product "Summary Tote"', line2.luumos_shopify_result_summary)
        self.assertIn('variant TOTE-1 price 55.00', line2.luumos_shopify_result_summary)

    def test_stock_export_summary(self):
        product = self.env['product.product'].create({
            'name': 'Summary Widget',
            'type': 'consu',
            'is_storable': True,
            'default_code': 'SUM-1',
            'luumos_shopify_inventory_item_id': 'gid://shopify/InventoryItem/999',
        })
        queue = self.env['luumos.shopify.stock.queue'].create({
            'luumos_shopify_instance_id': self.instance.id,
        })
        line = self.env['luumos.shopify.stock.queue.line'].create({
            'luumos_shopify_queue_id': queue.id,
            'luumos_shopify_instance_id': self.instance.id,
            'entity_type': 'stock',
            'direction': 'outbound',
            'res_model': 'product.product',
            'res_id': product.id,
            'external_id': 'gid://shopify/Location/321',
            'payload': json.dumps({'available_quantity': 7}),
        })
        self.patch(type(self.instance), '_luumos_shopify_get_client', lambda inst: _FakeStockClient())

        line._luumos_shopify_mark_done(line._luumos_shopify_process())
        self.assertIn('Set available = 7', line.luumos_shopify_result_summary)
        self.assertIn('SUM-1', line.luumos_shopify_result_summary)

    def test_generic_fallback_when_handler_returns_only_cost(self):
        """A handler result with only actual_cost (or a bare int) still records a
        generic "<verb> <entity> <ref>" note — every object type gets something."""
        queue = self.env['luumos.shopify.stock.queue'].create({
            'luumos_shopify_instance_id': self.instance.id,
        })
        line = self.env['luumos.shopify.stock.queue.line'].create({
            'luumos_shopify_queue_id': queue.id,
            'luumos_shopify_instance_id': self.instance.id,
            'entity_type': 'stock',
            'direction': 'outbound',
            'external_id': 'gid://shopify/Location/1',
        })
        # Dict carrying only a cost → generic fallback fills the summary.
        line._luumos_shopify_mark_done({'actual_cost': 5})
        self.assertTrue(line.luumos_shopify_result_summary)
        self.assertIn('stock', line.luumos_shopify_result_summary)
        self.assertIn('gid://shopify/Location/1', line.luumos_shopify_result_summary)

        # A bare int (older shape) is tolerated and still sets a note.
        line2 = self.env['luumos.shopify.stock.queue.line'].create({
            'luumos_shopify_queue_id': queue.id,
            'luumos_shopify_instance_id': self.instance.id,
            'entity_type': 'stock',
            'direction': 'outbound',
            'external_id': 'gid://shopify/Location/2',
        })
        line2._luumos_shopify_mark_done(0)
        self.assertTrue(line2.luumos_shopify_result_summary)
        self.assertIn('gid://shopify/Location/2', line2.luumos_shopify_result_summary)
