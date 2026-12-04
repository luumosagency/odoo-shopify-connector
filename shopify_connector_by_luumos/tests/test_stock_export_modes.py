# -*- coding: utf-8 -*-
"""Stock export modes on the Manual Import/Export wizard.

Three shapes share one queue: the variants an operator lists, everything that
MOVED since a date, and a whole-location
reconcile against Shopify. The tests below pin the behaviour that is easy to
get wrong rather than the plumbing:

* Changed Since reads stock MOVES, so a delivery counts and an untouched
  variant does not — which a quant-only filter would miss.
* Full Reset queues only the figures Shopify has wrong, zeroes included, and
  queues NOTHING when the location already agrees. It never empties the
  location first, so the storefront never shows the catalogue sold out.
* An inventory item Shopify holds that no Odoo variant claims is reported and
  left alone, never zeroed.
* Dry Run reads but does not enqueue, and does not move the watermark.

Shopify is never contacted: the instance's client is patched to a fake that
answers one page of inventory levels.
"""
import json
from datetime import timedelta

from odoo import fields
from odoo.exceptions import UserError
from odoo.tests import TransactionCase, tagged

from odoo.addons.shopify_connector_by_luumos.models import luumos_shopify_stock_comparison


class _FakeClient:
    """Answers the location inventory query with canned levels, ``page_size``
    per page, so a test can make Shopify's answer span several pages."""

    def __init__(self, levels, page_size=250, untracked=(), endless=False):
        self.levels = levels
        self.page_size = page_size
        self.untracked = set(untracked)
        self.endless = endless
        self.calls = []

    def execute(self, query, variables=None, **kwargs):
        self.calls.append((query, variables))
        items = list(self.levels.items())
        start = int((variables or {}).get('cursor') or 0)
        page = items[start:start + self.page_size]
        more = self.endless or start + self.page_size < len(items)
        return {'data': {'location': {
            'id': (variables or {}).get('id'),
            'name': 'Fake Location',
            'inventoryLevels': {
                'pageInfo': {'hasNextPage': more,
                             'endCursor': str(start + self.page_size) if more else None},
                'nodes': [
                    {'id': 'gid://shopify/InventoryLevel/%d' % (start + i),
                     'quantities': [{'name': 'available', 'quantity': qty},
                                    {'name': 'on_hand', 'quantity': qty}],
                     'item': {'id': gid, 'sku': 'SKU-%d' % (start + i),
                              'tracked': gid not in self.untracked}}
                    for i, (gid, qty) in enumerate(page)
                ],
            },
        }}}


