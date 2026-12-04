# -*- coding: utf-8 -*-
"""Return-sync GraphQL operations (OUTBOUND: Odoo → Shopify).

The inbound side of returns lives in ``returns.py`` (Shopify tells us a customer
asked to send something back). THIS module is the other direction: Odoo has
received the goods, raised the credit note and now has to finish the return on
Shopify — move the money and close the return — or cancel it outright.

Three rules are baked into the shapes below:

* **``returnClose`` is its own document.** It used to ride along in the
  same document as ``returnProcess``. GraphQL executes root fields
  unconditionally and in order, so a refund that FAILED still had its return
  closed a microsecond later, leaving a return CLOSED with zero (or a 0.00)
  refund on the order — a customer unpaid against a return Shopify calls
  finished. Closing is a separate call that only fires once the money is
  confirmed, and must stay one.

* **Refund totals are read in BOTH money spaces.** An EUR order on a CHF store
  writes its credit note in presentment currency, so the shop (CHF) amount never
  matches it — and ``totalRefundedSet`` still reads 0.00 on a gateway
  that has not settled, while the REFUND transaction amounts are already
  exact. Every refund selection therefore carries ``shopMoney``,
  ``presentmentMoney`` AND its transactions.

* **``gateway`` is selected on the refund transactions.** The connector owns the
  money leg:
  after Shopify refunds, the queue registers the refund payment on the Odoo
  credit note through the instance's ``luumos.shopify.payment.gateway`` mapping, and the
  gateway code is what picks the journal.

Validated against the Shopify Admin GraphQL schema via ``validate_graphql_codeblocks``.
Required scopes: ``read_returns, write_returns, read_orders, write_orders``.
"""

# ``returnProcess`` with the money leg. ``financialTransfer.issueRefund`` is what
# actually pays the customer; ``returnLineItems`` says which ReturnLineItems the
# process covers and in what quantity.
#
# NOTE the return is re-selected with its ``status``: a process that succeeded
# leaves the return OPEN (closing is the separate call below), so status is how
# a replay tells "already finished" from "still to do".
RETURN_PROCESS_REFUND = """
mutation luumosShopifyReturnProcessRefund($processInput: ReturnProcessInput!) {
  processReturn: returnProcess(input: $processInput) {
    return {
      id
      status
      refunds(first: 10) {
        edges {
          node {
            id
            totalRefundedSet {
              shopMoney { amount currencyCode }
              presentmentMoney { amount currencyCode }
            }
            transactions(first: 10) {
              nodes {
                id
                kind
                status
                gateway
                amountSet {
                  shopMoney { amount currencyCode }
                  presentmentMoney { amount currencyCode }
                }
              }
            }
          }
        }
      }
    }
    userErrors { field message }
  }
}
"""

# SEPARATE document, fired only once the refund is confirmed.
RETURN_CLOSE = """
mutation luumosShopifyReturnClose($returnId: ID!) {
  closeReturn: returnClose(id: $returnId) {
    return { id status }
    userErrors { field message }
  }
}
"""

# Cancelling a return is the "never mind" path: Odoo cancelled the return
# transfer, so the Shopify return must not stay open against the order. Success
# is ``status == 'CANCELED'`` (Shopify's spelling, one L).
RETURN_CANCEL = """
mutation luumosShopifyReturnCancel($returnId: ID!) {
  returnCancel(id: $returnId) {
    return { id status }
    userErrors { field message }
  }
}
"""

# Cheap pre-flight read: is this return still open, already closed by a previous
# attempt, or cancelled? Drives the per-return idempotency of the close handler.
#
# The order's ``totalReceivedSet`` ("the total amount received from the
# customer before returns") rides along. When Odoo finds no money-in
# transaction to refund against, 0.00 here is what lets the close go through
# WITHOUT a financial transfer — an unpaid order, where the refund only lowers
# what the customer owes. Anything else keeps the old refusal.
#
# The order's transactions ride along too, so the refund can be split
# across the payments it came from (``services/refund_split.py``).
RETURN_SYNC_STATE = """
query luumosShopifyReturnSyncState($id: ID!) {
  return(id: $id) {
    id
    name
    status
    exchangeLineItems(first: 1) { nodes { id } }
    order {
      id
      name
      displayFinancialStatus
      totalReceivedSet { shopMoney { amount currencyCode } }
      transactions {
        id
        kind
        status
        gateway
        amountSet {
          presentmentMoney { amount currencyCode }
          shopMoney { amount currencyCode }
        }
        parentTransaction { id }
      }
    }
  }
}
"""

