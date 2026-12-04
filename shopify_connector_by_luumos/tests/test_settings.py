# -*- coding: utf-8 -*-
"""Settings drive the scheduled actions behind them.

* A housekeeping switch turns its purge cron on and off, so switching it on
  is enough.
* Import Payouts, Repair Webhooks Daily and Fetch Missing Orders Daily ARE
  their crons: the switch reads and writes the crons' ``active`` flag.
* One retention applies to every queue; a queue's own parameter wins.
* The payment queue cannot be switched on.
"""
from datetime import timedelta

from odoo import fields
from odoo.exceptions import UserError
from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestLuumosShopifySettings(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.Param = cls.env['ir.config_parameter'].sudo()
        cls.journal = cls.env['account.journal'].search(
            [('type', '=', 'bank'), ('company_id', '=', cls.env.company.id)], limit=1)
        if not cls.journal:
            cls.journal = cls.env['account.journal'].create({
                'name': 'Payout Bank', 'code': 'SPBNK', 'type': 'bank'})

    def _cron(self, xmlid):
        return self.env.ref('shopify_connector_by_luumos.%s' % xmlid).with_context(active_test=False)

    def _save(self, **vals):
        settings = self.env['res.config.settings'].create(vals)
        settings.execute()
        return settings

    # -- housekeeping switches ----------------------------------------- #

    def test_a_cleanup_switch_starts_and_stops_its_purge(self):
        purge = self._cron('ir_cron_luumos_shopify_purge_done_lines')
        gc = self._cron('ir_cron_luumos_shopify_gc_dedup_window')
        self._save(is_luumos_shopify_queue_delete=True)
        self.assertTrue(purge.active)
        self.assertTrue(gc.active)
        self._save(is_luumos_shopify_queue_delete=False)
        self.assertFalse(purge.active)
        self.assertFalse(gc.active)

    def test_each_log_cleanup_has_its_own_cron(self):
        self._save(is_luumos_shopify_logs_delete=True,
                   is_luumos_shopify_execution_log_delete=False,
                   is_luumos_shopify_changelog_delete=True)
        self.assertTrue(self._cron('ir_cron_luumos_shopify_purge_logs').active)
        self.assertFalse(self._cron('ir_cron_luumos_shopify_purge_execution_log').active)
        self.assertTrue(self._cron('ir_cron_luumos_shopify_purge_changelog').active)

    def test_queue_cleanup_needs_at_least_one_day(self):
        with self.assertRaises(UserError):
            self._save(is_luumos_shopify_queue_delete=True,
                       luumos_shopify_queue_retention_days=0)

    # -- switches that are their crons ---------------------------------- #

    def test_import_payouts_switches_both_payout_crons(self):
        importer = self._cron('ir_cron_luumos_shopify_payout_import')
        reconciler = self._cron('ir_cron_luumos_shopify_payout_reconcile')
        self._save(luumos_shopify_import_payouts=True,
                   luumos_shopify_settlement_journal_id=self.journal.id)
        self.assertTrue(importer.active)
        self.assertTrue(reconciler.active)
        self.assertTrue(self.env['res.config.settings'].create({}).luumos_shopify_import_payouts)
        self._save(luumos_shopify_import_payouts=False)
        self.assertFalse(importer.active)
        self.assertFalse(reconciler.active)

    def test_import_payouts_needs_the_payout_journal(self):
        self.Param.set_param('shopify_connector_by_luumos.settlement_journal_id', False)
        with self.assertRaises(UserError):
            self._save(luumos_shopify_import_payouts=True)
        self.assertFalse(self._cron('ir_cron_luumos_shopify_payout_import').active)

    def test_a_cron_switched_on_elsewhere_shows_as_on(self):
        self._cron('ir_cron_luumos_shopify_webhook_reconcile').active = True
        self._cron('ir_cron_luumos_shopify_order_gap_watch').active = False
        settings = self.env['res.config.settings'].create({})
        self.assertTrue(settings.luumos_shopify_reconcile_webhooks)
        self.assertFalse(settings.luumos_shopify_watch_order_gaps)

    def test_safety_net_switches_drive_their_crons(self):
        self._save(luumos_shopify_reconcile_webhooks=True, luumos_shopify_watch_order_gaps=True)
        self.assertTrue(self._cron('ir_cron_luumos_shopify_webhook_reconcile').active)
        self.assertTrue(self._cron('ir_cron_luumos_shopify_order_gap_watch').active)

    # -- retention -------------------------------------------------------- #

    def test_one_retention_covers_every_queue(self):
        # The removal queue never had a retention of its own: it used to be
        # kept forever.
        Removal = self.env['luumos.shopify.order.removal.queue.line']
        self.Param.set_param(Removal._luumos_shopify_purge_param, False)
        self.Param.set_param('shopify_connector_by_luumos.queue_retention_days', '7')
        self.assertEqual(Removal._luumos_shopify_retention_days(), 7)

    def test_a_queue_own_retention_wins(self):
        Order = self.env['luumos.shopify.order.queue.line']
        self.Param.set_param('shopify_connector_by_luumos.queue_retention_days', '7')
        self.Param.set_param(Order._luumos_shopify_purge_param, '90')
        self.assertEqual(Order._luumos_shopify_retention_days(), 90)

    def test_the_purge_keeps_failed_lines_and_recent_ones(self):
        Line = self.env['luumos.shopify.order.queue.line']
        instance = self.env['luumos.shopify.instance'].create({
            'name': 'Purge Shop',
            'company_id': self.env.company.id,
            'luumos_shopify_shop_domain': 'purge-test.myshopify.com',
            'luumos_shopify_currency_code': 'CHF',
        })
        queue = self.env['luumos.shopify.order.queue'].create(
            {'luumos_shopify_instance_id': instance.id})

        def line(state, days_old):
            rec = Line.create({
                'luumos_shopify_queue_id': queue.id,
                'luumos_shopify_instance_id': instance.id,
                'entity_type': 'order',
                'direction': 'inbound',
                'state': state,
            })
            self.env.cr.execute(
                'UPDATE %s SET create_date = %%s WHERE id = %%s' % Line._table,
                (fields.Datetime.now() - timedelta(days=days_old), rec.id))
            return rec

        old_done = line('done', 40)
        new_done = line('done', 2)
        old_dead = line('dead_letter', 40)
        Line.invalidate_model(['create_date'])
        self.Param.set_param('shopify_connector_by_luumos.is_queue_delete', 'True')
        self.Param.set_param(Line._luumos_shopify_purge_param, False)
        self.Param.set_param('shopify_connector_by_luumos.queue_retention_days', '30')
        Line._luumos_shopify_cron_purge_done()
        self.assertFalse(old_done.exists())
        self.assertTrue(new_done.exists())
        self.assertTrue(old_dead.exists())

    # -- payment queue ------------------------------------------------------ #

    def test_the_payment_queue_cannot_be_switched_on(self):
        with self.assertRaises(UserError):
            self._save(luumos_shopify_sync_payment=True)
