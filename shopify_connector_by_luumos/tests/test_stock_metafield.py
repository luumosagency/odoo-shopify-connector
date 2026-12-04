# -*- coding: utf-8 -*-
"""Stock INBOUND + metafield push/pull handler tests.

Stock inbound is hard-disabled by policy (Odoo is the stock master),
so the stock-inbound cases here assert that `_process_inbound` is a no-op and
never writes on-hand — even for a fully mapped item+location. Metafield
inbound/outbound is a separate model and is unaffected.

No network. Stock inbound is exercised entirely through the webhook-body path
(available carried in the payload) so no client is needed; metafield push/pull
patch the queue line's `_luumos_shopify_get_client` to a fake whose `execute` records
mutations / returns canned reads.

Every queue line is created against a real header (luumos_shopify_queue_id is
required=True) and passes luumos_shopify_instance_id.
"""
import json

from odoo.tests import TransactionCase, tagged


class _FakeClient:
    """Records mutations and answers reads from a scripted map."""

    def __init__(self, responses=None):
        self.calls = []
        self._responses = responses or {}

    def execute(self, query, variables=None):
        self.calls.append((query, variables))
        # Route by a distinctive substring in the operation.
        if 'metafieldsSet' in query:
            return {'data': {'metafieldsSet': {'metafields': [], 'userErrors': []}}}
        if 'luumosShopifyMetafieldRead' in query or 'node(id:' in query:
            key = (variables or {}).get('key')
            value = self._responses.get(key)
            return {'data': {'node': {'metafield': {'value': value} if value is not None else None}}}
        return {'data': {}}