# Orphan-refund recovery: ``returnProcess`` is NOT atomic — it can commit
# the refund and THEN reject its own returnLineItems payload, and Shopify keeps
# the refund. Before calling such a run a failure, ask the order whether the
# money actually moved.
ORDER_REFUNDS = """
query luumosShopifyOrderRefunds($orderId: ID!) {
  order(id: $orderId) {
    id
    name
    refunds {
      id
      createdAt
      totalRefundedSet {
        shopMoney { amount currencyCode }
        presentmentMoney { amount currencyCode }
      }
      transactions(first: 10) {
        nodes {
          id
          kind
          status
          gateway
          amountSet {
            shopMoney { amount currencyCode }
            presentmentMoney { amount currencyCode }
          }
        }
      }
    }
  }
}
"""


# ---------------------------------------------------------------------- #
#  create — Odoo raised the return, Shopify has to be told       #
# ---------------------------------------------------------------------- #

# ``returnCreate`` is NOT idempotent: every successful call mints a NEW Shopify
# return, so a replay does not correct a half-written state, it duplicates the
# return. That is why the handler stamps the ids it gets back before anything
# else can fail, and why the queue line's event id is explicit (a re-press of
# the button dedups instead of creating a second return).
#
# ``reverseFulfillmentOrders`` is deliberately NOT selected. The connector
# matches Shopify return lines to Odoo moves on the ReturnLineItem GID itself —
# the id the outbound mutations actually address — so the
# ReverseFulfillmentOrderLineItem id has no reader and is not worth carrying.
RETURN_CREATE = """
mutation luumosShopifyReturnCreate($returnInput: ReturnInput!) {
  returnCreate(returnInput: $returnInput) {
    return {
      id
      name
      status
      order { id name }
      returnLineItems(first: 100) {
        nodes {
          ... on ReturnLineItem {
            id
            quantity
            fulfillmentLineItem { id lineItem { id } }
          }
        }
      }
    }
    userErrors { field message }
  }
}
"""

# The FulfillmentLineItem id the return payload needs.
#
# ``returnLineItems[].fulfillmentLineItemId`` wants a FulfillmentLineItem GID,
# which is NOT the FulfillmentOrderLineItem GID the connector stores on the
# stock move: different Shopify objects, different id spaces. Nothing in Odoo
# can derive one from the other, so it is read from the order each time a
# return is created. Storing it at fulfillment-import time fails the return
# whenever it is missing, and then needs a "backfill it from Shopify" repair.
# Reading it at payload-build time makes the repair the normal path and removes
# the failure mode: one extra
# query per return created, which happens once per return.
ORDER_FULFILLMENT_LINE_ITEMS = """
query luumosShopifyOrderFulfillmentLineItems($orderId: ID!) {
  order(id: $orderId) {
    id
    name
    fulfillments(first: 50) {
      id
      status
      fulfillmentLineItems(first: 250) {
        nodes {
          id
          quantity
          lineItem { id }
        }
      }
    }
  }
}
"""

# The return somebody else already created.
#
# A returns app (AfterShip, for example) can create the return at RMA approval,
# racing this queue. Shopify then rejects our ``returnCreate`` with an
# invalid-quantity userError, because the returnable quantity is already
# consumed by a return that exists and matches. Adopting
# that return's ids is the correct answer: failing leaves Odoo holding a return
# Shopify knows nothing about, and retrying can never succeed.
ORDER_OPEN_RETURNS = """
query luumosShopifyOrderOpenReturns($orderId: ID!) {
  order(id: $orderId) {
    id
    name
    returns(first: 20) {
      nodes {
        id
        name
        status
        returnLineItems(first: 50) {
          nodes {
            ... on ReturnLineItem {
              id
              quantity
              fulfillmentLineItem { lineItem { id } }
            }
          }
        }
      }
    }
  }
}
"""


# ---------------------------------------------------------------------- #
#  exchange — the return that swaps goods instead of money       #
# ---------------------------------------------------------------------- #

# An exchange is a return that carries ``exchangeLineItems``: Shopify adds the
# replacement item to the ORIGINAL order, so the shopper keeps one order and the
# replacement is fulfilled off the same sale order. That is the whole reason to
# send the swap to Shopify at all rather than just refunding and re-selling.
#
# This is a SEPARATE document from ``RETURN_CREATE`` rather than one document
# with a conditional selection interpolated at run time; keeping them apart
# means the ordinary return path cannot change shape because an exchange
# changed, and the exchange payload cannot reach a plain return.
#
# ``lineItems`` on ExchangeLineItem is a plain list, not a connection, and the
# singular ``lineItem`` field is deprecated. It is ALWAYS null here — Shopify
# mints the order line only when the item is released during ``returnProcess``
# (see RETURN_PROCESS_EXCHANGE) — but the node ids and quantities are needed to
# build the process payload, so the selection is carried on both documents.
RETURN_CREATE_EXCHANGE = """
mutation luumosShopifyReturnCreateExchange($returnInput: ReturnInput!) {
  returnCreate(returnInput: $returnInput) {
    return {
      id
      name
      status
      order { id name }
      returnLineItems(first: 100) {
        nodes {
          ... on ReturnLineItem {
            id
            quantity
            fulfillmentLineItem { id lineItem { id } }
          }
        }
      }
      exchangeLineItems(first: 50) {
        nodes {
          id
          variantId
          quantity
          processableQuantity
          processedQuantity
          unprocessedQuantity
          lineItems {
            id
            quantity
            discountedTotalSet { presentmentMoney { amount currencyCode } }
          }
        }
      }
    }
    userErrors { field message }
  }
}
"""

