# -*- coding: utf-8 -*-
"""Unit tests for the drain under concurrent updates .

Scenario: the cron and a manual import process the same order line.
The claim's advisory lock key came from Python's per-process ``hash()``, so
it never excluded the other worker, and the claim write was flushed inside the
first line's savepoint, outside its protection — a serialization failure
aborted the transaction, "failed to mark retry" followed and the batch was
lost. These tests pin the clean behaviour: a stable key, a conflict on a line
retries that line and hands the rest back to pending, a conflict on the claim
drops the run before anything runs.
"""
import json

from psycopg2.errors import InFailedSqlTransaction, SerializationFailure

from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestLuumosShopifyDrainConcurrency(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Drain Concurrency Test Shop',
            'company_id': cls.env.company.id,
            'luumos_shopify_shop_domain': 'drain-concurrency-test.myshopify.com',
            'luumos_shopify_currency_code': 'CHF',
            'state': 'active',
        })
        cls.queue = cls.env['luumos.shopify.order.queue'].create({
            'luumos_shopify_instance_id': cls.instance.id,
        })
        cls.Line = cls.env['luumos.shopify.order.queue.line']
        cls.env['ir.config_parameter'].sudo().set_param('shopify_connector_by_luumos.sync_order', 'True')

    def setUp(self):
        super().setUp()
        # Only this test's lines are runnable.
        self.Line.search([('state', 'in', ['pending', 'retrying'])]).write({'state': 'cancelled'})
        self.lines = self.Line.browse()
        for n in range(3):
            self.lines |= self.Line.create({
                'luumos_shopify_queue_id': self.queue.id,
                'luumos_shopify_instance_id': self.instance.id,
                'entity_type': 'order',
                'direction': 'inbound',
                'external_id': 'gid://shopify/Order/701900000000%s' % n,
                'payload': json.dumps({'body': {}}),
                'state': 'pending',
                'estimated_cost': 1,
            })
        self.processed = []

    def _patch_process(self, failing_line=None, error=SerializationFailure):
        test = self

        def _process(line):
            test.processed.append(line.id)
            if failing_line and line == failing_line:
                raise error('could not serialize access due to concurrent update')
            return {'actual_cost': 1, 'summary': 'ok'}
        self.patch(type(self.Line), '_luumos_shopify_process', _process)

    def test_the_lock_key_is_the_same_in_every_worker(self):
        """A digest, not hash(): the same (table, instance) gives the same key in
        every process, so the lock finally excludes the other workers."""
        self.assertEqual(
            self.Line._luumos_shopify_claim_lock_key('luumos_shopify_order_queue_line', 1), 1773625649)
        self.assertNotEqual(
            self.Line._luumos_shopify_claim_lock_key('luumos_shopify_order_queue_line', 1),
            self.Line._luumos_shopify_claim_lock_key('luumos_shopify_order_queue_line', 2))

    def test_a_conflict_on_a_line_retries_it_and_hands_back_the_rest(self):
        first, second, third = self.lines
        self._patch_process(failing_line=second)

        self.Line._luumos_shopify_cron_drain()

        self.assertEqual(first.state, 'done', 'work done before the conflict is kept')
        self.assertEqual(second.state, 'retrying')
        self.assertEqual(third.state, 'pending', 'the rest must not stay stuck in claimed')
        self.assertNotIn(third.id, self.processed, 'the run stops at the conflict')

    def test_a_swallowed_conflict_is_handled_like_a_conflict(self):
        """Inner code that caught a conflict leaves the line running on in an
        aborted transaction: it retries quietly like a conflict instead of
        failing loudly."""
        first, second, third = self.lines
        self._patch_process(failing_line=second, error=InFailedSqlTransaction)

        with self.assertNoLogs('odoo.addons.shopify_connector_by_luumos.models.mixins.luumos_shopify_queue_line_mixin',
                               level='ERROR'):
            self.Line._luumos_shopify_cron_drain()

        self.assertEqual(first.state, 'done')
        self.assertEqual(second.state, 'retrying')
        self.assertEqual(third.state, 'pending')

    def test_a_conflict_on_the_claim_drops_the_run(self):
        self._patch_process()
        rollbacks = []
        self.patch(self.env.cr, 'rollback', lambda: rollbacks.append(True))

        def _claim(lines):
            raise SerializationFailure('could not serialize access due to concurrent update')
        self.patch(type(self.Line), '_luumos_shopify_claim', _claim)

        self.Line._luumos_shopify_cron_drain()

        self.assertEqual(rollbacks, [True])
        self.assertFalse(self.processed, 'nothing runs after a failed claim')
