# -*- coding: utf-8 -*-
"""Ship-to country → tax, for an order line Shopify charged no tax on.

A general connector setting. When a line comes in with no Shopify tax lines, the
row for the order's ship-to country decides its tax; with no row, the
instance's fallback tax does (``luumos.shopify.instance.luumos_shopify_fallback_tax_id``). Only
when neither is configured does the product's own default tax apply.

See ``luumos.shopify.order.queue.line._luumos_shopify_line_tax_ids`` for the full order.
"""
from odoo import fields, models


class ShopifyV2CountryTax(models.Model):
    _name = 'luumos.shopify.country.tax'
    _description = 'Shopify Country Tax (ship-to country → tax)'
    _order = 'luumos_shopify_instance_id, country_id'

    luumos_shopify_instance_id = fields.Many2one(
        'luumos.shopify.instance', string='Shopify Instance',
        required=True, ondelete='cascade', index=True,
    )
    country_id = fields.Many2one('res.country', string='Ship-to Country', required=True)
    country_code = fields.Char(related='country_id.code', store=True)
    # Relation named explicitly: the 18.0.2.112.0 migration copies rows into it.
    tax_ids = fields.Many2many(
        'account.tax', 'luumos_shopify_country_tax_account_tax_rel',
        'country_tax_id', 'tax_id', string='Taxes',
        domain="[('type_tax_use', '=', 'sale')]",
        help='Applied to an order line Shopify charged no tax on, when the '
             'order ships to this country.',
    )

    _sql_constraints = [
        ('luumos_shopify_country_tax_uniq',
         'unique(luumos_shopify_instance_id, country_id)',
         'There is already a country tax row for this country on this Shopify '
         'instance.'),
    ]