@tagged('post_install', '-at_install')
class TestLuumosShopifyStockExportModes(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Stock Modes Test Shop',
            'company_id': cls.env.company.id,
            'luumos_shopify_shop_domain': 'stock-modes-test.myshopify.com',
        })
        cls.warehouse = cls.env['stock.warehouse'].create({
            'name': 'Stock Modes WH',
            'code': 'SMWH',
            'company_id': cls.env.company.id,
        })
        cls.mapping = cls.env['luumos.shopify.location.mapping'].create({
            'luumos_shopify_instance_id': cls.instance.id,
            'luumos_shopify_location_id': 'gid://shopify/Location/62000000777',
            'luumos_shopify_location_name': 'Stock Modes Location',
            'warehouse_id': cls.warehouse.id,
            'export_stock': True,
        })
        cls.stocked = cls._variant('SM-STOCKED', 'gid://shopify/InventoryItem/7001')
        cls.empty = cls._variant('SM-EMPTY', 'gid://shopify/InventoryItem/7002')
        cls.quiet = cls._variant('SM-QUIET', 'gid://shopify/InventoryItem/7003')
        cls._set_on_hand(cls.stocked, 5)

    @classmethod
    def _variant(cls, code, item_gid):
        return cls.env['product.product'].create({
            'name': 'Stock Modes %s' % code,
            'type': 'consu',
            'is_storable': True,
            'default_code': code,
            'luumos_shopify_inventory_item_id': item_gid,
        })

    @classmethod
    def _set_on_hand(cls, variant, quantity):
        quant = cls.env['stock.quant'].with_context(inventory_mode=True).create({
            'product_id': variant.id,
            'location_id': cls.warehouse.lot_stock_id.id,
            'inventory_quantity': quantity,
        })
        quant.action_apply_inventory()
        return quant

    def _wizard(self, **values):
        base = {
            'luumos_shopify_instance_id': self.instance.id,
            'operation': 'stock',
            'direction': 'outbound',
        }
        base.update(values)
        return self.env['luumos.shopify.manual.operation.wizard'].create(base)

    def _patch_levels(self, levels, **options):
        fake = _FakeClient(levels, **options)
        self.patch(type(self.instance), '_luumos_shopify_get_client', lambda inst: fake)
        return fake

    def _queued(self, lines):
        """{variant: pushed quantity} for a set of queue lines."""
        return {
            self.env['product.product'].browse(line.res_id): json.loads(line.payload)['available_quantity']
            for line in lines
        }

    # -- Changed Since -------------------------------------------------- #

    def test_a_delivery_makes_its_variant_changed(self):
        """Stock MOVES are read, so a shipped picking counts on its own.

        A quant-only filter would miss this: delivering goods changes what is
        on hand without anybody touching an inventory adjustment.
        """
        shipped = self._variant('SM-SHIPPED', 'gid://shopify/InventoryItem/7004')
        self._set_on_hand(shipped, 2)
        move = self.env['stock.move'].create({
            'name': 'Stock Modes out',
            'product_id': shipped.id,
            'product_uom_qty': 1,
            'location_id': self.warehouse.lot_stock_id.id,
            'location_dest_id': self.env.ref('stock.stock_location_customers').id,
            'company_id': self.env.company.id,
        })
        move._action_confirm()
        move._action_assign()
        move.picked = True
        move._action_done()
        self.assertEqual(move.state, 'done')
        wizard = self._wizard(
            stock_mode='update',
            export_stock_from=fields.Datetime.now() - timedelta(hours=1),
        )
        moved = wizard._luumos_shopify_stock_moved_variants(self.mapping, wizard.export_stock_from)
        self.assertIn(shipped, moved)

    def test_an_untouched_variant_is_not_pushed(self):
        wizard = self._wizard(
            stock_mode='update',
            export_stock_from=fields.Datetime.now() + timedelta(hours=1),
        )
        moved = wizard._luumos_shopify_stock_moved_variants(self.mapping, wizard.export_stock_from)
        self.assertNotIn(self.quiet, moved)

    def test_a_variant_shopify_cannot_receive_is_skipped(self):
        """No inventory item id means there is no level to set."""
        orphan = self._variant('SM-ORPHAN', False)
        self._set_on_hand(orphan, 3)
        wizard = self._wizard(
            stock_mode='update',
            export_stock_from=fields.Datetime.now() - timedelta(hours=1),
        )
        moved = wizard._luumos_shopify_stock_moved_variants(self.mapping, wizard.export_stock_from)
        self.assertNotIn(orphan, moved)

    def test_a_changed_run_moves_the_watermark(self):
        self.mapping.luumos_shopify_last_stock_export = False
        wizard = self._wizard(
            stock_mode='update',
            export_stock_from=fields.Datetime.now() - timedelta(days=1),
        )
        wizard._luumos_shopify_wizard_stock_outbound(self.instance)
        self.assertTrue(self.mapping.luumos_shopify_last_stock_export)

    def test_a_cleared_date_continues_from_the_last_run(self):
        watermark = fields.Datetime.now() - timedelta(hours=6)
        self.mapping.luumos_shopify_last_stock_export = watermark
        wizard = self._wizard(stock_mode='update', export_stock_from=False)
        self.assertEqual(wizard._luumos_shopify_stock_since(self.mapping), watermark)

    def test_a_first_run_without_a_date_refuses(self):
        """No silent fallback to thirty days; say so instead."""
        self.mapping.luumos_shopify_last_stock_export = False
        wizard = self._wizard(stock_mode='update', export_stock_from=False)
        with self.assertRaises(UserError):
            wizard._luumos_shopify_stock_since(self.mapping)

    # -- Full Reset ----------------------------------------------------- #

    def test_reset_pushes_only_what_shopify_has_wrong(self):
        self._patch_levels({
            self.stocked.luumos_shopify_inventory_item_id: 5,    # agrees — leave alone
            self.empty.luumos_shopify_inventory_item_id: 4,      # Shopify thinks 4, Odoo 0
        })
        wizard = self._wizard(stock_mode='reset', location_mapping_id=self.mapping.id)
        lines, summary = wizard._luumos_shopify_wizard_stock_outbound(self.instance)
        pushed = self._queued(lines)
        self.assertEqual(pushed, {self.empty: 0})

    def test_reset_zeroes_what_odoo_no_longer_stocks(self):
        """The point of the operator's "delete all stock", without the blackout.

        Shopify shows 9 of a variant Odoo has none of, so a zero goes out —
        while the variant Odoo does stock is pushed in the same pass rather
        than being emptied first and restored afterwards.
        """
        self._patch_levels({self.empty.luumos_shopify_inventory_item_id: 9})
        wizard = self._wizard(stock_mode='reset', location_mapping_id=self.mapping.id)
        lines, _summary = wizard._luumos_shopify_wizard_stock_outbound(self.instance)
        self.assertEqual(self._queued(lines), {self.empty: 0, self.stocked: 5})

    def test_reset_queues_nothing_when_the_location_agrees(self):
        self._patch_levels({
            self.stocked.luumos_shopify_inventory_item_id: 5,
            self.empty.luumos_shopify_inventory_item_id: 0,
            self.quiet.luumos_shopify_inventory_item_id: 0,
        })
        wizard = self._wizard(stock_mode='reset', location_mapping_id=self.mapping.id)
        lines, _summary = wizard._luumos_shopify_wizard_stock_outbound(self.instance)
        self.assertFalse(lines)

    def test_reset_activates_a_variant_not_yet_stocked_there(self):
        """Absent from Shopify but in stock in Odoo: push, do not skip."""
        self._patch_levels({})
        wizard = self._wizard(stock_mode='reset', location_mapping_id=self.mapping.id)
        lines, _summary = wizard._luumos_shopify_wizard_stock_outbound(self.instance)
        self.assertEqual(self._queued(lines), {self.stocked: 5})

    def test_reset_leaves_an_item_odoo_does_not_know_alone(self):
        self._patch_levels({
            'gid://shopify/InventoryItem/999999': 12,
            self.stocked.luumos_shopify_inventory_item_id: 5,
        })
        wizard = self._wizard(stock_mode='reset', location_mapping_id=self.mapping.id)
        lines, summary = wizard._luumos_shopify_wizard_stock_outbound(self.instance)
        self.assertFalse(lines)
        self.assertIn('not known to Odoo', summary)

    def test_reset_reads_every_page_of_the_location(self):
        """The old reader stopped at 5,000 levels — half a large
        location — and took every level it had not read for a missing one."""
        filler = {'gid://shopify/InventoryItem/8%05d' % i: 0 for i in range(5)}
        filler[self.stocked.luumos_shopify_inventory_item_id] = 5    # on the last page
        fake = self._patch_levels(filler, page_size=2)
        wizard = self._wizard(stock_mode='reset', location_mapping_id=self.mapping.id)
        lines, summary = wizard._luumos_shopify_wizard_stock_outbound(self.instance)
        self.assertEqual(len(fake.calls), 3)
        self.assertFalse(lines)
        self.assertIn('0 of 6 level(s) off', summary)

    def test_reset_stops_a_location_it_could_not_read_whole(self):
        self.patch(luumos_shopify_stock_comparison, 'MAX_PAGES', 2)
        self._patch_levels({self.empty.luumos_shopify_inventory_item_id: 4},
                           page_size=1, endless=True)
        wizard = self._wizard(stock_mode='reset', location_mapping_id=self.mapping.id)
        lines, summary = wizard._luumos_shopify_wizard_stock_outbound(self.instance)
        self.assertFalse(lines)
        self.assertIn('cut short', summary)

    def test_reset_covers_an_archived_variant(self):
        """Archived in Odoo but still on Shopify: ours, not "unknown"."""
        self.empty.active = False
        self._patch_levels({
            self.stocked.luumos_shopify_inventory_item_id: 5,
            self.empty.luumos_shopify_inventory_item_id: 3,
        })
        wizard = self._wizard(stock_mode='reset', location_mapping_id=self.mapping.id)
        lines, summary = wizard._luumos_shopify_wizard_stock_outbound(self.instance)
        self.assertEqual(self._queued(lines), {self.empty: 0})
        self.assertNotIn('not known to Odoo', summary)

    def test_reset_leaves_an_untracked_item_alone(self):
        self._patch_levels(
            {self.stocked.luumos_shopify_inventory_item_id: 5,
             self.empty.luumos_shopify_inventory_item_id: 7},
            untracked=[self.empty.luumos_shopify_inventory_item_id])
        wizard = self._wizard(stock_mode='reset', location_mapping_id=self.mapping.id)
        lines, _summary = wizard._luumos_shopify_wizard_stock_outbound(self.instance)
        self.assertFalse(lines)

    # -- Dry run and location scoping ----------------------------------- #

    def test_a_dry_run_reports_without_queueing(self):
        self._patch_levels({self.empty.luumos_shopify_inventory_item_id: 4})
        self.mapping.luumos_shopify_last_stock_export = False
        wizard = self._wizard(
            stock_mode='reset', location_mapping_id=self.mapping.id,
            stock_dry_run=True)
        lines, summary = wizard._luumos_shopify_wizard_stock_outbound(self.instance)
        self.assertFalse(lines)
        self.assertIn('Dry run', summary)
        self.assertFalse(self.mapping.luumos_shopify_last_stock_export)

    def test_an_empty_location_means_every_exporting_location(self):
        """No location picked means every exporting location is looped."""
        wizard = self._wizard(stock_mode='update')
        self.assertIn(self.mapping, wizard._luumos_shopify_stock_mappings(self.instance))

    def test_a_location_with_export_stock_off_is_left_out(self):
        self.mapping.export_stock = False
        wizard = self._wizard(stock_mode='update')
        with self.assertRaises(UserError):
            wizard._luumos_shopify_stock_mappings(self.instance)
