# -*- coding: utf-8 -*-
"""The tax-mapping discovery wizard.

Shopify has no "list all taxes" query, so the only way to learn what a shop
charges is to read what it charged. These tests drive the wizard over recorded
order nodes with the single network method replaced, and assert the part that
actually matters: that orders collapse to the combinations a mapping row is
keyed on, that a combination somebody already mapped is not offered again, and
that nothing is ever created without a fiscal position behind it.
"""
from unittest.mock import patch

from odoo.exceptions import UserError
from odoo.tests import TransactionCase, tagged

CUSTOMER_B2C_GID = 'gid://shopify/Customer/7100000000001'
CUSTOMER_B2B_GID = 'gid://shopify/Customer/7100000000002'


def _node(name, country=None, rate=0.077, title='VAT', included=True,
          customer=None, billing=None, tax_lines=None):
    """One order as the discovery query returns it."""
    node = {
        'id': 'gid://shopify/Order/%s' % abs(hash(name)),
        'name': name,
        'taxesIncluded': included,
        'customer': {'id': customer} if customer else None,
        'shippingAddress': {'countryCodeV2': country} if country else None,
        'billingAddress': {'countryCodeV2': billing} if billing else None,
        'lineItems': {'nodes': [{
            'taxLines': tax_lines if tax_lines is not None
            else [{'title': title, 'rate': rate}],
        }]},
    }
    return node


