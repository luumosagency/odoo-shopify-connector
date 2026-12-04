# -*- coding: utf-8 -*-
"""Order-replacement GraphQL operations (OUTBOUND: Odoo → Shopify).

A free replacement is a Shopify *order edit*: begin an edit session on the order,
add the replacement variant(s) (``allowDuplicates`` — the customer usually
re-receives a variant they already bought), zero each added line with a 100%
line-item discount (the customer pays nothing), then commit. After the commit we
re-read the order's line items to learn the REAL committed ``LineItem`` GIDs (the
``CalculatedLineItem`` ids do not survive the commit) and write them back onto the
zero-price Odoo sale lines so downstream fulfilment can track the delivery.

Required app scope: ``write_order_edits``.

Validated against the Shopify Admin GraphQL schema (pinned
``SHOPIFY_DEFAULT_API_VERSION``) via ``validate_graphql_codeblocks``.
"""

# 1) Open an edit session on the order → a CalculatedOrder we mutate.
ORDER_EDIT_BEGIN = """
mutation luumosShopifyOrderEditBegin($id: ID!) {
    orderEditBegin(id: $id) {
        calculatedOrder { id }
        userErrors { field message }
    }
}
"""

# 2) Add the replacement variant. ``allowDuplicates: true`` lets Shopify add a
#    variant already present on the order (the common replacement case).
ORDER_EDIT_ADD_VARIANT = """
mutation luumosShopifyOrderEditAddVariant($id: ID!, $variantId: ID!, $quantity: Int!) {
    orderEditAddVariant(id: $id, variantId: $variantId, quantity: $quantity, allowDuplicates: true) {
        calculatedLineItem { id }
        calculatedOrder { id }
        userErrors { field message }
    }
}
"""

# 3) Zero the just-added line with a 100% discount so the customer pays nothing.
ORDER_EDIT_ADD_DISCOUNT = """
mutation luumosShopifyOrderEditAddDiscount($id: ID!, $lineItemId: ID!, $discount: OrderEditAppliedDiscountInput!) {
    orderEditAddLineItemDiscount(id: $id, lineItemId: $lineItemId, discount: $discount) {
        calculatedLineItem { id }
        userErrors { field message }
    }
}
"""

# 4) Commit the edit. ``notifyCustomer: false`` — a replacement is not a new sale.
ORDER_EDIT_COMMIT = """
mutation luumosShopifyOrderEditCommit($id: ID!, $notifyCustomer: Boolean, $staffNote: String) {
    orderEditCommit(id: $id, notifyCustomer: $notifyCustomer, staffNote: $staffNote) {
        order { id }
        userErrors { field message }
    }
}
"""

# Post-commit re-read: the authoritative way to learn the real ``LineItem`` GIDs
# the commit produced (the ``CalculatedLineItem`` ids never survive commit). The
# write-back matches new nodes to the added variants by ProductVariant GID.
ORDER_LINE_ITEMS = """
query luumosShopifyReplacementOrderLineItems($id: ID!) {
    order(id: $id) {
        id
        lineItems(first: 250) {
            nodes {
                id
                quantity
                sku
                variant { id }
            }
        }
    }
}
"""
