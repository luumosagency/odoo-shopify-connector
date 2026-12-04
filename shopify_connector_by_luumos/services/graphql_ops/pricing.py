# -*- coding: utf-8 -*-
"""Per-market pricing GraphQL operations (Catalogs + Price Lists).

Shopify Markets steer per-market prices through a two-object chain:

    Market ──(context.marketIds)──▶ MarketCatalog ──▶ PriceList ──▶ fixed prices

Each market gets a MARKET-type ``Catalog`` (Shopify auto-creates one per market,
but we find-or-create defensively). A ``PriceList`` in the market's currency is
attached to the catalog, and per-variant fixed prices are pushed with
``priceListFixedPricesAdd`` (add-and-replace, so re-runs update in place).

Odoo is authoritative for the pushed amounts: they come from the
``luumos.shopify.market.pricelist_id`` Odoo pricelist, computed per variant.

Validated against the Shopify Admin GraphQL schema (2026-04) via
``validate_graphql_codeblocks``. Required scopes:
``read_markets`` (read the market's catalog + base currency),
``write_products`` (create catalogs / price lists / fixed prices),
``read_products`` (surfaced read dependency).

``priceListFixedPricesAdd`` accepts a maximum of 250 prices per request.
"""

# Max fixed prices Shopify accepts in one priceListFixedPricesAdd call.
PRICE_CHUNK_SIZE = 250

# READ: a market's base currency + its catalogs (with any attached price list).
# `catalogs` on a Market are MARKET-type; we pick one to reuse (find-or-create).
# Bind $id to the Market GID (gid://shopify/Market/<n>). Scope: read_markets.
MARKET_CATALOGS_READ = """
query luumosShopifyMarketCatalogs($id: ID!) {
    market(id: $id) {
        id
        currencySettings { baseCurrency { currencyCode } }
        catalogs(first: 20) {
            nodes {
                id
                status
                priceList { id currency }
            }
        }
    }
}
"""

# CREATE a MARKET catalog bound to the market via context.marketIds.
# We create WITHOUT a price list here (priceListCreate attaches one next), so
# the two-step flow mirrors the docs and stays idempotent per object.
# Scope: write_products.
CATALOG_CREATE = """
mutation luumosShopifyCatalogCreate($input: CatalogCreateInput!) {
    catalogCreate(input: $input) {
        catalog {
            id
            title
            status
            priceList { id currency }
        }
        userErrors { field message code }
    }
}
"""

# CREATE a price list in the market's currency, attached to the catalog.
# No `parent.adjustment` — we push explicit fixed prices per variant, which
# take precedence over any percentage adjustment. Scope: write_products.
PRICE_LIST_CREATE = """
mutation luumosShopifyPriceListCreate($input: PriceListCreateInput!) {
    priceListCreate(input: $input) {
        priceList { id currency }
        userErrors { field message code }
    }
}
"""

# ADD/REPLACE fixed prices for variants on a price list (max 250 per call).
# Idempotent by design: an existing fixed price for a variant is replaced.
# Scope: write_products.
PRICE_LIST_FIXED_PRICES_ADD = """
mutation luumosShopifyPriceListFixedPricesAdd($priceListId: ID!, $prices: [PriceListPriceInput!]!) {
    priceListFixedPricesAdd(priceListId: $priceListId, prices: $prices) {
        prices { variant { id } }
        userErrors { field message code }
    }
}
"""

# DELETE fixed prices for a set of variants (max 250 ids). Not used by the
# current export path (add-and-replace covers updates); kept for the deferred
# "prune variants no longer priced" follow-up. Scope: write_products.
PRICE_LIST_FIXED_PRICES_DELETE = """
mutation luumosShopifyPriceListFixedPricesDelete($priceListId: ID!, $variantIds: [ID!]!) {
    priceListFixedPricesDelete(priceListId: $priceListId, variantIds: $variantIds) {
        userErrors { field message code }
    }
}
"""
