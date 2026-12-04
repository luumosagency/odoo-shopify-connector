# -*- coding: utf-8 -*-
"""Compare Stock per Location.

Before "Sync Stock" is switched on, each mapped location is compared with
Shopify: the figure Odoo exports against Shopify's available quantity, plus the
items only one side has. These tests pin:

* a match is counted and not written, a difference is written with its sign,
* stock Odoo has at a location Shopify does not stock is "Only in Odoo",
* stock Shopify shows for an item no variant claims is "Only in Shopify",
* an untracked Shopify item is left out,
* one CSV per location lands on the chatter; the summary is on the instance
  and the mapping,
* a location whose read fails is reported without stopping the others.
"""
import base64
import csv
import io

from odoo.tests import TransactionCase, tagged

LOC_A = 'gid://shopify/Location/62000000901'
LOC_B = 'gid://shopify/Location/62000000902'
ITEM_MATCH = 'gid://shopify/InventoryItem/9901'
ITEM_ODOO_MORE = 'gid://shopify/InventoryItem/9902'
ITEM_ONLY_ODOO = 'gid://shopify/InventoryItem/9903'
ITEM_UNTRACKED = 'gid://shopify/InventoryItem/9904'
ITEM_FOREIGN = 'gid://shopify/InventoryItem/9999'


def _level(item_gid, available, on_hand=None, sku='', tracked=True):
    return {
        'quantities': [{'name': 'available', 'quantity': available},
                       {'name': 'on_hand', 'quantity': available if on_hand is None else on_hand}],
        'item': {'id': item_gid, 'sku': sku, 'tracked': tracked,
                 'variant': {'id': 'gid://shopify/ProductVariant/%s' % item_gid[-4:],
                             'displayName': 'Foreign - %s' % sku}},
    }


class _FakeClient:

    def __init__(self, pages_by_location, fail=()):
        self.pages = pages_by_location
        self.fail = fail
        self.calls = []

    def execute(self, query, variables=None, **_kw):
        self.calls.append(variables)
        location = variables['id']
        if location in self.fail:
            raise ValueError('throttled')
        pages = self.pages.get(location, [[]])
        index = int(variables.get('cursor') or 0)
        return {'data': {'location': {'id': location, 'inventoryLevels': {
            'nodes': pages[index],
            'pageInfo': {'hasNextPage': index + 1 < len(pages),
                         'endCursor': str(index + 1)},
        }}}}


