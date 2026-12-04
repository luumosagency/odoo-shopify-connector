# -*- coding: utf-8 -*-
"""Order-cancel GraphQL operations (OUTBOUND: Odoo → Shopify).

The order-cancel queue cancels a Shopify order that an operator cancelled in
Odoo via the "Cancel in Shopify" wizard: ``orderCancel`` with a refund to the
original payment method(s) and a restock, then a re-read of the order to learn
which ``Refund`` Shopify booked so the Odoo credit note can be stamped with its
GID (double credit-note guard) and its refund payment registered.

``orderCancel`` is ASYNCHRONOUS on Shopify's side: it returns a ``Job`` and the
order only carries ``cancelledAt`` / the refund once that job has run. The queue
polls the job briefly and re-reads the order.

Validated against the Shopify Admin GraphQL schema (2026-07) via
``validate_graphql_codeblocks``. The older ``refund: Boolean!`` argument is
deprecated in favour of ``refundMethod``; this uses ``refundMethod``.
"""

ORDER_CANCEL = """
mutation luumosShopifyOrderCancel(
    $orderId: ID!, $reason: OrderCancelReason!, $refundMethod: OrderCancelRefundMethodInput,
    $restock: Boolean!, $notifyCustomer: Boolean, $staffNote: String
) {
    orderCancel(
        orderId: $orderId, reason: $reason, refundMethod: $refundMethod,
        restock: $restock, notifyCustomer: $notifyCustomer, staffNote: $staffNote
    ) {
        job { id done }
        orderCancelUserErrors { field message code }
    }
}
"""

JOB_STATUS = """
query luumosShopifyJobStatus($id: ID!) {
    job(id: $id) { id done }
}
"""

# The order as Shopify sees it after the cancel job: cancellation stamp, financial
# status, every refund with its money-out transactions (gateway → Odoo journal
# mapping) and the order's own transactions (fallback gateway lookup).
ORDER_CANCEL_STATE = """
query luumosShopifyOrderCancelState($id: ID!) {
    order(id: $id) {
        id
        name
        cancelledAt
        cancelReason
        displayFinancialStatus
        totalRefundedSet { shopMoney { amount currencyCode } presentmentMoney { amount currencyCode } }
        refunds(first: 20) {
            id
            createdAt
            totalRefundedSet { shopMoney { amount currencyCode } presentmentMoney { amount currencyCode } }
            transactions(first: 20) {
                nodes {
                    id
                    kind
                    status
                    gateway
                    amountSet { shopMoney { amount currencyCode } presentmentMoney { amount currencyCode } }
                }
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

# Shopify refuses orderCancel while the order has outstanding fulfillments
# ("Cannot cancel an order that has outstanding fulfillments"). Apps like
# Insureful mark the Versandversicherung line fulfilled at checkout, so an order
# with no goods shipped still has one. The queue reads the fulfillments,
# cancels those that only hold non-shipping lines, then cancels the order.
ORDER_FULFILLMENTS = """
query luumosShopifyOrderFulfillments($id: ID!) {
    order(id: $id) {
        id
        fulfillments(first: 50) {
            id
            status
            fulfillmentLineItems(first: 50) {
                nodes {
                    quantity
                    lineItem { id name requiresShipping }
                }
            }
        }
    }
}
"""

FULFILLMENT_CANCEL = """
mutation luumosShopifyFulfillmentCancel($id: ID!) {
    fulfillmentCancel(id: $id) {
        fulfillment { id status }
        userErrors { field message }
    }
}
"""

# Shopify's OrderCancelReason enum, in the order the wizard offers them.
LUUMOS_SHOPIFY_CANCEL_REASONS = [
    ('CUSTOMER', 'Customer changed or cancelled the order'),
    ('INVENTORY', 'Items unavailable'),
    ('DECLINED', 'Payment declined'),
    ('FRAUD', 'Fraudulent order'),
    ('STAFF', 'Staff error'),
    ('OTHER', 'Other'),
]
