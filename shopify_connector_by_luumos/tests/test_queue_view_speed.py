# -*- coding: utf-8 -*-
"""Queue views stay fast with a large external-id map.

The "Odoo Record" link on every queue line validates against a list of models
built from the external-id map. That list was rebuilt by loading every map row
(hundreds of thousands on a large database) on each view load and again for each row shown, so the
queue views took 10 s or more. It is now cached and read with one DISTINCT.
"""
from odoo.tests import TransactionCase, tagged

from ..models.mixins.luumos_shopify_queue_line_mixin import _luumos_shopify_payload_topic


@tagged('post_install', '-at_install')
class TestQueueViewSpeed(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Queue Speed Shop',
            'company_id': cls.env.company.id,
            'luumos_shopify_shop_domain': 'queue-speed.myshopify.com',
            'luumos_shopify_currency_code': 'CHF',
        })
        cls.Line = cls.env['luumos.shopify.order.queue.line']

    def test_selection_is_cached(self):
        self.env.transaction.invalidate_ormcache()
        first = self.Line._luumos_shopify_record_ref_selection()
        self.assertIn('sale.order', dict(first))
        with self.assertQueryCount(0):
            self.assertEqual(self.Line._luumos_shopify_record_ref_selection(), first)

    def test_new_mapped_model_refreshes_the_selection(self):
        self.env.transaction.invalidate_ormcache()
        self.assertNotIn('res.country', dict(self.Line._luumos_shopify_record_ref_selection()))
        country = self.env.ref('base.ch')
        self.env['luumos.shopify.external.id'].create({
            'luumos_shopify_instance_id': self.instance.id,
            'res_model': 'res.country',
            'res_id': country.id,
            'external_id': 'gid://shopify/Test/1',
            'external_type': 'location',
        })
        self.assertIn('res.country', dict(self.Line._luumos_shopify_record_ref_selection()))

    def test_record_ref_and_operation_still_resolve(self):
        partner = self.env['res.partner'].create({'name': 'Queue Speed Buyer'})
        queue = self.env['luumos.shopify.order.queue'].create({'luumos_shopify_instance_id': self.instance.id})
        line = self.Line.create({
            'luumos_shopify_queue_id': queue.id,
            'luumos_shopify_instance_id': self.instance.id,
            'direction': 'inbound',
            'res_model': 'res.partner',
            'res_id': partner.id,
            'payload': '{"topic": "orders/create", "body": {"id": 1}}',
        })
        self.assertEqual(line.luumos_shopify_record_ref, partner)
        self.assertEqual(line.luumos_shopify_operation, 'create')

    def test_payload_topic(self):
        self.assertEqual(_luumos_shopify_payload_topic('{"topic": "orders/updated", "body": {}}'),
                         'orders/updated')
        self.assertEqual(_luumos_shopify_payload_topic('{"body": {"a": 1}, "topic": "products/create"}'),
                         'products/create')
        self.assertEqual(_luumos_shopify_payload_topic('{"body": {}}'), '')
        self.assertEqual(_luumos_shopify_payload_topic('not json'), '')
        self.assertEqual(_luumos_shopify_payload_topic('[1, 2]'), '')
        self.assertEqual(_luumos_shopify_payload_topic(False), '')
