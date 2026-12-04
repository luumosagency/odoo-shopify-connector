# -*- coding: utf-8 -*-
"""A customer's Shopify tags land on the contact as badges.

The customer import and the order import mirror the customer's tags onto
``res.partner.luumos_shopify_tags``; a body without tags leaves them alone. A customer
export sends exactly those tags back and never Odoo's own contact tags, since
customerUpdate replaces the whole tag list in Shopify.
"""
import json

from odoo.tests import TransactionCase, tagged

from .test_customer_import import CUSTOMER_FIXTURE

CUSTOMER_GID = CUSTOMER_FIXTURE['id']


@tagged('post_install', '-at_install')
class TestLuumosShopifyCustomerTags(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Customer Tags Test Shop',
            'company_id': cls.env.company.id,
            'luumos_shopify_shop_domain': 'customer-tags-test.myshopify.com',
        })
        cls.queue = cls.env['luumos.shopify.customer.queue'].create({
            'luumos_shopify_instance_id': cls.instance.id,
        })
        cls.CustomerLine = cls.env['luumos.shopify.customer.queue.line']
        cls.OrderLine = cls.env['luumos.shopify.order.queue.line']
        cls.Mapper = cls.env['luumos.shopify.external.id']

    def _import(self, **changes):
        data = dict(CUSTOMER_FIXTURE, **changes)
        for key in [k for k, v in changes.items() if v is None]:
            data.pop(key)
        line = self.CustomerLine.create({
            'luumos_shopify_queue_id': self.queue.id,
            'luumos_shopify_instance_id': self.instance.id,
            'entity_type': 'customer',
            'direction': 'inbound',
            'external_id': CUSTOMER_GID,
            'payload': json.dumps({'body': {}}),
        })
        self.patch(type(line), '_luumos_shopify_hydrate', lambda self, _d=data: _d)
        line._process_inbound()
        return self.Mapper._luumos_shopify_resolve(self.instance, 'customer', CUSTOMER_GID)

    @staticmethod
    def _names(partner):
        return sorted(partner.luumos_shopify_tags.mapped('name'))

    # -- customer import ------------------------------------------------ #

    def test_customer_import_writes_the_tags(self):
        partner = self._import()
        self.assertEqual(self._names(partner), ['newsletter', 'vip'])

    def test_a_reimport_replaces_the_tags(self):
        self._import()
        partner = self._import(tags=['vip', 'testorder'])
        self.assertEqual(self._names(partner), ['testorder', 'vip'])

    def test_a_comma_string_works_too(self):
        partner = self._import(tags='vip, testorder')
        self.assertEqual(self._names(partner), ['testorder', 'vip'])

    def test_empty_tags_clear_them(self):
        self._import()
        partner = self._import(tags=[])
        self.assertFalse(partner.luumos_shopify_tags)

    def test_a_body_without_tags_keeps_them(self):
        self._import()
        partner = self._import(tags=None)
        self.assertEqual(self._names(partner), ['newsletter', 'vip'])

    def test_a_tag_is_shared_not_duplicated(self):
        self._import(tags=['vip'])
        self._import(tags=['VIP', 'vip '])
        self.assertEqual(self.env['luumos.shopify.tag'].search_count(
            [('name', '=ilike', 'vip')]), 1)

    # -- order import --------------------------------------------------- #

    def test_order_import_updates_the_customer_tags(self):
        partner = self._import()
        body = {'email': CUSTOMER_FIXTURE['email'],
                'customer': {'id': CUSTOMER_GID, 'tags': ['testorder']}}
        resolved = self.OrderLine._luumos_shopify_resolve_order_partner(self.instance, body)
        self.assertEqual(resolved, partner)
        self.assertEqual(self._names(partner), ['testorder'])

    def test_order_without_customer_tags_keeps_them(self):
        partner = self._import()
        body = {'email': CUSTOMER_FIXTURE['email'],
                'customer': {'id': CUSTOMER_GID}}
        self.OrderLine._luumos_shopify_resolve_order_partner(self.instance, body)
        self.assertEqual(self._names(partner), ['newsletter', 'vip'])

    # -- export --------------------------------------------------------- #

    def test_export_sends_the_shopify_tags_only(self):
        partner = self._import()
        partner.category_id = [(0, 0, {'name': 'Odoo Only Tag'})]
        self.assertEqual(
            sorted(self.CustomerLine._luumos_shopify_export_customer_tags(partner)),
            ['newsletter', 'vip'])

    def test_export_without_shopify_tags_sends_none(self):
        partner = self.env['res.partner'].create({
            'name': 'No Shopify Tags',
            'category_id': [(0, 0, {'name': 'Odoo Only Tag 2'})],
        })
        self.assertEqual(self.CustomerLine._luumos_shopify_export_customer_tags(partner), [])
        customer_input, _children = self.CustomerLine._luumos_shopify_build_customer_input(
            partner, False, include_addresses=False)
        self.assertNotIn('tags', customer_input)
