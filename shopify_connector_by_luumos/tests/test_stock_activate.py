# -*- coding: utf-8 -*-
"""A variant not yet stocked at a mapped location is activated, not failed.

``inventorySetQuantities`` has nothing to set until the inventory item has an
``InventoryLevel`` at the location, and comes back with::

    userErrors: [{'field': ['input','quantities','0','locationId'],
                  'message': 'The specified inventory item is not stocked at the
                              location.', 'code': 'ITEM_NOT_STOCKED_AT_LOCATION'}]

Every stock line for a newly mapped location, or for a variant added to a shop
that already had one, died on that. The handler now calls ``inventoryActivate``,
which creates the level AND takes the quantity in one round trip.

No network: the instance's ``_luumos_shopify_get_client`` is patched to a fake that can
be told which mutation to fail and how.
"""
import json

from odoo.tests import TransactionCase, tagged

NOT_STOCKED = {
    'field': ['input', 'quantities', '0', 'locationId'],
    'message': 'The specified inventory item is not stocked at the location.',
    'code': 'ITEM_NOT_STOCKED_AT_LOCATION',
}
LEVEL_GID = 'gid://shopify/InventoryLevel/77000000001?inventory_item_id=99000000009'


class _FakeClient:
    """Answers both stock mutations; `set_errors` / `activate_errors` injectable."""

    def __init__(self, set_errors=None, activate_errors=None, level_id=LEVEL_GID):
        self.calls = []
        self.set_errors = list(set_errors or [])
        self.activate_errors = list(activate_errors or [])
        self.level_id = level_id

    def execute(self, query, variables=None, **kwargs):
        self.calls.append((query, variables))
        if 'inventoryActivate' in query:
            return {'data': {'inventoryActivate': {
                'inventoryLevel': {'id': self.level_id} if self.level_id else None,
                'userErrors': self.activate_errors,
            }}}
        return {'data': {'inventorySetQuantities': {
            'inventoryAdjustmentGroup': {'createdAt': '2026-10-09T00:00:00Z',
                                         'reason': 'correction'},
            'userErrors': self.set_errors,
        }}}

    @property
    def mutations(self):
        return ['activate' if 'inventoryActivate' in q else 'set'
                for q, _v in self.calls]


