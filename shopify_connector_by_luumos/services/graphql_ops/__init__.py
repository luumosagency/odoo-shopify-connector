# -*- coding: utf-8 -*-
"""Per-entity Shopify Admin GraphQL query/mutation strings.

Convention: every entity gets ONE module here — ``<entity>.py`` —
holding its operations as module-level string constants (``PRODUCT_HYDRATE``,
``ORDER_HYDRATE``, …). Concrete queue-line models import the constant they need
in their ``_luumos_shopify_hydrate_query()`` / handler, so the query text lives in one
place, is diff-reviewable on its own, and is validated against the real schema.

These are NOT Odoo models — this package is deliberately a plain-Python sibling
of ``services/graphql_client.py`` and is not imported by ``services/__init__.py``
(nothing to register). Import the constants directly, e.g.::

    from ..services.graphql_ops.product import PRODUCT_HYDRATE

Shared fragments live in ``common.py``.
"""
