# -*- coding: utf-8 -*-
"""Shopify tax mapping — order-driven, fiscal-position-based.

Rather than applying tax_ids directly, a mapping routes the order through an
Odoo fiscal position.

Resolution priority (lowest sequence wins among ties; empty fields = wildcard):
    market (most specific) > country > catch-all
    + customer_has_vat = True only matches when partner has a VAT id
"""
from odoo import _, api, fields, models
from odoo.exceptions import ValidationError


class ShopifyV2TaxMapping(models.Model):
    _name = 'luumos.shopify.tax.mapping'
    _description = 'Shopify Tax Mapping (order → fiscal position)'
    _order = 'luumos_shopify_instance_id, sequence, id'

    luumos_shopify_instance_id = fields.Many2one(
        'luumos.shopify.instance', string='Store', required=True, ondelete='cascade', index=True,
    )
    sequence = fields.Integer(default=10, help='Lower sequences are tried first.')
    active = fields.Boolean(default=True)

    name = fields.Char(
        required=True,
        help='Human label, e.g. "EU OSS — DE B2C", "CH B2C", "EU B2B reverse charge".',
    )

    # ---- Match conditions (all empty = catch-all) ------------------------ #
    luumos_shopify_market_id = fields.Many2one(
        'luumos.shopify.market', string='Shopify Market',
        domain="[('luumos_shopify_instance_id', '=', luumos_shopify_instance_id)]",
        help='Match orders belonging to this Shopify Market.',
    )
    country_id = fields.Many2one(
        'res.country', string='Ship-to Country',
        help='Match orders shipping to this country (used when market is unset '
             'or when targeting a specific country within a multi-country market).',
    )
    customer_has_vat = fields.Boolean(
        string='Only B2B (customer has VAT ID)',
        help='Match only when the order partner has a VAT id set. '
             'Used for reverse-charge fiscal positions.',
    )

    # ---- Result ---------------------------------------------------------- #
    fiscal_position_id = fields.Many2one(
        'account.fiscal.position', required=True, string='Fiscal Position',
        help='Odoo fiscal position to assign to the order partner. The native '
             'tax engine then maps default taxes to the correct ones.',
    )

    @api.constrains('country_id', 'luumos_shopify_market_id', 'customer_has_vat', 'fiscal_position_id')
    def _luumos_shopify_check_at_least_one_condition(self):
        """A pure catch-all (no conditions) is allowed but must have a fiscal position."""
        for rec in self:
            if not rec.fiscal_position_id:
                raise ValidationError(_('Tax mapping %s requires a fiscal position.') % rec.name)

    @api.model
    def _luumos_shopify_resolve(self, instance, market=None, country=None, partner=None):
        """Find the best-matching fiscal position for an order.

        Args:
            instance: luumos.shopify.instance record (required)
            market: luumos.shopify.market record or empty
            country: res.country record or empty
            partner: res.partner record or empty (used for VAT id check)

        Returns:
            account.fiscal.position record (empty if no mapping matches).
        """
        has_vat = bool(partner and partner.vat) if partner else False
        candidates = self.search([
            ('luumos_shopify_instance_id', '=', instance.id),
            ('active', '=', True),
        ], order='sequence asc, id asc')

        # Score each candidate by specificity. Higher specificity wins, with
        # sequence as the tiebreaker. Specificity points:
        #   +4 market match, +2 country match, +1 vat condition met
        # Wildcard fields (empty) don't filter but also don't add points.
        best = None
        best_score = -1
        for cand in candidates:
            if cand.customer_has_vat and not has_vat:
                continue
            if cand.luumos_shopify_market_id and (not market or cand.luumos_shopify_market_id != market):
                continue
            if cand.country_id and (not country or cand.country_id != country):
                continue

            score = 0
            if cand.luumos_shopify_market_id:
                score += 4
            if cand.country_id:
                score += 2
            if cand.customer_has_vat:
                score += 1

            if score > best_score:
                best = cand
                best_score = score

        return best.fiscal_position_id if best else self.env['account.fiscal.position'].browse()
