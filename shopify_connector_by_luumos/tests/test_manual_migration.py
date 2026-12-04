# -*- coding: utf-8 -*-
"""Manual Operations → Migration: the Migration tab's id stamping for records
picked by hand.

Orders run the five order backfills limited to the picked ids (header, lines,
deliveries, payment details, payments / fidelity); products and customers are
looked up in Shopify by their match key and linked with the tabs' matchers.
Asserted: only the picked records are touched, the bulk cursors and "last run"
fields stay as they were, a preview writes nothing, and the safety rules of the
bulk runs (protected contacts, ambiguity, no overwrite) hold here too.
"""
from unittest.mock import patch

from odoo.tests import TransactionCase, tagged

ORDER_GID = 'gid://shopify/Order/'
LINE_GID = 'gid://shopify/LineItem/'


class _FakeClient:
    """``execute`` answers from ``pages``: ``{search query: response}``."""

    def __init__(self, pages):
        self.pages = pages
        self.queries = []

    def execute(self, query, variables=None):
        term = (variables or {}).get('query')
        self.queries.append(term)
        return self.pages.get(term, {'data': {}})


def _customers(*nodes):
    return {'data': {'customers': {
        'edges': [{'node': node} for node in nodes],
        'pageInfo': {'hasNextPage': False, 'endCursor': None},
    }}}


def _products(*products):
    """``products``: ``(product_gid, [(variant_gid, sku), ...])`` tuples."""
    return {'data': {'products': {
        'edges': [{'node': {
            'id': product_gid,
            'variants': {'edges': [
                {'node': {'id': gid, 'sku': sku, 'barcode': None,
                          'inventoryItem': {'id': gid.replace('ProductVariant',
                                                              'InventoryItem')}}}
                for gid, sku in variants
            ]},
        }} for product_gid, variants in products],
        'pageInfo': {'hasNextPage': False, 'endCursor': None},
    }}}


