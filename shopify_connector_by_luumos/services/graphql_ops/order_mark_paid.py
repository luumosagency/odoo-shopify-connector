# -*- coding: utf-8 -*-
"""Order mark-as-paid GraphQL operations (OUTBOUND: Odoo → Shopify).

A pay-later order (created in Shopify with payment terms, e.g. "Due on
receipt") is paid by bank transfer and reconciled in Odoo. ``orderMarkAsPaid``
then settles the outstanding balance on Shopify with a manual transaction, so
the order no longer reads "Payment pending" there.

Validated against the Shopify Admin GraphQL schema (2026-07) via
``validate_graphql_codeblocks``.
"""

ORDER_PAYMENT_STATE = """
query luumosShopifyOrderPaymentState($id: ID!) {
    order(id: $id) {
        id
        name
        cancelledAt
        displayFinancialStatus
        totalOutstandingSet { shopMoney { amount currencyCode } presentmentMoney { amount currencyCode } }
    }
}
"""

ORDER_MARK_AS_PAID = """
mutation luumosShopifyOrderMarkAsPaid($input: OrderMarkAsPaidInput!) {
    orderMarkAsPaid(input: $input) {
        order {
            id
            displayFinancialStatus
            transactions(first: 20) {
                id
                kind
                status
                gateway
                createdAt
                processedAt
                amountSet { shopMoney { amount currencyCode } presentmentMoney { amount currencyCode } }
            }
        }
        userErrors { field message }
    }
}
"""
