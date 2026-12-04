# -*- coding: utf-8 -*-
"""Return gate, validate race and watchdog tick race.

* "Sync Returns" gates the return IMPORT only: the drain still runs the
  outbound lines with it off, and Settings keeps the return drain cron on.
* A concurrent update while validating a return is raised (Odoo retries the
  request), not swallowed by the Shopify return hook.
* A watchdog tick that loses the race to another drain is skipped quietly.
"""
from unittest.mock import patch

from psycopg2 import errors

from odoo.tests import TransactionCase, tagged

from ..models.luumos_shopify_cron_health import LUUMOS_SHOPIFY_WATCHDOG_LAST_TICK_PARAM

SYNC_PARAM = 'shopify_connector_by_luumos.sync_return'
OLD_TICK = '2020-01-01 00:00:00'


@tagged('post_install', '-at_install')
class TestLuumosShopifyReturnGateAndValidateRace(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.Param = cls.env['ir.config_parameter'].sudo()
        cls.Line = cls.env['luumos.shopify.return.queue.line']
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Gate Shop',
            'company_id': cls.env.company.id,
            'luumos_shopify_shop_domain': 'gate-test.myshopify.com',
            'luumos_shopify_currency_code': 'CHF',
        })
        cls.queue = cls.env['luumos.shopify.return.queue'].create({
            'luumos_shopify_instance_id': cls.instance.id,
        })

    def _line(self, direction):
        return self.Line.create({
            'luumos_shopify_queue_id': self.queue.id,
            'luumos_shopify_instance_id': self.instance.id,
            'entity_type': 'return',
            'direction': direction,
            'res_model': 'stock.picking',
            'res_id': 0,
            'external_id': 'gid://shopify/Return/%s' % direction,
        })

    def _drained(self):
        """Lines the drain would claim, without running them."""
        seen = self.Line.browse()

        def fake_claim(lines):
            nonlocal seen
            seen = lines
            return lines.browse()

        with patch.object(type(self.Line), '_luumos_shopify_claim', fake_claim), \
                patch.object(type(self.env['luumos.shopify.instance']), '_luumos_shopify_watchdog_tick',
                             lambda self: False):
            self.Line._luumos_shopify_cron_drain()
        return seen

    # -- gate ----------------------------------------------------------- #

    def test_sync_returns_off_still_drains_the_outbound_lines(self):
        self.Param.set_str(SYNC_PARAM, False)
        outbound, inbound = self._line('outbound'), self._line('inbound')
        drained = self._drained()
        self.assertIn(outbound, drained)
        self.assertNotIn(inbound, drained)

    def test_sync_returns_on_drains_both_directions(self):
        self.Param.set_str(SYNC_PARAM, 'True')
        outbound, inbound = self._line('outbound'), self._line('inbound')
        drained = self._drained()
        self.assertIn(outbound, drained)
        self.assertIn(inbound, drained)

    def test_other_queues_stay_fully_gated(self):
        Order = self.env['luumos.shopify.order.queue.line']
        self.Param.set_str(Order._luumos_shopify_sync_param, False)
        self.assertIsNone(Order._luumos_shopify_drain_gate_domain())

    def test_a_sync_switched_off_in_settings_gates_its_queue(self):
        # Settings store a switched-off boolean as the text 'False', which is
        # truthy; the gate must read it as a boolean.
        Order = self.env['luumos.shopify.order.queue.line']
        self.env['res.config.settings'].create({'luumos_shopify_sync_order': False}).execute()
        self.assertEqual(self.Param.get_str(Order._luumos_shopify_sync_param), 'False')
        self.assertIsNone(Order._luumos_shopify_drain_gate_domain())

    def test_saving_settings_keeps_the_return_drain_cron_on(self):
        cron = self.env.ref('shopify_connector_by_luumos.ir_cron_luumos_shopify_drain_return')
        cron.active = False
        self.env['res.config.settings'].create({'luumos_shopify_sync_return': False}).execute()
        self.assertTrue(cron.active)
        self.assertFalse(self.Param.get_bool(SYNC_PARAM))

    # -- validate race -------------------------------------------------- #

    def _picking(self):
        picking_type = self.env.ref('stock.picking_type_in')
        return self.env['stock.picking'].create({
            'picking_type_id': picking_type.id,
            'location_id': self.env.ref('stock.stock_location_customers').id,
            'location_dest_id': picking_type.default_location_dest_id.id,
        })

    def test_a_concurrent_update_in_the_return_hook_is_raised(self):
        picking = self._picking()
        with patch.object(type(picking), '_luumos_shopify_resolve_instance',
                          side_effect=errors.SerializationFailure()):
            with self.assertRaises(errors.SerializationFailure):
                picking._luumos_shopify_maybe_enqueue_return()

    def test_any_other_hook_failure_is_still_swallowed(self):
        picking = self._picking()
        with patch.object(type(picking), '_luumos_shopify_resolve_instance',
                          side_effect=ValueError('Shopify down')), \
                self.assertLogs('odoo.addons.shopify_connector_by_luumos.models.stock_picking',
                                level='ERROR'):
            picking._luumos_shopify_maybe_enqueue_return()

    # -- watchdog tick race --------------------------------------------- #

    def test_a_tick_that_loses_the_race_is_skipped_quietly(self):
        self.Param.set_str(LUUMOS_SHOPIFY_WATCHDOG_LAST_TICK_PARAM, OLD_TICK)
        Instance = self.env['luumos.shopify.instance']
        with patch.object(type(Instance), '_luumos_shopify_check_queue_cron_health',
                          side_effect=errors.SerializationFailure()), \
                self.assertLogs('odoo.addons.shopify_connector_by_luumos.models.luumos_shopify_cron_health',
                                level='INFO') as logs:
            self.assertFalse(Instance._luumos_shopify_watchdog_tick())
        self.assertFalse([r for r in logs.records if r.levelname == 'ERROR'])
        # Rolled back with the savepoint, and the cursor is still usable.
        self.assertEqual(self.Param.get_str(LUUMOS_SHOPIFY_WATCHDOG_LAST_TICK_PARAM), OLD_TICK)
        self.env.cr.execute('SELECT 1')
