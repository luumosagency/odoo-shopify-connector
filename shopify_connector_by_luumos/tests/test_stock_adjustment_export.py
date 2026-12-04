# -*- coding: utf-8 -*-
"""A manual inventory adjustment must queue a stock export, or say why.

The reported symptom was that a manual adjustment in Odoo did not create a
stock export queue although stock sync was enabled on both the instance and in
settings. Every gate in the old hook returned silently, so a mis-set
toggle looked exactly like a broken hook. These tests pin down:

* the happy path — Apply on a Physical Inventory queues ONE outbound line per
  (variant, Shopify location);
* each gate that suppresses the export, and that each one now leaves a
  ``luumos.shopify.log`` warning naming the reason and the variant;
* that the pushed quantity is the LOCATION's on-hand, not the adjusted quant's
  own figure (lots / child locations used to disappear from the storefront);
* that the outbound handler re-reads the quantity at process time instead of
  trusting a payload that a later adjustment or a picking has overtaken.
"""
import json

from odoo.tests import TransactionCase, tagged


class _CountingClient:
    """Records executed (query, variables) and returns a canned success."""

    def __init__(self):
        self.calls = []

    def execute(self, query, variables=None, **kwargs):
        self.calls.append((query, variables))
        return {'data': {'inventorySetQuantities': {
            'inventoryAdjustmentGroup': {'createdAt': '2026-09-28T00:00:00Z',
                                         'reason': 'correction'},
            'userErrors': [],
        }}}


class _AdjustmentCase(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Stock Adjustment Test Shop',
            'company_id': cls.env.company.id,
            'luumos_shopify_shop_domain': 'stock-adjust-test.myshopify.com',
            'state': 'active',
            'luumos_shopify_auto_sync_inventory': True,
        })
        cls.warehouse = cls.env['stock.warehouse'].search(
            [('company_id', '=', cls.env.company.id)], limit=1)
        cls.stock_location = cls.warehouse.lot_stock_id
        cls.shelf = cls.env['stock.location'].create({
            'name': 'LUUMOS-SHOPIFY-SHELF',
            'usage': 'internal',
            'location_id': cls.stock_location.id,
        })
        cls.mapping = cls.env['luumos.shopify.location.mapping'].create({
            'luumos_shopify_instance_id': cls.instance.id,
            'luumos_shopify_location_id': 'gid://shopify/Location/99000000001',
            'luumos_shopify_location_name': 'Adjustment Test Location',
            'warehouse_id': cls.warehouse.id,
            'export_stock': True,
        })
        cls.product = cls.env['product.product'].create({
            'name': 'Adjustment Widget',
            'type': 'consu',
            'is_storable': True,
            'default_code': 'ADJ-WIDGET',
            'luumos_shopify_inventory_item_id': 'gid://shopify/InventoryItem/99000000009',
        })
        cls.env['ir.config_parameter'].sudo().set_param(
            'shopify_connector_by_luumos.sync_stock', 'True')

    # -- helpers ----------------------------------------------------------- #

    def _adjust(self, quantity, location=None, product=None):
        """Set on-hand via the inventory-mode path and Apply, as the UI does."""
        quant = self.env['stock.quant'].with_context(inventory_mode=True).create({
            'product_id': (product or self.product).id,
            'location_id': (location or self.stock_location).id,
            'inventory_quantity': quantity,
        })
        quant.action_apply_inventory()
        return quant

    def _lines(self):
        return self.env['luumos.shopify.stock.queue.line'].search([
            ('luumos_shopify_instance_id', '=', self.instance.id),
            ('direction', '=', 'outbound'),
        ])

    def _logs(self):
        return self.env['luumos.shopify.log'].search([
            ('luumos_shopify_instance_id', '=', self.instance.id),
            ('level', '=', 'warning'),
        ])

    def _payload_qty(self, line):
        return json.loads(line.payload)['available_quantity']


