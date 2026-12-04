# -*- coding: utf-8 -*-
"""Metafield GraphQL operations.

Generic push/pull driven by ``luumos.shopify.metafield.mapping`` rows. One mutation
covers every owner resource (product / variant / customer / order) because
``metafieldsSet`` keys off the ``ownerId`` GID; one read query covers the pull
side via the ``HasMetafields`` interface on ``node(id:)``.

Validated against the Shopify Admin GraphQL schema (2026-04) via
``validate_graphql_codeblocks``.
"""

# PUSH (Odoo → Shopify). Set one or more metafield values in a single atomic
# call (max 25 per Shopify). Each entry in $metafields is a MetafieldsSetInput:
# {ownerId, namespace, key, type, value}. `type` is required when no metafield
# definition exists yet for that namespace/key/owner, so we always send it.
METAFIELDS_SET = """
mutation luumosShopifyMetafieldsSet($metafields: [MetafieldsSetInput!]!) {
    metafieldsSet(metafields: $metafields) {
        metafields {
            id
            namespace
            key
            value
            type
            ownerType
        }
        userErrors {
            field
            message
            code
        }
    }
}
"""

# PULL (Shopify → Odoo). Read one metafield value by namespace/key off any
# owner resource. `node(id:)` returns the owner; the HasMetafields interface
# exposes `metafield(namespace, key)`. Bind $id to the owner GID.
METAFIELD_READ = """
query luumosShopifyMetafieldRead($id: ID!, $namespace: String!, $key: String!) {
    node(id: $id) {
        id
        ... on HasMetafields {
            metafield(namespace: $namespace, key: $key) {
                id
                namespace
                key
                value
                type
            }
        }
    }
}
"""
