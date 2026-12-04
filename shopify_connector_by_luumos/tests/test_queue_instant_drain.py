# -*- coding: utf-8 -*-
"""Unit tests for waking the drain cron on enqueue .

Without a wake-up, a new order queue waits for the next cron tick, so a fresh
order could idle for up to a minute. An enqueue now asks its queue's drain cron to run immediately — while the webhook
itself stays asynchronous, because processing an order inline would have to
finish inside Shopify's webhook timeout.

What is tested here is the ASK, not the drain: whether an ``ir.cron.trigger``
row lands for the right cron, once, and only for the sources that want one.
"""
from odoo.tests import TransactionCase, tagged

ORDER_GID = 'gid://shopify/Order/5019999999999'


@tagged('post_install', '-at_install')
class TestLuumosShopifyInstantDrain(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Instant Drain Test Shop',
            'company_id': cls.env.company.id,
            'luumos_shopify_shop_domain': 'instant-drain-test.myshopify.com',
            'luumos_shopify_currency_code': 'CHF',
        })
        cls.Line = cls.env['luumos.shopify.order.queue.line']
        cls.cron = cls.env.ref('shopify_connector_by_luumos.ir_cron_luumos_shopify_drain_order')
        # The cron ships inactive and each database enables what it wants; an
        # inactive cron has its own test below, so pin the state here.
        cls.cron.active = True

    def _triggers(self):
        return self.env['ir.cron.trigger'].search_count([
            ('cron_id', '=', self.cron.id),
        ])

    def _enqueue(self, event, **kwargs):
        kwargs.setdefault('direction', 'inbound')
        kwargs.setdefault('external_id', '%s-%s' % (ORDER_GID, event))
        kwargs.setdefault('trigger_source', 'webhook')
        return self.Line._luumos_shopify_enqueue(
            self.instance, source_event_id=event, **kwargs)

    def test_a_webhook_enqueue_wakes_the_drain_cron(self):
        before = self._triggers()
        self._enqueue('W1')
        self.env.cr.precommit.run()
        self.assertEqual(self._triggers(), before + 1,
                         'a new order should not wait for the next cron tick')

    def test_a_bulk_enqueue_does_not_wake_the_cron(self):
        """A backfill is batch work with nobody waiting on it, and it enqueues
        thousands of lines — waking the drain from inside it buys nothing."""
        before = self._triggers()
        self._enqueue('W2', trigger_source='bulk')
        self.env.cr.precommit.run()
        self.assertEqual(self._triggers(), before)

    def test_a_cron_enqueue_does_not_wake_the_cron(self):
        before = self._triggers()
        self._enqueue('W3', trigger_source='cron')
        self.env.cr.precommit.run()
        self.assertEqual(self._triggers(), before)

    def test_many_enqueues_ask_the_cron_only_once(self):
        """`_trigger` queues a postcommit hook that opens its OWN postgres
        connection, one per call — so asking per line would open a connection
        per line. The ask is deduplicated per queue model per transaction."""
        before = self._triggers()
        for n in range(5):
            self._enqueue('W4-%s' % n)
        self.env.cr.precommit.run()
        self.assertEqual(self._triggers(), before + 1)

    def test_an_inactive_drain_cron_is_not_triggered(self):
        """An inactive cron drops a past-dated trigger anyway, so a row here
        would be litter pointing at a queue nothing is draining."""
        self.cron.active = False
        before = self._triggers()
        self._enqueue('W5')
        self.env.cr.precommit.run()
        self.assertEqual(self._triggers(), before)

    def test_a_queue_with_no_drain_cron_asks_for_nothing(self):
        """Only queues that opt in via `_luumos_shopify_drain_cron` wake a cron; the
        rest keep their plain cadence and must not trip over the new path."""
        Stock = self.env['luumos.shopify.stock.queue.line']
        self.assertFalse(Stock._luumos_shopify_drain_cron, 'fixture assumes stock opted out')
        before = self.env['ir.cron.trigger'].search_count([])
        Stock._luumos_shopify_enqueue(
            self.instance, direction='outbound',
            external_id=ORDER_GID + '-stock',
            source_event_id='W6', trigger_source='webhook',
        )
        self.env.cr.precommit.run()
        self.assertEqual(self.env['ir.cron.trigger'].search_count([]), before)

    def test_a_collapsed_enqueue_still_wakes_the_cron(self):
        """The second delivery collapses onto the pending line rather than
        creating one. That line is still unprocessed work, so it still needs
        the cron woken — a return that skips the ask would strand it."""
        self._enqueue('W7')
        self.env.cr.precommit.run()
        before = self._triggers()
        collapsed = self._enqueue(
            'W8', external_id='%s-W7' % ORDER_GID)
        self.assertEqual(collapsed.state, 'pending')
        self.env.cr.precommit.run()
        self.assertEqual(self._triggers(), before + 1)
