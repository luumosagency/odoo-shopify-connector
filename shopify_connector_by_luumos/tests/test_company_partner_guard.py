# -*- coding: utf-8 -*-
"""A Shopify customer never resolves to a company's own partner.

Regression: a customer backfill matched a Shopify customer by email to
a child contact of res.partner 1, climbed to the parent because it had an
email, and wrote the customer's name and address onto res.partner 1 — the
company itself — plus a customer mapping onto it.
"""
import json

from odoo.tests import TransactionCase, tagged

GID = 'gid://shopify/Customer/7000000000350'
EMAIL = 'internal.transfer@example.ch'

CUSTOMER = {
    'id': GID,
    'firstName': 'Customer',
    'lastName': 'Customer',
    'email': EMAIL,
    'phone': '+4930000000',
    'defaultAddress': {
        'id': 'gid://shopify/MailingAddress/1',
        'firstName': 'Customer', 'lastName': 'Customer',
        'address1': 'Lagerstrasse 1', 'city': 'Elsterberg',
        'countryCodeV2': 'DE', 'zip': '07985',
    },
    'addresses': [],
}


@tagged('post_install', '-at_install')
class TestLuumosShopifyCompanyPartnerGuard(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Company Guard Test Shop',
            'company_id': cls.env.company.id,
            'luumos_shopify_shop_domain': 'company-guard-test.myshopify.com',
        })
        cls.Mapper = cls.env['luumos.shopify.external.id']
        cls.Partner = cls.env['res.partner']
        cls.company_partner = cls.env.company.partner_id
        cls.company_partner.write({'email': 'office@company-guard.example.ch'})
        cls.child = cls.Partner.create({
            'name': 'Internal transfer contact',
            'parent_id': cls.company_partner.id,
            'type': 'contact',
            'email': EMAIL,
        })
        cls.customer_queue = cls.env['luumos.shopify.customer.queue'].create(
            {'luumos_shopify_instance_id': cls.instance.id})
        cls.order_queue = cls.env['luumos.shopify.order.queue'].create(
            {'luumos_shopify_instance_id': cls.instance.id})

    def _company_snapshot(self):
        p = self.company_partner
        return (p.name, p.email, p.phone, p.street, p.city, p.zip, p.country_id.id)

    def _customer_line(self, data=None):
        line = self.env['luumos.shopify.customer.queue.line'].create({
            'luumos_shopify_queue_id': self.customer_queue.id,
            'luumos_shopify_instance_id': self.instance.id,
            'entity_type': 'customer',
            'direction': 'inbound',
            'external_id': GID,
            'payload': json.dumps({'body': {}}),
        })
        data = dict(data or CUSTOMER)
        self.patch(type(line), '_luumos_shopify_hydrate', lambda self, _d=data: _d)
        return line

    def _order_line(self):
        return self.env['luumos.shopify.order.queue.line'].create({
            'luumos_shopify_queue_id': self.order_queue.id,
            'luumos_shopify_instance_id': self.instance.id,
            'entity_type': 'order',
            'direction': 'inbound',
            'external_id': 'gid://shopify/Order/1',
            'payload': json.dumps({'body': {}}),
        })

    def _mapped(self):
        return self.Mapper._luumos_shopify_resolve(self.instance, 'customer', GID)

    def test_customer_import_never_climbs_onto_the_company(self):
        before = self._company_snapshot()
        self._customer_line()._process_inbound()
        self.assertEqual(self._company_snapshot(), before,
                         'the company partner must stay untouched')
        self.assertEqual(self._mapped(), self.child,
                         'the child contact that carries the email is the customer')

    def test_order_customer_resolve_never_climbs_onto_the_company(self):
        before = self._company_snapshot()
        body = {'customer': {'id': GID, 'email': EMAIL}, 'email': EMAIL}
        partner = self._order_line()._luumos_shopify_resolve_order_partner(self.instance, body)
        self.assertEqual(partner, self.child)
        self.assertEqual(self._company_snapshot(), before)
        self.assertEqual(self._mapped(), self.child)

    def test_existing_mapping_onto_the_company_is_dropped(self):
        self.Mapper.create({
            'luumos_shopify_instance_id': self.instance.id,
            'res_model': 'res.partner',
            'res_id': self.company_partner.id,
            'external_type': 'customer',
            'external_id': GID,
        })
        before = self._company_snapshot()
        self._customer_line()._process_inbound()
        self.assertEqual(self._company_snapshot(), before)
        self.assertEqual(self._mapped(), self.child)
        log = self.env['luumos.shopify.log'].search(
            [('luumos_shopify_instance_id', '=', self.instance.id)], order='id desc', limit=1)
        self.assertIn(GID, log.summary)
        self.assertIn('mapping removed', log.summary)

    def test_company_partner_matched_directly_gets_a_fresh_partner(self):
        """The company partner itself carries the email: create, never write."""
        self.child.unlink()
        self.company_partner.email = EMAIL
        before = self._company_snapshot()
        self._customer_line()._process_inbound()
        self.assertEqual(self._company_snapshot(), before)
        mapped = self._mapped()
        self.assertTrue(mapped)
        self.assertNotEqual(mapped, self.company_partner)
        self.assertEqual(mapped.email, EMAIL)

    def test_mapper_refuses_a_company_partner(self):
        self.Mapper._luumos_shopify_set(self.instance, self.company_partner, 'customer', GID)
        self.assertFalse(self._mapped())

    def test_a_contact_s_new_address_never_lands_on_its_parent(self):
        """Odoo 19 writes a contact child's address on to its parent.

        The customer's address stays on the customer: the child becomes an
        ``other`` address instead of moving the dance school."""
        school = self.Partner.create({
            'name': 'Dance School AG', 'is_company': True,
            'street': 'Schulweg 5', 'city': 'Bern', 'zip': '3000',
        })
        contact = self.Partner.create({
            'name': 'Customer Customer', 'parent_id': school.id,
            'type': 'contact', 'email': 'teacher@school.example.ch',
        })
        self.child.unlink()
        self._customer_line(dict(CUSTOMER, email='teacher@school.example.ch'))._process_inbound()
        self.assertEqual(self._mapped(), contact)
        self.assertEqual((contact.street, contact.city, contact.type),
                         ('Lagerstrasse 1', 'Elsterberg', 'other'))
        self.assertEqual((school.street, school.city, school.zip),
                         ('Schulweg 5', 'Bern', '3000'))

    def test_climb_to_a_normal_parent_still_works(self):
        """Regression: the empty-parent-email promotion stays for non-company parents."""
        parent = self.Partner.create({'name': 'Dance School AG', 'email': 'info@school.example.ch'})
        child = self.Partner.create({
            'name': 'Dance School billing', 'parent_id': parent.id,
            'type': 'contact', 'email': 'billing@school.example.ch',
        })
        data = dict(CUSTOMER, email='billing@school.example.ch')
        self.child.unlink()
        self._customer_line(data)._process_inbound()
        self.assertEqual(self._mapped(), parent)
        self.assertNotEqual(self._mapped(), child)
