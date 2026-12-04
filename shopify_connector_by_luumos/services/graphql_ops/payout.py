# -*- coding: utf-8 -*-
"""Shopify Payments payout GraphQL operations.

Two paginated queries against ``shopifyPaymentsAccount``:

* ``PAYOUT_LIST`` — the payouts themselves (id, issue date, status, direction,
  net amount + the per-category ``summary`` money bags the single "fees"
  statement line is derived from).
* ``PAYOUT_TRANSACTIONS`` — the ``balanceTransactions`` (charge / refund /
  adjustment / dispute / …) that make up a payout. Filter to one payout with
  the search-syntax ``query`` argument ``"payout_id:<legacyResourceId>"``.

Both were validated against the live Admin schema (2026-04) via shopify-dev-mcp
(``validate_graphql_codeblocks`` → VALID). Required scope: ``read_shopify_payments``
or ``read_shopify_payments_accounts`` (see the handler note — the module currently
requests ``read_shopify_payments_payouts``, which is the REST-era scope name;
the OAuth scope list still needs reconciling).

Design notes:
* Payouts are filtered
  with ``query: "status:paid issued_at:>=<date>"`` and transactions with
  ``query: "payout_id:<id>"``.
* The GraphQL BalanceTransaction exposes ``associatedOrder { id }`` (the order GID)
  directly, so the handler resolves the sale.order through
  ``luumos.shopify.external.id`` ('order') on that GID — no numeric-id lookup needed.
  ``sourceType`` still tells charge vs refund vs adjustment.
"""

# Paginated list of payouts. Bind $query to e.g. "status:paid issued_at:>=2026-06-01".
# `net` is the amount deposited (deprecated `gross` intentionally omitted). The
# `summary` money bags carry the fee/adjustment breakdown used to synthesise the
# single "fees" statement line.
PAYOUT_LIST = """
query payoutList($first: Int!, $after: String, $query: String) {
  shopifyPaymentsAccount {
    payouts(first: $first, after: $after, query: $query, sortKey: ISSUED_AT) {
      pageInfo { hasNextPage endCursor }
      nodes {
        id
        legacyResourceId
        issuedAt
        status
        transactionType
        net { amount currencyCode }
        summary {
          chargesGross { amount currencyCode }
          chargesFee { amount currencyCode }
          refundsFeeGross { amount currencyCode }
          refundsFee { amount currencyCode }
          adjustmentsGross { amount currencyCode }
          adjustmentsFee { amount currencyCode }
          reservedFundsGross { amount currencyCode }
          reservedFundsFee { amount currencyCode }
          retriedPayoutsGross { amount currencyCode }
          retriedPayoutsFee { amount currencyCode }
        }
      }
    }
  }
}
"""

# Paginated balance transactions for ONE payout. Bind $query to
# "payout_id:<legacyResourceId>" (numeric id, not the GID). `associatedOrder.id`
# is the Order GID → resolve the sale.order through luumos.shopify.external.id ('order').
PAYOUT_TRANSACTIONS = """
query payoutTransactions($first: Int!, $after: String, $query: String) {
  shopifyPaymentsAccount {
    balanceTransactions(first: $first, after: $after, query: $query) {
      pageInfo { hasNextPage endCursor }
      nodes {
        id
        type
        test
        amount { amount currencyCode }
        fee { amount currencyCode }
        net { amount currencyCode }
        sourceId
        sourceType
        sourceOrderTransactionId
        associatedOrder { id name }
        associatedPayout { id status }
        adjustmentReason
      }
    }
  }
}
"""
