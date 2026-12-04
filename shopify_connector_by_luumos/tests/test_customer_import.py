# -*- coding: utf-8 -*-
"""Unit tests for the customer-import handler.

`_luumos_shopify_hydrate` is monkeypatched to return a fixture dict, so these run with
NO network / no live client. They assert the business rules:

* a new customer creates exactly one top-level partner + its external mapping,
* a second line carrying the SAME email does NOT create a duplicate partner
  (email is the primary dedup key),
* the default address stays on the main contact, a second address becomes a
  delivery child contact.
"""
import json

from odoo.tests import TransactionCase, tagged


# Minimal inline fixture mirroring the GraphQL `customer` object shape (a
# distinct shipping address is added so the delivery-child path is exercised).
CUSTOMER_FIXTURE = {
    'id': 'gid://shopify/Customer/7001234567890',
    'legacyResourceId': '7001234567890',
    'firstName': 'Lena',
    'lastName': 'Meier',
    'email': 'lena.meier@example.ch',
    'phone': '+41791234567',
    'tags': ['vip', 'newsletter'],
    'note': 'Prefers pickup at Zurich store.',
    'defaultAddress': {
        'id': 'gid://shopify/MailingAddress/9001234567890',
        'firstName': 'Lena',
        'lastName': 'Meier',
        'company': False,
        'address1': 'Bahnhofstrasse 12',
        'address2': '3. Stock',
        'city': 'Zurich',
        'province': 'Zurich',
        'provinceCode': 'ZH',
        'country': 'Switzerland',
        'countryCodeV2': 'CH',
        'zip': '8001',
        'phone': '+41791234567',
    },
    'addresses': [
        {
            'id': 'gid://shopify/MailingAddress/9001234567890',
            'firstName': 'Lena',
            'lastName': 'Meier',
            'address1': 'Bahnhofstrasse 12',
            'address2': '3. Stock',
            'city': 'Zurich',
            'countryCodeV2': 'CH',
            'zip': '8001',
        },
        {
            'id': 'gid://shopify/MailingAddress/9009999999999',
            'firstName': 'Lena',
            'lastName': 'Meier',
            'address1': 'Seefeldstrasse 5',
            'city': 'Zurich',
            'countryCodeV2': 'CH',
            'zip': '8008',
        },
    ],
}


