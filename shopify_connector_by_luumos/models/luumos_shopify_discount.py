# -*- coding: utf-8 -*-
"""Shopify Discount mirror (read-only).

Records → Discounts answers one question: what discounts does the shop have?
Today it is a mirror and nothing more — the import writes these rows, nobody
writes back to Shopify. Creating a discount from Odoo is a later step, which is
why every field here is `readonly` on the form: a value typed in Odoo would
silently disagree with the shop.

Shopify has two families, and the admin list shows them side by side:
  * **code** discounts — the customer types a code (`DiscountCode*`);
  * **automatic** discounts — Shopify applies them in the cart on its own
    (`DiscountAutomatic*`).

Each family has four shapes: a plain value off (`Basic`), buy-X-get-Y
(`Bxgy`), free shipping, and one driven by a Shopify Function (`App`). Only
the `Basic` shapes expose a single value, so `discount_value` is blank for the
rest and `summary` — the sentence Shopify itself composes — carries the terms.
"""
import logging

from odoo import _, api, fields, models

from ..services.shopify_datetime import luumos_shopify_parse_datetime

_logger = logging.getLogger(__name__)

# Shopify's union member name → (method, kind). The GraphQL `__typename` is the
# only thing in the payload that says which shape a node is, so this table is
# the single place that decodes it.
LUUMOS_SHOPIFY_DISCOUNT_TYPENAMES = {
    'DiscountCodeBasic': ('code', 'basic'),
    'DiscountCodeBxgy': ('code', 'bxgy'),
    'DiscountCodeFreeShipping': ('code', 'free_shipping'),
    'DiscountCodeApp': ('code', 'app'),
    'DiscountAutomaticBasic': ('automatic', 'basic'),
    'DiscountAutomaticBxgy': ('automatic', 'bxgy'),
    'DiscountAutomaticFreeShipping': ('automatic', 'free_shipping'),
    'DiscountAutomaticApp': ('automatic', 'app'),
}


