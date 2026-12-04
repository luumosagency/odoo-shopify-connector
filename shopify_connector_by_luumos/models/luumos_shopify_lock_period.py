# -*- coding: utf-8 -*-
from odoo import _, api, fields, models
from odoo.exceptions import ValidationError


class ShopifyLockPeriod(models.Model):
    """Date-range locks blocking edits to orders synced in that range.

    Used by sale.order to compute `luumos_shopify_is_locked` and gate writes.
    """
    _name = 'luumos.shopify.lock.period'
    _description = 'Shopify Order Lock Period'
    _order = 'date_to desc, date_from desc'
    _rec_name = 'display_name'

    luumos_shopify_instance_id = fields.Many2one(
        'luumos.shopify.instance', string='Store', required=True, ondelete='cascade', index=True,
    )
    name = fields.Char()
    date_from = fields.Date(required=True)
    date_to = fields.Date(required=True)
    active = fields.Boolean(default=True)
    reason = fields.Text()

    display_name = fields.Char(compute='_luumos_shopify_compute_display_name')

    @api.depends('name', 'date_from', 'date_to')
    def _luumos_shopify_compute_display_name(self):
        for rec in self:
            label = rec.name or _('Lock')
            rec.display_name = f'{label} ({rec.date_from} → {rec.date_to})'

    @api.constrains('date_from', 'date_to')
    def _luumos_shopify_check_period(self):
        for rec in self:
            if rec.date_from > rec.date_to:
                raise ValidationError(_('"From" date must be on or before "To" date.'))
