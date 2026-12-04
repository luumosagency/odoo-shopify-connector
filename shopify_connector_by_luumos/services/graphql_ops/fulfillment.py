# -*- coding: utf-8 -*-
"""Fulfillment entity GraphQL operations (outbound + tracking + split; inbound
reconciliation read).

Four operations, all validated against the live Admin GraphQL schema
(2026-04) via shopify-dev-mcp ``validate_graphql_codeblocks``:

* ``FULFILLMENT_BY_GID`` — read a single ``Fulfillment`` by GID for the inbound
  reconciliation handler (``fulfillments/create|update`` webhooks). A thin
  webhook that only carries the fulfillment GID is hydrated through this query so
  the handler always sees the owning ``order { id }``, the ``trackingInfo`` and
  the fulfilled ``fulfillmentLineItems`` (with the underlying order line item +
  variant GID + sku) needed to reflect the Shopify-side fulfillment onto the
  matching Odoo delivery. Extra required scopes (validator):
  ``read_assigned_fulfillment_orders``, ``read_merchant_managed_fulfillment_orders``,
  ``read_third_party_fulfillment_orders`` (union already covered below).

* ``FULFILLMENT_ORDERS_QUERY`` — resolve the open ``FulfillmentOrder``(s) and
  their ``FulfillmentOrderLineItem`` ids for a given order GID. The
  Admin API keys fulfillment creation off *fulfillment-order* line-item ids, not
  the order's own line items, so we must fetch them before building the
  ``fulfillmentCreateV2`` payload.

* ``FULFILLMENT_CREATE`` — ``fulfillmentCreateV2`` (input ``FulfillmentV2Input``).
  ``lineItemsByFulfillmentOrder`` pairs a fulfillment-order GID with the
  fulfillment-order line-item ids (+ quantities) to ship; the location is derived
  from the fulfillment order itself (no ``location_id`` argument in the GraphQL
  input, unlike the REST shape). ``trackingInfo`` carries number/url/company and
  ``notifyCustomer`` gates the shipping-confirmation email.

  NOTE (deprecation): the live schema marks ``fulfillmentCreateV2`` deprecated in
  favour of ``fulfillmentCreate`` (input ``FulfillmentInput``). The handler
  targets ``fulfillmentCreateV2`` and it still validates + resolves, so that is
  what the handler posts. ``FULFILLMENT_CREATE_V3`` below is the validated
  forward-port kept ready for the follow-up swap (identical variables shape bar
  the input type name), so the migration is a one-line constant change.

* ``FULFILLMENT_ORDER_SPLIT`` — ``fulfillmentOrderSplit`` (input
  ``[FulfillmentOrderSplitInput!]!``): when an Odoo delivery is split (partial ship + backorder) we mirror the split
  on Shopify so each Odoo picking maps to exactly one fulfillment order. Returns
  the split ``fulfillmentOrder`` (the shipped part) + ``remainingFulfillmentOrder``
  (the backorder) with their new line-item ids so we can rewrite the mappings.

* ``FULFILLMENT_ORDER_MERGE`` — ``fulfillmentOrderMerge`` (input
  ``[FulfillmentOrderMergeInput!]!``). The symmetric counterpart of the split
  used when two Odoo deliveries of the same order are merged BEFORE either is
  shipped: it combines their still-open ``FulfillmentOrder``s into a single
  merged ``FulfillmentOrder`` so the surviving picking maps to one FO. Each
  ``FulfillmentOrderMergeInput`` carries ``mergeIntents`` — a set of
  ``{fulfillmentOrderId, fulfillmentOrderLineItems:[{id, quantity}]}`` — and the
  payload returns the new merged ``fulfillmentOrder``.

  HARD SHOPIFY LIMITATION (validated 2026-01): there is **no** mutation to merge
  (or split) a ``Fulfillment`` that already exists — a Fulfillment is immutable
  once created. Only *fulfillment orders* that still hold unfulfilled line items
  can be merged. So merge is only mirrorable while BOTH pickings are still
  un-shipped (no ``luumos_shopify_fulfillment_id``); once a picking has been fulfilled its
  fulfillment cannot be folded into another (it would have to be cancelled and
  recreated). The connector refuses the merge in that case rather than doing
  something lossy — see ``stock.picking._luumos_shopify_merge_fulfillment_orders``.

* ``FULFILLMENT_ORDER_MOVE`` — ``fulfillmentOrderMove(id, newLocationId)``.
  Reassigns an OPEN fulfillment order to another Shopify location. Used when an
  Odoo delivery's operation type / source location is changed BEFORE it is
  validated: we resolve the picking's new fulfilling location → Shopify Location
  GID (``luumos.shopify.location.mapping``) and move the linked fulfillment order there so
  Shopify fulfils from the same place Odoo will ship from. The payload returns
  ``movedFulfillmentOrder`` (now at the destination location — equals the source
  FO when it held no already-fulfilled line items) and ``originalFulfillmentOrder``
  (final state of the source FO). ``remainingFulfillmentOrder`` on this payload is
  deprecated and intentionally not selected.

  BOTH sides select their line items, because a move can be PARTIAL: Shopify moves
  only what the destination location stocks and leaves the rest on the original
  fulfillment order, minting fresh ``FulfillmentOrderLineItem`` ids on both. The
  handler re-derives the per-move stamps from these nodes and warns about what
  stayed behind — otherwise the Shopify order silently grows a second open
  fulfillment order for one Odoo delivery. Only movable while the picking is
  un-shipped (no ``luumos_shopify_fulfillment_id``): a created ``Fulfillment`` closes its
  fulfillment order, and a CLOSED/CANCELLED FO cannot be moved — the caller guards
  on that (see ``stock.picking._luumos_shopify_maybe_enqueue_location_move`` and the queue
  handler ``_process_outbound_location_move``).

  Validated 2026-01 via shopify-dev-mcp ``validate_graphql_codeblocks``. Extra
  scopes beyond the union below (validator): ``read_marketplace_fulfillment_orders``,
  ``read_markets_home`` (both read-only; the write union is already covered).

Required scopes (union across the four, from the validator):
    read_orders, read_locations, read_inventory, read_products,
    read_assigned_fulfillment_orders, read_merchant_managed_fulfillment_orders,
    read_third_party_fulfillment_orders,
    write_assigned_fulfillment_orders, write_merchant_managed_fulfillment_orders,
    write_third_party_fulfillment_orders.
``fulfillmentOrderMerge`` additionally needs the ``fulfill_and_ship_orders`` user
permission (a staff-permission, not an OAuth scope).
"""

