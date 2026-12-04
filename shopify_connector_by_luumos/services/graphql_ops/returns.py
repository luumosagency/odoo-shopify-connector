# -*- coding: utf-8 -*-
"""Return entity GraphQL operations.

NOTE: this module is ``returns.py``, NOT ``return.py`` — ``return`` is a Python
keyword and an un-importable module name. The Shopify entity is ``Return``; the
external_type on ``luumos.shopify.external.id`` is still ``'return'``.

Fetch-by-GID used by ``luumos.shopify.return.queue.line._luumos_shopify_hydrate_query()``.

A Shopify ``Return`` is the customer's request to send delivered items back. The
inbound handler maps it to an Odoo return picking (an incoming transfer into
the mapped return location, ``luumos.shopify.location.mapping.return_location_id``), one
move per returned fulfillment line item, dedup'd on the return GID via
``luumos.shopify.external.id`` ('return').

Validated against the Shopify Admin GraphQL schema (2026-04) via shopify-dev-mcp
(``validate_graphql_codeblocks`` → VALID). Required scopes:
``read_returns, read_orders, read_products``. NOTE the validator flagged
``ReturnLineItem.returnReason`` as deprecated (superseded by
``returnReasonDefinition``); it still resolves, and we keep it because the
reason mapping is keyed on it — swap to ``returnReasonDefinition`` when the
reason library is modelled (BACKLOG).
"""

# Full return hydrate: header (name / status) + the order it belongs to + the
# return line items (each carries the returned quantity, the return reason, and
# the fulfillment line item → original LineItem GID/SKU/variant, which is how we
# resolve the Odoo product for each return move) + the reverse fulfillment orders
# (status, for future inbound-receipt automation). ``... on ReturnLineItem``
# fragment because ReturnLineItemType is an interface. Bind $id to the return GID
# (gid://shopify/Return/<n>).
RETURN_HYDRATE = """
query returnHydrate($id: ID!) {
  return(id: $id) {
    id
    name
    status
    totalQuantity
    order {
      id
      legacyResourceId
      name
    }
    returnLineItems(first: 100) {
      nodes {
        id
        ... on ReturnLineItem {
          quantity
          returnReason
          returnReasonNote
          fulfillmentLineItem {
            id
            lineItem {
              id
              name
              sku
              variant { id sku barcode }
            }
          }
        }
      }
    }
    reverseFulfillmentOrders(first: 10) {
      nodes {
        id
        status
      }
    }
  }
}
"""
