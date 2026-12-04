# -*- coding: utf-8 -*-
"""A Shopify account with a partial name never replaces a contact's full name,
and an order address fills a matched contact's missing city (otherwise a
warehouse rejects deliveries with "No lastname" / "City field is required")."""
import copy
import json

from odoo.tests import TransactionCase, tagged

from .test_customer_import import CUSTOMER_FIXTURE


@tagged('post_install', '-at_install')
class TestLuumosShopifyCustomerNameGuard(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Name Guard Test Shop',
            'company_id': cls.env.company.id,
            'luumos_shopify_shop_domain': 'name-guard-test.myshopify.com',
            'state': 'active',
        })
        cls.queue = cls.env['luumos.shopify.customer.queue'].create({
            'luumos_shopify_instance_id': cls.instance.id,
        })
        cls.Partner = cls.env['res.partner']
        cls.Mapper = cls.env['luumos.shopify.external.id']
        cls.de = cls.env['res.country'].search([('code', '=', 'DE')], limit=1)

    def _import(self, **overrides):
        fixture = copy.deepcopy(CUSTOMER_FIXTURE)
        fixture['addresses'] = fixture['addresses'][:1]
        default = overrides.pop('defaultAddress', None)
        if default is not None:
            fixture['defaultAddress'].update(default)
        fixture.update(overrides)
        line = self.env['luumos.shopify.customer.queue.line'].create({
            'luumos_shopify_queue_id': self.queue.id,
            'luumos_shopify_instance_id': self.instance.id,
            'entity_type': 'customer',
            'direction': 'inbound',
            'external_id': fixture['id'],
            'payload': json.dumps({'body': {}}),
        })
        self.patch(type(line), '_luumos_shopify_hydrate', lambda _self, _d=fixture: _d)
        line._process_inbound()
        return self.Mapper._luumos_shopify_resolve(self.instance, 'customer', fixture['id'])

    def _existing(self, name='Annette Gleisner'):
        return self.Partner.create({'name': name, 'email': CUSTOMER_FIXTURE['email']})

    def test_first_name_only_keeps_the_full_name(self):
        partner = self._existing()
        self._import(firstName='Annette', lastName=None,
                     defaultAddress={'firstName': 'Annette', 'lastName': None})
        self.assertEqual(partner.name, 'Annette Gleisner')

    def test_repeated_word_keeps_the_full_name(self):
        partner = self._existing('Christiane Mangal')
        self._import(firstName='C.Mangal', lastName='C.Mangal',
                     defaultAddress={'firstName': 'C.Mangal', 'lastName': 'C.Mangal'})
        self.assertEqual(partner.name, 'Christiane Mangal')

    def test_default_address_name_wins_over_a_partial_account_name(self):
        partner = self._existing('Annette')
        self._import(firstName='Annette', lastName='Annette',
                     defaultAddress={'firstName': 'Annette', 'lastName': 'Gleisner'})
        self.assertEqual(partner.name, 'Annette Gleisner')

    def test_full_account_name_still_updates(self):
        partner = self._existing('Lena M')
        self._import()
        self.assertEqual(partner.name, 'Lena Meier')

    def test_new_customer_with_repeated_word_gets_it_once(self):
        partner = self._import(firstName='Annette', lastName='Annette',
                               defaultAddress={'firstName': False, 'lastName': False})
        self.assertEqual(partner.name, 'Annette')

    def test_order_address_fills_missing_city(self):
        customer = self.Partner.create({
            'name': 'Claudia Rethmann', 'email': 'claudia@example.de',
            'street': 'Parkstraße 8', 'zip': '33332', 'country_id': self.de.id,
        })
        address = {'firstName': 'Claudia', 'lastName': 'Rethmann',
                   'address1': 'Parkstraße 8', 'city': 'Gütersloh',
                   'zip': '33332', 'countryCodeV2': 'DE'}
        _invoice, shipping = self.env['luumos.shopify.order.queue.line']._luumos_shopify_order_addresses(
            customer, {'billingAddress': address, 'shippingAddress': address})
        self.assertEqual(shipping, customer)
        self.assertEqual(customer.city, 'Gütersloh')
        self.assertFalse(customer.child_ids)

    def test_existing_city_is_never_changed(self):
        customer = self.Partner.create({
            'name': 'Claudia Rethmann', 'street': 'Parkstraße 8', 'zip': '33332',
            'city': 'Guetersloh', 'country_id': self.de.id,
        })
        filled = customer._luumos_shopify_fill_missing_address(
            {'city': 'Gütersloh', 'zip': '33332', 'country_id': self.de.id})
        self.assertFalse(filled)
        self.assertEqual(customer.city, 'Guetersloh')