# --- Read one fulfillment by GID (inbound reconciliation hydrate). -----------
# Bind $id to the fulfillment GID (gid://shopify/Fulfillment/<n>). Used by the
# inbound handler's ``_luumos_shopify_hydrate_query`` when a `fulfillments/create|update`
# webhook is thin (GID only) — it returns the owning order, the tracking block
# and the fulfilled line items so the handler can drive the matching Odoo
# picking to done and write tracking back. Validated 2026-04.
FULFILLMENT_BY_GID = """
query luumosShopifyFulfillment($id: ID!) {
  fulfillment(id: $id) {
    id
    status
    displayStatus
    name
    createdAt
    deliveredAt
    estimatedDeliveryAt
    location { id name }
    order {
      id
      name
    }
    trackingInfo {
      number
      url
      company
    }
    fulfillmentLineItems(first: 100) {
      nodes {
        id
        quantity
        lineItem {
          id
          sku
          name
          quantity
          variant {
            id
          }
        }
      }
    }
  }
}
"""

# --- Resolve the fulfillment order(s) + line-item ids for an order GID. ------
# Bind $id to the order GID (gid://shopify/Order/<n>). We fetch up to 20
# fulfillment orders (an order rarely has more than a handful) and, per FO, up
# to 100 line items with the remaining/total quantities and the underlying
# order line item (id + sku + variant GID) so the handler can match Odoo moves
# to the right FulfillmentOrderLineItem. The order's existing fulfillments
# (+ tracking numbers) let the handler adopt a shipment Shopify already has
# instead of creating it twice.
FULFILLMENT_ORDERS_QUERY = """
query luumosShopifyFulfillmentOrders($id: ID!) {
  order(id: $id) {
    id
    name
    fulfillments(first: 20) {
      id
      status
      trackingInfo(first: 5) { number }
    }
    fulfillmentOrders(first: 20) {
      nodes {
        id
        status
        requestStatus
        assignedLocation { location { id name } }
        lineItems(first: 100) {
          nodes {
            id
            remainingQuantity
            totalQuantity
            lineItem {
              id
              sku
              variant { id }
            }
          }
        }
      }
    }
  }
}
"""

