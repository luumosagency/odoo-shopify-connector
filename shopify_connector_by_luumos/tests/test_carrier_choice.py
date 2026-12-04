# -*- coding: utf-8 -*-
"""Unit tests for the customer-chosen shipping variant → mapped carrier pin.

Exercises ``shpfy.order.queue.line._shpfy_apply_carrier_choice`` directly (no
network): it mutates the order vals in place, writing ``carrier_id`` plus the
``_shpfy_carrier_lock_vals`` pin only when the chosen shipping line's title resolves
to a delivery method that has ``shpfy_map_to_carrier_id`` set. Everything else is
left untouched. Also asserts the resolver never creates a delivery.carrier.
"""
from unittest.mock import patch

from odoo.tests import TransactionCase, tagged


class _InstanceStub:
    """Minimal stand-in for a shpfy.instance — only company_id is read."""
    def __init__(self, company):
        self.company_id = company


@tagged('post_install', '-at_install')
class TestShpfyCarrierChoice(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Carrier = cls.env['delivery.carrier']
        cls.Queue = cls.env['shpfy.order.queue.line']
        cls.product = cls.env['product.product'].create({
            'name': 'Delivery test product', 'type': 'service',
        })
        # Operational + checkout-choice carrier, one record mapped to itself.
        cls.overnight = cls.Carrier.create({
            'name': 'DHL Overnight Express',
            'product_id': cls.product.id,
        })
        cls.overnight.shpfy_map_to_carrier_id = cls.overnight.id
        # An unmapped, ordinary method.
        cls.standard = cls.Carrier.create({
            'name': 'Standardversand', 'product_id': cls.product.id,
        })
        cls.instance = _InstanceStub(cls.env.company)

    def _apply(self, title):
        vals = {}
        body = {'shippingLines': {'nodes': [{'title': title}]}}
        self.Queue._shpfy_apply_carrier_choice(self.instance, body, vals)
        return vals

    def test_mapped_choice_pins_and_locks(self):
        vals = self._apply('DHL Overnight Express')
        self.assertEqual(vals.get('carrier_id'), self.overnight.id)
        for key, value in self.Queue._shpfy_carrier_lock_vals().items():
            self.assertEqual(vals.get(key), value)

    def test_pin_values_come_from_the_extension_point(self):
        Line = type(self.Queue)
        with patch.object(Line, '_shpfy_carrier_lock_vals',
                          lambda self: {'client_order_ref': 'PINNED'}):
            vals = self._apply('DHL Overnight Express')
        self.assertEqual(vals.get('client_order_ref'), 'PINNED')

    def test_no_pin_without_a_routing_module(self):
        if 'carrier_allocation_locked' in self.env['sale.order']._fields:
            self.skipTest('a carrier routing module is installed')
        self.assertEqual(self.Queue._shpfy_carrier_lock_vals(), {})

    def test_unmapped_choice_writes_nothing(self):
        vals = self._apply('Standardversand')
        self.assertNotIn('carrier_id', vals)
        self.assertNotIn('carrier_allocation_locked', vals)

    def test_unknown_title_writes_nothing_and_creates_no_carrier(self):
        before = self.Carrier.search_count([])
        vals = self._apply('Some Rate That Has No Odoo Carrier')
        self.assertEqual(vals, {})
        self.assertEqual(self.Carrier.search_count([]), before,
                         "resolver must be search-only — never create a carrier")
