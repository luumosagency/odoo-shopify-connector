# -*- coding: utf-8 -*-
"""Ops tests (no network).

Two features:

* Order-sequence gap watcher (``luumos.shopify.instance._luumos_shopify_order_gap_watch``) — seed
  a run of sale.orders with a hole in the ``#NNNN`` sequence and assert one
  inbound order queue line is enqueued per missing number, keyed on the
  reconstructed order name, and idempotent on a second run.
* GDPR redaction handlers on the webhook controller — call the handler bodies
  directly with ``request`` monkeypatched to the test env, asserting:
    - customers/redact anonymizes the matched partner + drops its mappings,
    - customers/data_request assembles an export (partner survives untouched),
    - shop/redact deactivates the instance and purges token + webhook secret.
"""
import json
import types
from datetime import datetime

from odoo.tests import TransactionCase, tagged

from odoo.addons.shopify_connector_by_luumos.controllers import webhook as webhook_mod


CUSTOMER_GID = 'gid://shopify/Customer/8009999000001'


@tagged('post_install', '-at_install')
class TestLuumosShopifyGapWatcher(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.company = cls.env.company
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Gap Watch Shop',
            'company_id': cls.company.id,
            'luumos_shopify_shop_domain': 'gap-watch-test.myshopify.com',
            'state': 'active',
        })
        cls.partner = cls.env['res.partner'].create({'name': 'Gap Buyer'})

    def _make_order(self, number):
        # date_order well inside the 3-day window.
        return self.env['sale.order'].create({
            'partner_id': self.partner.id,
            'luumos_shopify_instance_id': self.instance.id,
            'luumos_shopify_order_number': number,
            'date_order': datetime.now(),
        })

    def _pending_gap_lines(self):
        return self.env['luumos.shopify.order.queue.line'].search([
            ('luumos_shopify_instance_id', '=', self.instance.id),
            ('direction', '=', 'inbound'),
            ('trigger_source', '=', 'gap_watch'),
        ])

    def test_gap_detected_and_enqueued(self):
        """A hole in 1042,1045 enqueues two re-fetch lines."""
        for name in ('#1042', '#1045', '#1046'):
            self._make_order(name)

        enqueued = self.instance._luumos_shopify_order_gap_watch(window_days=3)
        self.assertEqual(enqueued, 2, 'two missing numbers (1043, 1044)')

        lines = self._pending_gap_lines()
        self.assertEqual(len(lines), 2)
        names = set()
        for line in lines:
            payload = json.loads(line.payload)
            names.add(payload['order_name'])
            self.assertTrue(payload.get('gap_watch'))
            # external_id is the reconstructed name (no GID known for a gap).
            self.assertEqual(line.external_id, payload['order_name'])
        self.assertEqual(names, {'#1043', '#1044'})

    def test_no_gap_enqueues_nothing(self):
        """A contiguous run enqueues nothing."""
        for name in ('#2000', '#2001', '#2002'):
            self._make_order(name)
        enqueued = self.instance._luumos_shopify_order_gap_watch(window_days=3)
        self.assertEqual(enqueued, 0)
        self.assertFalse(self._pending_gap_lines())

    def test_gap_watch_is_idempotent(self):
        """Re-running the watcher does not pile up duplicate lines for a gap."""
        for name in ('#3000', '#3003'):
            self._make_order(name)
        self.instance._luumos_shopify_order_gap_watch(window_days=3)
        first = self._pending_gap_lines()
        self.assertEqual(len(first), 2, 'missing 3001, 3002')

        # Second run inside the dedup window → no new lines.
        self.instance._luumos_shopify_order_gap_watch(window_days=3)
        self.assertEqual(len(self._pending_gap_lines()), 2,
                         'replay must not duplicate gap lines')

    def test_cron_entry_point_scans_instance(self):
        """The @api.model cron wrapper scans active instances end to end."""
        for name in ('#4000', '#4002'):
            self._make_order(name)
        total = self.env['luumos.shopify.instance']._luumos_shopify_cron_order_gap_watch(window_days=3)
        self.assertGreaterEqual(total, 1, 'the one gap is enqueued')


