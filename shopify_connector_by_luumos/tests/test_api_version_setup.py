# -*- coding: utf-8 -*-
"""Fetch Shopify's API versions and let the user pin a valid one.

The effective version is a free-text ``luumos_shopify_api_version`` that builds every
GraphQL endpoint URL; a typo or a stale (end-of-life) handle silently breaks
every later call. These tests drive the network-free parse/upsert helper and
the guard constraint directly with hand-built ``publicApiVersions`` nodes — no
client, no HTTP.
"""
from odoo.exceptions import ValidationError
from odoo.tests import TransactionCase, tagged

from ..models.luumos_shopify_instance import SHOPIFY_DEFAULT_API_VERSION


def _node(handle, supported=True, display=None):
    return {'handle': handle, 'supported': supported,
            'displayName': display or handle}


@tagged('post_install', '-at_install')
class TestLuumosShopifyApiVersionSetup(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'API Version Test Shop',
            'luumos_shopify_shop_domain': 'api-version-test.myshopify.com',
        })

    def test_default_is_the_tested_version(self):
        """New instances pin the version the connector is tested against."""
        self.assertEqual(SHOPIFY_DEFAULT_API_VERSION, '2026-04')
        self.assertEqual(self.instance.luumos_shopify_api_version, '2026-04')

    def test_sync_rows_upsert_prune_and_link(self):
        """Sync creates rows, updates on re-run, prunes vanished handles, and
        links the picker to the effective version."""
        created, updated, removed = self.instance._luumos_shopify_sync_api_version_rows([
            _node('2026-04'), _node('2026-01'),
            _node('unstable', supported=False),
        ])
        self.assertEqual((created, updated, removed), (3, 0, 0))
        self.assertEqual(len(self.instance.luumos_shopify_api_version_ids), 3)
        # Effective version 2026-04 is in the list → picker auto-links to it.
        self.assertEqual(self.instance.luumos_shopify_api_version_id.handle, '2026-04')

        # Re-run: 2026-01 flips to unsupported (update), 2026-07 is new,
        # 'unstable' vanishes (prune).
        created, updated, removed = self.instance._luumos_shopify_sync_api_version_rows([
            _node('2026-07'), _node('2026-04'),
            _node('2026-01', supported=False),
        ])
        self.assertEqual(created, 1)      # 2026-07
        self.assertEqual(removed, 1)      # unstable pruned
        handles = self.instance.luumos_shopify_api_version_ids
        self.assertEqual(
            sorted(handles.mapped('handle')), ['2026-01', '2026-04', '2026-07'])
        self.assertFalse(
            handles.filtered(lambda v: v.handle == '2026-01').supported)

    def test_latest_supported_ignores_unstable(self):
        self.instance._luumos_shopify_sync_api_version_rows([
            _node('2026-04'), _node('2026-07'),
            _node('unstable', supported=False),
        ])
        self.assertEqual(self.instance._luumos_shopify_latest_supported_version(), '2026-07')

    def test_constraint_rejects_unknown_only_after_fetch(self):
        """Before any fetch, any string is accepted (install must never block).
        After a fetch, an unreported handle is refused but a known one — even
        unsupported — is allowed."""
        # No rows yet → free text still allowed.
        self.instance.luumos_shopify_api_version = '1999-01'

        self.instance._luumos_shopify_sync_api_version_rows([
            _node('2026-04'), _node('2026-01', supported=False),
        ])
        # Known + supported: fine.
        self.instance.luumos_shopify_api_version = '2026-04'
        # Known but unsupported: still allowed (admin may run the RC).
        self.instance.luumos_shopify_api_version = '2026-01'
        # Unknown: refused with the fetched list.
        with self.assertRaises(ValidationError):
            self.instance.luumos_shopify_api_version = '2025-10'

    def test_picker_onchange_sets_effective_version(self):
        self.instance._luumos_shopify_sync_api_version_rows([_node('2026-04'), _node('2026-07')])
        row_2607 = self.instance.luumos_shopify_api_version_ids.filtered(
            lambda v: v.handle == '2026-07')
        self.instance.luumos_shopify_api_version_id = row_2607
        self.instance._luumos_shopify_onchange_api_version_id()
        self.assertEqual(self.instance.luumos_shopify_api_version, '2026-07')
