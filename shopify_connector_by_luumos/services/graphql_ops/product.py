# -*- coding: utf-8 -*-
"""Product entity GraphQL operations.

Fetch-by-GID used by luumos.shopify.product.queue.line._luumos_shopify_hydrate_query().
Captures inventoryItem.id per variant — the GID stock sync needs.
Validated against the Shopify Admin GraphQL schema (2026-04).
"""

# Full product hydrate: header + up to 100 variants, each with its
# inventoryItem GID. Bind $id to the product GID (gid://shopify/Product/<n>).
# Validated against the Admin schema (2026-04):
# variants.nodes.inventoryItem.id is the GID stock sync needs;
# media(first:1) per variant replaces the deprecated ProductVariant.image.
PRODUCT_HYDRATE = """
query luumosShopifyProductById($id: ID!) {
    product(id: $id) {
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
        featuredMedia {
            id
            ... on MediaImage {
                image { url altText }
            }
        }
        media(first: 50) {
            nodes {
                id
                mediaContentType
                ... on MediaImage {
                    image { url altText width height }
                }
            }
        }
        variants(first: 100) {
            nodes {
                id
                legacyResourceId
                title
                sku
                barcode
                price
                compareAtPrice
                position
                selectedOptions { name value }
                inventoryItem { id sku }
                media(first: 1) {
                    nodes {
                        id
                        ... on MediaImage {
                            image { url altText }
                        }
                    }
                }
            }
        }
    }
}
"""

# ---------------------------------------------------------------------------
#  EXPORT (Odoo → Shopify) — Tier 2 outbound catalog                          #
# ---------------------------------------------------------------------------
# Odoo is authoritative for the exported fields. `productSet` upserts the
# product header + productOptions + variants + media in ONE idempotent call
# (Admin API 2024-04+). CREATE = omit `input.id`; UPDATE = pass the stored
# Product GID. `synchronous: true` returns the reconciled product (with its new
# variant + media GIDs) inline so we can mirror them into luumos.shopify.external.id the
# same way the product import does.
#
# Validated against the live Admin GraphQL schema (2026-04) via shopify-dev-mcp
# `validate_graphql_codeblocks`. Required scope: write_products (the mutation
# additionally surfaces read_products/read_inventory/read_files as read deps).
#
# Field placement confirmed against the schema (do NOT "fix" these):
#   * SKU + inventory tracking live on ProductVariantSetInput.inventoryItem
#     ({ sku, tracked }) — NOT directly on the variant.
#   * optionValues use { optionName, name } and must line up with productOptions.
#   * product images/media go through ProductSetInput.files (FileSetInput);
#     `originalSource` accepts a Shopify-hosted `resourceUrl` produced by the
#     staged-upload flow (STAGED_UPLOADS_CREATE below) — the image BYTES are
#     pushed to Shopify first, so a private/offline Odoo instance no longer has
#     to be internet-reachable for image export to work.

# Staged image upload (step 1 of 2). We create a staged upload target for each
# image, then HTTP POST the raw bytes to the returned signed `url` (see the
# handler), and finally hand Shopify the returned `resourceUrl` as
# FileSetInput.originalSource on productSet. `resource: IMAGE` + POST returns a
# GCS/S3 signed-POST target whose `parameters` must be sent as form fields
# (with the file part LAST). Requires scope: write_files (in addition to
# write_products). Validated against the live Admin GraphQL schema (2026-04) via
# shopify-dev-mcp `validate_graphql_codeblocks`.
STAGED_UPLOADS_CREATE = """
mutation luumosShopifyStagedUploadsCreate($input: [StagedUploadInput!]!) {
    stagedUploadsCreate(input: $input) {
        stagedTargets {
            url
            resourceUrl
            parameters { name value }
        }
        userErrors { field message }
    }
}
"""

PRODUCT_SET = """
mutation luumosShopifyProductSet($input: ProductSetInput!, $synchronous: Boolean!) {
    productSet(input: $input, synchronous: $synchronous) {
        product {
            id
            handle
            onlineStoreUrl
            status
            publishedAt
            variants(first: 100) {
                nodes {
                    id
                    sku
                    barcode
                    selectedOptions { name value }
                    inventoryItem { id sku }
                    media(first: 1) { nodes { id } }
                }
            }
            media(first: 50) { nodes { id mediaContentType } }
        }
        userErrors { field message code }
    }
}
"""

# Best-effort publication to the Online Store channel after an export. Products
# are only visible in a channel when published there AND their status is ACTIVE.
# Publishing an already-published product is a server-side no-op (empty
# userErrors), so this stays idempotent. Requires scope: write_publications.
PRODUCT_PUBLISH = """
mutation luumosShopifyPublishablePublish($id: ID!, $input: [PublicationInput!]!) {
    publishablePublish(id: $id, input: $input) {
        publishable {
            resourcePublicationsCount { count }
        }
        userErrors { field message }
    }
}
"""

# Storefront link after a first publish: productSet answers before the publish,
# so its own onlineStoreUrl is still null at that point.
PRODUCT_ONLINE_STORE_URL = """
query luumosShopifyProductOnlineStoreUrl($id: ID!) {
    product(id: $id) { onlineStoreUrl }
}
"""

# Resolve the Online Store publication GID (needed by PRODUCT_PUBLISH). We match
# on `name` / `catalog.title` == 'Online Store'. `Publication.name` is flagged
# deprecated in favour of `catalog.title`, so we read both and accept either —
# it still resolves on 2026-04 and this keeps us forward-compatible. Requires
# scope: read_publications.
PUBLICATIONS_QUERY = """
query luumosShopifyPublications {
    publications(first: 25) {
        nodes { id name catalog { title } }
    }
}
"""
