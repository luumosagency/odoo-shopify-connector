# -*- coding: utf-8 -*-
"""Bulk Operations GraphQL — asynchronous server-side exports.

Cursor pagination (see luumos.shopify.instance._SHOPIFY_PRODUCTS_QUERY) is fine for a
few hundred rows but scales poorly for a full-catalog backfill: N sequential
round-trips, each burning rate-limit points and holding a worker. The Bulk
Operations API instead runs ONE query server-side, writes the whole result set
to a JSONL file, and hands back a download URL — one submit + poll + stream,
independent of dataset size.

Flow (see services/bulk_operations.py for the driver):
    1. bulkOperationRunQuery(query: <inner query>) -> starts an async export.
    2. poll currentBulkOperation(type: QUERY) until status == COMPLETED.
    3. GET the returned `url` — a JSONL file, one JSON object per line, with
       parent/child rows linked by the synthetic `__parentId` field.

Validated against the live Admin GraphQL schema (2026-01) via shopify-dev-mcp
`validate_graphql_codeblocks`:
  * bulkOperationRunQuery / currentBulkOperation      — SUCCESS.
  * PRODUCT_BULK_QUERY (the inner export query)        — SUCCESS.
    Required scopes: read_products, read_inventory (already in the module's
    default OAuth scope set — see luumos.shopify.instance.action_luumos_shopify_open_install).

NOTE on currentBulkOperation: 2026-01 flags it deprecated in favour of
`bulkOperations(query: "status:...")` / `bulkOperation(id:)`, but it still
resolves and is the single-shop "what's my current op?" primitive this driver
needs. If a future version drops it, swap CURRENT_BULK_OPERATION for a
bulkOperation(id:) fetch keyed on the submitted op GID.
"""

# Start an async export. Bind $query to the inner export query (a plain,
# un-paginated GraphQL query string — bulk connections must NOT carry
# first/after). Returns the new BulkOperation with its GID + initial status
# (CREATED). Shopify runs one QUERY bulk op per shop at a time; submitting a
# second while one is RUNNING fails with a userError — the driver pre-checks
# currentBulkOperation to surface that as a clean guard instead.
BULK_OPERATION_RUN_QUERY = """
mutation luumosShopifyBulkOperationRunQuery($query: String!) {
    bulkOperationRunQuery(query: $query) {
        bulkOperation {
            id
            status
        }
        userErrors {
            field
            message
        }
    }
}
"""

# Poll the shop's current QUERY bulk operation. `status` drives the driver's
# state machine (CREATED/RUNNING -> keep polling; COMPLETED -> download `url`;
# FAILED/CANCELED/EXPIRED -> raise with `errorCode`). `url` is the JSONL
# download link (null until COMPLETED, and also null when COMPLETED with zero
# results). `objectCount` is the running total (root + nested); `rootObjectCount`
# counts only root objects. `partialDataUrl` holds whatever was exported before
# a failure. url/partialDataUrl expire 7 days after completion.
CURRENT_BULK_OPERATION = """
query luumosShopifyCurrentBulkOperation {
    currentBulkOperation(type: QUERY) {
        id
        status
        errorCode
        createdAt
        completedAt
        objectCount
        rootObjectCount
        fileSize
        url
        partialDataUrl
    }
}
"""

# Sample/product export query fed to bulkOperationRunQuery as $query. It mirrors
# the field set the product import handler (luumos.shopify.product.queue.line._process_inbound
# + _luumos_shopify_template_vals / _luumos_shopify_sync_variants) reads, so a bulk-backfilled row
# needs no per-record re-fetch. In JSONL each Product node is emitted first,
# immediately followed by its ProductVariant nodes (each carrying
# `__parentId` = the product GID). `inventoryItem` and `selectedOptions` are
# plain (non-connection) fields, so they stay inline on the variant row rather
# than being split onto their own lines.
#
# Deliberately no media/image connections: those would push nesting past the
# 2-level bulk limit and need their own pagination. Product import treats images
# as best-effort and tolerates their absence, so the backfill skips them.
#
# Validated (2026-01): SUCCESS. Required scopes: read_products, read_inventory.
PRODUCT_BULK_QUERY = """
{
    products {
        edges {
            node {
                id
                legacyResourceId
                title
                handle
                onlineStoreUrl
                descriptionHtml
                status
                productType
                vendor
                tags
                publishedAt
                updatedAt
                options {
                    id
                    name
                    position
                    values
                }
                variants {
                    edges {
                        node {
                            id
                            legacyResourceId
                            title
                            sku
                            barcode
                            price
                            compareAtPrice
                            position
                            selectedOptions {
                                name
                                value
                            }
                            inventoryItem {
                                id
                                sku
                            }
                        }
                    }
                }
            }
        }
    }
}
"""

