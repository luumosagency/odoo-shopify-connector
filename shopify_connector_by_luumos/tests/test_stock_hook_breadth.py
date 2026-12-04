# -*- coding: utf-8 -*-
"""What the stock hook fires on.

Hooking `_apply_inventory` alone would export manual adjustments but not
shipped orders — Shopify would go stale the moment a picking was validated. The
hook therefore sits on `stock.quant.write()`.

`reserved_quantity` follows what the shop actually publishes: watched
when an active instance exports Free To Use or Forecasted — figures a
reservation moves — and left out under plain On Hand, where it does not. The
config parameter still forces it on. These tests pin every side of that.
"""
import json

from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestLuumosShopifyStockHookBreadth(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Hook Breadth Shop',
            'company_id': cls.env.company.id,
            'luumos_shopify_shop_domain': 'hook-breadth.myshopify.com',
            'luumos_shopify_auto_sync_inventory': True,
            'state': 'active',
        })
        cls.env['ir.config_parameter'].sudo().set_param(
            'shopify_connector_by_luumos.sync_stock', 'True')
        cls.warehouse = cls.env['stock.warehouse'].create({
            'name': 'Breadth WH', 'code': 'BRWH',
            'company_id': cls.env.company.id})
        cls.env['luumos.shopify.location.mapping'].create({
            'luumos_shopify_instance_id': cls.instance.id,
            'luumos_shopify_location_id': 'gid://shopify/Location/62000000555',
            'warehouse_id': cls.warehouse.id,
            'export_stock': True,
        })
        cls.variant = cls.env['product.product'].create({
            'name': 'Breadth Widget', 'type': 'consu', 'is_storable': True,
            'default_code': 'BREADTH-1',
            'luumos_shopify_inventory_item_id': 'gid://shopify/InventoryItem/8801',
        })

    def _lines(self):
        return self.env['luumos.shopify.stock.queue.line'].search_count([
            ('res_id', '=', self.variant.id),
            ('res_model', '=', 'product.product'),
            ('direction', '=', 'outbound'),
        ])

    def _adjust(self, quantity):
        quant = self.env['stock.quant'].with_context(inventory_mode=True).create({
            'product_id': self.variant.id,
            'location_id': self.warehouse.lot_stock_id.id,
            'inventory_quantity': quantity,
        })
        quant.action_apply_inventory()
        return quant

    def _deliver(self, quantity):
        move = self.env['stock.move'].create({
            'name': 'breadth out',
            'product_id': self.variant.id,
            'product_uom_qty': quantity,
            'location_id': self.warehouse.lot_stock_id.id,
            'location_dest_id': self.env.ref('stock.stock_location_customers').id,
            'company_id': self.env.company.id,
        })
        move._action_confirm()
        move._action_assign()
        move.picked = True
        move._action_done()
        return move

    def _drain(self):
        """Mimic the every-minute drain cron: nothing left pending.

        Without this, `_luumos_shopify_enqueue` deliberately collapses a new request
        onto the still-pending line for the same (variant, location), so a
        test that counts lines measures the dedup rather than the hook.
        """
        self.env['luumos.shopify.stock.queue.line'].search(
            [('res_id', '=', self.variant.id)]).write({'state': 'done'})

    def _pending(self):
        return self.env['luumos.shopify.stock.queue.line'].search_count([
            ('res_id', '=', self.variant.id),
            ('state', 'not in', ('done', 'cancelled')),
        ])

    def _reserve(self, quantity):
        """Confirm and reserve WITHOUT shipping, so only reserved_quantity moves."""
        move = self.env['stock.move'].create({
            'name': 'breadth reserve',
            'product_id': self.variant.id,
            'product_uom_qty': quantity,
            'location_id': self.warehouse.lot_stock_id.id,
            'location_dest_id': self.env.ref('stock.stock_location_customers').id,
            'company_id': self.env.company.id,
        })
        move._action_confirm()
        move._action_assign()
        return move

    def test_an_adjustment_still_exports(self):
        self._adjust(10)
        self.assertEqual(self._lines(), 1)

    def test_a_delivery_now_exports_too(self):
        """Regression: this used to queue nothing at all."""
        self._adjust(10)
        self._drain()
        self._deliver(3)
        self.assertEqual(self._pending(), 1)

    def test_a_delivery_pushes_the_quantity_left_not_the_queued_one(self):
        """Newest-wins: the payload is advisory, the push re-reads.

        The adjustment's line is still pending, so the delivery collapses onto
        it and the payload keeps saying 10 — but what goes to Shopify is read
        at process time, so it is 7.
        """
        self._adjust(10)
        self._deliver(3)
        line = self.env['luumos.shopify.stock.queue.line'].search(
            [('res_id', '=', self.variant.id), ('direction', '=', 'outbound')],
            order='id desc', limit=1)
        self.assertEqual(json.loads(line.payload)['available_quantity'], 10)
        self.assertEqual(
            line._luumos_shopify_stock_target_quantity(self.instance, self.variant, 10), 7)

    def test_an_adjustment_queues_once_not_twice(self):
        """write() and _apply_inventory must not both fire for one adjustment."""
        self._adjust(10)
        self.assertEqual(self._lines(), 1)

    def _receive(self, quantity):
        move = self.env['stock.move'].create({
            'name': 'breadth in',
            'product_id': self.variant.id,
            'product_uom_qty': quantity,
            'location_id': self.env.ref('stock.stock_location_suppliers').id,
            'location_dest_id': self.warehouse.lot_stock_id.id,
            'company_id': self.env.company.id,
        })
        move._action_confirm()
        move._action_assign()
        move.picked = True
        move._action_done()
        return move

    def test_a_receipt_into_an_empty_location_exports(self):
        """The first receipt CREATES the quant — write never fires.

        Without this, variants received in Odoo stayed at 0 on Shopify when
        they were booked into a location that had no quant yet.
        """
        self.assertFalse(self.env['stock.quant'].search([
            ('product_id', '=', self.variant.id),
            ('location_id', '=', self.warehouse.lot_stock_id.id)]))
        self._receive(2)
        self.assertEqual(self._pending(), 1)
        line = self.env['luumos.shopify.stock.queue.line'].search(
            [('res_id', '=', self.variant.id), ('direction', '=', 'outbound')])
        self.assertEqual(
            line._luumos_shopify_stock_target_quantity(self.instance, self.variant, 0), 2)

    def test_a_second_receipt_still_exports(self):
        self._receive(2)
        self._drain()
        self._receive(3)
        self.assertEqual(self._pending(), 1)

    def test_an_unrelated_write_exports_nothing(self):
        quant = self._adjust(10)
        self._drain()
        quant.write({'inventory_date': '2026-01-01'})
        self.assertEqual(self._pending(), 0)

    def test_a_reservation_exports_when_free_to_use_is_published(self):
        """The default. Free To Use is on-hand minus reserved, so reserving
        four units lowers what the storefront may offer."""
        self.assertEqual(self.instance.luumos_shopify_stock_field, 'free_qty')
        self._adjust(10)
        self._drain()
        self._reserve(4)
        self.assertEqual(self._pending(), 1)

    def test_a_reservation_is_ignored_when_on_hand_is_published(self):
        """On Hand counts reserved units too, so nothing Shopify shows moved."""
        self.instance.luumos_shopify_stock_field = 'qty_available'
        self._adjust(10)
        self._drain()
        self._reserve(4)
        self.assertEqual(self._pending(), 0)

    def test_an_inactive_shop_does_not_widen_the_hook(self):
        """Only shops actually publishing count — a draft instance set to Free
        To Use must not make every reservation enqueue."""
        self.instance.luumos_shopify_stock_field = 'qty_available'
        self.env['luumos.shopify.instance'].create({
            'name': 'Draft Free-To-Use Shop',
            'company_id': self.env.company.id,
            'luumos_shopify_shop_domain': 'draft-free-to-use.myshopify.com',
            'luumos_shopify_stock_field': 'free_qty',
        })
        self.assertNotIn(
            'reserved_quantity',
            self.env['stock.quant']._luumos_shopify_stock_watched_fields())

    def test_the_parameter_forces_reservations_on(self):
        """For widening the hook without changing what is published."""
        self.instance.luumos_shopify_stock_field = 'qty_available'
        self._adjust(10)
        self.env['ir.config_parameter'].sudo().set_param(
            'shopify_connector_by_luumos.stock_hook_watch_reserved', 'True')
        self._drain()
        self._reserve(4)
        self.assertEqual(self._pending(), 1)

    def test_the_parameter_reads_falsey_strings_as_off(self):
        self.instance.luumos_shopify_stock_field = 'qty_available'
        Quant = self.env['stock.quant']
        Param = self.env['ir.config_parameter'].sudo()
        for value in ('', '0', 'False', 'false', 'no', 'off'):
            Param.set_param('shopify_connector_by_luumos.stock_hook_watch_reserved', value)
            self.assertNotIn(
                'reserved_quantity', Quant._luumos_shopify_stock_watched_fields(),
                'value %r should read as off' % value)
