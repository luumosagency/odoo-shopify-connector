# -*- coding: utf-8 -*-
"""The stock hook never leaves its caller's transaction aborted.

Orders stayed quotations: confirming them reserved stock,
the quant write flushed the product's stored on-hand inside the hook's
`cr.savepoint()` entry, Postgres raised a serialization failure there, and the
hook swallowed it. The transaction was dead, so the next query in the confirm
failed with "current transaction is aborted" and the order queue had nothing it
could retry. The hook now flushes before its savepoint and re-raises
concurrency errors.
"""
from unittest.mock import patch

from psycopg2 import errors as pg_errors

from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestLuumosShopifyStockHookTransaction(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.warehouse = cls.env['stock.warehouse'].create({
            'name': 'Hook Tx WH', 'code': 'HTWH',
            'company_id': cls.env.company.id})
        cls.variant = cls.env['product.product'].create({
            'name': 'Hook Tx Widget', 'type': 'consu', 'is_storable': True,
            'default_code': 'HOOKTX-1',
        })
        cls.quant = cls.env['stock.quant'].create({
            'product_id': cls.variant.id,
            'location_id': cls.warehouse.lot_stock_id.id,
            'quantity': 5,
        })
        cls.Quant = type(cls.env['stock.quant'])

    def test_a_concurrency_error_reaches_the_caller(self):
        with patch.object(self.Quant, '_luumos_shopify_enqueue_stock_export',
                          side_effect=pg_errors.SerializationFailure()):
            with self.assertRaises(pg_errors.SerializationFailure):
                self.quant._luumos_shopify_enqueue_stock_export_best_effort()

    def test_a_failed_flush_reaches_the_caller_instead_of_aborting_it(self):
        Env = type(self.env)
        real_flush = Env.flush_all

        calls = []

        def failing_flush(env):
            # Fails once, like a concurrent update in production; later flushes
            # (the test framework's own) go through.
            real_flush(env)
            if not calls:
                calls.append(env)
                raise pg_errors.SerializationFailure()

        with self.assertRaises(pg_errors.SerializationFailure):
            with patch.object(Env, 'flush_all', failing_flush):
                self.quant._luumos_shopify_enqueue_stock_export_best_effort()

    def test_any_other_export_error_is_logged_and_the_transaction_lives(self):
        with patch.object(self.Quant, '_luumos_shopify_enqueue_stock_export',
                          side_effect=ValueError('shop down')), \
                self.assertLogs('odoo.addons.shopify_connector_by_luumos.models.stock_quant',
                                level='ERROR'):
            self.quant._luumos_shopify_enqueue_stock_export_best_effort()
        # The caller's transaction still works.
        self.quant.quantity = 3
        self.env.flush_all()
        self.env.cr.execute('SELECT quantity FROM stock_quant WHERE id = %s', [self.quant.id])
        self.assertEqual(self.env.cr.fetchone()[0], 3)
