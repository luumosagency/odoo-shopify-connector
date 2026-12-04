# -*- coding: utf-8 -*-
"""Abstract base for every per-entity queue HEADER model.

A header groups a batch of lines (one webhook burst, one cron sweep, one
import run) for chatter + dashboard rollup. Concrete headers declare:

    _name = 'luumos.shopify.<entity>.queue'
    _inherit = 'luumos.shopify.queue.header.mixin'
    line_ids = fields.One2many('luumos.shopify.<entity>.queue.line', 'luumos_shopify_queue_id', ...)
"""
from odoo import _, api, fields, models


class LuumosShopifyQueueHeaderMixin(models.AbstractModel):
    _name = 'luumos.shopify.queue.header.mixin'
    _description = 'Shopify Queue Header (abstract base)'
    _inherit = ['mail.thread']
    _order = 'create_date desc'
    _rec_name = 'name'

    name = fields.Char(required=True, default=lambda self: _('New'), tracking=True)
    luumos_shopify_instance_id = fields.Many2one(
        'luumos.shopify.instance', string='Store', required=True, ondelete='cascade', index=True, tracking=True,
    )
    trigger_source = fields.Selection([
        ('webhook', 'Webhook'),
        ('cron', 'Scheduled'),
        ('hook', 'Odoo Hook'),
        ('manual', 'Manual'),
        ('bulk', 'Bulk Import'),
    ], required=True, default='manual', index=True)

    state = fields.Selection([
        ('pending', 'Pending'),
        ('partially_done', 'Partially Done'),
        ('done', 'Done'),
        ('failed', 'Failed'),
    ], default='pending', tracking=True, compute='_luumos_shopify_compute_state', store=True)

    line_count = fields.Integer(compute='_luumos_shopify_compute_line_counts')
    pending_count = fields.Integer(compute='_luumos_shopify_compute_line_counts')
    done_count = fields.Integer(compute='_luumos_shopify_compute_line_counts')
    failed_count = fields.Integer(compute='_luumos_shopify_compute_line_counts')
    dead_letter_count = fields.Integer(compute='_luumos_shopify_compute_line_counts')

    started_at = fields.Datetime(copy=False)
    finished_at = fields.Datetime(copy=False)
    notes = fields.Text()

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if vals.get('name', _('New')) == _('New'):
                vals['name'] = self.env['ir.sequence'].next_by_code('luumos.shopify.job') or _('New')
        return super().create(vals_list)

    @api.depends('line_ids.state')
    def _luumos_shopify_compute_state(self):
        for job in self:
            lines = job.line_ids
            if not lines:
                job.state = 'pending'
                continue
            states = set(lines.mapped('state'))
            if states <= {'done', 'cancelled'}:
                job.state = 'done'
            elif states & {'pending', 'claimed', 'in_progress', 'retrying'}:
                job.state = 'partially_done' if states & {'done', 'dead_letter'} else 'pending'
            elif states & {'dead_letter'}:
                job.state = 'failed'
            else:
                job.state = 'partially_done'

    @api.depends('line_ids.state')
    def _luumos_shopify_compute_line_counts(self):
        for job in self:
            lines = job.line_ids
            job.line_count = len(lines)
            job.pending_count = len(lines.filtered(
                lambda l: l.state in ('pending', 'claimed', 'in_progress', 'retrying')))
            job.done_count = len(lines.filtered(lambda l: l.state == 'done'))
            job.failed_count = len(lines.filtered(lambda l: l.state == 'retrying'))
            job.dead_letter_count = len(lines.filtered(lambda l: l.state == 'dead_letter'))

    def action_luumos_shopify_open_lines(self):
        self.ensure_one()
        line_model = self.line_ids._name if self.line_ids else (
            self._name.replace('.queue', '.queue.line'))
        return {
            'name': _('Lines — %s') % self.name,
            'type': 'ir.actions.act_window',
            'res_model': line_model,
            'view_mode': 'list,form',
            'domain': [('luumos_shopify_queue_id', '=', self.id)],
            'context': {'default_luumos_shopify_queue_id': self.id},
        }

    def action_luumos_shopify_replay_dead_letter(self):
        for job in self:
            job.line_ids.filtered(lambda l: l.state == 'dead_letter').action_luumos_shopify_replay()
