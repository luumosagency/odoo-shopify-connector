# -*- coding: utf-8 -*-
"""The AfterShip checkout can hold the return label fee on an exchange.

Only what the shopper paid beyond the fee is an upgrade payment. Counting the
fee as one shrinks appliedDiscount and Shopify shows the fee as due.
"""
import json
from types import SimpleNamespace

from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestShpfyExchangeCheckoutFee(TransactionCase):

    def _owed(self, payload, units=1):
        picking = SimpleNamespace(
            _fields={'aftership_return_payload': True},
            aftership_return_payload=json.dumps(payload),
        )
        return self.env['shpfy.return.queue.line']._shpfy_exchange_owed_per_unit(
            picking, units)

    def test_fee_only_checkout_owes_nothing(self):
        self.assertEqual(self._owed({
            'checkout_total': {'amount': '6.95', 'currency': 'EUR'},
            'cost_of_return': {'value': {'amount': '6.95', 'currency': 'EUR'}},
        }), 0.0)

    def test_upgrade_part_is_split_per_unit(self):
        self.assertAlmostEqual(self._owed({'data': {
            'checkout_total': {'amount': '36.95', 'currency': 'EUR'},
            'cost_of_return': {'value': {'amount': '6.95', 'currency': 'EUR'}},
        }}, units=2), 15.0)

    def test_waived_fee_never_goes_negative(self):
        self.assertEqual(self._owed({
            'checkout_total': {'amount': '0.00', 'currency': 'EUR'},
            'cost_of_return': {'value': {'amount': '6.95', 'currency': 'EUR'}},
        }), 0.0)

    def test_no_fee_keeps_the_whole_checkout(self):
        self.assertAlmostEqual(self._owed({
            'checkout_total': {'amount': '20.00', 'currency': 'CHF'},
        }), 20.0)
