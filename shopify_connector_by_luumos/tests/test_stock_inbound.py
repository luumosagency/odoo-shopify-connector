# -*- coding: utf-8 -*-
"""Stock INBOUND (Shopify → Odoo) is hard-disabled.

Odoo is the stock master; stock must only flow
Odoo → Shopify. These tests pin the guardrails that stop the storefront from
overwriting Odoo on-hand:

* the class flag `_LUUMOS_SHOPIFY_INBOUND_STOCK_DISABLED` is on, and
* `_luumos_shopify_apply_on_hand` — the only method that writes on-hand — refuses to
  write while the flag is on, leaving the quant untouched.
"""
from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestLuumosShopifyStockInbound(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Stock Inbound Test Shop',
            'company_id': cls.env.company.id,
            'luumos_shopify_shop_domain': 'stock-inbound-test.myshopify.com',
        })
        cls.warehouse = cls.env['stock.warehouse'].search(
            [('company_id', '=', cls.env.company.id)], limit=1)
        cls.mapping = cls.env['luumos.shopify.location.mapping'].create({
            'luumos_shopify_instance_id': cls.instance.id,
            'luumos_shopify_location_id': 'gid://shopify/Location/62000000009',
            'warehouse_id': cls.warehouse.id,
            'import_inventory_levels': True,  # even ticked, must not import
        })
        cls.product = cls.env['product.product'].create({
            'name': 'Test Inbound Widget',
            'type': 'consu',
            'is_storable': True,
            'default_code': 'W6-INBOUND',
        })
        cls.stock_queue = cls.env['luumos.shopify.stock.queue'].create({
            'luumos_shopify_instance_id': cls.instance.id,
        })
        cls.line = cls.env['luumos.shopify.stock.queue.line'].create({
            'luumos_shopify_queue_id': cls.stock_queue.id,
            'luumos_shopify_instance_id': cls.instance.id,
            'entity_type': 'stock',
            'direction': 'inbound',
            'res_model': 'product.product',
            'res_id': cls.product.id,
        })

    def _on_hand(self):
        return self.product.with_context(
            location=self.warehouse.lot_stock_id.id).qty_available

    def test_flag_is_enabled(self):
        self.assertTrue(
            self.line._LUUMOS_SHOPIFY_INBOUND_STOCK_DISABLED,
            'Inbound stock must stay hard-disabled — Odoo is the stock master.',
        )

    def test_import_inventory_levels_defaults_off(self):
        fresh = self.env['luumos.shopify.location.mapping'].new({
            'luumos_shopify_instance_id': self.instance.id,
        })
        self.assertFalse(
            fresh.import_inventory_levels,
            'import_inventory_levels must default off (inbound is disabled).',
        )

    def test_apply_on_hand_refuses_to_write(self):
        self.assertEqual(self._on_hand(), 0.0)
        # Even called directly with a mapped product + location, the guard
        # must leave Odoo on-hand untouched.
        self.line._luumos_shopify_apply_on_hand(self.product, self.mapping, 99)
        self.assertEqual(
            self._on_hand(), 0.0,
            'Shopify → Odoo on-hand write must be refused while inbound is '
            'disabled.',
        )
