# -*- coding: utf-8 -*-
"""Unit tests for the customer migration match engine (_luumos_shopify_match_customer).

`_luumos_shopify_match_customer` is pure ORM — it searches res.partner and writes the
GID / mapping — so these run with NO network and NO client construction: we
call it directly with an inline Shopify-customer node dict and assert the
match/no-match/conflict/ambiguity rules and the resulting stats. Mirror of the
product migration's variant-matching rules, adapted for contacts:

* single email/phone match  -> link partner + write external.id mapping,
* already-linked (same GID)  -> counted, never re-written,
* linked to a DIFFERENT GID  -> conflict, existing link kept,
* more than one Odoo match   -> ambiguous, skipped (never guessed),
* address child (parent_id set) is excluded from matching,
* missing / unmatched key     -> skipped.
"""
from odoo.tests import TransactionCase, tagged


def _node(gid, email=None, phone=None, first='Test', last='Customer'):
    """Minimal Shopify customer node as CUSTOMERS_MIGRATION_QUERY returns it."""
    return {
        'id': gid,
        'email': email,
        'phone': phone,
        'firstName': first,
        'lastName': last,
    }


def _fresh_stats():
    return {
        'customers_seen': 0,
        'matched': 0,
        'already_linked': 0,
        'conflicts': 0,
        'skipped_no_key': 0,
        'skipped_no_match': 0,
        'skipped_ambiguous': 0,
    }