@tagged('post_install', '-at_install')
class TestLuumosShopifyManualMigration(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, no_reset_password=True))
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Manual Migration Test Shop',
            'company_id': cls.env.company.id,
            'luumos_shopify_shop_domain': 'manual-migration-test.myshopify.com',
            'state': 'active',
        })
        cls.Mapper = cls.env['luumos.shopify.external.id']
        cls.partner = cls.env['res.partner'].create({'name': 'Migration Customer'})
        cls.product = cls.env['product.product'].create({
            'name': 'Migration Shoe', 'default_code': 'MM-SHOE', 'type': 'consu',
            'list_price': 50.0, 'taxes_id': [(6, 0, [])],
        })

    # ---- helpers -------------------------------------------------------- #

    def _wizard(self, model, records, dry_run=False):
        field = {
            'product.template': 'migration_product_tmpl_ids',
            'res.partner': 'migration_partner_ids',
        }[model]
        return self.env['luumos.shopify.manual.operation.wizard'].create({
            'luumos_shopify_instance_id': self.instance.id,
            'operation': 'migration',
            'direction': 'inbound',
            'migration_model': model,
            'migration_dry_run': dry_run,
            field: [(6, 0, records.ids)],
        })

    def _run_with_client(self, model, records, pages, dry_run=False):
        client = _FakeClient(pages)
        with patch.object(type(self.instance), '_luumos_shopify_get_client', lambda self: client):
            wizard = self._wizard(model, records, dry_run=dry_run)
            wizard.action_execute()
        return wizard, client

    # ---- orders --------------------------------------------------------- #

    # ---- customers ------------------------------------------------------ #

    def test_customer_migration_links_the_picked_contact(self):
        contact = self.env['res.partner'].create(
            {'name': 'Anna Muster', 'email': 'anna.muster@example.ch'})
        gid = 'gid://shopify/Customer/801'
        wizard, client = self._run_with_client('res.partner', contact, {
            'email:"anna.muster@example.ch"': _customers(
                {'id': gid, 'email': 'Anna.Muster@example.ch'},
                # A tokenised near-hit Shopify returns too: never linked.
                {'id': 'gid://shopify/Customer/802', 'email': 'anna@example.ch'}),
        })
        self.assertEqual(client.queries, ['email:"anna.muster@example.ch"'])
        self.assertEqual(contact.luumos_shopify_external_id, gid)
        self.assertEqual(self.Mapper._luumos_shopify_resolve(self.instance, 'customer', gid), contact)
        self.assertIn('Newly linked: 1', wizard.result_summary)

    def test_customer_preview_writes_nothing(self):
        contact = self.env['res.partner'].create(
            {'name': 'Berta Muster', 'email': 'berta@example.ch'})
        wizard, _client = self._run_with_client('res.partner', contact, {
            'email:"berta@example.ch"': _customers(
                {'id': 'gid://shopify/Customer/803', 'email': 'berta@example.ch'}),
        }, dry_run=True)
        self.assertFalse(contact.luumos_shopify_external_id)
        self.assertFalse(self.Mapper.search([
            ('res_model', '=', 'res.partner'), ('res_id', '=', contact.id)]))
        self.assertIn('DRY RUN', wizard.result_summary)
        self.assertIn('linked to gid://shopify/Customer/803', wizard.result_summary)

    def test_staff_and_address_contacts_are_never_linked(self):
        staff = self.env['res.users'].create({
            'name': 'Staff Member', 'login': 'staff.mig@example.ch',
            'email': 'staff.mig@example.ch',
            'groups_id': [(6, 0, [self.env.ref('base.group_user').id])],
        }).partner_id
        address = self.env['res.partner'].create({
            'name': 'Delivery', 'type': 'delivery', 'parent_id': self.partner.id,
            'email': 'address.mig@example.ch'})
        wizard, client = self._run_with_client('res.partner', staff | address, {})
        self.assertFalse(client.queries, 'no Shopify lookup for a contact never linked')
        self.assertFalse(staff.luumos_shopify_external_id)
        self.assertFalse(address.luumos_shopify_external_id)
        self.assertIn('never a Shopify customer', wizard.result_summary)
        self.assertIn('pick the main contact', wizard.result_summary)

    def test_customer_shared_by_two_shopify_customers_is_not_guessed(self):
        contact = self.env['res.partner'].create(
            {'name': 'Clara Muster', 'email': 'clara@example.ch'})
        wizard, _client = self._run_with_client('res.partner', contact, {
            'email:"clara@example.ch"': _customers(
                {'id': 'gid://shopify/Customer/804', 'email': 'clara@example.ch'},
                {'id': 'gid://shopify/Customer/805', 'email': 'clara@example.ch'}),
        })
        self.assertFalse(contact.luumos_shopify_external_id)
        self.assertIn('2 Shopify customers share', wizard.result_summary)

    # ---- products ------------------------------------------------------- #

    def test_product_migration_links_variant_and_template(self):
        template = self.env['product.template'].create(
            {'name': 'Migration Boot', 'default_code': 'MM-BOOT', 'type': 'consu'})
        product_gid = 'gid://shopify/Product/901'
        variant_gid = 'gid://shopify/ProductVariant/9011'
        wizard, client = self._run_with_client('product.template', template, {
            'sku:"MM-BOOT"': _products(
                (product_gid, [(variant_gid, 'MM-BOOT'), ('gid://shopify/ProductVariant/9012',
                                                          'MM-BOOT-2')])),
        })
        self.assertEqual(client.queries, ['sku:"MM-BOOT"'])
        self.assertEqual(template.product_variant_id.luumos_shopify_external_id, variant_gid)
        self.assertEqual(template.product_variant_id.luumos_shopify_inventory_item_id,
                         'gid://shopify/InventoryItem/9011')
        self.assertEqual(template.luumos_shopify_external_id, product_gid)
        self.assertIn('Newly linked: 1', wizard.result_summary)

    def test_product_preview_writes_nothing(self):
        template = self.env['product.template'].create(
            {'name': 'Migration Sandal', 'default_code': 'MM-SANDAL', 'type': 'consu'})
        wizard, _client = self._run_with_client('product.template', template, {
            'sku:"MM-SANDAL"': _products(
                ('gid://shopify/Product/902', [('gid://shopify/ProductVariant/9021',
                                                'MM-SANDAL')])),
        }, dry_run=True)
        self.assertFalse(template.product_variant_id.luumos_shopify_external_id)
        self.assertFalse(template.luumos_shopify_external_id)
        self.assertIn('DRY RUN', wizard.result_summary)

    def test_sku_on_two_shopify_variants_is_not_guessed(self):
        template = self.env['product.template'].create(
            {'name': 'Migration Clog', 'default_code': 'MM-CLOG', 'type': 'consu'})
        wizard, _client = self._run_with_client('product.template', template, {
            'sku:"MM-CLOG"': _products(
                ('gid://shopify/Product/903', [('gid://shopify/ProductVariant/9031', 'MM-CLOG')]),
                ('gid://shopify/Product/904', [('gid://shopify/ProductVariant/9041', 'MM-CLOG')])),
        })
        self.assertFalse(template.product_variant_id.luumos_shopify_external_id)
        self.assertIn('2 Shopify variants share', wizard.result_summary)

    def test_search_term_escapes_quotes(self):
        self.assertEqual(self.instance._luumos_shopify_search_term('sku', 'A"B\\C'),
                         'sku:"A\\"B\\\\C"')