# --- Create a fulfillment (with tracking) — the outbound headline mutation. --
# Variables:
#   {"fulfillment": {
#       "lineItemsByFulfillmentOrder": [
#           {"fulfillmentOrderId": "gid://shopify/FulfillmentOrder/<n>",
#            "fulfillmentOrderLineItems": [{"id": "<FOLineItem GID>", "quantity": <int>}]}],
#       "notifyCustomer": <bool>,
#       "trackingInfo": {"number": "<tn>", "url": "<url>", "company": "<carrier>"}}}
# Leaving fulfillmentOrderLineItems empty fulfils the whole fulfillment order.
# Which of a fulfillment order's line items the DESTINATION location stocks
#. `inventoryLevel(locationId:)` is null when the inventory item has
# no level at that location — and `fulfillmentOrderMove` only moves the line
# items that ARE stocked there, leaving the rest on the original fulfillment
# order. The handler activates the missing levels before it moves.
FULFILLMENT_ORDER_STOCK_AT_LOCATION = """
query luumosShopifyFulfillmentOrderStockAtLocation($id: ID!, $locationId: ID!) {
  fulfillmentOrder(id: $id) {
    id
    status
    lineItems(first: 100) {
      nodes {
        id
        remainingQuantity
        totalQuantity
        lineItem {
          id
          sku
          variant {
            id
            inventoryItem {
              id
              tracked
              inventoryLevel(locationId: $locationId) {
                id
              }
            }
          }
        }
      }
    }
  }
}
"""

FULFILLMENT_CREATE = """
mutation luumosShopifyFulfillmentCreate($fulfillment: FulfillmentV2Input!) {
  fulfillmentCreateV2(fulfillment: $fulfillment) {
    fulfillment {
      id
      status
      trackingInfo {
        number
        url
        company
      }
    }
    userErrors {
      field
      message
    }
  }
}
"""

# Forward-port (non-deprecated). Same variables shape; input type FulfillmentInput
# instead of FulfillmentV2Input. Kept validated + ready; swap FULFILLMENT_CREATE
# to this once the connector drops fulfillmentCreateV2 (BACKLOG follow-up).
FULFILLMENT_CREATE_V3 = """
mutation luumosShopifyFulfillmentCreate($fulfillment: FulfillmentInput!) {
  fulfillmentCreate(fulfillment: $fulfillment) {
    fulfillment {
      id
      status
      trackingInfo {
        number
        url
        company
      }
    }
    userErrors {
      field
      message
    }
  }
}
"""