@tagged('post_install', '-at_install')
class TestLuumosShopifyCustomerMigration(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Customer Migration Test Shop',
            'company_id': cls.env.company.id,
            'luumos_shopify_shop_domain': 'customer-migration-test.myshopify.com',
        })
        cls.Partner = cls.env['res.partner']
        cls.Mapper = cls.env['luumos.shopify.external.id']
        cls.Log = cls.env['luumos.shopify.log']

    def _match(self, node, match_field='email'):
        """Run the match engine on one node against a fresh stats dict."""
        stats = _fresh_stats()
        self.instance._luumos_shopify_match_customer(node, match_field, stats, self.Log)
        return stats

    # ---- match ---------------------------------------------------------- #

    def test_single_email_match_links_partner_and_mapping(self):
        partner = self.Partner.create({
            'name': 'Anna Keller', 'email': 'anna.keller@example.ch',
        })
        gid = 'gid://shopify/Customer/8001'
        stats = self._match(_node(gid, email='anna.keller@example.ch'))

        self.assertEqual(stats['matched'], 1)
        self.assertEqual(partner.luumos_shopify_external_id, gid)
        self.assertEqual(partner.luumos_shopify_instance_id, self.instance)
        resolved = self.Mapper._luumos_shopify_resolve(self.instance, 'customer', gid)
        self.assertEqual(resolved, partner, 'external.id mapping must be written')

    def test_email_match_is_case_insensitive(self):
        partner = self.Partner.create({
            'name': 'Beat Muster', 'email': 'Beat.Muster@Example.ch',
        })
        gid = 'gid://shopify/Customer/8002'
        stats = self._match(_node(gid, email='beat.muster@example.ch'))

        self.assertEqual(stats['matched'], 1)
        self.assertEqual(partner.luumos_shopify_external_id, gid)

    def test_phone_match_field(self):
        partner = self.Partner.create({
            'name': 'Cora Frei', 'phone': '+41791110000',
        })
        gid = 'gid://shopify/Customer/8003'
        stats = self._match(_node(gid, phone='+41791110000'), match_field='phone')

        self.assertEqual(stats['matched'], 1)
        self.assertEqual(partner.luumos_shopify_external_id, gid)

    # ---- skips ---------------------------------------------------------- #

    def test_missing_key_is_skipped(self):
        stats = self._match(_node('gid://shopify/Customer/8004', email=None))
        self.assertEqual(stats['skipped_no_key'], 1)
        self.assertEqual(stats['matched'], 0)

    def test_no_odoo_match_is_skipped(self):
        stats = self._match(
            _node('gid://shopify/Customer/8005', email='nobody@example.ch'))
        self.assertEqual(stats['skipped_no_match'], 1)
        self.assertEqual(stats['matched'], 0)

    def test_address_child_is_not_matched(self):
        """A child contact that inherited the parent's email is excluded."""
        parent = self.Partner.create({'name': 'Parent Co'})
        self.Partner.create({
            'name': 'Delivery Address', 'type': 'delivery',
            'parent_id': parent.id, 'email': 'child-only@example.ch',
        })
        stats = self._match(
            _node('gid://shopify/Customer/8006', email='child-only@example.ch'))
        # Only the child carries this email, and children are excluded -> no match.
        self.assertEqual(stats['skipped_no_match'], 1)
        self.assertEqual(stats['matched'], 0)

    # ---- ambiguity & conflict ------------------------------------------ #

    def test_ambiguous_email_is_skipped_not_guessed(self):
        self.Partner.create({'name': 'Dup One', 'email': 'dup@example.ch'})
        self.Partner.create({'name': 'Dup Two', 'email': 'dup@example.ch'})
        stats = self._match(
            _node('gid://shopify/Customer/8007', email='dup@example.ch'))

        self.assertEqual(stats['skipped_ambiguous'], 1)
        self.assertEqual(stats['matched'], 0)
        # Neither partner was linked.
        linked = self.Partner.search_count([
            ('email', '=ilike', 'dup@example.ch'),
            ('luumos_shopify_external_id', '!=', False),
        ])
        self.assertEqual(linked, 0, 'ambiguous key must link nothing')

    def test_already_linked_same_gid_is_counted_not_rewritten(self):
        gid = 'gid://shopify/Customer/8008'
        partner = self.Partner.create({
            'name': 'Elsa Roth', 'email': 'elsa.roth@example.ch',
            'luumos_shopify_external_id': gid, 'luumos_shopify_instance_id': self.instance.id,
        })
        stats = self._match(_node(gid, email='elsa.roth@example.ch'))

        self.assertEqual(stats['already_linked'], 1)
        self.assertEqual(stats['matched'], 0)
        self.assertEqual(partner.luumos_shopify_external_id, gid)
        # Mapping is (idempotently) present even when only the marker was set.
        resolved = self.Mapper._luumos_shopify_resolve(self.instance, 'customer', gid)
        self.assertEqual(resolved, partner)

    def test_conflict_keeps_existing_different_gid(self):
        existing_gid = 'gid://shopify/Customer/8009'
        incoming_gid = 'gid://shopify/Customer/9999'
        partner = self.Partner.create({
            'name': 'Fritz Weber', 'email': 'fritz.weber@example.ch',
            'luumos_shopify_external_id': existing_gid, 'luumos_shopify_instance_id': self.instance.id,
        })
        stats = self._match(_node(incoming_gid, email='fritz.weber@example.ch'))

        self.assertEqual(stats['conflicts'], 1)
        self.assertEqual(stats['matched'], 0)
        self.assertEqual(
            partner.luumos_shopify_external_id, existing_gid,
            'conflict must never overwrite a different existing GID',
        )

    # ---- sync stamps (18.0.2.41.0) -------------------------------------- #

    def test_matched_partner_is_stamped_with_sync_dates(self):
        partner = self.Partner.create({
            'name': 'Nora Stamp', 'email': 'nora.stamp@example.ch',
        })
        self._match(_node('gid://shopify/Customer/8101', email='nora.stamp@example.ch'))
        self.assertTrue(partner.luumos_shopify_initial_sync_date, 'Initial Sync must be set on match')
        self.assertTrue(partner.luumos_shopify_last_sync_date, 'Last Sync must be set on match')

    def test_already_linked_partner_without_dates_is_backfilled(self):
        gid = 'gid://shopify/Customer/8102'
        partner = self.Partner.create({
            'name': 'Old Link', 'email': 'old.link@example.ch',
            'luumos_shopify_external_id': gid, 'luumos_shopify_instance_id': self.instance.id,
        })
        self.assertFalse(partner.luumos_shopify_initial_sync_date)
        stats = self._match(_node(gid, email='old.link@example.ch'))
        self.assertEqual(stats['already_linked'], 1)
        self.assertTrue(partner.luumos_shopify_initial_sync_date, 're-running the import fills the missing stamp')
        self.assertTrue(partner.luumos_shopify_last_sync_date)

    def test_already_linked_partner_with_dates_is_left_alone(self):
        gid = 'gid://shopify/Customer/8103'
        partner = self.Partner.create({
            'name': 'Fresh Link', 'email': 'fresh.link@example.ch',
            'luumos_shopify_external_id': gid, 'luumos_shopify_instance_id': self.instance.id,
        })
        partner._luumos_shopify_stamp_sync()
        initial, last = partner.luumos_shopify_initial_sync_date, partner.luumos_shopify_last_sync_date
        self._match(_node(gid, email='fresh.link@example.ch'))
        self.assertEqual(partner.luumos_shopify_initial_sync_date, initial)
        self.assertEqual(partner.luumos_shopify_last_sync_date, last, 'match-only re-run is not a sync')
