# -*- coding: utf-8 -*-
"""Customer / product backfill in batches per click.

The buttons used to run ONE bulk export of the whole shop inside the web
request and enqueue every row before the first commit. On a large shop the
request outlived the worker and rolled back: no queue, no log. They now page
through Shopify, enqueue at most the instance's "Records per Backfill Run",
keep the page cursor on the instance and continue from it on the next click.
"""
import json

from odoo.exceptions import UserError, ValidationError
from odoo.tests import TransactionCase, tagged


class _PagedShop:
    """Fake client serving `connection` pages from an in-memory list."""

    def __init__(self, connection, nodes):
        self.connection = connection
        self.nodes = nodes
        self.calls = []

    def execute(self, query, variables=None, **kwargs):
        variables = variables or {}
        self.calls.append(variables)
        start = int(variables.get('after') or 0)
        end = start + variables['first']
        page = self.nodes[start:end]
        return {'data': {self.connection: {
            'edges': [{'node': node} for node in page],
            'pageInfo': {'hasNextPage': end < len(self.nodes),
                         'endCursor': str(end) if page else None},
        }}}


@tagged('post_install', '-at_install')
class TestLuumosShopifyBackfillPaged(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Paged Backfill Test Shop',
            'company_id': cls.env.company.id,
            'luumos_shopify_shop_domain': 'paged-backfill-test.myshopify.com',
            'state': 'active',
        })

    def _shop(self, connection, nodes):
        shop = _PagedShop(connection, nodes)
        self.patch(type(self.instance), '_luumos_shopify_get_client', lambda _self: shop)
        return shop

    def _lines(self, model):
        return self.env[model].search([('luumos_shopify_instance_id', '=', self.instance.id)])

    def test_the_default_limit_is_500(self):
        self.assertEqual(self.instance.luumos_shopify_backfill_limit, 500)

    def test_customers_are_enqueued_in_batches_and_resume(self):
        nodes = [{'id': f'gid://shopify/Customer/{n}', 'email': f'c{n}@example.ch'}
                 for n in range(1, 6)]
        shop = self._shop('customers', nodes)
        self.instance.luumos_shopify_backfill_limit = 3

        self.instance.action_luumos_shopify_bulk_backfill_customers()
        lines = self._lines('luumos.shopify.customer.queue.line')
        self.assertEqual(len(lines), 3, 'one click stops at the limit')
        self.assertEqual(shop.calls[0]['first'], 3, 'never asks for more than the limit')
        self.assertEqual(self.instance.luumos_shopify_customer_backfill_cursor, '3')
        body = json.loads(lines.sorted('id')[0].payload)['body']
        self.assertEqual(body['email'], 'c1@example.ch',
                         'the page row is the import body — no re-fetch')

        self.instance.action_luumos_shopify_bulk_backfill_customers()
        lines = self._lines('luumos.shopify.customer.queue.line')
        self.assertEqual(len(lines), 5)
        self.assertEqual(shop.calls[-1]['after'], '3', 'the second click resumes')
        self.assertFalse(self.instance.luumos_shopify_customer_backfill_cursor,
                         'the last page clears the cursor')

    def test_products_enqueue_ids_in_batches(self):
        nodes = [{'id': f'gid://shopify/Product/{n}'} for n in range(1, 4)]
        self._shop('products', nodes)
        self.instance.luumos_shopify_backfill_limit = 2

        self.instance.action_luumos_shopify_bulk_backfill_products()
        self.assertEqual(len(self._lines('luumos.shopify.product.queue.line')), 2)
        self.assertEqual(self.instance.luumos_shopify_product_backfill_cursor, '2')
        self.instance.action_luumos_shopify_bulk_backfill_products()
        lines = self._lines('luumos.shopify.product.queue.line')
        self.assertEqual(set(lines.mapped('external_id')), {n['id'] for n in nodes})
        self.assertEqual(len(lines.mapped('luumos_shopify_queue_id')), 2, 'one header per click')
        self.assertFalse(self.instance.luumos_shopify_product_backfill_cursor)

    def test_each_click_is_logged(self):
        self._shop('customers', [{'id': 'gid://shopify/Customer/1'}])
        self.instance.action_luumos_shopify_bulk_backfill_customers()
        log = self.env['luumos.shopify.log'].search(
            [('luumos_shopify_instance_id', '=', self.instance.id)], order='id desc', limit=1)
        self.assertIn('1 import line(s) enqueued', log.summary)

    def test_restart_clears_the_cursor(self):
        self.instance.luumos_shopify_customer_backfill_cursor = 'abc'
        self.instance.action_luumos_shopify_reset_customer_backfill_cursor()
        self.assertFalse(self.instance.luumos_shopify_customer_backfill_cursor)

    def test_the_limit_must_be_positive(self):
        with self.assertRaises(ValidationError):
            self.instance.luumos_shopify_backfill_limit = 0

    def test_inactive_instance_refuses(self):
        self.instance.state = 'paused'
        with self.assertRaises(UserError):
            self.instance.action_luumos_shopify_bulk_backfill_customers()