# --- Split a fulfillment order (partial ship + backorder). -------------------
# Variables:
#   {"fulfillmentOrderSplits": [
#       {"fulfillmentOrderId": "gid://shopify/FulfillmentOrder/<n>",
#        "fulfillmentOrderLineItems": [{"id": "<FOLineItem GID>", "quantity": <int>}]}]}
# `fulfillmentOrder` = the split-off part (what stays on THIS picking);
# `remainingFulfillmentOrder` = the backorder. Both return their new line-item
# ids so the caller can rewrite the picking→FO / move→FOLineItem mappings.
FULFILLMENT_ORDER_SPLIT = """
mutation luumosShopifyFulfillmentOrderSplit($fulfillmentOrderSplits: [FulfillmentOrderSplitInput!]!) {
  fulfillmentOrderSplit(fulfillmentOrderSplits: $fulfillmentOrderSplits) {
    fulfillmentOrderSplits {
      fulfillmentOrder {
        id
        lineItems(first: 100) {
          nodes { id totalQuantity lineItem { id sku variant { id } } }
        }
      }
      remainingFulfillmentOrder {
        id
        lineItems(first: 100) {
          nodes { id totalQuantity lineItem { id sku variant { id } } }
        }
      }
    }
    userErrors {
      field
      message
    }
  }
}
"""

# --- Merge fulfillment orders (two un-shipped deliveries combined). ----------
# The symmetric counterpart of FULFILLMENT_ORDER_SPLIT. Variables:
#   {"fulfillmentOrderMergeInputs": [
#       {"mergeIntents": [
#           {"fulfillmentOrderId": "gid://shopify/FulfillmentOrder/<a>",
#            "fulfillmentOrderLineItems": [{"id": "<FOLineItem GID>", "quantity": <int>}]},
#           {"fulfillmentOrderId": "gid://shopify/FulfillmentOrder/<b>",
#            "fulfillmentOrderLineItems": [{"id": "<FOLineItem GID>", "quantity": <int>}]}]}]}
# Each mergeIntent set is folded into ONE new merged fulfillment order returned
# as `fulfillmentOrder`; its line-item ids are read back so the caller can
# repoint every merged picking's luumos_shopify_fulfillment_order_id to it.
# Validated against the 2026-01 Admin schema via shopify-dev-mcp.
# NOTE: this merges fulfillment ORDERS only. Shopify exposes no mutation to merge
# an existing Fulfillment (immutable once created) — the caller MUST guard on
# `luumos_shopify_fulfillment_id` being empty before invoking this.
FULFILLMENT_ORDER_MERGE = """
mutation luumosShopifyFulfillmentOrderMerge($fulfillmentOrderMergeInputs: [FulfillmentOrderMergeInput!]!) {
  fulfillmentOrderMerge(fulfillmentOrderMergeInputs: $fulfillmentOrderMergeInputs) {
    fulfillmentOrderMerges {
      fulfillmentOrder {
        id
        status
        lineItems(first: 100) {
          nodes {
            id
            totalQuantity
            remainingQuantity
            lineItem { id sku variant { id } }
          }
        }
      }
    }
    userErrors {
      field
      message
    }
  }
}
"""

# --- Move a fulfillment order to another location. ------------------
# Variables: {"id": "gid://shopify/FulfillmentOrder/<n>",
#             "newLocationId": "gid://shopify/Location/<m>"}
# Reassigns an OPEN fulfillment order to `newLocationId`. `movedFulfillmentOrder`
# is the FO now at the destination (equal to the source FO when it held no
# already-fulfilled line items — our guard guarantees this by only moving
# un-shipped pickings). `originalFulfillmentOrder` is the source FO's final state.
# `remainingFulfillmentOrder` is DEPRECATED on this payload and not selected.
# Validated against the 2026-01 Admin schema via shopify-dev-mcp.
FULFILLMENT_ORDER_MOVE = """
mutation luumosShopifyFulfillmentOrderMove($id: ID!, $newLocationId: ID!) {
  fulfillmentOrderMove(id: $id, newLocationId: $newLocationId) {
    movedFulfillmentOrder {
      id
      status
      assignedLocation { location { id name } }
      lineItems(first: 100) {
        nodes { id totalQuantity remainingQuantity lineItem { id sku variant { id } } }
      }
    }
    originalFulfillmentOrder {
      id
      status
      assignedLocation { location { id name } }
      lineItems(first: 100) {
        nodes { id totalQuantity remainingQuantity lineItem { id sku variant { id } } }
      }
    }
    userErrors {
      field
      message
    }
  }
}
"""
