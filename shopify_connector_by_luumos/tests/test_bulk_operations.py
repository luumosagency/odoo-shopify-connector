# -*- coding: utf-8 -*-
"""Bulk Operations API driver tests — network-free.

Three seams are exercised without a live Shopify shop:
  * ``reconstruct_tree`` — pure JSONL parent/child reassembly (incl. a variant
    ``__parentId`` case), tested directly.
  * ``run_bulk_query`` — submit -> poll -> stream, with a fake GraphQL client
    (``_luumos_shopify_get_client`` patched) and the JSONL download seam
    (``_iter_jsonl_lines`` patched) fed from an in-memory fixture.

The backfill buttons no longer drive a bulk export — see
``test_backfill_paged.py``.
"""
from odoo.tests import TransactionCase, tagged

from odoo.addons.shopify_connector_by_luumos.services import bulk_operations
from odoo.addons.shopify_connector_by_luumos.services.bulk_operations import (
    reconstruct_tree,
    run_bulk_query,
)
from odoo.addons.shopify_connector_by_luumos.services.graphql_client import (
    ShopifyAPIError,
    ShopifyTransientError,
)

PRODUCT_1 = 'gid://shopify/Product/1111'
PRODUCT_2 = 'gid://shopify/Product/2222'
VARIANT_1A = 'gid://shopify/ProductVariant/11111'
VARIANT_1B = 'gid://shopify/ProductVariant/11112'
VARIANT_2A = 'gid://shopify/ProductVariant/22221'

# Flat JSONL rows exactly as Shopify streams them: each product, then its
# variant children (each carrying `__parentId` = the product GID), contiguous.
JSONL_ROWS = [
    {'id': PRODUCT_1, 'title': 'Beanie', 'handle': 'beanie', 'status': 'ACTIVE'},
    {'id': VARIANT_1A, 'sku': 'BEANIE-CHR', 'inventoryItem': {'id': 'gid://shopify/InventoryItem/1'},
     '__parentId': PRODUCT_1},
    {'id': VARIANT_1B, 'sku': 'BEANIE-OAT', 'inventoryItem': {'id': 'gid://shopify/InventoryItem/2'},
     '__parentId': PRODUCT_1},
    {'id': PRODUCT_2, 'title': 'Scarf', 'handle': 'scarf', 'status': 'DRAFT'},
    {'id': VARIANT_2A, 'sku': 'SCARF-RED', 'inventoryItem': {'id': 'gid://shopify/InventoryItem/3'},
     '__parentId': PRODUCT_2},
]


class _FakeClient:
    """Fake ShopifyGraphQLClient routing by GraphQL top-level field.

    `poll_script` is the sequence of currentBulkOperation payloads returned on
    successive polls (the first is consumed by run_bulk_query's one-op guard).
    """

    def __init__(self, poll_script):
        self._poll_script = list(poll_script)
        self.submitted = []

    def execute(self, query, variables=None, **kwargs):
        if 'bulkOperationRunQuery' in query:
            self.submitted.append(variables)
            return {'data': {'bulkOperationRunQuery': {
                'bulkOperation': {'id': 'gid://shopify/BulkOperation/999', 'status': 'CREATED'},
                'userErrors': [],
            }}}
        if 'currentBulkOperation' in query:
            payload = self._poll_script.pop(0) if self._poll_script else None
            return {'data': {'currentBulkOperation': payload}}
        return {'data': {}}


@tagged('post_install', '-at_install')
class TestLuumosShopifyBulkOperations(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Bulk Backfill Test Shop',
            'company_id': cls.env.company.id,
            'luumos_shopify_shop_domain': 'bulk-test.myshopify.com',
        })

    # -- reconstruct_tree ---------------------------------------------- #

    def test_reconstruct_tree_nests_variants_under_products(self):
        roots = list(reconstruct_tree(list(JSONL_ROWS)))
        self.assertEqual([r['id'] for r in roots], [PRODUCT_1, PRODUCT_2],
                         'only root (product) rows are yielded')

        p1_children = roots[0]['__children']
        self.assertEqual([c['id'] for c in p1_children], [VARIANT_1A, VARIANT_1B])
        # The __parentId link is preserved on the nested child.
        self.assertEqual(p1_children[0]['__parentId'], PRODUCT_1)
        self.assertEqual(roots[1]['__children'][0]['id'], VARIANT_2A)
        # A root with children keeps its own scalar fields untouched.
        self.assertEqual(roots[0]['title'], 'Beanie')

    def test_reconstruct_tree_empty_stream(self):
        self.assertEqual(list(reconstruct_tree([])), [])

    # -- run_bulk_query ------------------------------------------------ #

    def _patch_client(self, poll_script):
        client = _FakeClient(poll_script)
        self.patch(type(self.instance), '_luumos_shopify_get_client', lambda _self, _c=client: _c)
        return client

    def test_run_bulk_query_submit_poll_stream(self):
        """Guard (no op) -> submit -> COMPLETED with url -> streamed rows,
        reconstructed with the variant __parentId nesting."""
        self._patch_client([
            None,  # guard: no in-flight op
            {'status': 'COMPLETED', 'url': 'https://x/bulk.jsonl', 'objectCount': 5},
        ])
        self.patch(bulk_operations, '_iter_jsonl_lines',
                   lambda url, **kw: iter(JSONL_ROWS))

        roots = list(run_bulk_query(self.instance, '{ products { edges { node { id } } } }',
                                    poll_interval=0))
        self.assertEqual([r['id'] for r in roots], [PRODUCT_1, PRODUCT_2])
        self.assertEqual(roots[0]['__children'][0]['sku'], 'BEANIE-CHR')

    def test_run_bulk_query_empty_url_zero_results(self):
        """COMPLETED with a null url == zero results -> yields nothing, never
        touches the download seam."""
        self._patch_client([
            None,
            {'status': 'COMPLETED', 'url': None, 'objectCount': 0},
        ])

        def _boom(url, **kw):
            raise AssertionError('download must not run for an empty result')

        self.patch(bulk_operations, '_iter_jsonl_lines', _boom)
        self.assertEqual(list(run_bulk_query(self.instance, 'q', poll_interval=0)), [])

    def test_run_bulk_query_guard_refuses_when_op_in_flight(self):
        """A RUNNING op already owns the shop -> ShopifyTransientError, no submit."""
        client = self._patch_client([
            {'status': 'RUNNING', 'id': 'gid://shopify/BulkOperation/1'},
        ])
        with self.assertRaises(ShopifyTransientError):
            list(run_bulk_query(self.instance, 'q', poll_interval=0))
        self.assertEqual(client.submitted, [], 'no bulk op submitted while one is in flight')

    def test_run_bulk_query_failed_raises_api_error(self):
        """A FAILED op is terminal -> ShopifyAPIError (non-retryable)."""
        self._patch_client([
            None,
            {'status': 'FAILED', 'errorCode': 'INTERNAL_SERVER_ERROR', 'url': None},
        ])
        with self.assertRaises(ShopifyAPIError):
            list(run_bulk_query(self.instance, 'q', poll_interval=0))
