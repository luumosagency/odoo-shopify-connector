# -*- coding: utf-8 -*-
"""The queue payload rendered as key/value instead of one JSON line.

The raw `payload` field stays on the form underneath, so this rendering is a
reading aid; what it must never do is LIE (drop a key, mangle a value) or let
payload content act as markup — a Shopify customer note is attacker-supplied
text that lands verbatim in a queue payload.
"""
import json

from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestLuumosShopifyQueuePayloadPretty(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Payload View Test Shop',
            'company_id': cls.env.company.id,
            'luumos_shopify_shop_domain': 'payload-view-test.myshopify.com',
        })
        cls.queue = cls.env['luumos.shopify.order.queue'].create({
            'luumos_shopify_instance_id': cls.instance.id,
        })

    def _line(self, payload):
        return self.env['luumos.shopify.order.queue.line'].create({
            'luumos_shopify_queue_id': self.queue.id,
            'luumos_shopify_instance_id': self.instance.id,
            'entity_type': 'order',
            'direction': 'inbound',
            'payload': payload if isinstance(payload, str) else json.dumps(payload),
        })

    def _rendered(self, payload):
        return str(self._line(payload).luumos_shopify_payload_pretty or '')

    # -- structure --------------------------------------------------- #

    def test_nested_objects_become_dotted_paths(self):
        html = self._rendered({'topic': 'orders/create',
                               'body': {'id': 42, 'customer': {'email': 'a@b.ch'}}})
        self.assertIn('<td style="word-break:break-word">orders/create</td>', html)
        self.assertIn('body.id', html)
        self.assertIn('body.customer.email', html)
        self.assertIn('a@b.ch', html)

    def test_list_items_carry_their_index(self):
        html = self._rendered({'lines': [{'sku': 'A'}, {'sku': 'B'}]})
        self.assertIn('lines[0].sku', html)
        self.assertIn('lines[1].sku', html)

    def test_scalars_render_readably(self):
        html = self._rendered({'ok': True, 'off': False, 'nothing': None, 'n': 0})
        self.assertIn('true', html)
        self.assertIn('false', html)
        self.assertIn('<i>null</i>', html)
        self.assertIn('>0<', html)

    def test_empty_containers_are_shown_not_dropped(self):
        html = self._rendered({'tags': [], 'meta': {}})
        self.assertIn('tags', html)
        self.assertIn('[]', html)
        self.assertIn('meta', html)

    def test_every_key_survives_the_rendering(self):
        payload = {'a': 1, 'b': {'c': 2, 'd': [3, 4]}, 'e': 'five'}
        html = self._rendered(payload)
        for key in ('a', 'b.c', 'b.d[0]', 'b.d[1]', 'e'):
            self.assertIn(key, html, '%s went missing' % key)

    # -- safety ------------------------------------------------------- #

    def test_payload_content_is_escaped_not_executed(self):
        """A Shopify note is customer text; it must render, never run."""
        html = self._rendered({'note': '<script>alert(1)</script>',
                               '<img src=x>': 'odd key'})
        self.assertNotIn('<script>', html)
        self.assertIn('&lt;script&gt;', html)
        self.assertNotIn('<img src=x>', html)
        self.assertIn('&lt;img', html)

    # -- degenerate input --------------------------------------------- #

    def test_non_json_payload_is_shown_verbatim(self):
        html = self._rendered('not json at all <b>x</b>')
        self.assertIn('<pre', html)
        self.assertIn('not json at all', html)
        self.assertNotIn('<b>x</b>', html)

    def test_no_payload_renders_nothing(self):
        line = self._line({})
        line.payload = False
        self.assertFalse(line.luumos_shopify_payload_pretty)

    def test_empty_json_object_says_so(self):
        self.assertIn('Empty payload', self._rendered({}))

    def test_huge_payload_is_capped_and_says_how_many_are_left(self):
        Line = self.env['luumos.shopify.order.queue.line']
        cap = Line._LUUMOS_SHOPIFY_PRETTY_MAX_ROWS
        html = self._rendered({'k%03d' % i: i for i in range(cap + 25)})
        self.assertIn('25 more row(s)', html)
        self.assertIn('raw JSON below', html)