@tagged('post_install', '-at_install')
class TestLuumosShopifyStockActivate(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Stock Activate Test Shop',
            'company_id': cls.env.company.id,
            'luumos_shopify_shop_domain': 'stock-activate-test.myshopify.com',
            'state': 'active',
        })
        cls.warehouse = cls.env['stock.warehouse'].search(
            [('company_id', '=', cls.env.company.id)], limit=1)
        cls.location_gid = 'gid://shopify/Location/88000000001'
        cls.mapping = cls.env['luumos.shopify.location.mapping'].create({
            'luumos_shopify_instance_id': cls.instance.id,
            'luumos_shopify_location_id': cls.location_gid,
            'luumos_shopify_location_name': 'Activate Test Location',
            'warehouse_id': cls.warehouse.id,
            'export_stock': True,
        })
        cls.product = cls.env['product.product'].create({
            'name': 'Activate Widget',
            'type': 'consu',
            'is_storable': True,
            'default_code': 'ACT-WIDGET',
            'luumos_shopify_inventory_item_id': 'gid://shopify/InventoryItem/99000000009',
        })
        cls.queue = cls.env['luumos.shopify.stock.queue'].create({
            'luumos_shopify_instance_id': cls.instance.id,
        })
        # The handler re-reads on-hand at process time, so the figure
        # it pushes comes from stock, not from the enqueued payload. Seed 5 in
        # the mapped warehouse so both the set and the activate carry 5.
        cls.env['stock.quant']._update_available_quantity(
            cls.product, cls.warehouse.lot_stock_id, 5)

    # ---- helpers -------------------------------------------------------- #

    def _make_line(self, available=5, location_gid=None):
        return self.env['luumos.shopify.stock.queue.line'].create({
            'luumos_shopify_queue_id': self.queue.id,
            'luumos_shopify_instance_id': self.instance.id,
            'entity_type': 'stock',
            'direction': 'outbound',
            'res_model': 'product.product',
            'res_id': self.product.id,
            'external_id': location_gid or self.location_gid,
            'payload': json.dumps({'available_quantity': available}),
        })

    def _run(self, line, **fake_kwargs):
        fake = _FakeClient(**fake_kwargs)
        self.patch(type(self.instance), '_luumos_shopify_get_client', lambda inst: fake)
        return line._process_outbound(), fake

    def _activate_vars(self, fake):
        return next(v for q, v in fake.calls if 'inventoryActivate' in q)

    # ------------------------------------------------------------------ #

    def test_a_not_stocked_item_is_activated_with_its_quantity(self):
        """The repair is one extra call that both stocks AND sets."""
        line = self._make_line(available=5)
        result, fake = self._run(line, set_errors=[NOT_STOCKED])

        self.assertEqual(fake.mutations, ['set', 'activate'])
        variables = self._activate_vars(fake)
        self.assertEqual(variables['inventoryItemId'],
                         self.product.luumos_shopify_inventory_item_id)
        self.assertEqual(variables['locationId'], self.location_gid)
        self.assertEqual(variables['available'], 5,
                         'activating carries the quantity — no second set call')
        self.assertIn('Stocked and set available = 5', result['summary'])

    def test_the_activate_key_differs_from_the_set_key(self):
        """Same work unit, different mutation — Shopify must not collapse them."""
        line = self._make_line(available=5)
        _result, fake = self._run(line, set_errors=[NOT_STOCKED])
        set_vars = next(v for q, v in fake.calls if 'inventorySetQuantities' in q)
        self.assertNotEqual(self._activate_vars(fake)['idempotencyKey'],
                            set_vars['idempotencyKey'])
        self.assertTrue(self._activate_vars(fake)['idempotencyKey'])

    def test_a_clean_set_never_activates(self):
        """The repair costs nothing on the normal path."""
        line = self._make_line(available=5)
        result, fake = self._run(line)
        self.assertEqual(fake.mutations, ['set'])
        self.assertIn('Set available = 5', result['summary'])
        self.assertNotIn('Stocked', result['summary'])

    def test_a_different_user_error_still_fails(self):
        """Only the not-stocked complaint is repairable; the rest must surface."""
        line = self._make_line(available=5)
        with self.assertRaises(ValueError) as caught:
            self._run(line, set_errors=[{'field': ['input'], 'message': 'Nope',
                                         'code': 'INVALID'}])
        self.assertIn('inventorySetQuantities userErrors', str(caught.exception))

    def test_a_second_error_alongside_it_is_not_papered_over(self):
        """A real failure next to the repairable one is still a failure."""
        line = self._make_line(available=5)
        other = {'field': ['input'], 'message': 'Also broken', 'code': 'INVALID'}
        with self.assertRaises(ValueError) as caught:
            self._run(line, set_errors=[NOT_STOCKED, other])
        self.assertIn('inventorySetQuantities userErrors', str(caught.exception))

    def test_an_unmapped_location_is_not_activated(self):
        """We do not invent a stock level at a location nobody maps."""
        line = self._make_line(available=5,
                               location_gid='gid://shopify/Location/88000000999')
        with self.assertRaises(ValueError) as caught:
            self._run(line, set_errors=[NOT_STOCKED])
        message = str(caught.exception)
        self.assertIn('no location mapping owns that location', message)

    def test_a_failing_activate_fails_the_line(self):
        """An activate that Shopify refuses is reported, not swallowed."""
        line = self._make_line(available=5)
        with self.assertRaises(ValueError) as caught:
            self._run(line, set_errors=[NOT_STOCKED],
                      activate_errors=[{'field': ['locationId'],
                                        'message': 'Location is deactivated'}])
        self.assertIn('inventoryActivate userErrors', str(caught.exception))

    def test_an_activate_with_no_level_back_fails_the_line(self):
        """No InventoryLevel in the response means the item is still not stocked."""
        line = self._make_line(available=5)
        with self.assertRaises(ValueError) as caught:
            self._run(line, set_errors=[NOT_STOCKED], level_id=None)
        self.assertIn('returned no inventory level', str(caught.exception))