@tagged('post_install', '-at_install')
class TestLuumosShopifyGdpr(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.company = cls.env.company
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'GDPR Shop',
            'company_id': cls.company.id,
            'luumos_shopify_shop_domain': 'gdpr-test.myshopify.com',
            'state': 'active',
            'luumos_shopify_access_token': 'tok-secret',
            'luumos_shopify_webhook_secret': 'wh-secret',
            'luumos_shopify_granted_scopes': 'read_orders',
        })
        cls.controller = webhook_mod.ShopifyWebhookController()

    def _patch_request(self):
        """Point the controller module's `request` at this test env."""
        stub = types.SimpleNamespace(env=self.env)
        self.patch(webhook_mod, 'request', stub)
        return stub

    def _make_partner(self, email='jane.doe@example.com'):
        partner = self.env['res.partner'].create({
            'name': 'Jane Doe',
            'email': email,
            'phone': '+41 79 000 00 00',
            'street': 'Bahnhofstrasse 1',
            'city': 'Zurich',
            'zip': '8001',
        })
        self.env['luumos.shopify.external.id']._luumos_shopify_set(
            self.instance, partner, 'customer', CUSTOMER_GID)
        return partner

    def test_customers_redact_anonymizes_partner(self):
        self._patch_request()
        partner = self._make_partner()
        body = {'customer': {'id': 8009999000001,
                             'admin_graphql_api_id': CUSTOMER_GID,
                             'email': 'jane.doe@example.com'}}

        summary = self.controller._luumos_shopify_gdpr_customers_redact(self.instance, body)

        self.assertIn('anonymized', summary)
        self.assertEqual(partner.name, '[redacted]')
        self.assertFalse(partner.email)
        self.assertFalse(partner.phone)
        self.assertFalse(partner.street)
        self.assertFalse(partner.active)
        # Mapping is gone.
        self.assertFalse(self.env['luumos.shopify.external.id'].search([
            ('luumos_shopify_instance_id', '=', self.instance.id),
            ('res_model', '=', 'res.partner'),
            ('res_id', '=', partner.id),
        ]))

    def test_redacting_a_contact_leaves_its_parent_alone(self):
        """Odoo 19 writes a contact child's address and VAT on to the parent."""
        self._patch_request()
        school = self.env['res.partner'].create({
            'name': 'Dance School AG', 'is_company': True,
            'street': 'Schulweg 5', 'city': 'Bern', 'zip': '3000',
        })
        # Set without the VAT validator: the value only has to survive.
        self.env.cr.execute("UPDATE res_partner SET vat = 'CHE-000.000.000' WHERE id = %s",
                            [school.id])
        school.invalidate_recordset(['vat'])
        contact = self.env['res.partner'].create({
            'name': 'Jane Doe', 'parent_id': school.id, 'type': 'contact',
            'email': 'jane.doe@example.com',
        })
        self.env['luumos.shopify.external.id']._luumos_shopify_set(
            self.instance, contact, 'customer', CUSTOMER_GID)
        body = {'customer': {'id': 8009999000001,
                             'admin_graphql_api_id': CUSTOMER_GID,
                             'email': 'jane.doe@example.com'}}

        self.controller._luumos_shopify_gdpr_customers_redact(self.instance, body)

        self.assertEqual(contact.name, '[redacted]')
        self.assertFalse(contact.street)
        self.assertEqual((school.name, school.street, school.city, school.zip, school.vat),
                         ('Dance School AG', 'Schulweg 5', 'Bern', '3000', 'CHE-000.000.000'))

    def test_customers_data_request_preserves_partner(self):
        self._patch_request()
        partner = self._make_partner(email='keep.me@example.com')
        body = {'customer': {'id': 8009999000001,
                             'admin_graphql_api_id': CUSTOMER_GID,
                             'email': 'keep.me@example.com'}}

        summary = self.controller._luumos_shopify_gdpr_customers_data_request(self.instance, body)

        self.assertIn('assembled', summary)
        # A data request must NOT scrub anything.
        self.assertEqual(partner.name, 'Jane Doe')
        self.assertEqual(partner.email, 'keep.me@example.com')
        self.assertTrue(partner.active)
        # An export log line was written.
        self.assertTrue(self.env['luumos.shopify.log'].search([
            ('luumos_shopify_instance_id', '=', self.instance.id),
            ('summary', 'ilike', 'data export assembled'),
        ]))

    def test_shop_redact_deactivates_and_purges(self):
        self._patch_request()
        summary = self.controller._luumos_shopify_gdpr_shop_redact(self.instance, {})

        self.assertIn('deactivated', summary)
        self.assertEqual(self.instance.state, 'uninstalled')
        self.assertFalse(self.instance.active)
        self.assertFalse(self.instance.luumos_shopify_access_token)
        self.assertFalse(self.instance.luumos_shopify_webhook_secret)
        self.assertFalse(self.instance.luumos_shopify_granted_scopes)
