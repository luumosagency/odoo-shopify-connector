# -*- coding: utf-8 -*-
"""Test mode: an order tagged ``testorder`` ships from the test warehouse.

Test orders on the live shop must not reach the fulfilment partner. An order
carrying the instance's Test Order Tag when it is imported is booked on the
Test Order Warehouse, whole, whatever location Shopify
assigned. A tag added after the import only logs a warning: the delivery may
already be with the partner, so a person decides.
"""
import json

from odoo.tests import TransactionCase, tagged

from .test_order_import import ORDER_GID, CUSTOMER_GID, VARIANT_GID_1, VARIANT_GID_2, _load_order
from .test_order_multi_location_routing import FO_A, FO_B, LINE_A, LINE_B, _fo

LOC_MAPPED = 'gid://shopify/Location/9110'


@tagged('post_install', '-at_install')
class TestLuumosShopifyOrderTestMode(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.company = cls.env.company
        cls.wh_main = cls.env['stock.warehouse'].search(
            [('company_id', '=', cls.company.id)], limit=1)
        cls.wh_test = cls.env['stock.warehouse'].create({
            'name': 'Test Mode Backlog', 'code': 'TMBK', 'company_id': cls.company.id,
        })
        cls.wh_mapped = cls.env['stock.warehouse'].create({
            'name': 'Test Mode Mapped', 'code': 'TMMP', 'company_id': cls.company.id,
        })
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Test Mode Shop',
            'company_id': cls.company.id,
            'luumos_shopify_shop_domain': 'test-mode.myshopify.com',
            'luumos_shopify_currency_code': 'CHF',
            'warehouse_id': cls.wh_main.id,
            'luumos_shopify_test_order_warehouse_id': cls.wh_test.id,
        })
        cls.env['luumos.shopify.location.mapping'].create({
            'luumos_shopify_instance_id': cls.instance.id,
            'luumos_shopify_location_id': LOC_MAPPED,
            'luumos_shopify_location_name': 'Mapped',
            'warehouse_id': cls.wh_mapped.id,
        })
        cls.queue = cls.env['luumos.shopify.order.queue'].create({
            'luumos_shopify_instance_id': cls.instance.id,
        })
        cls.Queue = cls.env['luumos.shopify.order.queue.line']
        cls.Mapper = cls.env['luumos.shopify.external.id']

        partner = cls.env['res.partner'].create({
            'name': 'Test Mode Customer', 'email': 'test.mode@example.ch',
            'customer_rank': 1,
        })
        cls.Mapper._luumos_shopify_set(cls.instance, partner, 'customer', CUSTOMER_GID)
        for gid, code in ((VARIANT_GID_1, 'TM-1'), (VARIANT_GID_2, 'TM-2')):
            product = cls.env['product.product'].create({
                'name': 'Test Mode %s' % code, 'default_code': code,
                'type': 'consu', 'invoice_policy': 'order', 'list_price': 27.66,
            })
            cls.Mapper._luumos_shopify_set(cls.instance, product, 'variant', gid)
        cls.product_a, cls.product_b = cls.env['product.product'].create([
            {'name': 'Test Mode Widget A', 'type': 'consu', 'list_price': 10.0},
            {'name': 'Test Mode Widget B', 'type': 'consu', 'list_price': 20.0},
        ])

    # -- helpers -------------------------------------------------------- #

    def _body(self, tags, location=LOC_MAPPED):
        return {'tags': tags,
                'fulfillmentOrders': {'nodes': [_fo(FO_A, location, [LINE_A])]}}

    def _warning_logs(self):
        return self.env['luumos.shopify.log'].search([
            ('luumos_shopify_instance_id', '=', self.instance.id),
            ('level', '=', 'warning'),
            ('summary', 'ilike', 'after it was imported'),
        ])

    def _order(self, warehouse):
        return self.env['sale.order'].create({
            'partner_id': self.env['res.partner'].create({'name': 'TM Order'}).id,
            'luumos_shopify_instance_id': self.instance.id,
            'warehouse_id': warehouse.id,
            'order_line': [
                (0, 0, {'product_id': self.product_a.id, 'product_uom_qty': 1,
                        'luumos_shopify_line_id': LINE_A}),
                (0, 0, {'product_id': self.product_b.id, 'product_uom_qty': 1,
                        'luumos_shopify_line_id': LINE_B}),
            ],
        })

    # -- warehouse choice ----------------------------------------------- #

    def test_a_tagged_order_ships_from_the_test_warehouse(self):
        for tags in (['web', 'testorder'], 'web, testorder', ['TestOrder'], ' testorder '):
            with self.subTest(tags=tags):
                self.assertEqual(
                    self.Queue._luumos_shopify_order_warehouse(self.instance, self._body(tags)),
                    self.wh_test)

    def test_an_untagged_order_keeps_its_mapped_warehouse(self):
        for tags in (['web'], '', None, ['testorders'], 'my-testorder'):
            with self.subTest(tags=tags):
                self.assertEqual(
                    self.Queue._luumos_shopify_order_warehouse(self.instance, self._body(tags)),
                    self.wh_mapped)

    def test_a_tagged_customer_makes_a_test_order(self):
        """Online checkout: the test customer carries the tag, the order not."""
        for customer_tags in (['vip', 'testorder'], 'vip, TestOrder'):
            with self.subTest(customer_tags=customer_tags):
                body = self._body(['web'])
                body['customer'] = {'id': CUSTOMER_GID, 'tags': customer_tags}
                self.assertEqual(
                    self.Queue._luumos_shopify_order_warehouse(self.instance, body),
                    self.wh_test)

    def test_an_untagged_customer_keeps_the_mapped_warehouse(self):
        for customer in ({'id': CUSTOMER_GID, 'tags': ['vip']},
                         {'id': CUSTOMER_GID}, None):
            with self.subTest(customer=customer):
                body = self._body(['web'])
                body['customer'] = customer
                self.assertEqual(
                    self.Queue._luumos_shopify_order_warehouse(self.instance, body),
                    self.wh_mapped)

    def test_a_tagged_customer_is_ignored_when_test_mode_is_off(self):
        self.instance.luumos_shopify_test_order_warehouse_id = False
        body = self._body(['web'])
        body['customer'] = {'id': CUSTOMER_GID, 'tags': ['testorder']}
        self.assertEqual(
            self.Queue._luumos_shopify_order_warehouse(self.instance, body), self.wh_mapped)

    def test_no_test_warehouse_means_test_mode_is_off(self):
        self.instance.luumos_shopify_test_order_warehouse_id = False
        self.assertEqual(
            self.Queue._luumos_shopify_order_warehouse(self.instance, self._body(['testorder'])),
            self.wh_mapped)

    def test_the_tag_follows_the_instance_setting(self):
        self.instance.luumos_shopify_test_order_tag = 'qa-run'
        self.assertEqual(
            self.Queue._luumos_shopify_order_warehouse(self.instance, self._body(['testorder'])),
            self.wh_mapped)
        self.assertEqual(
            self.Queue._luumos_shopify_order_warehouse(self.instance, self._body(['QA-Run'])),
            self.wh_test)

    def test_a_tagged_split_order_stays_whole(self):
        order = self._order(self.wh_test)
        body = {'tags': ['testorder'], 'fulfillmentOrders': {'nodes': [
            _fo(FO_A, LOC_MAPPED, [LINE_A]),
            _fo(FO_B, 'gid://shopify/Location/9120', [LINE_B]),
        ]}}
        self.Queue._luumos_shopify_route_lines_by_location(self.instance, order, body)
        self.assertEqual(order.order_line.mapped('warehouse_id'), self.wh_test)

    # -- a tag added after the import ----------------------------------- #

    def test_a_late_tag_logs_a_warning_and_moves_nothing(self):
        order = self._order(self.wh_main)
        self.Queue._luumos_shopify_warn_late_test_tag(
            self.instance, order, 'web', {'tags': ['web', 'testorder']})
        self.assertEqual(len(self._warning_logs()), 1)
        self.assertEqual(order.warehouse_id, self.wh_main)

    def test_no_late_tag_warning_when_nothing_changed(self):
        cases = (
            ('already tagged', self.wh_main, 'testorder', {'tags': ['testorder']}),
            ('no tags in body', self.wh_main, 'web', {'note': 'x'}),
            ('already on test wh', self.wh_test, 'web', {'tags': ['testorder']}),
            ('still untagged', self.wh_main, 'web', {'tags': ['web', 'vip']}),
        )
        for label, warehouse, before, body in cases:
            with self.subTest(label):
                self.Queue._luumos_shopify_warn_late_test_tag(
                    self.instance, self._order(warehouse), before, body)
        self.assertFalse(self._warning_logs())

    def test_no_late_tag_warning_when_test_mode_is_off(self):
        self.instance.luumos_shopify_test_order_warehouse_id = False
        self.Queue._luumos_shopify_warn_late_test_tag(
            self.instance, self._order(self.wh_main), 'web', {'tags': ['testorder']})
        self.assertFalse(self._warning_logs())

    # -- full import ---------------------------------------------------- #

    def _import(self, tags, customer_tags=None):
        fixture = _load_order()
        fixture['tags'] = tags
        if customer_tags is not None:
            fixture['customer'] = dict(fixture.get('customer') or {},
                                       tags=customer_tags)
        line = self.Queue.create({
            'luumos_shopify_queue_id': self.queue.id,
            'luumos_shopify_instance_id': self.instance.id,
            'entity_type': 'order',
            'direction': 'inbound',
            'external_id': ORDER_GID,
            'payload': json.dumps({'body': {}}),
        })
        data = json.loads(json.dumps(fixture))
        self.patch(type(line), '_luumos_shopify_hydrate', lambda self, _d=data: _d)
        line._process_inbound()
        return self.Mapper._luumos_shopify_resolve(self.instance, 'order', ORDER_GID)

    def test_a_tagged_import_lands_on_the_test_warehouse_with_a_note(self):
        order = self._import(['web', 'testorder'])
        self.assertEqual(order.warehouse_id, self.wh_test)
        self.assertEqual(
            order.order_line.filtered('product_id').mapped('warehouse_id'), self.wh_test)
        self.assertTrue(order.message_ids.filtered(
            lambda m: 'Test order' in (m.body or '')))

    def test_a_tagged_customer_import_lands_on_the_test_warehouse(self):
        order = self._import(['web'], customer_tags=['testorder'])
        self.assertEqual(order.warehouse_id, self.wh_test)
        self.assertTrue(order.message_ids.filtered(
            lambda m: 'Test order' in (m.body or '')))

    def test_an_untagged_import_has_no_test_note(self):
        order = self._import(['web'])
        self.assertNotEqual(order.warehouse_id, self.wh_test)
        self.assertFalse(order.message_ids.filtered(
            lambda m: 'Test order' in (m.body or '')))
