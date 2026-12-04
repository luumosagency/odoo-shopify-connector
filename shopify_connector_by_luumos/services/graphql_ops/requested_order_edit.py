# -*- coding: utf-8 -*-
"""Requested order edit GraphQL operations.

A customer asks to remove unfulfilled items from an order, or all of them
(a cancellation), in their customer account. Shopify keeps that as a
``RequestedOrderEdit`` with status REQUESTED; nothing changes on the order.
Odoo decides: it removes the items or cancels the order through the usual
Remove Items / Cancel in Shopify flows, then marks the request resolved.
``requestedOrderEditResolve`` only marks it done, it does not edit the order.

Needs Admin API 2026-10 or later (``REQUESTED_ORDER_EDIT_MIN_VERSION``).
Validated against the Shopify Admin GraphQL schema (2026-10) via the Shopify
dev MCP ``validate`` tool.
"""

REQUESTED_ORDER_EDIT_MIN_VERSION = '2026-10'

ORDERS_WITH_EDIT_REQUESTS = """
query luumosShopifyOrdersWithEditRequests($first: Int!, $after: String) {
  orders(first: $first, after: $after, query: "requested_order_edit_status:requested") {
    pageInfo { hasNextPage endCursor }
    nodes {
      id
      name
      requestedOrderEdits(first: 10) {
        nodes {
          id
          status
          requestedAt
          lineItems {
            removals(first: 100) {
              nodes {
                quantity
                lineItem { id }
              }
            }
          }
        }
      }
    }
  }
}
"""

REQUESTED_ORDER_EDIT_RESOLVE = """
mutation luumosShopifyRequestedOrderEditResolve($id: ID!) {
  requestedOrderEditResolve(input: {id: $id}) {
    requestedOrderEdit { id status }
    userErrors { field message }
  }
}
"""
