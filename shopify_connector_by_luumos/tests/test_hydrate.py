# -*- coding: utf-8 -*-
"""Unit tests for the hydrate seam (`_luumos_shopify_hydrate`).

Covers the payload-present path only: when the webhook body carries the full
entity, hydrate must parse and return it WITHOUT any network call. The
full-fetch (GraphQL) path is exercised by the entity handler tests, where a
live/mocked client is available.
"""
import json
import os

from odoo.tests import TransactionCase, tagged

FIXTURE_DIR = os.path.join(os.path.dirname(__file__), 'fixtures')


def _load_fixture(name):
    """Load a recorded Shopify GraphQL response fixture as a dict."""
    with open(os.path.join(FIXTURE_DIR, name), encoding='utf-8') as fh:
        return json.load(fh)


@tagged('post_install', '-at_install')
class TestLuumosShopifyHydrate(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Hydrate Test Shop',
            'company_id': cls.env.company.id,
            'luumos_shopify_shop_domain': 'hydrate-test.myshopify.com',
        })
        # Queue lines require a header (luumos_shopify_queue_id is required=True).
        cls.queue = cls.env['luumos.shopify.order.queue'].create({
            'luumos_shopify_instance_id': cls.instance.id,
        })

    def _make_order_line(self, payload):
        """Create a bare order queue line carrying `payload` (a dict or None)."""
        return self.env['luumos.shopify.order.queue.line'].create({
            'luumos_shopify_queue_id': self.queue.id,
            'luumos_shopify_instance_id': self.instance.id,
            'entity_type': 'order',
            'direction': 'inbound',
            'external_id': 'gid://shopify/Order/5001234567890',
            'payload': json.dumps(payload) if payload is not None else False,
        })

    def test_hydrate_returns_body_from_payload(self):
        """Full entity in payload['body'] is returned as-is, no fetch."""
        # The webhook body is the `order` object out of a recorded response.
        body = _load_fixture('order_with_line_items.json')['data']['order']
        line = self._make_order_line({'body': body})

        data = line._luumos_shopify_hydrate()

        self.assertEqual(data['id'], 'gid://shopify/Order/5001234567890')
        self.assertEqual(data['name'], '#1042')
        # Nested structures survive round-tripping through the payload.
        self.assertEqual(len(data['lineItems']['nodes']), 2)
        self.assertEqual(data['taxLines'][0]['title'], 'VAT')

    def test_hydrate_does_not_hit_network_when_payload_present(self):
        """Payload path must never construct a GraphQL client."""
        body = _load_fixture('order_with_line_items.json')['data']['order']
        line = self._make_order_line({'body': body})

        # If hydrate tried to fetch, it would call _luumos_shopify_get_client(); make
        # that explode so any accidental network path fails loudly.
        def _boom(*args, **kwargs):
            raise AssertionError('hydrate must not fetch when payload is present')

        self.patch(type(self.instance), '_luumos_shopify_get_client', _boom)
        data = line._luumos_shopify_hydrate()
        self.assertEqual(data['name'], '#1042')

    def test_hydrate_ignores_empty_body_and_needs_external_id(self):
        """Empty/absent body falls through; with no external_id it raises."""
        line = self.env['luumos.shopify.order.queue.line'].create({
            'luumos_shopify_queue_id': self.queue.id,
            'luumos_shopify_instance_id': self.instance.id,
            'entity_type': 'order',
            'direction': 'inbound',
            'payload': json.dumps({'body': {}}),
            # no external_id
        })
        with self.assertRaises(ValueError):
            line._luumos_shopify_hydrate()

    def test_hydrate_query_hook_not_implemented_on_base(self):
        """A concrete model without a _luumos_shopify_hydrate_query override raises.

        Order/product/customer now override the hook; the
        fulfillment queue line is still a stub, so the base NotImplementedError
        surfaces there — the canary for "handler not built yet".
        """
        queue = self.env['luumos.shopify.fulfillment.queue'].create({
            'luumos_shopify_instance_id': self.instance.id,
        })
        line = self.env['luumos.shopify.fulfillment.queue.line'].create({
            'luumos_shopify_queue_id': queue.id,
            'luumos_shopify_instance_id': self.instance.id,
            'entity_type': 'fulfillment',
            'direction': 'inbound',
            'external_id': 'gid://shopify/Fulfillment/9001',
        })
        with self.assertRaises(NotImplementedError):
            line._luumos_shopify_hydrate_query()
