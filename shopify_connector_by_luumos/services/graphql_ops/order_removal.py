# -*- coding: utf-8 -*-
"""Order-removal GraphQL operations (OUTBOUND: Odoo → Shopify).

The removal queue posts a Shopify ``Refund`` for the line items a customer had
removed from an order — the Shopify-side counterpart of the Odoo credit note the
order-removal wizard books.

Validated against the Shopify Admin GraphQL schema (pinned
``SHOPIFY_DEFAULT_API_VERSION``) via ``validate_graphql_codeblocks``.
"""

# Ask Shopify which payment transaction a refund of these line items should be
# booked against. ``suggestedRefund`` returns the gateway + ``parentTransaction``
# (the original SALE / CAPTURE) per suggested transaction, plus the maximum
# refundable amount — the money leg we must pass in ``RefundInput.transactions``.
# WITHOUT that leg ``refundCreate`` only removes the items and refunds 0.00. The plain ``transactions`` list is read as a
# fallback when Shopify suggests nothing (e.g. an already fully refunded order).
ORDER_SUGGESTED_REFUND = """
query luumosShopifyOrderSuggestedRefund($id: ID!, $refundLineItems: [RefundLineItemInput!]) {
    order(id: $id) {
        id
        suggestedRefund(refundLineItems: $refundLineItems, suggestFullRefund: false) {
            amountSet { shopMoney { amount currencyCode } presentmentMoney { amount currencyCode } }
            maximumRefundableSet { shopMoney { amount currencyCode } presentmentMoney { amount currencyCode } }
            suggestedTransactions {
                gateway
                kind
                amountSet { shopMoney { amount currencyCode } presentmentMoney { amount currencyCode } }
                parentTransaction { id }
            }
        }
        transactions(first: 50) {
            id
            kind
            status
            gateway
            parentTransaction { id }
            amountSet { shopMoney { amount currencyCode } presentmentMoney { amount currencyCode } }
        }
    }
}
"""

# Post a refund on an order. ``$input`` is a ``RefundInput`` carrying the order
# GID, the refunded line items (``lineItemId`` + ``quantity`` + ``restockType``),
# a note AND the ``transactions`` money leg (``parentId`` = the original payment
# transaction, ``amount``, ``gateway``, ``kind: REFUND``) — that leg is what makes
# Shopify actually move money; without it the refund is a 0.00 item removal. The
# CURRENCY goes on the RefundInput and nowhere else: ``OrderTransactionInput``
# defines no ``currency`` field and Shopify rejects the whole mutation if one is
# sent inside the transaction. We
# read back the refund GID + total so the caller can stamp the Odoo credit note in
# ``luumos.shopify.external.id`` (the inbound double-CN guard) and report the amount.
#
# ``@idempotent(key:)`` is REQUIRED on refundCreate on the store's effective API
# (same class as inventorySetQuantities): without it Shopify rejects the
# call with "The @idempotent directive is required for this mutation but was not
# provided." The caller passes a STABLE key derived from the work unit so a retry
# of the same queue line is deduplicated server-side (never a double refund).
REFUND_CREATE = """
mutation luumosShopifyRefundCreate($input: RefundInput!, $idempotencyKey: String!) {
    refundCreate(input: $input) @idempotent(key: $idempotencyKey) {
        refund {
            id
            totalRefundedSet { shopMoney { amount currencyCode } }
        }
        userErrors { field message }
    }
}
"""