@tagged('post_install', '-at_install')
class TestLuumosShopifyStockInbound(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Stock Metafield Test Shop',
            'company_id': cls.env.company.id,
            'luumos_shopify_shop_domain': 'stock-metafield-test.myshopify.com',
        })
        cls.ExternalId = cls.env['luumos.shopify.external.id']
        cls.warehouse = cls.env['stock.warehouse'].search(
            [('company_id', '=', cls.env.company.id)], limit=1)

        cls.product = cls.env['product.product'].create({
            'name': 'Test Widget',
            'type': 'consu',
            'is_storable': True,
            'default_code': 'W6-WIDGET',
            'luumos_shopify_inventory_item_id': 'gid://shopify/InventoryItem/46000000000001',
        })
        # The product import records this mapping so inbound can reverse-resolve the variant.
        cls.ExternalId._luumos_shopify_set(
            cls.instance, cls.product, 'inventory_level',
            'gid://shopify/InventoryItem/46000000000001')

        cls.location_mapping = cls.env['luumos.shopify.location.mapping'].create({
            'luumos_shopify_instance_id': cls.instance.id,
            'luumos_shopify_location_id': 'gid://shopify/Location/62000000001',
            'luumos_shopify_location_name': 'Main',
            'warehouse_id': cls.warehouse.id,
            'import_inventory_levels': True,
        })

        cls.stock_queue = cls.env['luumos.shopify.stock.queue'].create({
            'luumos_shopify_instance_id': cls.instance.id,
        })

    def _make_stock_line(self, body):
        return self.env['luumos.shopify.stock.queue.line'].create({
            'luumos_shopify_queue_id': self.stock_queue.id,
            'luumos_shopify_instance_id': self.instance.id,
            'entity_type': 'stock',
            'direction': 'inbound',
            'external_id': 'gid://shopify/InventoryItem/46000000000001',
            'payload': json.dumps({'topic': 'inventory_levels/update', 'body': body}),
        })

    def _on_hand(self):
        location = self.warehouse.lot_stock_id
        quant = self.env['stock.quant'].search([
            ('product_id', '=', self.product.id),
            ('location_id', '=', location.id),
        ], limit=1)
        return quant.quantity if quant else 0.0

    def test_inbound_mapped_item_does_not_write_on_hand(self):
        """POLICY: inbound stock is disabled — even a fully mapped
        item+location webhook must NOT touch Odoo on-hand. Odoo is the master.
        """
        line = self._make_stock_line({
            'inventory_item_id': 46000000000001,
            'location_id': 62000000001,
            'available': 7,
        })
        result = line._process_inbound()
        self.assertEqual(result, {'actual_cost': 0})
        self.assertEqual(self._on_hand(), 0.0)

    def test_inbound_repeated_updates_never_change_on_hand(self):
        """Repeated mapped inbound webhooks stay a no-op — no set/overwrite."""
        self._make_stock_line({
            'inventory_item_id': 46000000000001,
            'location_id': 62000000001, 'available': 7,
        })._process_inbound()
        self._make_stock_line({
            'inventory_item_id': 46000000000001,
            'location_id': 62000000001, 'available': 3,
        })._process_inbound()
        self.assertEqual(self._on_hand(), 0.0)

    def test_inbound_unmapped_item_is_noop(self):
        """An inventory item we never imported is ignored, not an error."""
        line = self.env['luumos.shopify.stock.queue.line'].create({
            'luumos_shopify_queue_id': self.stock_queue.id,
            'luumos_shopify_instance_id': self.instance.id,
            'entity_type': 'stock',
            'direction': 'inbound',
            'external_id': 'gid://shopify/InventoryItem/99999999999999',
            'payload': json.dumps({'body': {
                'inventory_item_id': 99999999999999,
                'location_id': 62000000001, 'available': 5,
            }}),
        })
        result = line._process_inbound()
        self.assertEqual(result, {'actual_cost': 0})
        self.assertEqual(self._on_hand(), 0.0)

    def test_inbound_unmapped_location_is_noop(self):
        """A location with no mapping (or import off) is ignored."""
        line = self._make_stock_line({
            'inventory_item_id': 46000000000001,
            'location_id': 62000000999,   # not mapped
            'available': 9,
        })
        result = line._process_inbound()
        self.assertEqual(result, {'actual_cost': 0})
        self.assertEqual(self._on_hand(), 0.0)

    # -- outbound (Odoo -> Shopify) ----------------------------------- #

    def test_outbound_sets_available_unconditionally(self):
        """The push builds an inventorySetQuantities input that opts out of the
        compare-and-swap check the Admin API 2026-01 way: no top-level
        `ignoreCompareQuantity` / per-item `compareQuantity` (deprecated,
        removed in 2026-04), but `changeFromQuantity: None` on each element so
        the connector authoritatively overwrites Shopify's available quantity.

        The quantity sent is the mapped location's on-hand read at PROCESS time
       , so the fixture puts the 42 on the stock location rather than
        only in the queued payload.
        """
        fake = _FakeClient()
        self.patch(type(self.instance), '_luumos_shopify_get_client', lambda self: fake)
        self.env['stock.quant']._update_available_quantity(
            self.product, self.warehouse.lot_stock_id, 42)
        line = self.env['luumos.shopify.stock.queue.line'].create({
            'luumos_shopify_queue_id': self.stock_queue.id,
            'luumos_shopify_instance_id': self.instance.id,
            'entity_type': 'stock',
            'direction': 'outbound',
            'res_id': self.product.id,
            'external_id': 'gid://shopify/Location/62000000001',
            'payload': json.dumps({'available_quantity': 42}),
        })

        result = line._process_outbound()
        self.assertEqual(result['actual_cost'], 10)

        self.assertEqual(len(fake.calls), 1)
        query, variables = fake.calls[0]
        self.assertIn('inventorySetQuantities', query)
        inp = variables['input']
        # Shopify's deprecated compare-check opt-out field must be gone.
        self.assertNotIn('ignoreCompareQuantity', inp)
        self.assertEqual(inp['reason'], 'correction')
        self.assertEqual(inp['name'], 'available')
        self.assertEqual(len(inp['quantities']), 1)
        qty = inp['quantities'][0]
        self.assertEqual(qty['inventoryItemId'], self.product.luumos_shopify_inventory_item_id)
        self.assertEqual(qty['locationId'], 'gid://shopify/Location/62000000001')
        self.assertEqual(qty['quantity'], 42)
        self.assertNotIn('compareQuantity', qty)
        # Explicit null == unconditional set (bypass compare-and-swap).
        self.assertIn('changeFromQuantity', qty)
        self.assertIsNone(qty['changeFromQuantity'])