@tagged('post_install', '-at_install')
class TestLuumosShopifyStockComparison(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Stock Compare Shop',
            'company_id': cls.env.company.id,
            'luumos_shopify_shop_domain': 'stock-compare.myshopify.com',
            'state': 'active',
            'luumos_shopify_stock_field': 'qty_available',
        })
        cls.wh_a = cls.env['stock.warehouse'].create({
            'name': 'Compare A', 'code': 'CMPA', 'company_id': cls.env.company.id})
        cls.wh_b = cls.env['stock.warehouse'].create({
            'name': 'Compare B', 'code': 'CMPB', 'company_id': cls.env.company.id})
        Mapping = cls.env['luumos.shopify.location.mapping']
        cls.map_a = Mapping.create({
            'luumos_shopify_instance_id': cls.instance.id, 'luumos_shopify_location_id': LOC_A,
            'luumos_shopify_location_name': 'Shop A', 'warehouse_id': cls.wh_a.id})
        cls.map_b = Mapping.create({
            'luumos_shopify_instance_id': cls.instance.id, 'luumos_shopify_location_id': LOC_B,
            'luumos_shopify_location_name': 'Shop B', 'warehouse_id': cls.wh_b.id})
        Variant = cls.env['product.product']
        cls.v_match, cls.v_more, cls.v_only, cls.v_untracked = (
            Variant.create({'name': name, 'type': 'consu', 'is_storable': True,
                            'default_code': sku, 'luumos_shopify_inventory_item_id': item})
            for name, sku, item in (
                ('Match Shoe', 'CMP-MATCH', ITEM_MATCH),
                ('More Shoe', 'CMP-MORE', ITEM_ODOO_MORE),
                ('Only Shoe', 'CMP-ONLY', ITEM_ONLY_ODOO),
                ('Untracked Shoe', 'CMP-UNTR', ITEM_UNTRACKED)))
        for variant, qty in ((cls.v_match, 4), (cls.v_more, 7), (cls.v_only, 2),
                             (cls.v_untracked, 3)):
            cls._stock(variant, cls.wh_a, qty)

    @classmethod
    def _stock(cls, variant, warehouse, quantity):
        cls.env['stock.quant'].with_context(inventory_mode=True).create({
            'product_id': variant.id,
            'location_id': warehouse.lot_stock_id.id,
            'inventory_quantity': quantity,
        })._apply_inventory()

    def _patch(self, client):
        self.patch(type(self.instance), '_luumos_shopify_get_client', lambda _self: client)

    def _shop_a(self):
        return [[
            _level(ITEM_MATCH, 4),
            _level(ITEM_ODOO_MORE, 5, on_hand=6),
        ], [
            _level(ITEM_UNTRACKED, 0, tracked=False),
            _level(ITEM_FOREIGN, 9, sku='FOREIGN-1'),
            _level('gid://shopify/InventoryItem/9998', 0, sku='FOREIGN-EMPTY'),
        ]]

    def _ours(self, result):
        return {row['sku']: row for row in result.rows
                if row['sku'].startswith(('CMP-', 'FOREIGN'))}

    def test_each_difference_is_written_with_its_side(self):
        self._patch(_FakeClient({LOC_A: self._shop_a()}))
        result = self.instance._luumos_shopify_compare_location(self.map_a)

        rows = self._ours(result)
        self.assertNotIn('CMP-MATCH', rows, 'a match is counted, not written')
        self.assertEqual(rows['CMP-MORE']['status'], 'More in Odoo')
        self.assertEqual(rows['CMP-MORE']['odoo_quantity'], 7)
        self.assertEqual(rows['CMP-MORE']['shopify_available'], 5)
        self.assertEqual(rows['CMP-MORE']['shopify_on_hand'], 6)
        self.assertEqual(rows['CMP-MORE']['difference'], -2)
        self.assertEqual(rows['CMP-ONLY']['status'], 'Only in Odoo')
        self.assertEqual(rows['CMP-ONLY']['shopify_available'], '')
        self.assertEqual(rows['FOREIGN-1']['status'], 'Only in Shopify')
        self.assertEqual(rows['FOREIGN-1']['difference'], 9)
        self.assertNotIn('CMP-UNTR', rows, 'an untracked item is left out')
        self.assertNotIn('FOREIGN-EMPTY', rows, 'an empty foreign level is not a difference')
        self.assertGreaterEqual(result.counts['match'], 1)
        self.assertEqual(result.counts['untracked'], 1)
        self.assertEqual(result.verdict, 'DIFFERENCES')

    def test_shopify_holding_more_is_its_own_status(self):
        self._patch(_FakeClient({LOC_A: [[_level(ITEM_MATCH, 10)]]}))
        rows = self._ours(self.instance._luumos_shopify_compare_location(self.map_a))
        self.assertEqual(rows['CMP-MATCH']['status'], 'More in Shopify')
        self.assertEqual(rows['CMP-MATCH']['difference'], 6)

    def test_every_location_gets_its_own_csv(self):
        self._patch(_FakeClient({LOC_A: self._shop_a(), LOC_B: [[_level(ITEM_MATCH, 1)]]}))
        self.instance._luumos_shopify_stock_comparison_run()

        message = self.instance.message_ids[:1]
        names = message.attachment_ids.mapped('name')
        self.assertEqual(len(names), 2, names)
        self.assertTrue(any('shop_a' in n for n in names))
        self.assertTrue(any('shop_b' in n for n in names))
        csv_b = next(a for a in message.attachment_ids if 'shop_b' in a.name)
        rows = list(csv.DictReader(io.StringIO(base64.b64decode(csv_b.datas).decode())))
        ours = [r for r in rows if r['sku'] == 'CMP-MATCH']
        self.assertEqual(ours[0]['status'], 'More in Shopify',
                         'Shop B has no Odoo stock for it')
        self.assertTrue(self.instance.luumos_shopify_last_stock_check_summary.startswith('DIFFERENCES'))
        self.assertIn('Shop A', self.instance.luumos_shopify_last_stock_check_summary)
        self.assertTrue(self.map_a.luumos_shopify_last_stock_check_summary.startswith('DIFFERENCES'))
        self.assertTrue(self.map_a.luumos_shopify_last_stock_check_at)

    def test_a_failed_location_does_not_stop_the_others(self):
        self._patch(_FakeClient({LOC_B: [[_level(ITEM_MATCH, 1)]]}, fail=(LOC_A,)))
        with self.assertLogs('odoo.addons.shopify_connector_by_luumos.models.luumos_shopify_stock_comparison',
                             level='ERROR'):
            self.instance._luumos_shopify_stock_comparison_run()

        self.assertTrue(self.map_a.luumos_shopify_last_stock_check_summary.startswith('FAILED'))
        self.assertIn('throttled', self.map_a.luumos_shopify_last_stock_check_summary)
        self.assertTrue(self.map_b.luumos_shopify_last_stock_check_summary.startswith('DIFFERENCES'))
        self.assertTrue(self.instance.luumos_shopify_last_stock_check_summary.startswith('FAILED'))

    def test_the_button_queues_the_one_shot_cron(self):
        cron = self.env.ref('shopify_connector_by_luumos.ir_cron_luumos_shopify_stock_comparison')
        self.assertFalse(cron.active)
        self.instance.action_luumos_shopify_compare_stock()
        self.assertTrue(cron.active)

    def test_the_cron_switches_itself_off(self):
        cron = self.env.ref('shopify_connector_by_luumos.ir_cron_luumos_shopify_stock_comparison')
        notified = []
        self.patch(type(self.env['ir.cron']), '_notify_progress',
                   lambda _self, **kw: notified.append(kw))
        self._patch(_FakeClient({}))
        self.env['luumos.shopify.instance']._luumos_shopify_cron_stock_comparison()
        self.assertTrue(notified and notified[0]['deactivate'])
        self.assertTrue(self.instance.luumos_shopify_last_stock_check_summary)
        self.assertFalse(cron.active)
