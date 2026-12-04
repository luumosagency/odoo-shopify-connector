# -*- coding: utf-8 -*-
"""Stock / inventory GraphQL operations.

Two directions share this module:

* OUTBOUND (Odoo → Shopify) already lives inline in
  ``luumos.shopify.stock.queue.line._process_outbound`` as ``inventorySetQuantities`` —
  left there untouched.
* INBOUND (Shopify → Odoo) needs to read the current ``available`` quantity for
  one inventory item at one location. ``inventory_levels/update`` webhooks are
  thin (they carry only ``inventory_item_id``, ``location_id`` and
  ``available``), so when the payload is absent we re-fetch by the InventoryItem
  GID and pick the matching location's ``available`` state.

Validated against the Shopify Admin GraphQL schema (2026-04) via
``validate_graphql_codeblocks``.
"""

# Full inventory hydrate: an InventoryItem by GID with every location's
# `available` (and companion states) plus the owning variant/product. The
# inbound handler filters `inventoryLevels.edges` by the mapped location GID.
# Bind $id to the InventoryItem GID (gid://shopify/InventoryItem/<n>).
INVENTORY_ITEM_HYDRATE = """
query luumosShopifyInventoryItemById($id: ID!) {
    inventoryItem(id: $id) {
        id
        sku
        inventoryLevels(first: 20) {
            edges {
                node {
                    id
                    location { id name }
                    quantities(names: ["available", "on_hand", "committed", "reserved"]) {
                        name
                        quantity
                    }
                }
            }
        }
        variants(first: 1) {
            nodes {
                id
                title
                product { id title }
            }
        }
    }
}
"""

# Read one inventory level (item at a specific location) directly by the
# InventoryLevel GID. Bind $id to gid://shopify/InventoryLevel/<n>?inventory_item_id=<m>.
# Used when a webhook hands us the level GID rather than only the item GID.
INVENTORY_LEVEL_HYDRATE = """
query luumosShopifyInventoryLevelById($id: ID!) {
    inventoryLevel(id: $id) {
        id
        quantities(names: ["available", "on_hand", "committed", "reserved"]) {
            name
            quantity
        }
        item { id sku }
        location { id name }
    }
}
"""

# Activate an inventory item AT a location — i.e. create the `InventoryLevel`
# that `inventorySetQuantities` needs in order to have something to set. A
# variant that was never stocked at a mapped location has no level there, and
# the set call comes back with `ITEM_NOT_STOCKED_AT_LOCATION`.
#
# `available` sets the initial quantity in the same call, so activating and
# setting is ONE round trip rather than activate-then-retry. `@idempotent(key:)`
# is required as of Admin API 2026-04, exactly as for `inventorySetQuantities`.
# `userErrors` here is a plain `UserError` — it has `field` and `message`, and
# NO `code`.
INVENTORY_ACTIVATE = """
mutation luumosShopifyInventoryActivate(
    $inventoryItemId: ID!, $locationId: ID!, $available: Int, $idempotencyKey: String!
) {
    inventoryActivate(
        inventoryItemId: $inventoryItemId, locationId: $locationId, available: $available
    ) @idempotent(key: $idempotencyKey) {
        inventoryLevel { id }
        userErrors { field message }
    }
}
"""


# Every inventory level Shopify currently holds AT one location, page by page —
# the other side of the Full Reset reconcile. The wizard walks this to
# learn what Shopify thinks it has, so it can push only the differences and a
# zero for anything Shopify still shows that Odoo no longer stocks.
#
# Bind $id to the Location GID and $cursor to `null` for the first page, then to
# `pageInfo.endCursor` while `hasNextPage`. `item.sku` is only for the operator
# log line — the match is on the InventoryItem GID.
LOCATION_INVENTORY_LEVELS = """
query luumosShopifyLocationInventoryLevels($id: ID!, $cursor: String) {
    location(id: $id) {
        id
        name
        inventoryLevels(first: 250, after: $cursor) {
            pageInfo { hasNextPage endCursor }
            nodes {
                id
                quantities(names: ["available"]) {
                    name
                    quantity
                }
                item { id sku }
            }
        }
    }
}
"""


# Every inventory level AT one location with both figures and the variant, for
# the read-only "Compare Stock per Location" report. 100 per page, not
# 250: the variant per node keeps the page under Shopify's single-query cost.
LOCATION_INVENTORY_COMPARISON = """
query luumosShopifyLocationInventoryComparison($id: ID!, $cursor: String) {
    location(id: $id) {
        id
        name
        inventoryLevels(first: 100, after: $cursor) {
            pageInfo { hasNextPage endCursor }
            nodes {
                quantities(names: ["available", "on_hand"]) {
                    name
                    quantity
                }
                item {
                    id
                    sku
                    tracked
                    variant { id displayName }
                }
            }
        }
    }
}
"""