@tagged('post_install', '-at_install')
class TestLuumosShopifyMetafieldPushPull(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Metafield Test Shop',
            'company_id': cls.env.company.id,
            'luumos_shopify_shop_domain': 'metafield-test.myshopify.com',
        })
        cls.ExternalId = cls.env['luumos.shopify.external.id']

        cls.template = cls.env['product.template'].create({
            'name': 'Metafield Widget',
            'luumos_shopify_instance_id': cls.instance.id,
            'luumos_shopify_external_id': 'gid://shopify/Product/8100000000001',
        })
        cls.ExternalId._luumos_shopify_set(
            cls.instance, cls.template, 'product',
            'gid://shopify/Product/8100000000001')

        # A text field to map. sale_ok is boolean and always present, but we
        # want a text metafield too; description_sale is a stock text field.
        cls.field_text = cls.env['ir.model.fields'].search([
            ('model', '=', 'product.template'),
            ('name', '=', 'description_sale'),
        ], limit=1)
        cls.field_bool = cls.env['ir.model.fields'].search([
            ('model', '=', 'product.template'),
            ('name', '=', 'sale_ok'),
        ], limit=1)

        cls.mapping_push = cls.env['luumos.shopify.metafield.mapping'].create({
            'luumos_shopify_instance_id': cls.instance.id,
            'name': 'Sale description',
            'odoo_model': 'product.template',
            'odoo_field_id': cls.field_text.id,
            'metafield_namespace': 'custom',
            'metafield_key': 'sale_description',
            'metafield_type': 'single_line_text_field',
            'direction': 'push',
            'active': True,
        })
        cls.queue = cls.env['luumos.shopify.metafield.queue'].create({
            'luumos_shopify_instance_id': cls.instance.id,
        })

    def _patch_client(self, line, fake):
        self.patch(type(self.instance), '_luumos_shopify_get_client', lambda self: fake)

    def _make_line(self, *, direction, res_model='product.template', res_id=None, payload=None):
        return self.env['luumos.shopify.metafield.queue.line'].create({
            'luumos_shopify_queue_id': self.queue.id,
            'luumos_shopify_instance_id': self.instance.id,
            'entity_type': 'metafield',
            'direction': direction,
            'res_model': res_model,
            'res_id': res_id or self.template.id,
            'payload': json.dumps(payload) if payload is not None else False,
        })

    # -- push --------------------------------------------------------- #

    def test_push_sets_metafield_from_odoo_field(self):
        """Outbound push serialises the Odoo field into a metafieldsSet call."""
        self.template.description_sale = 'Ships in 2 days'
        fake = _FakeClient()
        line = self._make_line(direction='outbound')
        self._patch_client(line, fake)

        result = line._process_outbound()
        self.assertEqual(result, {'actual_cost': 10})

        self.assertEqual(len(fake.calls), 1)
        _query, variables = fake.calls[0]
        metafields = variables['metafields']
        self.assertEqual(len(metafields), 1)
        mf = metafields[0]
        self.assertEqual(mf['ownerId'], 'gid://shopify/Product/8100000000001')
        self.assertEqual(mf['namespace'], 'custom')
        self.assertEqual(mf['key'], 'sale_description')
        self.assertEqual(mf['type'], 'single_line_text_field')
        self.assertEqual(mf['value'], 'Ships in 2 days')

    def test_push_without_owner_gid_is_noop(self):
        """No resolvable owner GID → defer (no mutation, no error)."""
        tmpl = self.env['product.template'].create({'name': 'Unlinked'})
        fake = _FakeClient()
        line = self._make_line(direction='outbound', res_id=tmpl.id)
        self._patch_client(line, fake)

        result = line._process_outbound()
        self.assertEqual(result, {'actual_cost': 0})
        self.assertEqual(fake.calls, [])

    def test_push_boolean_serialises_true_false(self):
        """A boolean mapping pushes the JSON literals true/false."""
        self.env['luumos.shopify.metafield.mapping'].create({
            'luumos_shopify_instance_id': self.instance.id,
            'name': 'Sellable',
            'odoo_model': 'product.template',
            'odoo_field_id': self.field_bool.id,
            'metafield_namespace': 'custom',
            'metafield_key': 'sellable',
            'metafield_type': 'boolean',
            'direction': 'push',
            'active': True,
        })
        self.template.description_sale = 'x'
        self.template.sale_ok = True
        fake = _FakeClient()
        line = self._make_line(direction='outbound')
        self._patch_client(line, fake)
        line._process_outbound()

        _query, variables = fake.calls[0]
        by_key = {m['key']: m for m in variables['metafields']}
        self.assertEqual(by_key['sellable']['value'], 'true')
        self.assertEqual(by_key['sellable']['type'], 'boolean')

    # -- pull --------------------------------------------------------- #

    def test_pull_writes_odoo_field_from_payload_body(self):
        """Inbound pull writes the Odoo field from a metafield in the payload."""
        self.mapping_push.direction = 'both'  # pull-eligible
        line = self._make_line(direction='inbound', payload={'body': {
            'metafields': [{
                'namespace': 'custom', 'key': 'sale_description',
                'value': 'Back in stock soon',
            }],
        }})
        # No client needed — value is in the payload.
        fake = _FakeClient()
        self._patch_client(line, fake)

        result = line._process_inbound()
        self.assertEqual(result, {'actual_cost': 0})
        self.assertEqual(self.template.description_sale, 'Back in stock soon')
        self.assertEqual(fake.calls, [])

    def test_pull_reads_metafield_via_graphql_when_absent(self):
        """With no payload value, inbound pull reads it live and writes it."""
        self.mapping_push.direction = 'pull'
        fake = _FakeClient(responses={'sale_description': 'Fetched value'})
        line = self._make_line(direction='inbound', payload={'body': {}})
        self._patch_client(line, fake)

        result = line._process_inbound()
        self.assertEqual(result, {'actual_cost': 1})
        self.assertEqual(self.template.description_sale, 'Fetched value')
        self.assertEqual(len(fake.calls), 1)

    def test_pull_no_pull_mappings_is_noop(self):
        """Only push mappings exist → inbound pull is a no-op."""
        fake = _FakeClient()
        line = self._make_line(direction='inbound', payload={'body': {}})
        self._patch_client(line, fake)
        result = line._process_inbound()
        self.assertEqual(result, {'actual_cost': 0})
        self.assertEqual(fake.calls, [])

    # -- typed value coercion ----------------------------------------- #

    def _weight_field(self):
        return self.env['ir.model.fields'].search([
            ('model', '=', 'product.template'),
            ('name', '=', 'weight'),
        ], limit=1)

    def _make_weight_mapping(self, direction):
        return self.env['luumos.shopify.metafield.mapping'].create({
            'luumos_shopify_instance_id': self.instance.id,
            'name': 'Shipping weight',
            'odoo_model': 'product.template',
            'odoo_field_id': self._weight_field().id,
            'metafield_namespace': 'custom',
            'metafield_key': 'shipping_weight',
            'metafield_type': 'weight',
            'direction': direction,
            'active': True,
        })

    def test_pull_measurement_writes_numeric_value(self):
        """A weight metafield ({"value":..,"unit":..}) lands as a float, not 0.0.

        Regression: measurement metafield values are JSON objects, so
        the old `float(raw)` on the whole string coerced to 0.0 and the mapped
        Odoo field never got the real value.
        """
        self._make_weight_mapping('pull')
        line = self._make_line(direction='inbound', payload={'body': {
            'metafields': [{
                'namespace': 'custom', 'key': 'shipping_weight',
                'value': '{"value":2.5,"unit":"KILOGRAMS"}',
            }],
        }})
        fake = _FakeClient()
        self._patch_client(line, fake)

        result = line._process_inbound()
        self.assertEqual(result, {'actual_cost': 0})
        self.assertEqual(self.template.weight, 2.5)

    def test_push_measurement_serialises_json_object(self):
        """Outbound push wraps the Odoo scalar into Shopify's measurement JSON.

        Regression: the old `str(value)` pushed a bare '2.5' to a
        weight metafield, which Shopify rejects → the line dead-lettered and the
        push never reflected.
        """
        self._make_weight_mapping('push')
        self.template.weight = 2.5
        fake = _FakeClient()
        line = self._make_line(direction='outbound')
        self._patch_client(line, fake)

        line._process_outbound()
        _query, variables = fake.calls[0]
        by_key = {m['key']: m for m in variables['metafields']}
        self.assertIn('shipping_weight', by_key)
        self.assertEqual(by_key['shipping_weight']['type'], 'weight')
        self.assertEqual(
            json.loads(by_key['shipping_weight']['value']),
            {'value': 2.5, 'unit': 'KILOGRAMS'},
        )

    def test_datetime_coercion_round_trips(self):
        """date_time normalises ISO-8601 ⇄ Odoo naive-UTC in both directions."""
        line = self._make_line(direction='inbound')
        # Inbound: Shopify ISO instant → Odoo 'YYYY-MM-DD HH:MM:SS' (UTC).
        self.assertEqual(
            line._luumos_shopify_deserialise('2026-07-31T10:00:00Z', 'datetime', 'date_time'),
            '2026-07-31 10:00:00',
        )
        # A non-UTC offset is converted to UTC.
        self.assertEqual(
            line._luumos_shopify_deserialise('2026-07-31T12:00:00+02:00', 'datetime', 'date_time'),
            '2026-07-31 10:00:00',
        )
        # Outbound: Odoo naive datetime string → Shopify ISO-8601 'Z' instant.
        self.assertEqual(
            line._luumos_shopify_serialise('2026-07-31 10:00:00', 'date_time'),
            '2026-07-31T10:00:00Z',
        )
