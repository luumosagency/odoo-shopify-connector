# -*- coding: utf-8 -*-
"""One address = one contact.

Regression: a customer backfill created tens of thousands of address contacts, most of
them copies — an invoice child for the default address the main contact
already holds, one child per duplicate Shopify address, and the first child of
a type overwritten with whatever address came next. A second backfill pass
then re-imported every customer it had already linked.

These tests pin the fixed behaviour of the customer import, the order import,
the backfill and the cleanup of the copies already created.
"""
import copy
import json

from odoo.tests import TransactionCase, tagged

from .test_backfill_paged import _PagedShop
from .test_customer_import import CUSTOMER_FIXTURE

CUSTOMER_GID = CUSTOMER_FIXTURE['id']
SEEFELD_GID = 'gid://shopify/MailingAddress/9009999999999'


def _address(gid, street, zip_code, street2=False, first='Lena', last='Meier'):
    return {
        'id': gid, 'firstName': first, 'lastName': last, 'address1': street,
        'address2': street2, 'city': 'Zurich', 'countryCodeV2': 'CH', 'zip': zip_code,
    }


@tagged('post_install', '-at_install')
class TestLuumosShopifyAddressDedup(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Address Dedup Test Shop',
            'company_id': cls.env.company.id,
            'luumos_shopify_shop_domain': 'address-dedup-test.myshopify.com',
            'state': 'active',
        })
        cls.queue = cls.env['luumos.shopify.customer.queue'].create({
            'luumos_shopify_instance_id': cls.instance.id,
        })
        cls.Partner = cls.env['res.partner']
        cls.Mapper = cls.env['luumos.shopify.external.id']
        cls.ch = cls.env['res.country'].search([('code', '=', 'CH')], limit=1)

    # ------------------------------------------------------------------ #
    #  Helpers                                                            #
    # ------------------------------------------------------------------ #

    def _import(self, fixture):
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

    def _fixture(self, *extra_addresses):
        fixture = copy.deepcopy(CUSTOMER_FIXTURE)
        fixture['addresses'] = [fixture['addresses'][0]] + list(extra_addresses)
        return fixture

    def _customer(self, **vals):
        return self.Partner.create(dict({
            'name': 'Lena Meier', 'email': 'lena.meier@example.ch',
            'street': 'Bahnhofstrasse 12', 'street2': '3. Stock', 'zip': '8001',
            'city': 'Zurich', 'country_id': self.ch.id,
        }, **vals))

    def _child(self, parent, street, zip_code, child_type='delivery', gid=False, **vals):
        return self.Partner.create(dict({
            'name': 'Lena Meier', 'parent_id': parent.id, 'type': child_type,
            'street': street, 'zip': zip_code, 'city': 'Zurich',
            'country_id': self.ch.id, 'luumos_shopify_external_id': gid,
            'luumos_shopify_instance_id': self.instance.id if gid else False,
        }, **vals))

    # ------------------------------------------------------------------ #
    #  Customer import                                                    #
    # ------------------------------------------------------------------ #

    def test_default_address_only_makes_no_child(self):
        partner = self._import(self._fixture())
        self.assertEqual(partner.street, 'Bahnhofstrasse 12')
        self.assertFalse(partner.child_ids, 'the main contact holds the default address')
        self.assertEqual(partner.luumos_shopify_address_gid, CUSTOMER_FIXTURE['defaultAddress']['id'])

    def test_second_address_makes_one_delivery_child_and_replay_none(self):
        fixture = self._fixture(_address(SEEFELD_GID, 'Seefeldstrasse 5', '8008'))
        partner = self._import(fixture)
        self.assertEqual(partner.child_ids.mapped('street'), ['Seefeldstrasse 5'])
        self.assertEqual(partner.child_ids.type, 'delivery')

        self._import(fixture)
        self._import(fixture)
        self.assertEqual(len(partner.child_ids), 1, 'replays reuse the same child')

    def test_shopify_duplicate_addresses_resolve_to_one_contact(self):
        partner = self._import(self._fixture(
            # The default address again, under another GID and spelled differently.
            _address('gid://shopify/MailingAddress/1', 'Bahnhofstr. 12', '8001', '3. stock'),
            _address(SEEFELD_GID, 'Seefeldstrasse 5', '8008'),
            _address('gid://shopify/MailingAddress/2', 'SEEFELDSTRASSE 5', '8008'),
        ))
        self.assertEqual(len(partner.child_ids), 1)
        self.assertEqual(partner.child_ids.street, 'Seefeldstrasse 5')

    def test_existing_other_child_is_matched_and_left_unchanged(self):
        customer = self._customer()
        legacy = self._child(customer, 'Seefeldstr. 5', '8008', child_type='other')

        partner = self._import(self._fixture(
            _address(SEEFELD_GID, 'Seefeldstrasse 5', '8008')))

        self.assertEqual(partner, customer)
        self.assertEqual(partner.child_ids, legacy, 'no new contact for a known address')
        self.assertEqual(legacy.street, 'Seefeldstr. 5', 'its address is not rewritten')
        self.assertEqual(legacy.type, 'other')
        self.assertEqual(legacy.luumos_shopify_external_id, SEEFELD_GID, 'the Shopify GID is stamped')

    def test_child_with_another_address_is_never_overwritten(self):
        customer = self._customer()
        dorf = self._child(customer, 'Dorfstrasse 1', '8600')

        self._import(self._fixture(_address(SEEFELD_GID, 'Seefeldstrasse 5', '8008')))

        self.assertEqual(dorf.street, 'Dorfstrasse 1')
        self.assertEqual(dorf.zip, '8600')
        self.assertFalse(dorf.luumos_shopify_external_id)
        self.assertEqual(sorted(customer.child_ids.mapped('street')),
                         ['Dorfstrasse 1', 'Seefeldstrasse 5'])

    def test_address_edited_in_shopify_gets_a_new_contact(self):
        partner = self._import(self._fixture(
            _address(SEEFELD_GID, 'Seefeldstrasse 5', '8008')))
        old = partner.child_ids

        self._import(self._fixture(_address(SEEFELD_GID, 'Seefeldstrasse 7', '8008')))

        new = partner.child_ids - old
        self.assertEqual(old.street, 'Seefeldstrasse 5', 'orders keep the old address')
        self.assertFalse(old.luumos_shopify_external_id, 'the GID moved off the old contact')
        self.assertEqual(new.street, 'Seefeldstrasse 7')
        self.assertEqual(new.luumos_shopify_external_id, SEEFELD_GID)

    def test_address_without_street_makes_no_child(self):
        partner = self._import(self._fixture(
            {'id': 'gid://shopify/MailingAddress/3', 'city': 'Zurich',
             'countryCodeV2': 'CH', 'zip': '8001'}))
        self.assertFalse(partner.child_ids)

    # ------------------------------------------------------------------ #
    #  Order import                                                       #
    # ------------------------------------------------------------------ #

    def _order_addresses(self, partner, billing, shipping):
        Line = self.env['luumos.shopify.order.queue.line']
        return Line._luumos_shopify_order_addresses(
            partner, {'billingAddress': billing, 'shippingAddress': shipping})

    def test_order_addresses(self):
        customer = self._customer()
        own = _address(False, 'Bahnhofstrasse 12', '8001', '3. Stock')
        seefeld = _address(False, 'Seefeldstrasse 5', '8008')

        invoice, shipping = self._order_addresses(customer, own, seefeld)
        self.assertEqual(invoice, customer, "the customer's own address is the customer")
        self.assertEqual(shipping.parent_id, customer)
        self.assertEqual(shipping.type, 'delivery')
        self.assertEqual(shipping.street, 'Seefeldstrasse 5')

        invoice2, shipping2 = self._order_addresses(
            customer, own, _address(False, 'Seefeldstr 5', '8008'))
        self.assertEqual((invoice2, shipping2), (customer, shipping),
                         'the second order reuses the contacts')

        _invoice3, shipping3 = self._order_addresses(
            customer, own, _address(False, 'Dorfstrasse 1', '8600'))
        self.assertNotEqual(shipping3, shipping)
        self.assertEqual(shipping.street, 'Seefeldstrasse 5',
                         "another order's address is never overwritten")
        self.assertEqual(len(customer.child_ids), 2)

    def test_order_gift_recipient_is_its_own_contact(self):
        customer = self._customer()
        _invoice, shipping = self._order_addresses(
            customer, {}, _address(False, 'Bahnhofstrasse 12', '8001', '3. Stock',
                                   first='Mia', last='Keller'))
        self.assertNotEqual(shipping, customer, 'another recipient is another label')
        self.assertEqual(shipping.name, 'Mia Keller')

    def test_order_address_fills_a_customer_without_address(self):
        customer = self.Partner.create({'name': 'Lena Meier', 'email': 'lena@example.ch'})
        invoice, shipping = self._order_addresses(
            customer, _address(False, 'Seefeldstrasse 5', '8008'),
            _address(False, 'Seefeldstrasse 5', '8008'))
        self.assertEqual((invoice, shipping), (customer, customer))
        self.assertEqual(customer.street, 'Seefeldstrasse 5')
        self.assertEqual(customer.country_id, self.ch)
        self.assertFalse(customer.child_ids, 'no second copy of the same address')

    def test_order_address_without_street_is_the_customer(self):
        customer = self._customer()
        invoice, shipping = self._order_addresses(
            customer, {'city': 'Zurich'}, {})
        self.assertEqual((invoice, shipping), (customer, customer))

    # ------------------------------------------------------------------ #
    #  Backfill                                                           #
    # ------------------------------------------------------------------ #

    def test_backfill_skips_linked_customers(self):
        linked = self._customer()
        self.Mapper._luumos_shopify_set(self.instance, linked, 'customer', 'gid://shopify/Customer/1')
        archived = self._customer(email='archived@example.ch')
        self.Mapper._luumos_shopify_set(self.instance, archived, 'customer', 'gid://shopify/Customer/2')
        archived.active = False
        shop = _PagedShop('customers', [
            {'id': f'gid://shopify/Customer/{n}', 'email': f'c{n}@example.ch'}
            for n in (1, 2, 3)])
        self.patch(type(self.instance), '_luumos_shopify_get_client', lambda _self: shop)

        self.instance.action_luumos_shopify_bulk_backfill_customers()

        lines = self.env['luumos.shopify.customer.queue.line'].search([
            ('luumos_shopify_instance_id', '=', self.instance.id)])
        self.assertEqual(sorted(lines.mapped('external_id')),
                         ['gid://shopify/Customer/2', 'gid://shopify/Customer/3'],
                         'a linked customer is not enqueued again')
        self.assertTrue(self.instance.message_ids.filtered(
            lambda m: '1 already linked' in (m.body or '')))

    # ------------------------------------------------------------------ #
    #  Cleanup of the copies already created                              #
    # ------------------------------------------------------------------ #