class ShopifyDiscount(models.Model):
    _name = 'luumos.shopify.discount'
    _description = 'Shopify Discount'
    _order = 'luumos_shopify_instance_id, status, name, id'
    _rec_name = 'name'

    luumos_shopify_instance_id = fields.Many2one(
        'luumos.shopify.instance', string='Store', required=True, ondelete='cascade', index=True,
    )
    active = fields.Boolean(default=True)

    luumos_shopify_discount_id = fields.Char(
        string='Discount GID', required=True, index=True, copy=False,
        help='Shopify DiscountNode GID (gid://shopify/DiscountCodeNode/...).',
    )
    name = fields.Char(string='Title', required=True)
    summary = fields.Char(
        help='The terms exactly as Shopify words them. For buy-X-get-Y and '
             'app-driven discounts this is the only description of the deal.',
    )

    discount_method = fields.Selection([
        ('code', 'Discount code'),
        ('automatic', 'Automatic'),
    ], string='Method', index=True,
        help='Whether the customer types a code or Shopify applies the '
             'discount on its own.')
    discount_kind = fields.Selection([
        ('basic', 'Amount off'),
        ('bxgy', 'Buy X get Y'),
        ('free_shipping', 'Free shipping'),
        ('app', 'App / Shopify Function'),
    ], string='Type')
    luumos_shopify_typename = fields.Char(
        string='Shopify Type', readonly=True,
        help='The GraphQL union member Shopify returned, kept verbatim so an '
             'unknown new discount type is still visible here.',
    )

    status = fields.Selection([
        ('ACTIVE', 'Active'),
        ('SCHEDULED', 'Scheduled'),
        ('EXPIRED', 'Expired'),
    ], index=True, help='Shopify computes this from the discount window.')

    code = fields.Char(
        string='Code',
        help='The first code on this discount. A discount can carry many; '
             'see Codes for how many.',
    )
    code_count = fields.Integer(
        string='Codes',
        help='How many codes this discount has in Shopify. A bulk code '
             'discount can have thousands, of which only the first is shown.',
    )

    starts_at = fields.Datetime(string='Starts')
    ends_at = fields.Datetime(
        string='Ends', help='Empty means the discount does not expire.')

    usage_limit = fields.Integer(
        string='Usage Limit',
        help='How often the discount may be used in total. 0 means unlimited.')
    usage_count = fields.Integer(
        string='Times Used',
        help="Shopify's own usage counter for this discount.")
    applies_once_per_customer = fields.Boolean(string='Once per Customer')

    value_type = fields.Selection([
        ('percentage', 'Percentage'),
        ('amount', 'Fixed amount'),
    ], string='Value Type')
    value_percentage = fields.Float(
        string='Percentage', digits=(5, 2),
        help='Percentage off, as a percentage (20.0 = 20% off).')
    value_amount = fields.Monetary(
        string='Amount', currency_field='currency_id',
        help='Fixed amount off, in the currency Shopify quoted it in.')
    currency_id = fields.Many2one('res.currency', string='Currency')
    discount_value = fields.Char(
        string='Value', compute='_compute_discount_value',
        help='The value as a merchant reads it, for the list view.')

    luumos_shopify_last_sync = fields.Datetime(
        string='Last Synced', readonly=True, copy=False,
        help='When the Import Discounts button last refreshed this row.')

    _sql_constraints = [
        ('luumos_shopify_discount_uniq',
         'unique(luumos_shopify_instance_id, luumos_shopify_discount_id)',
         'A discount with this GID already exists for this instance.'),
    ]

    @api.depends('value_type', 'value_percentage', 'value_amount',
                 'currency_id', 'discount_kind')
    def _compute_discount_value(self):
        for discount in self:
            if discount.value_type == 'percentage' and discount.value_percentage:
                # Shopify stores 0.2 for 20%; we store 20.0 (see
                # _luumos_shopify_discount_vals) and print it the same way.
                value = '%g%%' % discount.value_percentage
            elif discount.value_type == 'amount' and discount.value_amount:
                value = '%s %s' % (
                    discount.currency_id.name or '',
                    '%.2f' % discount.value_amount,
                )
            elif discount.discount_kind == 'free_shipping':
                value = _('Free shipping')
            else:
                # Buy-X-get-Y and app discounts have no single value.
                value = ''
            discount.discount_value = value.strip()

    # ------------------------------------------------------------------ #
    #  Payload → vals                                                     #
    # ------------------------------------------------------------------ #

    @api.model
    def _luumos_shopify_discount_vals(self, node):
        """Turn one `discountNodes` node into write vals, or False.

        False means "this node is not a discount we can mirror" — no GID, or a
        union member Shopify added after this was written. An unknown member is
        logged once and skipped rather than imported half-decoded, because its
        `__typename` is all we would have.
        """
        gid = (node or {}).get('id')
        discount = (node or {}).get('discount') or {}
        typename = discount.get('__typename')
        if not gid or not typename:
            return False
        if typename not in LUUMOS_SHOPIFY_DISCOUNT_TYPENAMES:
            _logger.info(
                'shopify_connector_by_luumos: skipping discount %s of unknown type %s.',
                gid, typename,
            )
            return False
        method, kind = LUUMOS_SHOPIFY_DISCOUNT_TYPENAMES[typename]

        codes = ((discount.get('codes') or {}).get('nodes')) or []
        first_code = (codes[0] or {}).get('code') if codes else False

        vals = {
            'name': discount.get('title') or _('Unnamed Discount'),
            'summary': discount.get('summary') or False,
            'discount_method': method,
            'discount_kind': kind,
            'luumos_shopify_typename': typename,
            'status': discount.get('status') or False,
            'code': first_code or False,
            'code_count': ((discount.get('codesCount') or {}).get('count')) or 0,
            'starts_at': luumos_shopify_parse_datetime(discount.get('startsAt')),
            'ends_at': luumos_shopify_parse_datetime(discount.get('endsAt')),
            'usage_limit': discount.get('usageLimit') or 0,
            'usage_count': discount.get('asyncUsageCount') or 0,
            'applies_once_per_customer': bool(
                discount.get('appliesOncePerCustomer')),
            'luumos_shopify_last_sync': fields.Datetime.now(),
        }
        vals.update(self._luumos_shopify_discount_value_vals(discount))
        return vals

    @api.model
    def _luumos_shopify_discount_value_vals(self, discount):
        """The value half of the vals — blank for the types that have none."""
        blank = {
            'value_type': False,
            'value_percentage': 0.0,
            'value_amount': 0.0,
            'currency_id': False,
        }
        value = ((discount.get('customerGets') or {}).get('value')) or {}
        kind = value.get('__typename')
        if kind == 'DiscountPercentage':
            # Shopify sends a fraction (0.2); a merchant reads 20%.
            try:
                percentage = float(value.get('percentage') or 0.0) * 100.0
            except (TypeError, ValueError):
                return blank
            return dict(blank, value_type='percentage',
                        value_percentage=round(percentage, 2))
        if kind == 'DiscountAmount':
            money = value.get('amount') or {}
            try:
                amount = float(money.get('amount') or 0.0)
            except (TypeError, ValueError):
                return blank
            currency = self.env['res.currency'].with_context(
                active_test=False,
            ).search([('name', '=', money.get('currencyCode'))], limit=1)
            return dict(blank, value_type='amount', value_amount=amount,
                        currency_id=currency.id or False)
        return blank
