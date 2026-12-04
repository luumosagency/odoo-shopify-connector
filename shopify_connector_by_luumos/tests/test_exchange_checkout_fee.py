# -*- coding: utf-8 -*-
"""A returns-app checkout can hold the return label fee on an exchange.

Only what the shopper paid beyond the fee is an upgrade payment. Counting the
fee as one shrinks appliedDiscount and Shopify shows the fee as due. The
amounts come from ``stock.picking._luumos_shopify_exchange_checkout_amounts``, which a
returns-app bridge implements; here it is faked.
"""
from types import SimpleNamespace

from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestLuumosShopifyExchangeCheckoutFee(TransactionCase):

    def _owed(self, paid, fee, units=1):
        picking = SimpleNamespace(_luumos_shopify_exchange_checkout_amounts=lambda: (paid, fee))
        return self.env['luumos.shopify.return.queue.line']._luumos_shopify_exchange_owed_per_unit(
            picking, units)

    def test_default_picking_owes_nothing(self):
        picking = self.env['stock.picking'].new({})
        self.assertEqual(picking._luumos_shopify_exchange_checkout_amounts(), (0.0, 0.0))

    def test_no_picking_owes_nothing(self):
        self.assertEqual(self.env['luumos.shopify.return.queue.line']._luumos_shopify_exchange_owed_per_unit(
            None, 1), 0.0)

    def test_fee_only_checkout_owes_nothing(self):
        self.assertEqual(self._owed(6.95, 6.95), 0.0)

    def test_upgrade_part_is_split_per_unit(self):
        self.assertAlmostEqual(self._owed(36.95, 6.95, units=2), 15.0)

    def test_waived_fee_never_goes_negative(self):
        self.assertEqual(self._owed(0.0, 6.95), 0.0)

    def test_no_fee_keeps_the_whole_checkout(self):
        self.assertAlmostEqual(self._owed(20.0, 0.0), 20.0)