# Customer export query fed to bulkOperationRunQuery as $query. It mirrors the
# field set the customer import handler (luumos.shopify.customer.queue.line._process_inbound
# + _luumos_shopify_address_vals / _luumos_shopify_upsert_child_address) reads, so a bulk-backfilled
# row needs no per-record re-fetch. Customer.defaultAddress is a single object and
# Customer.addresses is a plain LIST (not a connection) — both stay INLINE on the
# customer row rather than splitting onto their own JSONL lines, so a customer row
# carries no `__children` (unlike products, whose variants split). Only ONE
# top-level connection (customers), well within the bulk 2-level nesting limit.
#
# Validated (2026-04): VALID. INFORM only — Customer.email / Customer.phone /
# Customer.addresses are deprecated-but-resolving (same fields CUSTOMER_HYDRATE
# uses; kept for consistency). Required scope: read_customers.
CUSTOMER_BULK_QUERY = """
{
    customers {
        edges {
            node {
                id
                legacyResourceId
                firstName
                lastName
                email
                phone
                tags
                note
                defaultAddress {
                    id firstName lastName company
                    address1 address2 city
                    province provinceCode
                    country countryCodeV2 zip phone
                }
                addresses {
                    id firstName lastName company
                    address1 address2 city
                    province provinceCode
                    country countryCodeV2 zip phone
                }
            }
        }
    }
}
"""

# Terminal BulkOperationStatus values (poll loop stops on these).
BULK_STATUS_COMPLETED = 'COMPLETED'
BULK_STATUS_FAILED = 'FAILED'
BULK_STATUS_CANCELED = 'CANCELED'
BULK_STATUS_CANCELING = 'CANCELING'
BULK_STATUS_EXPIRED = 'EXPIRED'
# In-flight statuses (keep polling).
BULK_STATUS_CREATED = 'CREATED'
BULK_STATUS_RUNNING = 'RUNNING'

# Statuses that mean "a bulk op already owns the shop" for the one-at-a-time guard.
BULK_STATUS_IN_FLIGHT = (BULK_STATUS_CREATED, BULK_STATUS_RUNNING, BULK_STATUS_CANCELING)

# ---------------------------------------------------------------------------
# Paged backfill. The bulk export above runs the WHOLE shop in one
# job, and the buttons drove it inside a web request: poll the job, download
# the file, enqueue every row, commit once at the end. On a large shop that
# request outlives the worker and rolls back — no queue, no log. The buttons
# now walk the shop with ordinary cursor pagination instead, at most the
# instance's "Records per Backfill Run" per click, and keep the cursor on the
# instance so the next click continues.

# Same node shape as CUSTOMER_BULK_QUERY, so the enqueued body is identical and
# the customer handler still imports without a re-fetch. `addresses` is a plain
# list, not a connection, so a page of 100 stays far below the cost limit.
CUSTOMER_BACKFILL_PAGE_QUERY = """
query luumosShopifyCustomerBackfillPage($first: Int!, $after: String) {
    customers(first: $first, after: $after, sortKey: ID) {
        edges {
            node {
                id
                legacyResourceId
                firstName
                lastName
                email
                phone
                tags
                note
                defaultAddress {
                    id firstName lastName company
                    address1 address2 city
                    province provinceCode
                    country countryCodeV2 zip phone
                }
                addresses {
                    id firstName lastName company
                    address1 address2 city
                    province provinceCode
                    country countryCodeV2 zip phone
                }
            }
        }
        pageInfo { hasNextPage endCursor }
    }
}
"""

# Product lines re-fetch the full product by GID anyway
# (`luumos.shopify.product.queue.line._luumos_shopify_force_full_fetch`), so the page only needs
# the ids.
PRODUCT_BACKFILL_PAGE_QUERY = """
query luumosShopifyProductBackfillPage($first: Int!, $after: String) {
    products(first: $first, after: $after, sortKey: ID) {
        edges { node { id } }
        pageInfo { hasNextPage endCursor }
    }
}
"""
