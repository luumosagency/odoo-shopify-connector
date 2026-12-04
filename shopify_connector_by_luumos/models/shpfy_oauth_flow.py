# -*- coding: utf-8 -*-
from odoo import api, fields, models


class ShopifyOAuthFlow(models.Model):
    _name = 'shpfy.oauth.flow'
    _description = 'Shopify OAuth Install Flow'
    _order = 'create_date desc'
    _rec_name = 'state_nonce'

    shpfy_instance_id = fields.Many2one(
        'shpfy.instance', required=True, ondelete='cascade', index=True,
    )
    state_nonce = fields.Char(required=True, index=True, copy=False)
    requested_scopes = fields.Char(required=True)
    expires_at = fields.Datetime(required=True)
    consumed = fields.Boolean(default=False, copy=False)
    consumed_at = fields.Datetime(copy=False)

    _sql_constraints = [
        ('shpfy_state_nonce_uniq', 'unique(state_nonce)',
         'OAuth state nonce must be unique.'),
    ]

    @api.model
    def _shpfy_gc_expired(self):
        domain = [
            '|',
            ('expires_at', '<', fields.Datetime.now()),
            ('consumed', '=', True),
        ]
        self.search(domain).unlink()
