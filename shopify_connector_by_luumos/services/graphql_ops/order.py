# -*- coding: utf-8 -*-
"""Order entity GraphQL operations.

Fetch-by-GID used by luumos.shopify.order.queue.line._luumos_shopify_hydrate_query().

It is a full order-CREATE hydrate: header totals + per-line-item
variant GID / quantity / unit price / tax lines / discount allocations / duties,
plus shipping lines, order-level discount applications, billing + shipping address,
customer GID and the payment transactions (gateway routing). It also captures the
order risk assessment (`risk { recommendation assessments { riskLevel facts } }`)
used to gate the auto-payment workflow — the 2024-04+ `OrderRiskSummary` that
replaced the deprecated `Order.risks` list. Validated against the Shopify Admin
GraphQL schema (2026-04) via shopify-dev-mcp — required scopes
`read_orders, read_customers, read_products` (the risk block needs only
`read_orders`; all already granted; see data/ir_config_parameter_data.xml).
`Customer.email` is deprecated-but-resolving and kept for consistency with the customer
handler's `customer { email }` shape.
"""

# Full order hydrate: header + tax lines + up to 100 line items (each with its
# own tax lines, discount allocations, duties and variant GID) + shipping lines +
# order-level discount applications + billing/shipping address + transactions
# (gateway routing + per-transaction payment detail: id, authorizationCode,
# parentTransaction and receiptJson for the gateway charge reference — consumed by
# luumos.shopify.order.queue.line._luumos_shopify_apply_payment_details to stamp the account.payment).
#
# It also captures the order's `fulfillments` (each with its GID, status and the
# per-line `fulfillmentLineItems` — quantity + underlying order `lineItem { id }`)
# so an order imported ALREADY FULFILLED / PARTIALLY_FULFILLED on Shopify can drive
# its Odoo delivery to `done` for exactly the fulfilled quantities (leaving a
# backorder for the rest) instead of stranding the picking in draft — see
# luumos.shopify.order.queue.line._luumos_shopify_mirror_fulfillment. `Order.fulfillments(first:)`
# returns a plain LIST (not a connection), so it is read directly, not via `nodes`.
#
# `fulfillmentOrders` (a real connection, hence `nodes`) is the OPEN work Shopify
# still expects: it is what fulfillmentOrderSplit / fulfillmentOrderMove operate
# on, so the delivery must carry its FO GID from import — before anything is
# fulfilled — or splitting a delivery and moving it to another operation type
# mirror nothing. `assignedLocation` lets a multi-location order match each FO to
# the right picking. See luumos.shopify.order.queue.line._luumos_shopify_stamp_fulfillment_orders.
# `lineItems` says WHICH order lines each FO covers, which is what lets the
# import route those lines through the matching Odoo warehouse, so Shopify's
# split across locations becomes one delivery per location.
# Extra required scopes (validator): read_assigned_fulfillment_orders,
# read_merchant_managed_fulfillment_orders, read_third_party_fulfillment_orders
# (all already granted; see data/ir_config_parameter_data.xml).
# `refunds` is read so a RE-SYNC can backfill a refund whose `refunds/create`
# webhook never arrived — a dev build whose URL rotated, a shop connected after
# the refund, or any outage. It is a plain list, not a connection, and
# only the GID is needed: `_luumos_shopify_backfill_refunds` enqueues the refund queue,
# which hydrates each one properly. `createdAt` + `totalRefundedSet` are carried
# for the log line only. Scope read_orders, already granted.
# Bind $id to the order GID (gid://shopify/Order/<n>).
ORDER_HYDRATE = """
query orderHydrate($id: ID!) {
  order(id: $id) {
    id
    legacyResourceId
    name
    email
    phone
    createdAt
    updatedAt
    cancelledAt
    displayFinancialStatus
    displayFulfillmentStatus
    tags
    note
    taxesIncluded
    customerLocale
    risk {
      recommendation
      assessments {
        riskLevel
        facts { description }
      }
    }
    currentTotalPriceSet { shopMoney { amount currencyCode } presentmentMoney { amount currencyCode } }
    totalPriceSet { shopMoney { amount currencyCode } presentmentMoney { amount currencyCode } }
    currentTotalTaxSet { shopMoney { amount currencyCode } presentmentMoney { amount currencyCode } }
    totalShippingPriceSet { shopMoney { amount currencyCode } presentmentMoney { amount currencyCode } }
    totalDiscountsSet { shopMoney { amount currencyCode } presentmentMoney { amount currencyCode } }
    totalTipReceivedSet { shopMoney { amount currencyCode } presentmentMoney { amount currencyCode } }
    customer { id legacyResourceId email tags }
    fulfillmentOrders(first: 20) {
      nodes {
        id
        status
        requestStatus
        createdAt
        fulfillAt
        fulfillBy
        deliveryMethod { methodType }
        assignedLocation { name location { id name } }
        lineItems(first: 50) {
          nodes {
            id
            remainingQuantity
            lineItem { id }
          }
        }
      }
    }
    fulfillments(first: 50) {
      id
      name
      status
      displayStatus
      createdAt
      deliveredAt
      estimatedDeliveryAt
      location { id name }
      trackingInfo { company number url }
      fulfillmentLineItems(first: 100) {
        nodes {
          id
          quantity
          lineItem { id }
        }
      }
    }
    billingAddress {
      firstName lastName company
      address1 address2 city zip
      province provinceCode
      country countryCodeV2
      phone
    }
    shippingAddress {
      firstName lastName company
      address1 address2 city zip
      province provinceCode
      country countryCodeV2
      phone
    }
    taxLines {
      title
      rate
      priceSet { shopMoney { amount currencyCode } presentmentMoney { amount currencyCode } }
    }
    shippingLines(first: 10) {
      nodes {
        title
        originalPriceSet { shopMoney { amount currencyCode } presentmentMoney { amount currencyCode } }
        discountedPriceSet { shopMoney { amount currencyCode } presentmentMoney { amount currencyCode } }
        taxLines { title rate priceSet { shopMoney { amount currencyCode } presentmentMoney { amount currencyCode } } }
      }
    }
    discountApplications(first: 20) {
      nodes {
        allocationMethod
        targetSelection
        targetType
        value {
          __typename
          ... on MoneyV2 { amount currencyCode }
          ... on PricingPercentageValue { percentage }
        }
      }
    }
    transactions(first: 20) {
      id
      gateway
      kind
      status
      createdAt
      processedAt
      paymentId
      authorizationCode
      parentTransaction { id }
      receiptJson
      amountSet {
        shopMoney { amount currencyCode }
        presentmentMoney { amount currencyCode }
      }
    }
    refunds(first: 50) {
      id
      createdAt
      totalRefundedSet { shopMoney { amount currencyCode } presentmentMoney { amount currencyCode } }
    }
    returns(first: 20) {
      nodes {
        id
        name
        status
        totalQuantity
      }
    }
    lineItems(first: 100) {
      nodes {
        id
        name
        quantity
        currentQuantity
        sku
        isGiftCard
        variant { id legacyResourceId sku barcode }
        product { id legacyResourceId }
        originalUnitPriceSet { shopMoney { amount currencyCode } presentmentMoney { amount currencyCode } }
        discountedUnitPriceSet { shopMoney { amount currencyCode } presentmentMoney { amount currencyCode } }
        totalDiscountSet { shopMoney { amount currencyCode } presentmentMoney { amount currencyCode } }
        duties {
          price { shopMoney { amount currencyCode } presentmentMoney { amount currencyCode } }
        }
        taxLines {
          title
          rate
          priceSet { shopMoney { amount currencyCode } presentmentMoney { amount currencyCode } }
        }
        discountAllocations {
          allocatedAmountSet { shopMoney { amount currencyCode } presentmentMoney { amount currencyCode } }
        }
      }
    }
  }
}
"""

# The emails Shopify itself sent the customer about each order.
# ``action:mail_sent`` keeps exactly those: order confirmation, shipping
# confirmation, refund, cancellation, order edit. The rest of the timeline is
# Shopify's own bookkeeping, which Odoo already holds as real records. Batched
# through ``nodes`` so one call covers several orders; an id Shopify no longer
# knows answers null.
ORDER_MAIL_EVENTS = """
query orderMailEvents($ids: [ID!]!) {
  nodes(ids: $ids) {
    ... on Order {
      id
      events(first: 25, query: "action:mail_sent", sortKey: CREATED_AT) {
        nodes { id createdAt action message }
      }
    }
  }
}
"""