@tagged('post_install', '-at_install')
class TestLuumosShopifyTaxDiscoveryWizard(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.company = cls.env.company
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Tax Discovery Test Shop',
            'company_id': cls.company.id,
            'luumos_shopify_shop_domain': 'tax-discovery-test.myshopify.com',
            'luumos_shopify_currency_code': 'CHF',
        })
        cls.ch = cls.env.ref('base.ch')
        cls.de = cls.env.ref('base.de')
        cls.nz = cls.env.ref('base.nz')

        cls.fp_ch = cls.env['account.fiscal.position'].create({
            'name': 'Discovery CH B2C',
            'company_id': cls.company.id,
        })
        cls.fp_de = cls.env['account.fiscal.position'].create({
            'name': 'Discovery DE B2C',
            'company_id': cls.company.id,
        })

        cls.Mapper = cls.env['luumos.shopify.external.id']
        cls.partner_b2c = cls.env['res.partner'].create({
            'name': 'Lena Meier', 'country_id': cls.ch.id,
        })
        cls.partner_b2b = cls.env['res.partner'].with_context(
            no_vat_validation=True).create({
                'name': 'Tanzschule Beispiel GmbH',
                'country_id': cls.de.id,
                'vat': 'DE123456789',
            })
        cls.Mapper._luumos_shopify_set(cls.instance, cls.partner_b2c, 'customer', CUSTOMER_B2C_GID)
        cls.Mapper._luumos_shopify_set(cls.instance, cls.partner_b2b, 'customer', CUSTOMER_B2B_GID)

    # ------------------------------------------------------------------ #

    def _wizard(self):
        return self.env['luumos.shopify.tax.discovery.wizard'].create({
            'luumos_shopify_instance_id': self.instance.id,
            'sample_size': 50,
        })

    def _discover(self, wizard, nodes):
        """Run the wizard over ``nodes`` with the network method replaced."""
        with patch.object(
            type(wizard), '_luumos_shopify_fetch_tax_samples', lambda self: nodes,
        ):
            wizard.action_discover()
        return wizard.line_ids

    def _line(self, wizard, country, has_vat=False, rate=None):
        lines = wizard.line_ids.filtered(
            lambda l: l.country_id == country and l.customer_has_vat == has_vat
            and (rate is None or abs(l.tax_rate - rate) < 0.0001))
        self.assertEqual(len(lines), 1, 'expected exactly one row, got %s' % len(lines))
        return lines

    # ------------------------------------------------------------------ #

    def test_two_orders_at_the_same_rate_collapse_to_one_row(self):
        """The wizard reports combinations, not orders — that is the whole point."""
        wizard = self._wizard()
        self._discover(wizard, [
            _node('#1001', country='CH', customer=CUSTOMER_B2C_GID),
            _node('#1002', country='CH', customer=CUSTOMER_B2C_GID),
            _node('#1003', country='CH', customer=CUSTOMER_B2C_GID),
        ])
        self.assertEqual(len(wizard.line_ids), 1)
        self.assertEqual(wizard.line_ids.order_count, 3)
        self.assertEqual(wizard.sampled_orders, 3)

    def test_a_shopify_rate_is_reported_as_a_percentage(self):
        """Shopify sends 0.077; a human reading the row needs 7.7."""
        wizard = self._wizard()
        self._discover(wizard, [
            _node('#1001', country='CH', rate=0.077, customer=CUSTOMER_B2C_GID)])
        self.assertAlmostEqual(wizard.line_ids.tax_rate, 7.7, places=4)

    def test_a_different_ship_to_country_is_its_own_row(self):
        wizard = self._wizard()
        self._discover(wizard, [
            _node('#1001', country='CH', rate=0.077, customer=CUSTOMER_B2C_GID),
            _node('#1002', country='DE', rate=0.19, customer=CUSTOMER_B2C_GID),
        ])
        self.assertEqual(len(wizard.line_ids), 2)
        self.assertEqual(self._line(wizard, self.ch).order_count, 1)
        self.assertEqual(self._line(wizard, self.de).order_count, 1)

    def test_a_customer_with_a_vat_id_is_a_separate_row(self):
        """B2B is a different tax treatment, so it must never merge with B2C."""
        wizard = self._wizard()
        self._discover(wizard, [
            _node('#1001', country='DE', rate=0.19, customer=CUSTOMER_B2C_GID),
            _node('#1002', country='DE', rate=0.19, customer=CUSTOMER_B2B_GID),
        ])
        self.assertEqual(len(wizard.line_ids), 2)
        self.assertTrue(self._line(wizard, self.de, has_vat=True))
        self.assertTrue(self._line(wizard, self.de, has_vat=False))

    def test_an_unmapped_customer_counts_as_b2c(self):
        """No partner means no VAT id we can see — and B2C is the safe guess:
        a B2C row on a B2B order shows up as a visible wrong tax, while the
        reverse silently zero-rates."""
        wizard = self._wizard()
        self._discover(wizard, [
            _node('#1001', country='DE', customer='gid://shopify/Customer/999999')])
        self.assertFalse(wizard.line_ids.customer_has_vat)

    def test_an_order_with_no_tax_still_produces_a_row(self):
        """A zero-tax export is exactly the combination most likely to be
        missing a mapping, so it must not be dropped for having no tax line."""
        wizard = self._wizard()
        self._discover(wizard, [
            _node('#1001', country='NZ', tax_lines=[], customer=CUSTOMER_B2C_GID)])
        self.assertEqual(len(wizard.line_ids), 1)
        self.assertEqual(wizard.line_ids.tax_rate, 0.0)
        self.assertFalse(wizard.line_ids.tax_title)

    def test_the_billing_country_is_used_when_there_is_no_shipping_address(self):
        wizard = self._wizard()
        self._discover(wizard, [
            _node('#1001', country=None, billing='DE', customer=CUSTOMER_B2C_GID)])
        self.assertEqual(wizard.line_ids.country_id, self.de)

    def test_a_combination_an_existing_mapping_serves_is_listed_but_not_ticked(self):
        """Re-running the wizard on a configured shop must not invite you to
        create a duplicate of a row that already works."""
        self.env['luumos.shopify.tax.mapping'].create({
            'luumos_shopify_instance_id': self.instance.id,
            'name': 'CH B2C',
            'country_id': self.ch.id,
            'fiscal_position_id': self.fp_ch.id,
        })
        wizard = self._wizard()
        self._discover(wizard, [
            _node('#1001', country='CH', customer=CUSTOMER_B2C_GID),
            _node('#1002', country='DE', customer=CUSTOMER_B2C_GID),
        ])
        covered = self._line(wizard, self.ch)
        self.assertFalse(covered.selected)
        self.assertEqual(covered.existing_mapping_id.fiscal_position_id, self.fp_ch)
        uncovered = self._line(wizard, self.de)
        self.assertTrue(uncovered.selected)
        self.assertFalse(uncovered.existing_mapping_id)

    def test_the_suggestion_comes_from_odoos_auto_apply_fiscal_positions(self):
        """The proposal must be Odoo's own answer, not the connector's — that
        is what makes it a second opinion worth reading."""
        auto = self.env['account.fiscal.position'].create({
            'name': 'Discovery NZ auto-apply',
            'company_id': self.company.id,
            'auto_apply': True,
            'country_id': self.nz.id,
        })
        wizard = self._wizard()
        self._discover(wizard, [
            _node('#1001', country='NZ', customer=CUSTOMER_B2C_GID)])
        self.assertEqual(wizard.line_ids.fiscal_position_id, auto)

    def test_creating_the_mappings_writes_one_row_per_ticked_line(self):
        wizard = self._wizard()
        self._discover(wizard, [
            _node('#1001', country='CH', rate=0.077, customer=CUSTOMER_B2C_GID),
            _node('#1002', country='DE', rate=0.19, customer=CUSTOMER_B2B_GID),
        ])
        self._line(wizard, self.ch).fiscal_position_id = self.fp_ch
        self._line(wizard, self.de, has_vat=True).fiscal_position_id = self.fp_de
        wizard.action_create_mappings()
        mappings = self.env['luumos.shopify.tax.mapping'].search([
            ('luumos_shopify_instance_id', '=', self.instance.id)])
        self.assertEqual(len(mappings), 2)
        ch = mappings.filtered(lambda m: m.country_id == self.ch)
        self.assertEqual(ch.fiscal_position_id, self.fp_ch)
        self.assertFalse(ch.customer_has_vat)
        de = mappings.filtered(lambda m: m.country_id == self.de)
        self.assertEqual(de.fiscal_position_id, self.fp_de)
        self.assertTrue(de.customer_has_vat)

    def test_an_unticked_line_creates_nothing(self):
        wizard = self._wizard()
        self._discover(wizard, [
            _node('#1001', country='CH', customer=CUSTOMER_B2C_GID),
            _node('#1002', country='DE', customer=CUSTOMER_B2C_GID),
        ])
        self._line(wizard, self.ch).fiscal_position_id = self.fp_ch
        self._line(wizard, self.de).selected = False
        wizard.action_create_mappings()
        mappings = self.env['luumos.shopify.tax.mapping'].search([
            ('luumos_shopify_instance_id', '=', self.instance.id)])
        self.assertEqual(mappings.country_id, self.ch)

    def test_a_line_without_a_fiscal_position_refuses_to_be_created(self):
        """The connector must never invent a tax treatment to fill a blank."""
        wizard = self._wizard()
        self._discover(wizard, [
            _node('#1001', country='NZ', customer=CUSTOMER_B2C_GID)])
        wizard.line_ids.fiscal_position_id = False
        with self.assertRaises(UserError):
            wizard.action_create_mappings()
        self.assertFalse(self.env['luumos.shopify.tax.mapping'].search([
            ('luumos_shopify_instance_id', '=', self.instance.id)]))

    def test_creating_with_nothing_ticked_refuses(self):
        wizard = self._wizard()
        self._discover(wizard, [
            _node('#1001', country='CH', customer=CUSTOMER_B2C_GID)])
        wizard.line_ids.selected = False
        with self.assertRaises(UserError):
            wizard.action_create_mappings()

    def test_a_rescan_replaces_the_lines_instead_of_adding_to_them(self):
        wizard = self._wizard()
        self._discover(wizard, [
            _node('#1001', country='CH', customer=CUSTOMER_B2C_GID)])
        self._discover(wizard, [
            _node('#1001', country='CH', customer=CUSTOMER_B2C_GID)])
        self.assertEqual(len(wizard.line_ids), 1)
        self.assertEqual(wizard.line_ids.order_count, 1)
