# -*- coding: utf-8 -*-
"""Unit tests for the queue-line enqueue dedup/collapse logic.

Focus: ``_luumos_shopify_enqueue`` on the shared ``luumos.shopify.queue.line.mixin``. A single
Shopify order fires several webhooks in quick succession, each carrying a
DISTINCT ``X-Shopify-Webhook-Id`` (source_event_id). Before the fix each
delivery minted a brand-new queue line; now, when an UNPROCESSED (pending /
retrying) line already exists for the same instance + entity + external id +
direction, the newest delivery collapses onto that line instead of creating a
second one.
"""
from unittest.mock import patch

from odoo.tests import TransactionCase, tagged

ORDER_GID = 'gid://shopify/Order/5009999999999'


@tagged('post_install', '-at_install')
class TestLuumosShopifyQueueEnqueueCollapse(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Enqueue Collapse Test Shop',
            'company_id': cls.env.company.id,
            'luumos_shopify_shop_domain': 'enqueue-collapse-test.myshopify.com',
            'luumos_shopify_currency_code': 'CHF',
        })
        cls.Line = cls.env['luumos.shopify.order.queue.line']

    def _count_lines(self):
        return self.Line.search_count([
            ('luumos_shopify_instance_id', '=', self.instance.id),
            ('external_id', '=', ORDER_GID),
        ])

    def test_repeated_inbound_updates_collapse_onto_pending_line(self):
        """Two inbound enqueues (same entity+external_id, DIFFERENT source_event
        ids) with a pending first line → the second returns the SAME line id with
        the refreshed payload, and only ONE line exists."""
        first = self.Line._luumos_shopify_enqueue(
            self.instance,
            direction='inbound',
            external_id=ORDER_GID,
            payload={'topic': 'orders/updated', 'webhook_id': 'W1', 'rev': 1},
            source_event_id='W1',
            trigger_source='webhook',
        )
        self.assertEqual(first.state, 'pending')
        self.assertEqual(self._count_lines(), 1)

        second = self.Line._luumos_shopify_enqueue(
            self.instance,
            direction='inbound',
            external_id=ORDER_GID,
            payload={'topic': 'orders/updated', 'webhook_id': 'W2', 'rev': 2},
            source_event_id='W2',
            trigger_source='webhook',
        )

        # Same physical line — collapsed, not duplicated.
        self.assertEqual(second.id, first.id, 'second update must reuse the pending line')
        self.assertEqual(self._count_lines(), 1, 'only one line may exist after collapse')
        # Payload refreshed to the newest webhook body.
        self.assertIn('"rev": 2', second.payload)
        self.assertEqual(second.state, 'pending')
        self.assertFalse(second.last_error)

    def test_true_webhook_retry_still_dedups_to_same_line(self):
        """Re-delivery with the SAME source_event_id dedups via the idempotency
        key (unchanged pre-existing behaviour), not via the collapse path."""
        first = self.Line._luumos_shopify_enqueue(
            self.instance, direction='inbound', external_id=ORDER_GID,
            payload={'rev': 1}, source_event_id='W1', trigger_source='webhook',
        )
        again = self.Line._luumos_shopify_enqueue(
            self.instance, direction='inbound', external_id=ORDER_GID,
            payload={'rev': 1}, source_event_id='W1', trigger_source='webhook',
        )
        self.assertEqual(again.id, first.id)
        self.assertEqual(self._count_lines(), 1)

    def test_collapse_raises_priority_but_never_demotes(self):
        """The reused line keeps at least its existing (most urgent) priority."""
        first = self.Line._luumos_shopify_enqueue(
            self.instance, direction='inbound', external_id=ORDER_GID,
            payload={'rev': 1}, source_event_id='W1', priority=10,
            trigger_source='webhook',
        )
        # A later cron-priority (50) enqueue must NOT demote the webhook line.
        second = self.Line._luumos_shopify_enqueue(
            self.instance, direction='inbound', external_id=ORDER_GID,
            payload={'rev': 2}, source_event_id='W2', priority=50,
            trigger_source='cron',
        )
        self.assertEqual(second.id, first.id)
        self.assertEqual(second.priority, 10, 'priority may rise (lower) but never fall')

    def test_claimed_line_is_not_collapsed(self):
        """A line a worker already claimed is left untouched; a fresh line is
        created so the in-flight unit is not mutated under the worker."""
        first = self.Line._luumos_shopify_enqueue(
            self.instance, direction='inbound', external_id=ORDER_GID,
            payload={'rev': 1}, source_event_id='W1', trigger_source='webhook',
        )
        first.write({'state': 'claimed'})

        second = self.Line._luumos_shopify_enqueue(
            self.instance, direction='inbound', external_id=ORDER_GID,
            payload={'rev': 2}, source_event_id='W2', trigger_source='webhook',
        )
        self.assertNotEqual(second.id, first.id, 'must not mutate an in-flight (claimed) line')
        self.assertEqual(self._count_lines(), 2)
        self.assertEqual(first.state, 'claimed')

    def test_outbound_lines_do_not_collapse(self):
        """Collapse is inbound-only; outbound lines keep create-per-call."""
        first = self.Line._luumos_shopify_enqueue(
            self.instance, direction='outbound', external_id=ORDER_GID,
            payload={'rev': 1}, source_event_id='E1', trigger_source='manual',
        )
        second = self.Line._luumos_shopify_enqueue(
            self.instance, direction='outbound', external_id=ORDER_GID,
            payload={'rev': 2}, source_event_id='E2', trigger_source='manual',
        )
        self.assertNotEqual(second.id, first.id)
        self.assertEqual(self._count_lines(), 2)

    # ------------------------------------------------------------------ #
    #  A DONE line is immutable history, never resurrected                #
    # ------------------------------------------------------------------ #

    def test_manual_outbound_reenqueue_after_done_creates_new_line(self):
        """A manual/outbound export (no explicit source_event_id) that lands on a
        DONE line must NOT resurrect it: the done line stays done + unchanged and
        a FRESH line is created for the new work."""
        first = self.Line._luumos_shopify_enqueue(
            self.instance, direction='outbound',
            res_model='product.template', res_id=42,
            external_id=ORDER_GID, trigger_source='manual',
        )
        self.assertEqual(first.state, 'pending')
        # Simulate the drain running this export to completion.
        first.write({'state': 'done'})
        first_key = first.idempotency_key
        first_event = first.source_event_id

        # A brand-new manual export of the SAME product (again no explicit
        # source_event_id → same deterministic key that hit the done line).
        second = self.Line._luumos_shopify_enqueue(
            self.instance, direction='outbound',
            res_model='product.template', res_id=42,
            external_id=ORDER_GID, trigger_source='manual',
        )
        self.assertNotEqual(second.id, first.id, 'a fresh export must open a NEW line')
        self.assertEqual(second.state, 'pending')
        self.assertEqual(self._count_lines(), 2, 'the done line is kept + a new one added')
        # The completed line is untouched history.
        self.assertEqual(first.state, 'done', 'the done line must NOT be reset to pending')
        self.assertEqual(first.idempotency_key, first_key)
        self.assertEqual(first.source_event_id, first_event)
        # The new line carries a DISTINCT source_event_id so the unique
        # (instance, external_id, source_event_id) constraint is not violated.
        self.assertTrue(second.source_event_id)
        self.assertNotEqual(second.source_event_id, first.source_event_id)

    def test_duplicate_delivery_after_done_still_dedups(self):
        """A genuine duplicate delivery (SAME explicit source_event_id) that lands
        on a DONE line dedups to that line — never reprocesses, never duplicates
        (a webhook redelivery of an already-handled event)."""
        first = self.Line._luumos_shopify_enqueue(
            self.instance, direction='inbound', external_id=ORDER_GID,
            payload={'rev': 1}, source_event_id='W1', trigger_source='webhook',
        )
        first.write({'state': 'done'})

        again = self.Line._luumos_shopify_enqueue(
            self.instance, direction='inbound', external_id=ORDER_GID,
            payload={'rev': 1}, source_event_id='W1', trigger_source='webhook',
        )
        self.assertEqual(again.id, first.id, 'same delivery id must dedup to the done line')
        self.assertEqual(again.state, 'done', 'a redelivered done event must not be reprocessed')
        self.assertEqual(self._count_lines(), 1, 'no duplicate line for a redelivered webhook')

    def test_manual_reenqueue_onto_dead_letter_still_resets(self):
        """Non-done terminal lines (a FAILED attempt) are still reset + retried by
        a manual re-request — only DONE lines are treated as immutable history, so
        this rule does not regress dead-letter retry-on-re-request."""
        first = self.Line._luumos_shopify_enqueue(
            self.instance, direction='outbound',
            res_model='product.template', res_id=7,
            external_id=ORDER_GID, trigger_source='manual',
        )
        first.write({'state': 'dead_letter', 'attempt': 5, 'last_error': 'boom'})

        again = self.Line._luumos_shopify_enqueue(
            self.instance, direction='outbound',
            res_model='product.template', res_id=7,
            external_id=ORDER_GID, trigger_source='manual',
        )
        self.assertEqual(again.id, first.id, 'dead-letter is reset in place, not duplicated')
        self.assertEqual(again.state, 'pending')
        self.assertEqual(again.attempt, 0)
        self.assertFalse(again.last_error)
        self.assertEqual(self._count_lines(), 1)


