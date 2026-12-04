# -*- coding: utf-8 -*-
"""The language each order was placed in, for the order-language backfill."""

# Batched through ``nodes``; an id Shopify no longer knows answers null.
ORDER_LOCALES = """
query orderLocales($ids: [ID!]!) {
  nodes(ids: $ids) {
    ... on Order {
      id
      customerLocale
    }
  }
}
"""
