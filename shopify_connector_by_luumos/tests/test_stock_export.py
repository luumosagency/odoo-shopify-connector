# -*- coding: utf-8 -*-
"""Stock OUTBOUND (`inventorySetQuantities`) handler tests.

No network: the queue line's ``_luumos_shopify_get_client`` is patched to a fake whose
``execute`` records the (query, variables) and returns a canned success. We
assert the two things the store's effective Admin API now requires:

* the mutation string carries the ``@idempotent`` directive on the
  ``inventorySetQuantities`` field (mandatory as of 2026-04), and
* a STABLE idempotency key is computed and passed as the ``idempotencyKey``
  GraphQL variable — the same line yields the same key across retries, a
  different quantity yields a different key, and no random/time component is
  used (recomputation matches).

It also guards the input shape: per-item ``changeFromQuantity: None``.
"""
import json

from odoo.tests import TransactionCase, tagged


class _FakeClient:
    """Records executed (query, variables) and returns a canned success."""

    def __init__(self):
        self.calls = []

    def execute(self, query, variables=None, **kwargs):
        self.calls.append((query, variables))
        return {'data': {'inventorySetQuantities': {
            'inventoryAdjustmentGroup': {'createdAt': '2026-08-05T00:00:00Z',
                                         'reason': 'correction'},
            'userErrors': [],
        }}}


@tagged('post_install', '-at_install')
class TestLuumosShopifyStockOutbound(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Stock Export Test Shop',
            'company_id': cls.env.company.id,
            'luumos_shopify_shop_domain': 'stock-export-test.myshopify.com',
        })
        cls.product = cls.env['product.product'].create({
            'name': 'Test Export Widget',
            'type': 'consu',
            'is_storable': True,
            'default_code': 'W6-EXPORT',
            'luumos_shopify_inventory_item_id': 'gid://shopify/InventoryItem/46000000009999',
        })
        cls.stock_queue = cls.env['luumos.shopify.stock.queue'].create({
            'luumos_shopify_instance_id': cls.instance.id,
        })

    def _make_line(self, available):
        return self.env['luumos.shopify.stock.queue.line'].create({
            'luumos_shopify_queue_id': self.stock_queue.id,
            'luumos_shopify_instance_id': self.instance.id,
            'entity_type': 'stock',
            'direction': 'outbound',
            'res_model': 'product.product',
            'res_id': self.product.id,
            'external_id': 'gid://shopify/Location/62000000009',
            'payload': json.dumps({'available_quantity': available}),
        })

    def _run(self, line):
        fake = _FakeClient()
        self.patch(type(self.instance), '_luumos_shopify_get_client', lambda inst: fake)
        result = line._process_outbound()
        self.assertEqual(len(fake.calls), 1)
        query, variables = fake.calls[0]
        return result, query, variables

    def test_mutation_carries_idempotent_directive(self):
        line = self._make_line(7)
        _result, query, variables = self._run(line)
        # The directive attaches to the mutation field and takes a key argument.
        self.assertIn('@idempotent(key: $idempotencyKey)', query)
        self.assertIn('$idempotencyKey: String!', query)
        # The key is passed as a variable (non-empty stable string).
        self.assertIn('idempotencyKey', variables)
        self.assertTrue(variables['idempotencyKey'])
        self.assertIsInstance(variables['idempotencyKey'], str)

    def test_idempotency_key_is_stable_and_recomputable(self):
        line = self._make_line(7)
        _result, _query, variables = self._run(line)
        key = variables['idempotencyKey']
        # Recomputing from the same work unit yields the same key (no random /
        # time component) — a retry of the SAME line reuses the SAME key.
        recomputed = line._luumos_shopify_stock_idempotency_key(
            self.instance, self.product.luumos_shopify_inventory_item_id, line.external_id, 7,
        )
        self.assertEqual(key, recomputed)

    def test_idempotency_key_differs_per_work_unit(self):
        line_a = self._make_line(7)
        _r, _q, vars_a = self._run(line_a)
        line_b = self._make_line(9)
        _r, _q, vars_b = self._run(line_b)
        # Different line id AND different quantity → different key.
        self.assertNotEqual(vars_a['idempotencyKey'], vars_b['idempotencyKey'])

    def test_input_shape_preserved_from_16312(self):
        line = self._make_line(7)
        _result, _query, variables = self._run(line)
        quantities = variables['input']['quantities']
        self.assertEqual(len(quantities), 1)
        qty = quantities[0]
        # Per-item compare opt-out via changeFromQuantity: None.
        self.assertIn('changeFromQuantity', qty)
        self.assertIsNone(qty['changeFromQuantity'])
        self.assertEqual(qty['quantity'], 7)
        self.assertEqual(qty['inventoryItemId'], self.product.luumos_shopify_inventory_item_id)
        self.assertEqual(qty['locationId'], line.external_id)
