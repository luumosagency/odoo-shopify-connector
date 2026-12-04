# -*- coding: utf-8 -*-
"""Refund entity GraphQL operations.

Fetch-by-GID used by ``luumos.shopify.refund.queue.line._luumos_shopify_hydrate_query()``.

A Shopify ``Refund`` is the financial record of money returned to a customer for
an order. The inbound handler turns it into an Odoo credit note
(``account.move`` reversal of the order's posted invoice), keeping only the
refunded lines, and dedups on the refund GID via ``luumos.shopify.external.id`` ('refund').

Validated against the Shopify Admin GraphQL schema (2026-04) via shopify-dev-mcp
(``validate_graphql_codeblocks`` → SUCCESS). Required scopes:
``read_orders, read_products, read_locations, read_inventory`` — all already
granted (see data/ir_config_parameter_data.xml, same set the order hydrate uses).

Money is read shop-side (``shopMoney``) to match the order handler; a
``Refund`` can have MULTIPLE transactions (multi-gateway split refund) — the
handler sums ``transactions.amountSet`` to reconcile the credit-note total.
"""

# Full refund hydrate: header (note / createdAt / totalRefundedSet) + the order
# it belongs to + the refund transactions (one per gateway — multi-payment split)
# + refund line items (each with restockType + restock location + the original
# LineItem GID/SKU/variant used to match the Odoo invoice line) + refunded
# shipping lines. Bind $id to the refund GID (gid://shopify/Refund/<n>).
REFUND_HYDRATE = """
query refundHydrate($id: ID!) {
  refund(id: $id) {
    id
    legacyResourceId
    note
    createdAt
    order {
      id
      legacyResourceId
      name
    }
    totalRefundedSet { shopMoney { amount currencyCode } }
    transactions(first: 20) {
      nodes {
        id
        gateway
        kind
        status
        authorizationCode
        parentTransaction { id }
        receiptJson
        amountSet { shopMoney { amount currencyCode } }
      }
    }
    refundLineItems(first: 100) {
      nodes {
        quantity
        restockType
        restocked
        location { id name }
        priceSet { shopMoney { amount currencyCode } }
        subtotalSet { shopMoney { amount currencyCode } }
        totalTaxSet { shopMoney { amount currencyCode } }
        lineItem {
          id
          name
          sku
          variant { id sku barcode }
        }
      }
    }
    refundShippingLines(first: 20) {
      nodes {
        subtotalAmountSet { shopMoney { amount currencyCode } }
        shippingLine { id title }
      }
    }
  }
}
"""