@tagged('post_install', '-at_install')
class TestLuumosShopifyProcessSelected(TransactionCase):
    """Batch 'Process Selected' now runs failed (dead_letter) lines too."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Process Selected Test Shop',
            'company_id': cls.env.company.id,
            'luumos_shopify_shop_domain': 'process-selected-test.myshopify.com',
            'luumos_shopify_currency_code': 'CHF',
        })
        cls.Line = cls.env['luumos.shopify.order.queue.line']

    def _make_line(self, state, attempt=0):
        line = self.Line._luumos_shopify_enqueue(
            self.instance, direction='inbound', external_id=ORDER_GID,
            payload={'topic': 'orders/updated'}, source_event_id=state,
            trigger_source='webhook',
        )
        if state != 'pending':
            line.write({'state': state, 'attempt': attempt, 'last_error': 'boom'})
        return line

    def test_dead_letter_is_processed_and_reset(self):
        """A failed (dead_letter) line is NOT skipped — it's reset for a fair
        retry and run through the single-line path."""
        dl = self._make_line('dead_letter', attempt=5)
        called = []
        with patch.object(type(dl), 'action_luumos_shopify_process_now',
                          lambda self: called.extend(self.ids)):
            dl.action_luumos_shopify_process_selected()
        self.assertIn(dl.id, called, 'dead_letter line must be processed, not skipped')
        self.assertEqual(dl.attempt, 0, 'dead_letter attempt reset for a fair retry')
        self.assertFalse(dl.last_error)

    def test_cancelled_is_skipped(self):
        """A deliberately cancelled line stays skipped (use Replay to revive)."""
        c = self._make_line('cancelled')
        called = []
        with patch.object(type(c), 'action_luumos_shopify_process_now',
                          lambda self: called.extend(self.ids)):
            c.action_luumos_shopify_process_selected()
        self.assertNotIn(c.id, called, 'cancelled line must be skipped')
        self.assertEqual(c.state, 'cancelled')
