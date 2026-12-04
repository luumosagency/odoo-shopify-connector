# -*- coding: utf-8 -*-
"""Outbound auto-keyed enqueues collapse onto one pending line.

`_luumos_shopify_enqueue_line` derives a deterministic idempotency key for auto-keyed
callers (hooks, crons, manual buttons) and dedups on an exact match. That only
works while the record's FIRST line is unprocessed: once it is `done`, the
lookup keeps finding the done line, mints a distinct `K:<uuid>` key and opens a
NEW line every time. So a picking that writes the quant twice — once on reserve,
once on done — left two queue lines holding the same number, and the collapse
that would have caught it was guarded to inbound only.
"""
from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestLuumosShopifyOutboundEnqueueCollapse(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Collapse Shop',
            'company_id': cls.env.company.id,
            'luumos_shopify_shop_domain': 'collapse-shop.myshopify.com',
            'state': 'active',
        })
        cls.variant = cls.env['product.product'].create({
            'name': 'Collapse Widget', 'type': 'consu',
            'default_code': 'COLLAPSE-1',
            'luumos_shopify_inventory_item_id': 'gid://shopify/InventoryItem/8899',
        })
        cls.location_gid = 'gid://shopify/Location/62000000999'

    def _enqueue(self, quantity, **overrides):
        vals = dict(
            direction='outbound',
            res_model='product.product',
            res_id=self.variant.id,
            external_id=self.location_gid,
            payload={'available_quantity': quantity},
            trigger_source='hook',
        )
        vals.update(overrides)
        return self.env['luumos.shopify.stock.queue.line']._luumos_shopify_enqueue(
            self.instance, **vals)

    def _pending(self):
        return self.env['luumos.shopify.stock.queue.line'].search([
            ('res_id', '=', self.variant.id),
            ('direction', '=', 'outbound'),
            ('state', 'in', ('pending', 'retrying')),
        ])

    def test_a_second_change_after_a_done_line_reuses_one_line(self):
        first = self._enqueue(10)
        first.state = 'done'
        second = self._enqueue(7)
        third = self._enqueue(5)

        self.assertEqual(second, third, 'both must land on the same line')
        self.assertEqual(len(self._pending()), 1,
                         'one pending line, not one per write')

    def test_the_reused_line_carries_the_newest_figure(self):
        self._enqueue(10).state = 'done'
        self._enqueue(7)
        line = self._enqueue(5)
        self.assertEqual(line.payload, '{"available_quantity": 5}')

    def test_the_done_line_is_left_as_history(self):
        first = self._enqueue(10)
        first.state = 'done'
        self._enqueue(7)
        self.assertEqual(first.state, 'done',
                         'completed work is an immutable record')

    def test_a_line_being_worked_on_is_not_touched(self):
        """A worker may be mid-run; mutating its payload would corrupt it."""
        self._enqueue(10).state = 'done'
        in_flight = self._enqueue(7)
        in_flight.state = 'in_progress'

        fresh = self._enqueue(5)

        self.assertNotEqual(fresh, in_flight)
        self.assertEqual(in_flight.payload, '{"available_quantity": 7}')

    def test_another_variant_gets_its_own_line(self):
        """Collapse is per record — one Shopify location holds a line per
        variant, so matching on external_id alone would merge them."""
        other = self.env['product.product'].create({
            'name': 'Other Collapse Widget', 'type': 'consu',
            'default_code': 'COLLAPSE-2',
            'luumos_shopify_inventory_item_id': 'gid://shopify/InventoryItem/8900',
        })
        self._enqueue(10).state = 'done'
        mine = self._enqueue(7)
        theirs = self._enqueue(3, res_id=other.id)

        self.assertNotEqual(mine, theirs)

    def test_an_explicit_event_still_dedups_by_its_own_id(self):
        """A real delivery id names one delivery: unchanged behaviour."""
        self._enqueue(10).state = 'done'
        first = self._enqueue(7, source_event_id='evt-1')
        again = self._enqueue(9, source_event_id='evt-1')
        other = self._enqueue(4, source_event_id='evt-2')

        self.assertEqual(first, again, 'the same delivery id must dedup')
        self.assertNotEqual(first, other, 'a different delivery is new work')
