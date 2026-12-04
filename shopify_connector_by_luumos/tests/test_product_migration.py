# -*- coding: utf-8 -*-
"""Unit tests for the match-only product import (`_luumos_shopify_match_variant`).

The import links existing Odoo variants to Shopify by SKU / barcode without
creating anything. These tests call the per-variant matcher directly (no
network) and assert the link rules plus the sync stamps added in 18.0.2.41.0:
a matched variant carries Initial / Last Sync, an already-linked one without
the stamps is backfilled on the next run, and one that already has them is
left untouched (a match-only re-run is not a sync).
"""
from odoo.tests import TransactionCase, tagged


def _node(variant_gid, sku=None, barcode=None, inventory_item_gid=None):
    return {
        'id': variant_gid,
        'sku': sku,
        'barcode': barcode,
        'inventoryItem': {'id': inventory_item_gid} if inventory_item_gid else None,
    }


def _fresh_stats():
    return {
        'products_seen': 0, 'variants_seen': 0, 'matched': 0,
        'already_linked': 0, 'conflicts': 0,
        'skipped_no_key': 0, 'skipped_no_match': 0,
    }


@tagged('post_install', '-at_install')
class TestLuumosShopifyProductMigration(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Product Migration Test Shop',
            'company_id': cls.env.company.id,
            'luumos_shopify_shop_domain': 'product-migration-test.myshopify.com',
            'state': 'active',
        })
        cls.Product = cls.env['product.product']
        cls.Log = cls.env['luumos.shopify.log']
        cls.PRODUCT_GID = 'gid://shopify/Product/7001'

    def _match(self, node, match_field='default_code'):
        stats = _fresh_stats()
        assignments = {}
        self.instance._luumos_shopify_match_variant(
            node, self.PRODUCT_GID, match_field, stats, assignments, self.Log)
        return stats, assignments

    def _variant(self, sku, **vals):
        vals.update({'name': 'Variant %s' % sku, 'default_code': sku})
        return self.Product.create(vals)

    def test_sku_match_links_variant_and_stamps_sync_dates(self):
        variant = self._variant('MIG-001')
        gid = 'gid://shopify/ProductVariant/1'
        stats, assignments = self._match(
            _node(gid, sku='MIG-001', inventory_item_gid='gid://shopify/InventoryItem/1'))

        self.assertEqual(stats['matched'], 1)
        self.assertEqual(variant.luumos_shopify_external_id, gid)
        self.assertEqual(variant.luumos_shopify_inventory_item_id, 'gid://shopify/InventoryItem/1')
        self.assertTrue(variant.luumos_shopify_initial_sync_date, 'Initial Sync must be set on match')
        self.assertTrue(variant.luumos_shopify_last_sync_date, 'Last Sync must be set on match')
        self.assertEqual(assignments, {variant.product_tmpl_id.id: {self.PRODUCT_GID}})

    def test_already_linked_variant_without_dates_is_backfilled(self):
        gid = 'gid://shopify/ProductVariant/2'
        variant = self._variant('MIG-002', luumos_shopify_external_id=gid)
        self.assertFalse(variant.luumos_shopify_initial_sync_date)
        stats, _ = self._match(_node(gid, sku='MIG-002'))
        self.assertEqual(stats['already_linked'], 1)
        self.assertEqual(stats['matched'], 0)
        self.assertTrue(variant.luumos_shopify_initial_sync_date, 're-running the import fills the missing stamp')
        self.assertTrue(variant.luumos_shopify_last_sync_date)

    def test_already_linked_variant_with_dates_is_left_alone(self):
        gid = 'gid://shopify/ProductVariant/3'
        variant = self._variant('MIG-003', luumos_shopify_external_id=gid)
        variant._luumos_shopify_stamp_sync()
        initial, last = variant.luumos_shopify_initial_sync_date, variant.luumos_shopify_last_sync_date
        self._match(_node(gid, sku='MIG-003'))
        self.assertEqual(variant.luumos_shopify_initial_sync_date, initial)
        self.assertEqual(variant.luumos_shopify_last_sync_date, last, 'match-only re-run is not a sync')

    def test_conflicting_gid_is_kept_and_not_stamped(self):
        variant = self._variant('MIG-004', luumos_shopify_external_id='gid://shopify/ProductVariant/old')
        stats, _ = self._match(_node('gid://shopify/ProductVariant/new', sku='MIG-004'))
        self.assertEqual(stats['conflicts'], 1)
        self.assertEqual(variant.luumos_shopify_external_id, 'gid://shopify/ProductVariant/old')
        self.assertFalse(variant.luumos_shopify_initial_sync_date)

    def test_unknown_sku_is_skipped(self):
        stats, _ = self._match(_node('gid://shopify/ProductVariant/5', sku='NOPE-005'))
        self.assertEqual(stats['skipped_no_match'], 1)

    def test_missing_key_is_skipped(self):
        stats, _ = self._match(_node('gid://shopify/ProductVariant/6', sku=''))
        self.assertEqual(stats['skipped_no_key'], 1)