@tagged('post_install', '-at_install')
class TestLuumosShopifyStockAdjustmentEnqueue(_AdjustmentCase):

    def test_apply_inventory_queues_one_outbound_line(self):
        """The reported symptom: Apply must leave a stock export queue line."""
        self._adjust(7)
        lines = self._lines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines.res_model, 'product.product')
        self.assertEqual(lines.res_id, self.product.id)
        self.assertEqual(lines.external_id, self.mapping.luumos_shopify_location_id)
        self.assertEqual(lines.luumos_shopify_queue_id.trigger_source, 'hook')
        self.assertEqual(self._payload_qty(lines), 7)
        self.assertFalse(self._logs())

    def test_child_location_adjustment_pushes_the_location_total(self):
        """A quant on WH/Stock/SHELF must push the whole mapped location's stock.

        The old hook sent the adjusted quant's own available_quantity, so the
        10 already sitting on WH/Stock vanished from Shopify the moment
        somebody counted 3 onto a shelf under it.
        """
        self._adjust(10)
        self._lines().unlink()
        self._adjust(3, location=self.shelf)
        lines = self._lines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(self._payload_qty(lines), 13)

    def test_variant_without_inventory_item_is_not_queued(self):
        """A variant not listed on Shopify has nothing to set quantities on."""
        other = self.env['product.product'].create({
            'name': 'Not On Shopify', 'type': 'consu', 'is_storable': True,
        })
        self._adjust(5, product=other)
        self.assertFalse(self._lines())
        self.assertFalse(self._logs())

    def test_second_adjustment_reuses_the_pending_line(self):
        """Dedup is intentional — the handler re-reads, so one line suffices."""
        self._adjust(4)
        first = self._lines()
        self.assertEqual(len(first), 1)
        self._adjust(9)
        self.assertEqual(self._lines(), first)


@tagged('post_install', '-at_install')
class TestLuumosShopifyStockAdjustmentSkipReasons(_AdjustmentCase):
    """Every gate must SAY it stopped the export."""

    def _assert_skipped(self, reason):
        self.assertFalse(self._lines(), 'nothing should have been queued')
        logs = self._logs()
        self.assertEqual(len(logs), 1)
        self.assertIn(reason, logs.summary)
        self.assertIn('Adjustment Widget', logs.message)
        self.assertEqual(logs.direction, 'outbound')
        return logs

    def test_global_sync_stock_off_is_reported(self):
        self.env['ir.config_parameter'].sudo().set_param(
            'shopify_connector_by_luumos.sync_stock', False)
        self._adjust(6)
        log = self._assert_skipped('sync_off')
        self.assertIn('Settings', log.message)

    def test_instance_auto_sync_inventory_off_is_reported(self):
        self.instance.luumos_shopify_auto_sync_inventory = False
        self._adjust(6)
        log = self._assert_skipped('auto_sync_off')
        self.assertIn('Auto Sync Inventory', log.message)

    def test_inactive_instance_is_reported(self):
        self.instance.state = 'paused'
        self._adjust(6)
        self._assert_skipped('instance_inactive')

    def test_no_mapping_covering_the_location_is_reported(self):
        self.mapping.export_stock = False
        self._adjust(6)
        self._assert_skipped('no_mapping')

    def test_each_reason_is_logged_once_however_many_quants(self):
        """One log line per (instance, reason), naming every variant."""
        self.instance.luumos_shopify_auto_sync_inventory = False
        second = self.env['product.product'].create({
            'name': 'Second Widget', 'type': 'consu', 'is_storable': True,
            'luumos_shopify_inventory_item_id': 'gid://shopify/InventoryItem/99000000010',
        })
        quants = self.env['stock.quant'].with_context(inventory_mode=True).create([{
            'product_id': self.product.id,
            'location_id': self.stock_location.id,
            'inventory_quantity': 2,
        }, {
            'product_id': second.id,
            'location_id': self.shelf.id,
            'inventory_quantity': 3,
        }])
        quants.action_apply_inventory()
        logs = self._logs()
        self.assertEqual(len(logs), 1)
        self.assertIn('Adjustment Widget', logs.message)
        self.assertIn('Second Widget', logs.message)


@tagged('post_install', '-at_install')
class TestLuumosShopifyStockOutboundRereads(_AdjustmentCase):
    """The absolute `inventorySetQuantities` must send TODAY's number."""

    def _process(self, line):
        fake = _CountingClient()
        self.patch(type(self.instance), '_luumos_shopify_get_client', lambda inst: fake)
        result = line._process_outbound()
        self.assertEqual(len(fake.calls), 1)
        variables = fake.calls[0][1]
        return result, variables['input']['quantities'][0]['quantity']

    def test_handler_pushes_the_current_quantity_not_the_queued_one(self):
        self._adjust(5)
        line = self._lines()
        self.assertEqual(self._payload_qty(line), 5)
        # A later adjustment collapses onto the same pending line without
        # rewriting its payload — exactly the stale-payload case.
        self._adjust(12)
        self.assertEqual(self._payload_qty(line), 5)
        result, pushed = self._process(line)
        self.assertEqual(pushed, 12)
        self.assertIn('was 5 when queued', result['summary'])

    def test_unmapped_location_falls_back_to_the_queued_quantity(self):
        self._adjust(5)
        line = self._lines()
        self.mapping.unlink()
        _result, pushed = self._process(line)
        self.assertEqual(pushed, 5)
