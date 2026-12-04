# -*- coding: utf-8 -*-
"""A Shopify customer never resolves to an internal user's or an employee's
contact (extends the company guard).

Regression: a customer backfill matched Shopify customers by email to
employee contacts and wrote the customer's name onto them, renaming the
employees.
"""
import json
import types

from odoo.tests import TransactionCase, tagged

from ..controllers import webhook as webhook_mod

GID = 'gid://shopify/Customer/7000000000351'
EMAIL = 'staff.member@example.ch'


def _customer(email=EMAIL):
    return {
        'id': GID,
        'firstName': 'Lena',
        'lastName': 'Probst',
        'email': email,
        'phone': '+41790000000',
        'defaultAddress': {
            'id': 'gid://shopify/MailingAddress/2',
            'firstName': 'Lena', 'lastName': 'Probst',
            'address1': 'Seestrasse 9', 'city': 'Zurich',
            'countryCodeV2': 'CH', 'zip': '8002',
        },
        'addresses': [],
    }


@tagged('post_install', '-at_install')
class TestLuumosShopifyStaffPartnerGuard(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, no_reset_password=True))
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Staff Guard Test Shop',
            'company_id': cls.env.company.id,
            'luumos_shopify_shop_domain': 'staff-guard-test.myshopify.com',
        })
        cls.Mapper = cls.env['luumos.shopify.external.id']
        cls.Partner = cls.env['res.partner']
        cls.customer_queue = cls.env['luumos.shopify.customer.queue'].create(
            {'luumos_shopify_instance_id': cls.instance.id})
        cls.order_queue = cls.env['luumos.shopify.order.queue'].create(
            {'luumos_shopify_instance_id': cls.instance.id})

    # -- helpers --------------------------------------------------------- #

    def _user(self, email=EMAIL, groups='base.group_user', active=True):
        user = self.env['res.users'].create({
            'name': 'Anna Muster',
            'login': email,
            'email': email,
            'groups_id': [(6, 0, [self.env.ref(groups).id])],
        })
        if not active:
            user.active = False
        return user

    def _employee_contact(self, email=EMAIL):
        if 'hr.employee' not in self.env:
            self.skipTest('hr is not installed')
        contact = self.Partner.create({'name': 'Petra Beispiel', 'email': email})
        self.env['hr.employee'].create({
            'name': 'Petra Beispiel', 'work_contact_id': contact.id,
        })
        return contact

    def _customer_line(self, data=None):
        line = self.env['luumos.shopify.customer.queue.line'].create({
            'luumos_shopify_queue_id': self.customer_queue.id,
            'luumos_shopify_instance_id': self.instance.id,
            'entity_type': 'customer',
            'direction': 'inbound',
            'external_id': GID,
            'payload': json.dumps({'body': {}}),
        })
        data = dict(data or _customer())
        self.patch(type(line), '_luumos_shopify_hydrate', lambda self, _d=data: _d)
        return line

    def _order_line(self):
        return self.env['luumos.shopify.order.queue.line'].create({
            'luumos_shopify_queue_id': self.order_queue.id,
            'luumos_shopify_instance_id': self.instance.id,
            'entity_type': 'order',
            'direction': 'inbound',
            'external_id': 'gid://shopify/Order/2',
            'payload': json.dumps({'body': {}}),
        })

    def _mapped(self):
        return self.Mapper._luumos_shopify_resolve(self.instance, 'customer', GID)

    @staticmethod
    def _snapshot(p):
        return (p.name, p.email, p.phone, p.street, p.city, p.zip, p.country_id.id)

    def _assert_fresh_customer(self, protected, before):
        self.assertEqual(self._snapshot(protected), before,
                         'the staff contact must stay untouched')
        mapped = self._mapped()
        self.assertTrue(mapped, 'the Shopify customer gets its own partner')
        self.assertNotEqual(mapped, protected)
        self.assertEqual(mapped.email, EMAIL)

    # -- internal users -------------------------------------------------- #

    def test_internal_user_partner_is_protected(self):
        partner = self._user().partner_id
        self.assertTrue(partner._luumos_shopify_is_protected_partner())

    def test_customer_import_never_writes_onto_an_internal_user(self):
        partner = self._user().partner_id
        before = self._snapshot(partner)
        self._customer_line()._process_inbound()
        self._assert_fresh_customer(partner, before)

    def test_customer_import_never_writes_onto_an_archived_internal_user(self):
        partner = self._user(active=False).partner_id
        before = self._snapshot(partner)
        self._customer_line()._process_inbound()
        self._assert_fresh_customer(partner, before)

    def test_order_customer_resolve_skips_an_internal_user(self):
        partner = self._user().partner_id
        before = self._snapshot(partner)
        body = {'customer': {'id': GID, 'email': EMAIL}, 'email': EMAIL}
        resolved = self._order_line()._luumos_shopify_resolve_order_partner(self.instance, body)
        self.assertNotEqual(resolved, partner)
        self.assertEqual(self._snapshot(partner), before)

    def test_existing_mapping_onto_an_internal_user_is_dropped(self):
        partner = self._user().partner_id
        self.Mapper.create({
            'luumos_shopify_instance_id': self.instance.id,
            'res_model': 'res.partner',
            'res_id': partner.id,
            'external_type': 'customer',
            'external_id': GID,
        })
        before = self._snapshot(partner)
        self._customer_line()._process_inbound()
        self._assert_fresh_customer(partner, before)
        log = self.env['luumos.shopify.log'].search(
            [('luumos_shopify_instance_id', '=', self.instance.id)], order='id desc', limit=1)
        self.assertIn('mapping removed', log.summary)
        self.assertIn('employee', log.summary)

    def test_mapper_refuses_an_internal_user(self):
        partner = self._user().partner_id
        self.Mapper._luumos_shopify_set(self.instance, partner, 'customer', GID)
        self.assertFalse(self._mapped())

    def test_portal_user_is_still_a_normal_customer(self):
        """Regression: portal users are customers; only internal users are staff."""
        partner = self._user(groups='base.group_portal').partner_id
        self.assertFalse(partner._luumos_shopify_is_protected_partner())
        self._customer_line()._process_inbound()
        self.assertEqual(self._mapped(), partner)

    # -- employees ------------------------------------------------------- #

    def test_customer_import_never_writes_onto_an_employee_contact(self):
        contact = self._employee_contact()
        self.assertTrue(contact._luumos_shopify_is_protected_partner())
        before = self._snapshot(contact)
        self._customer_line()._process_inbound()
        self._assert_fresh_customer(contact, before)

    def test_customer_import_never_writes_onto_an_archived_employee_contact(self):
        contact = self._employee_contact()
        self.env['hr.employee'].search([('work_contact_id', '=', contact.id)]).active = False
        before = self._snapshot(contact)
        self._customer_line()._process_inbound()
        self._assert_fresh_customer(contact, before)

    # -- GDPR redact ----------------------------------------------------- #

    def test_gdpr_redact_never_anonymizes_staff(self):
        self.patch(webhook_mod, 'request', types.SimpleNamespace(env=self.env))
        staff = self._user().partner_id
        customer = self.Partner.create({'name': 'Real Customer', 'email': EMAIL})
        controller = webhook_mod.ShopifyWebhookController()
        partners = controller._luumos_shopify_gdpr_resolve_partners(
            self.instance, {'customer': {'id': 7000000000351, 'email': EMAIL}})
        self.assertIn(customer, partners)
        self.assertNotIn(staff, partners)
