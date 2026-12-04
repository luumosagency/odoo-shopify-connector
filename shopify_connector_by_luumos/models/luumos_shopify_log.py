# -*- coding: utf-8 -*-
from odoo import api, fields, models


class ShopifyLog(models.Model):
    _name = 'luumos.shopify.log'
    _description = 'Shopify Log Entry'
    _inherit = ['mail.thread']
    _order = 'create_date desc'
    _rec_name = 'summary'

    luumos_shopify_instance_id = fields.Many2one(
        'luumos.shopify.instance', string='Store', required=True, ondelete='cascade', index=True,
    )
    # Generic link to the per-entity queue line that produced this log
    # (the queue is now split, so this can't be a single FK).
    queue_line_model = fields.Char(index=True)
    queue_line_id = fields.Many2oneReference(model_field='queue_line_model', index=True)
    level = fields.Selection([
        ('info', 'Info'),
        ('warning', 'Warning'),
        ('error', 'Error'),
        ('critical', 'Critical'),
    ], default='error', required=True, index=True)
    direction = fields.Selection([
        ('inbound', 'Shopify → Odoo'),
        ('outbound', 'Odoo → Shopify'),
    ], index=True)
    summary = fields.Char(required=True)
    message = fields.Text()
    payload = fields.Text(help='JSON payload involved in the failure (sanitized).')

    @api.model
    def _luumos_shopify_log(
        self, instance, summary, *,
        level='error', direction=None, message=None,
        payload=None, job_line=None,
    ):
        return self.create({
            'luumos_shopify_instance_id': instance.id,
            'queue_line_model': job_line._name if job_line else False,
            'queue_line_id': job_line.id if job_line else False,
            'level': level,
            'direction': direction,
            'summary': summary,
            'message': message,
            'payload': payload,
        })

    @api.model
    def _luumos_shopify_cron_purge_logs(self):
        from datetime import timedelta
        Param = self.env['ir.config_parameter'].sudo()
        if not Param.get_param('shopify_connector_by_luumos.is_logs_delete'):
            return
        try:
            days = int(Param.get_param('shopify_connector_by_luumos.shopify_logs_dlt', default='0') or 0)
        except (TypeError, ValueError):
            days = 0
        if not days:
            return
        cutoff = fields.Datetime.now() - timedelta(days=days)
        stale = self.search([('create_date', '<', cutoff)], limit=2000, order='create_date asc')
        if stale:
            stale.unlink()