# The exchange's process step — deliberately a SEPARATE document from
# ``RETURN_PROCESS_REFUND`` rather than one document with a conditional
# variable. Nothing on this path may ever create a refund transaction: an
# exchange is an even swap, the shopper paid for the replacement when they paid
# for the original, and the matching credit note is offset against the
# replacement invoice on the Odoo side. The cheapest way to guarantee that is
# for the refund payload to be UNREACHABLE from here — no ``financialTransfer``
# key exists in what this document is ever called with, and Shopify documents
# processing a return without refunding as supported.
#
# ``refunds`` is selected so the caller can assert that no MONEY came back,
# and the assertion has to be on the AMOUNT and the TRANSACTIONS rather than on
# the presence of a refund record: Shopify ALWAYS mints a Refund on
# ``returnProcess`` for an exchange — it is the accounting vehicle for the
# returned goods, not a payout. Asserting the list was empty aborted the run
# before ``returnClose`` and stranded a half-finished return in the shopper's
# account. A refund carrying transactions or a non-zero total is the real
# alarm; a 0.00 one with none is the normal shape.
#
# This is also where ``exchangeLineItems.lineItems`` finally carries something:
# releasing the exchange item is what mints the order line whose id the
# replacement sale line has to carry before the order-update webhook arrives.
RETURN_PROCESS_EXCHANGE = """
mutation luumosShopifyReturnProcessExchange($processInput: ReturnProcessInput!) {
  processReturn: returnProcess(input: $processInput) {
    return {
      id
      status
      exchangeLineItems(first: 50) {
        nodes {
          id
          variantId
          quantity
          processableQuantity
          processedQuantity
          unprocessedQuantity
          lineItems {
            id
            quantity
            discountedTotalSet { presentmentMoney { amount currencyCode } }
          }
        }
      }
      refunds(first: 5) {
        edges {
          node {
            id
            totalRefundedSet { shopMoney { amount currencyCode } }
            transactions(first: 5) {
              nodes { id kind status amountSet { shopMoney { amount } } }
            }
          }
        }
      }
    }
    userErrors { field message }
  }
}
"""

# Re-read an exchange return that was created but not finished, so the retry
# lane can process and close it without ever calling ``returnCreate`` again.
# ``unprocessedQuantity`` on both halves is what makes that replay safe: a
# partially processed return is never double-processed.
RETURN_EXCHANGE_STATE = """
query luumosShopifyReturnExchangeState($id: ID!) {
  return(id: $id) {
    id
    name
    status
    order { id name }
    returnLineItems(first: 100) {
      nodes {
        ... on ReturnLineItem {
          id
          quantity
          refundableQuantity
          fulfillmentLineItem { id lineItem { id } }
        }
      }
    }
    exchangeLineItems(first: 50) {
      nodes {
        id
        variantId
        quantity
        processableQuantity
        processedQuantity
        unprocessedQuantity
        lineItems {
          id
          quantity
          discountedTotalSet { presentmentMoney { amount currencyCode } }
        }
      }
    }
  }
}
"""

# The two prices the computed ``appliedDiscount`` is checked against, in ONE
# round trip.
#
# Every figure here is PRESENTMENT money — what the shopper is actually billed —
# because presentment is the currency Shopify applies ``appliedDiscount`` in.
# Reading shop money instead invents a discount: on an order billed in EUR on a
# CHF store, the variant's CHF list price (130.00) compared against 126.58 CHF
# paid produces 3.42 — a pure FX artifact, since to the shopper both items are
# EUR 135.00. Shopify then applied
# that 3.42 as EUR 3.42, leaving the order short and the admin showing "you owe
# the customer a refund" on an even swap.
#
# ``contextualPricing`` is the variant's price in the ORDER'S OWN MARKET, so it
# is directly comparable with what was paid. ``ProductVariant.price`` is the
# shop-currency list price and must never be used for this arithmetic. The
# market follows the delivery country, which is why the country is an INPUT: it
# cannot be read out of the answer to a question it is needed to ask.
EXCHANGE_PRICING = """
query luumosShopifyExchangePricing($orderId: ID!, $variantIds: [ID!]!, $country: CountryCode!) {
  order(id: $orderId) {
    id
    name
    currencyCode
    presentmentCurrencyCode
    shippingAddress { countryCodeV2 }
  }
  nodes(ids: $variantIds) {
    id
    ... on ProductVariant {
      contextualPricing(context: {country: $country}) {
        price { amount currencyCode }
      }
    }
  }
}
"""