@tagged('post_install', '-at_install')
class TestLuumosShopifyCustomerImport(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Customer Import Test Shop',
            'company_id': cls.env.company.id,
            'luumos_shopify_shop_domain': 'customer-import-test.myshopify.com',
        })
        # Queue lines require a header (luumos_shopify_queue_id is required=True).
        cls.queue = cls.env['luumos.shopify.customer.queue'].create({
            'luumos_shopify_instance_id': cls.instance.id,
        })
        cls.Partner = cls.env['res.partner']
        cls.Mapper = cls.env['luumos.shopify.external.id']

    def _make_line(self, external_id, fixture=None):
        """Create an inbound customer line whose hydrate is patched to `fixture`."""
        line = self.env['luumos.shopify.customer.queue.line'].create({
            'luumos_shopify_queue_id': self.queue.id,
            'luumos_shopify_instance_id': self.instance.id,
            'entity_type': 'customer',
            'direction': 'inbound',
            'external_id': external_id,
            # Non-empty payload so the real hydrate would parse a body; but we
            # patch _luumos_shopify_hydrate anyway, so its content is irrelevant.
            'payload': json.dumps({'body': {}}),
        })
        data = dict(fixture if fixture is not None else CUSTOMER_FIXTURE)
        # Patch the seam on the instance class so any line resolves to `data`,
        # with no client construction / network.
        self.patch(type(line), '_luumos_shopify_hydrate', lambda self, _d=data: _d)
        return line

    def _partner_count_for_email(self, email):
        return self.Partner.search_count([
            ('email', '=ilike', email),
            ('parent_id', '=', False),
        ])

    def test_new_customer_creates_single_partner(self):
        """First import creates exactly one top-level partner + a mapping."""
        line = self._make_line('gid://shopify/Customer/7001234567890')

        result = line._process_inbound()

        self.assertIsInstance(result, dict)
        self.assertIn('actual_cost', result)

        self.assertEqual(self._partner_count_for_email('lena.meier@example.ch'), 1)
        partner = self.Mapper._luumos_shopify_resolve(
            self.instance, 'customer', 'gid://shopify/Customer/7001234567890')
        self.assertTrue(partner, 'external.id mapping must be written')
        self.assertEqual(partner.name, 'Lena Meier')
        self.assertEqual(partner.email, 'lena.meier@example.ch')
        self.assertFalse(partner.parent_id, 'top-level partner has no parent')

    def test_duplicate_email_does_not_create_second_partner(self):
        """A second line with the same email reuses the partner (no dup)."""
        line1 = self._make_line('gid://shopify/Customer/7001234567890')
        line1._process_inbound()
        first = self.Mapper._luumos_shopify_resolve(
            self.instance, 'customer', 'gid://shopify/Customer/7001234567890')

        # Second Shopify customer id, SAME email — must dedup to the same partner.
        second_fixture = dict(CUSTOMER_FIXTURE)
        second_fixture['id'] = 'gid://shopify/Customer/7009999999999'
        line2 = self._make_line(
            'gid://shopify/Customer/7009999999999', fixture=second_fixture)
        line2._process_inbound()

        self.assertEqual(
            self._partner_count_for_email('lena.meier@example.ch'), 1,
            'email is the primary dedup key — no second top-level partner',
        )
        second = self.Mapper._luumos_shopify_resolve(
            self.instance, 'customer', 'gid://shopify/Customer/7009999999999')
        self.assertEqual(
            second, first,
            'the second external id must resolve to the same deduped partner',
        )

    def test_reprocessing_same_line_is_idempotent(self):
        """Re-running the same line does not duplicate partner or addresses."""
        line = self._make_line('gid://shopify/Customer/7001234567890')
        line._process_inbound()
        partner = self.Mapper._luumos_shopify_resolve(
            self.instance, 'customer', 'gid://shopify/Customer/7001234567890')
        child_count = len(partner.child_ids)

        line._process_inbound()  # replay

        self.assertEqual(self._partner_count_for_email('lena.meier@example.ch'), 1)
        self.assertEqual(len(partner.child_ids), child_count,
                         'replay must not spawn duplicate child addresses')

    def test_inbound_line_links_to_partner(self):
        """After processing, the line links directly to the resolved partner.

        Inbound customer lines used to leave res_model/res_id empty, so the queue
        gave no way to open the linked record. Routing through _luumos_shopify_process
        (not the bare handler) now stamps the partner onto the line and the
        Linked Record reference resolves to it.
        """
        line = self._make_line('gid://shopify/Customer/7001234567890')

        line._luumos_shopify_process()

        partner = self.Mapper._luumos_shopify_resolve(
            self.instance, 'customer', 'gid://shopify/Customer/7001234567890')
        self.assertEqual(line.res_model, 'res.partner')
        self.assertEqual(line.res_id, partner.id)
        # The computed Linked Record reference resolves via the direct link.
        self.assertEqual(line.luumos_shopify_record_ref, partner)

    def test_process_never_overwrites_an_existing_link(self):
        """A line that already carries a link keeps it (outbound stays authoritative)."""
        line = self._make_line('gid://shopify/Customer/7001234567890')
        # Pre-set a (deliberately different) link to prove fill-only semantics.
        other = self.Partner.create({'name': 'Pre-existing link'})
        line.write({'res_model': 'res.partner', 'res_id': other.id})

        line._luumos_shopify_process()

        self.assertEqual(line.res_id, other.id,
                         'an already-linked line must not be re-pointed')

    def test_the_company_line_of_an_address_is_kept(self):
        """Odoo 20 has no res.partner.company_name: the company line of a
        Shopify address lands in luumos_shopify_company_name."""
        fixture = dict(CUSTOMER_FIXTURE)
        fixture['addresses'] = [CUSTOMER_FIXTURE['addresses'][0],
                                dict(CUSTOMER_FIXTURE['addresses'][1],
                                     company='Tanzschule Muster AG')]
        self._make_line('gid://shopify/Customer/7001234567890', fixture)._process_inbound()
        partner = self.Mapper._luumos_shopify_resolve(
            self.instance, 'customer', 'gid://shopify/Customer/7001234567890')
        delivery = partner.child_ids.filtered(lambda c: c.type == 'delivery')
        self.assertEqual(delivery.luumos_shopify_company_name, 'Tanzschule Muster AG')

    def test_addresses_attached_as_children(self):
        """The default address stays on the main contact; a second address is a delivery child."""
        line = self._make_line('gid://shopify/Customer/7001234567890')
        line._process_inbound()
        partner = self.Mapper._luumos_shopify_resolve(
            self.instance, 'customer', 'gid://shopify/Customer/7001234567890')

        self.assertEqual(partner.street, 'Bahnhofstrasse 12')
        self.assertFalse(partner.child_ids.filtered(lambda c: c.type == 'invoice'),
                         'the default address gets no child of its own')
        delivery = partner.child_ids.filtered(lambda c: c.type == 'delivery')
        self.assertEqual(len(delivery), 1, 'one shipping/delivery contact')
        self.assertEqual(delivery.street, 'Seefeldstrasse 5')
        self.assertEqual(delivery.luumos_shopify_external_id,
                         'gid://shopify/MailingAddress/9009999999999')
        # Country resolved from countryCodeV2.
        ch = self.env['res.country'].search([('code', '=', 'CH')], limit=1)
        self.assertEqual(delivery.country_id, ch)
        self.assertEqual(partner.country_id, ch)
