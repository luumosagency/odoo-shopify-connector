# -*- coding: utf-8 -*-
"""GraphQL operations for Shopify discounts (read-only).

`discountNodes` is the one query that returns BOTH kinds of discount: the ones
a customer types a code for (`DiscountCode*`) and the ones Shopify applies on
its own (`DiscountAutomatic*`). Each node's `discount` is a union, so every
shape we care about needs its own inline fragment — a field asked for on the
wrong member is a schema error, not an empty value.

Only the fields a merchant reads in the Shopify admin list are requested:
title, status, the human `summary` Shopify itself composes, the window, the
usage counters and, where the type has one, the value. The Buy-X-Get-Y and
app-driven types have no single `customerGets.value`, so their worth is in
`summary` alone.

`codes(first: 10)` is a deliberate cap: a bulk code discount can carry
thousands of codes, and `codesCount` tells us how many there really are.

Validated against the 2026-01 Admin schema. Required scope: `read_discounts`.
"""

# One page of discounts. Shopify's own limit on this connection is 250; 100
# keeps a single query's cost well inside the bucket.
DISCOUNT_PAGE_SIZE = 100

# Hard stop on pagination, so a runaway cursor cannot loop forever.
DISCOUNT_MAX_PAGES = 50

DISCOUNTS_READ = """
query LuumosShopifyDiscounts($first: Int!, $after: String) {
  discountNodes(first: $first, after: $after) {
    pageInfo { hasNextPage endCursor }
    nodes {
      id
      discount {
        __typename
        ... on DiscountCodeBasic {
          title
          status
          summary
          startsAt
          endsAt
          usageLimit
          appliesOncePerCustomer
          asyncUsageCount
          codesCount { count }
          codes(first: 10) { nodes { code } }
          customerGets {
            value {
              __typename
              ... on DiscountPercentage { percentage }
              ... on DiscountAmount { amount { amount currencyCode } }
            }
          }
        }
        ... on DiscountCodeBxgy {
          title
          status
          summary
          startsAt
          endsAt
          usageLimit
          appliesOncePerCustomer
          asyncUsageCount
          codesCount { count }
          codes(first: 10) { nodes { code } }
        }
        ... on DiscountCodeFreeShipping {
          title
          status
          summary
          startsAt
          endsAt
          usageLimit
          appliesOncePerCustomer
          asyncUsageCount
          codesCount { count }
          codes(first: 10) { nodes { code } }
        }
        ... on DiscountCodeApp {
          title
          status
          startsAt
          endsAt
          usageLimit
          appliesOncePerCustomer
          asyncUsageCount
          codesCount { count }
          codes(first: 10) { nodes { code } }
        }
        ... on DiscountAutomaticBasic {
          title
          status
          summary
          startsAt
          endsAt
          asyncUsageCount
          customerGets {
            value {
              __typename
              ... on DiscountPercentage { percentage }
              ... on DiscountAmount { amount { amount currencyCode } }
            }
          }
        }
        ... on DiscountAutomaticBxgy {
          title
          status
          summary
          startsAt
          endsAt
          asyncUsageCount
        }
        ... on DiscountAutomaticFreeShipping {
          title
          status
          summary
          startsAt
          endsAt
          asyncUsageCount
        }
        ... on DiscountAutomaticApp {
          title
          status
          startsAt
          endsAt
          asyncUsageCount
        }
      }
    }
  }
}
"""
