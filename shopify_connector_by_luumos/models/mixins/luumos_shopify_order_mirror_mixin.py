# -*- coding: utf-8 -*-
"""What Shopify itself says about an order, kept as rows Odoo never authors.

An order carries four kinds of Shopify-side record the connector reads during
import and otherwise discards: the transactions that moved money, the
fulfillment orders saying what is to be shipped and from where, the
fulfillments that shipped it and the returns that came back. Each is
useful for exactly one reason — Shopify's own status — and each needs the same
three columns to be found again: whose order it is, which shop it came from, and
the GID it is keyed on.

This mixin holds those three plus the enum tolerance every mirror needs. It is
deliberately thin: a mirror is a record of someone else's truth, so there is no
outbound path here and no model that inherits it writes back to Shopify.
"""
from odoo import fields, models


class LuumosShopifyOrderMirrorMixin(models.AbstractModel):
    _name = 'luumos.shopify.order.mirror.mixin'
    _description = 'Shopify Order Mirror'
    _rec_name = 'luumos_shopify_external_id'

    order_id = fields.Many2one(
        'sale.order', string='Order', required=True, index=True,
        ondelete='cascade')
    luumos_shopify_instance_id = fields.Many2one(
        'luumos.shopify.instance', string='Shopify Instance', ondelete='cascade')
    luumos_shopify_external_id = fields.Char(
        string='Shopify ID', required=True, index=True,
        help='The Shopify GID — the identity this row is keyed on.')

    @staticmethod
    def _luumos_shopify_enum(value, allowed):
        """Shopify's UPPERCASE enum → our lowercase selection value, or False.

        A value Shopify adds later lands as False and shows blank, which is a
        gap in one cell rather than an import that dead-letters.
        """
        key = (value or '').strip().lower()
        return key if key in allowed else False
