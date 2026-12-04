# -*- coding: utf-8 -*-
"""Shared GraphQL fragments reused across entity operations.

Concatenate a fragment string onto an operation that spreads it, e.g.::

    from .common import MONEY_BAG_FIELDS
    QUERY = "query { ... currentTotalPriceSet { ...MoneyBag } }" + MONEY_BAG_FIELDS

Keeping fragments here avoids repeating the ``shopMoney { amount currencyCode }``
shape (and friends) in every per-entity query.
"""

# MoneyBag → shop-currency amount. Presentment currency is intentionally
# omitted; handlers post in shop currency. Spread with ``...MoneyBag``.
MONEY_BAG_FIELDS = """
fragment MoneyBag on MoneyBag {
  shopMoney { amount currencyCode }
}
"""
