# -*- coding: utf-8 -*-
"""WHICH quantity a shop publishes as its inventory level.

Exporting `qty_available` unconditionally would publish a HIGHER number than
Free To Use Quantity (`free_qty` = on hand − reserved) for every variant with
reserved stock — offering units already committed to an unshipped order. That
is an overselling risk, and a silent one.

The choice is the instance's own and defaults to Free To Use, so a fresh shop
does not oversell. These tests pin each
figure against stock that is partly reserved and partly incoming, where the
three definitions genuinely disagree.
"""
from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestLuumosShopifyStockExportedFigure(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Exported Figure Shop',
            'company_id': cls.env.company.id,
            'luumos_shopify_shop_domain': 'exported-figure.myshopify.com',
            'state': 'active',
        })
        cls.warehouse = cls.env['stock.warehouse'].create({
            'name': 'Figure WH', 'code': 'FIGWH',
            'company_id': cls.env.company.id,
        })
        cls.mapping = cls.env['luumos.shopify.location.mapping'].create({
            'luumos_shopify_instance_id': cls.instance.id,
            'luumos_shopify_location_id': 'gid://shopify/Location/62000000777',
            'warehouse_id': cls.warehouse.id,
            'export_stock': True,
        })
        cls.variant = cls.env['product.product'].create({
            'name': 'Figure Widget', 'type': 'consu', 'is_storable': True,
            'default_code': 'FIGURE-1',
            'luumos_shopify_inventory_item_id': 'gid://shopify/InventoryItem/8877',
        })
        cls.customer = cls.env['res.partner'].create({'name': 'Figure Buyer'})

    # ------------------------------------------------------------------ #
    #  Helpers                                                            #
    # ------------------------------------------------------------------ #

    def _stock(self, quantity):
        self.env['stock.quant'].with_context(inventory_mode=True).create({
            'product_id': self.variant.id,
            'location_id': self.warehouse.lot_stock_id.id,
            'inventory_quantity': quantity,
        })._apply_inventory()

    def _reserve(self, quantity):
        """Reserve `quantity` by confirming a delivery that needs it."""
        picking = self.env['stock.picking'].create({
            'picking_type_id': self.warehouse.out_type_id.id,
            'partner_id': self.customer.id,
            'location_id': self.warehouse.lot_stock_id.id,
            'location_dest_id': self.env.ref('stock.stock_location_customers').id,
            'move_ids': [(0, 0, {
                'name': self.variant.name,
                'product_id': self.variant.id,
                'product_uom_qty': quantity,
                'product_uom': self.variant.uom_id.id,
                'location_id': self.warehouse.lot_stock_id.id,
                'location_dest_id': self.env.ref(
                    'stock.stock_location_customers').id,
            })],
        })
        picking.action_confirm()
        picking.action_assign()
        return picking

    def _incoming(self, quantity):
        """Confirm a receipt so the variant has incoming, unarrived stock."""
        picking = self.env['stock.picking'].create({
            'picking_type_id': self.warehouse.in_type_id.id,
            'partner_id': self.customer.id,
            'location_id': self.env.ref('stock.stock_location_suppliers').id,
            'location_dest_id': self.warehouse.lot_stock_id.id,
            'move_ids': [(0, 0, {
                'name': self.variant.name,
                'product_id': self.variant.id,
                'product_uom_qty': quantity,
                'product_uom': self.variant.uom_id.id,
                'location_id': self.env.ref('stock.stock_location_suppliers').id,
                'location_dest_id': self.warehouse.lot_stock_id.id,
            })],
        })
        picking.action_confirm()
        return picking

    def _exported(self):
        return self.mapping._luumos_shopify_export_quantity(self.variant)

    # ------------------------------------------------------------------ #
    #  The three figures, on stock that makes them disagree               #
    # ------------------------------------------------------------------ #

    def test_free_to_use_leaves_out_what_is_reserved(self):
        self._stock(10)
        self._reserve(4)
        self.instance.luumos_shopify_stock_field = 'free_qty'
        self.assertEqual(self._exported(), 6,
                         '10 on hand − 4 reserved for an open order')

    def test_on_hand_counts_what_is_reserved(self):
        self._stock(10)
        self._reserve(4)
        self.instance.luumos_shopify_stock_field = 'qty_available'
        self.assertEqual(self._exported(), 10,
                         'on hand ignores the open order — the oversell shape')

    def test_forecast_counts_what_has_not_arrived(self):
        self._stock(10)
        self._reserve(4)
        self._incoming(5)
        self.instance.luumos_shopify_stock_field = 'virtual_available'
        self.assertEqual(self._exported(), 11,
                         '10 on hand + 5 incoming − 4 outgoing')

    def test_a_fresh_shop_publishes_free_to_use(self):
        """The default is Free To Use, not on-hand."""
        shop = self.env['luumos.shopify.instance'].create({
            'name': 'Brand New Shop',
            'company_id': self.env.company.id,
            'luumos_shopify_shop_domain': 'brand-new.myshopify.com',
        })
        self.assertEqual(shop.luumos_shopify_stock_field, 'free_qty')

    # ------------------------------------------------------------------ #
    #  Edges                                                             #
    # ------------------------------------------------------------------ #

    def test_a_partial_unit_rounds_down(self):
        """Shopify levels are whole units; half a unit cannot be picked."""
        self._stock(10)
        self._reserve(4)
        self.instance.luumos_shopify_stock_field = 'free_qty'
        self.env['stock.quant'].with_context(inventory_mode=True).create({
            'product_id': self.variant.id,
            'location_id': self.warehouse.lot_stock_id.id,
            'inventory_quantity': 10.5,
        })._apply_inventory()
        self.assertEqual(self._exported(), 6,
                         '10.5 − 4 = 6.5 must not be offered as 7')

    def test_oversold_stock_floors_away_from_zero(self):
        """A negative figure must floor, not truncate toward zero.

        `int(-0.5)` is 0, which would publish "sold out" for a location that is
        actually short — so the same count would be sold again.
        """
        self._stock(-0.5)
        self.instance.luumos_shopify_stock_field = 'free_qty'
        self.assertEqual(self._exported(), -1,
                         '-0.5 floors to -1, never to 0')

    def test_no_stock_location_says_nothing(self):
        """`None`, not zero — "nothing to say" is not "sold out"."""
        self.mapping.warehouse_id = False
        self.mapping.stock_location_id = False
        self.assertIsNone(self._exported())
