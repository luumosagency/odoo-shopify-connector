# -*- coding: utf-8 -*-
"""Per-market price export tests (network-free).

Monkeypatches ``luumos.shopify.instance._luumos_shopify_get_client`` with a fake recording client
that returns canned GraphQL responses keyed on the operation name. Asserts:

  * first run find-or-creates the Catalog + PriceList, stores the GIDs, and
    pushes one fixed price per mapped variant;
  * second run reuses the stored GIDs (no duplicate catalog / price list
    create);
  * a market without a mapped pricelist is skipped (no Shopify calls).
"""
from unittest.mock import patch

from odoo.tests import TransactionCase, tagged

MARKET_GID = 'gid://shopify/Market/770'
CATALOG_GID = 'gid://shopify/MarketCatalog/880'
PRICE_LIST_GID = 'gid://shopify/PriceList/990'
VARIANT_GID = 'gid://shopify/ProductVariant/1234567890'


class FakeShopifyClient:
    """Records executed operations and returns canned responses.

    The market read returns NO catalogs (forcing a create path); catalogCreate
    and priceListCreate return fresh GIDs; priceListFixedPricesAdd echoes the
    variants it received.
    """

    def __init__(self):
        self.calls = []  # list of (op_name, variables)

    def execute(self, query, variables=None, **kwargs):
        if 'luumosShopifyMarketCatalogs' in query:
            self.calls.append(('marketRead', variables))
            return {'data': {'market': {
                'id': MARKET_GID,
                'currencySettings': {'baseCurrency': {'currencyCode': 'EUR'}},
                'catalogs': {'nodes': []},
            }}}
        if 'catalogCreate' in query:
            self.calls.append(('catalogCreate', variables))
            return {'data': {'catalogCreate': {
                'catalog': {'id': CATALOG_GID, 'title': 'x', 'status': 'ACTIVE',
                            'priceList': None},
                'userErrors': [],
            }}}
        if 'priceListCreate' in query:
            self.calls.append(('priceListCreate', variables))
            return {'data': {'priceListCreate': {
                'priceList': {'id': PRICE_LIST_GID, 'currency': 'EUR'},
                'userErrors': [],
            }}}
        if 'priceListFixedPricesAdd' in query:
            self.calls.append(('fixedPricesAdd', variables))
            prices = (variables or {}).get('prices') or []
            return {'data': {'priceListFixedPricesAdd': {
                'prices': [{'variant': {'id': p['variantId']}} for p in prices],
                'userErrors': [],
            }}}
        raise AssertionError('Unexpected operation: %s' % query[:80])

    def op_names(self):
        return [name for name, _ in self.calls]


@tagged('post_install', '-at_install')
class TestMarketPricing(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Pricing Shop',
            'company_id': cls.env.company.id,
            'luumos_shopify_shop_domain': 'pricing-test.myshopify.com',
            'state': 'active',
        })
        cls.eur = cls.env.ref('base.EUR')
        cls.eur.active = True
        cls.pricelist = cls.env['product.pricelist'].create({
            'name': 'EU Prices',
            'currency_id': cls.eur.id,
        })
        cls.product = cls.env['product.product'].create({
            'name': 'Widget',
            'list_price': 42.0,
        })
        # Map the variant so the export has something to price.
        cls.env['luumos.shopify.external.id'].create({
            'luumos_shopify_instance_id': cls.instance.id,
            'res_model': 'product.product',
            'res_id': cls.product.id,
            'external_id': VARIANT_GID,
            'external_type': 'variant',
        })
        cls.market = cls.env['luumos.shopify.market'].create({
            'luumos_shopify_instance_id': cls.instance.id,
            'luumos_shopify_market_id': MARKET_GID,
            'name': 'Europe',
            'pricelist_id': cls.pricelist.id,
        })

    def _run(self, market, fake):
        InstanceModel = type(self.instance)
        with patch.object(InstanceModel, '_luumos_shopify_get_client', lambda self: fake):
            market._luumos_shopify_export_market_prices()

    def test_first_run_creates_and_stores_gids(self):
        fake = FakeShopifyClient()
        self._run(self.market, fake)

        # Catalog + PriceList created, GIDs stored on the record.
        self.assertEqual(self.market.luumos_shopify_catalog_id, CATALOG_GID)
        self.assertEqual(self.market.luumos_shopify_price_list_id, PRICE_LIST_GID)

        ops = fake.op_names()
        self.assertEqual(ops.count('catalogCreate'), 1)
        self.assertEqual(ops.count('priceListCreate'), 1)
        self.assertEqual(ops.count('fixedPricesAdd'), 1)

        # The mapped variant got a EUR fixed price pushed.
        add_call = next(v for name, v in fake.calls if name == 'fixedPricesAdd')
        self.assertEqual(add_call['priceListId'], PRICE_LIST_GID)
        prices = add_call['prices']
        self.assertEqual(len(prices), 1)
        self.assertEqual(prices[0]['variantId'], VARIANT_GID)
        self.assertEqual(prices[0]['price']['currencyCode'], 'EUR')

    def test_second_run_reuses_gids(self):
        # First run seeds the GIDs.
        self._run(self.market, FakeShopifyClient())
        self.assertEqual(self.market.luumos_shopify_catalog_id, CATALOG_GID)

        # Second run must not create a duplicate catalog / price list.
        fake2 = FakeShopifyClient()
        self._run(self.market, fake2)
        ops = fake2.op_names()
        self.assertNotIn('catalogCreate', ops)
        self.assertNotIn('priceListCreate', ops)
        self.assertNotIn('marketRead', ops)  # both GIDs known → no read needed
        self.assertEqual(ops.count('fixedPricesAdd'), 1)

    def test_market_without_pricelist_is_skipped(self):
        market = self.env['luumos.shopify.market'].create({
            'luumos_shopify_instance_id': self.instance.id,
            'luumos_shopify_market_id': 'gid://shopify/Market/771',
            'name': 'No Pricelist Market',
        })
        fake = FakeShopifyClient()
        self._run(market, fake)
        self.assertEqual(fake.calls, [])
        self.assertFalse(market.luumos_shopify_catalog_id)
        self.assertFalse(market.luumos_shopify_price_list_id)
