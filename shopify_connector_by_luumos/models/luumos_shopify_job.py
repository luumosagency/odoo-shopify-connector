# -*- coding: utf-8 -*-
"""Every queue line of every queue, in one read-only list.

The connector keeps one queue per kind of work (orders, fulfillments,
returns, ...). A merchant asking "is anything stuck?" should not have to open
twelve lists, so this model is a SQL view over all of them: a UNION ALL of the
queue line tables, one row per line.

Rows are read-only. The actions dispatch to the queue line behind each row,
which keeps every rule about what may be retried in one place (the queue line
mixin).
"""
from odoo import _, api, fields, models
from odoo.tools import SQL
from odoo.exceptions import UserError

from .mixins.luumos_shopify_queue_constants import LUUMOS_SHOPIFY_QUEUE_LINE_MODELS

# What the merchant reads in the Queue column. Same order as
# LUUMOS_SHOPIFY_QUEUE_LINE_MODELS; the position also builds the row id, so
# append new queues at the end.
LUUMOS_SHOPIFY_JOB_QUEUES = [
    ('order', 'Orders'),
    ('fulfillment', 'Fulfillments'),
    ('return', 'Returns'),
    ('refund', 'Refunds'),
    ('payment', 'Payments'),
    ('stock', 'Stock'),
    ('product', 'Products'),
    ('customer', 'Customers'),
    ('metafield', 'Metafields'),
    ('order_removal', 'Item Removals'),
    ('order_replacement', 'Replacements'),
    ('order_cancel', 'Cancellations'),
]
# Room for this many queues in a row id: id = line id * factor + position.
LUUMOS_SHOPIFY_JOB_ID_FACTOR = 100

# The states that ask a person to look: retries that keep failing, and lines
# that gave up.
LUUMOS_SHOPIFY_ATTENTION_STATES = ('retrying', 'dead_letter')
LUUMOS_SHOPIFY_WAITING_STATES = ('pending', 'claimed', 'in_progress')


class LuumosShopifyJob(models.Model):
    _name = 'luumos.shopify.job'
    _description = 'Shopify Job'
    _auto = False
    _order = 'create_date desc, id desc'
    _rec_name = 'name'
    # The view reads these columns of every queue line table: the ORM flushes
    # pending writes to them before it queries the view.
    _depends = {
        model_name: [
            'name', 'luumos_shopify_instance_id', 'direction', 'state', 'attempt',
            'last_error', 'last_run_at', 'next_run_at', 'external_id', 'res_model',
            'res_id', 'create_date',
        ]
        for model_name in LUUMOS_SHOPIFY_QUEUE_LINE_MODELS
    }

    name = fields.Char(readonly=True)
    queue = fields.Selection(LUUMOS_SHOPIFY_JOB_QUEUES, readonly=True)
    line_model = fields.Char(readonly=True)
    line_id = fields.Integer(readonly=True)
    luumos_shopify_instance_id = fields.Many2one(
        'luumos.shopify.instance', string='Store', readonly=True)
    company_id = fields.Many2one('res.company', readonly=True)
    direction = fields.Selection([
        ('inbound', 'Shopify → Odoo'),
        ('outbound', 'Odoo → Shopify'),
    ], readonly=True)
    state = fields.Selection([
        ('pending', 'Waiting'),
        ('claimed', 'Starting'),
        ('in_progress', 'Running'),
        ('retrying', 'Retrying'),
        ('done', 'Done'),
        ('dead_letter', 'Failed'),
        ('cancelled', 'Dismissed'),
        ('paused', 'Paused'),
    ], readonly=True)
    needs_attention = fields.Boolean(readonly=True)
    attempt = fields.Integer(string='Attempts', readonly=True)
    last_error = fields.Text(string='Error', readonly=True)
    last_run_at = fields.Datetime(string='Last Run', readonly=True)
    next_run_at = fields.Datetime(string='Next Run', readonly=True)
    external_id = fields.Char(string='Shopify ID', readonly=True)
    res_model = fields.Char(readonly=True)
    res_id = fields.Integer(readonly=True)
    create_date = fields.Datetime(string='Queued', readonly=True)

    @property
    def _table_sql(self):
        # Odoo 20 reads a query-backed model from _table_sql; the flush list
        # keeps the queue lines' pending writes visible to every search.
        to_flush = [self.env[model]._fields[name]
                    for model, names in self._depends.items() if model in self.env
                    for name in names]
        return SQL("(%s)", SQL(self._luumos_shopify_jobs_query()), to_flush=to_flush)

    def _luumos_shopify_jobs_query(self):
        selects = []
        for position, (model_name, (queue, _label)) in enumerate(
                zip(LUUMOS_SHOPIFY_QUEUE_LINE_MODELS, LUUMOS_SHOPIFY_JOB_QUEUES)):
            if model_name not in self.env:
                continue
            table = self.env[model_name]._table
            selects.append(f"""
                SELECT l.id * {LUUMOS_SHOPIFY_JOB_ID_FACTOR} + {position} AS id,
                       l.name, '{queue}' AS queue, '{model_name}' AS line_model,
                       l.id AS line_id, l.luumos_shopify_instance_id,
                       i.company_id, l.direction, l.state,
                       l.state IN {LUUMOS_SHOPIFY_ATTENTION_STATES} AS needs_attention,
                       l.attempt, l.last_error, l.last_run_at, l.next_run_at,
                       l.external_id, l.res_model, l.res_id,
                       l.create_date
                  FROM {table} l
                  JOIN luumos_shopify_instance i ON i.id = l.luumos_shopify_instance_id""")
        return ' UNION ALL '.join(selects)

    # ------------------------------------------------------------------ #
    #  Counts for the store form and the dashboard                         #
    # ------------------------------------------------------------------ #

    @api.model
    def _luumos_shopify_counts(self, instances):
        """``{instance_id: {'waiting': n, 'attention': n}}`` in one query."""
        counts = {inst.id: {'waiting': 0, 'attention': 0} for inst in instances}
        if not instances:
            return counts
        groups = self.sudo()._read_group(
            [('luumos_shopify_instance_id', 'in', instances.ids),
             ('state', 'in', LUUMOS_SHOPIFY_WAITING_STATES + LUUMOS_SHOPIFY_ATTENTION_STATES)],
            ['luumos_shopify_instance_id', 'state'], ['__count'])
        for instance, state, count in groups:
            key = 'attention' if state in LUUMOS_SHOPIFY_ATTENTION_STATES else 'waiting'
            counts[instance.id][key] += count
        return counts

    # ------------------------------------------------------------------ #
    #  Actions                                                             #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_lines(self):
        """The queue lines behind these rows, one recordset per queue model."""
        by_model = {}
        for job in self:
            by_model.setdefault(job.line_model, []).append(job.line_id)
        return [self.env[model].browse(ids).exists() for model, ids in by_model.items()]

    def action_luumos_shopify_open_line(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'res_model': self.line_model,
            'res_id': self.line_id,
            'view_mode': 'form',
            'target': 'current',
        }

    def action_luumos_shopify_retry(self):
        """Run the selected jobs again on the next drain.

        A failed line starts over with a fresh attempt count; a line that is
        still retrying runs now instead of waiting for its backoff.
        """
        retried = 0
        for lines in self._luumos_shopify_lines():
            failed = lines.filtered(lambda l: l.state in ('dead_letter', 'cancelled'))
            failed.action_luumos_shopify_replay()
            waiting = lines.filtered(lambda l: l.state in ('retrying', 'paused'))
            waiting.write({'state': 'pending', 'next_run_at': fields.Datetime.now()})
            touched = failed | waiting
            if touched:
                touched._luumos_shopify_request_drain()
            retried += len(touched)
        if not retried:
            raise UserError(_('Only failed, retrying, dismissed or paused jobs can be retried.'))
        self.invalidate_model()
        return self._luumos_shopify_notify(
            _('%s job(s) queued again. They run with the next pass of their '
              'queue, as long as its sync is on in Settings.') % retried)

    def action_luumos_shopify_dismiss(self):
        """Mark the selected jobs as handled without running them."""
        dismissed = 0
        for lines in self._luumos_shopify_lines():
            open_lines = lines.filtered(lambda l: l.state not in ('done', 'cancelled'))
            open_lines.write({'state': 'cancelled'})
            dismissed += len(open_lines)
        self.invalidate_model()
        return self._luumos_shopify_notify(_('%s job(s) dismissed.') % dismissed)

    def _luumos_shopify_notify(self, message):
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'message': message,
                'type': 'success',
                'next': {'type': 'ir.actions.client', 'tag': 'soft_reload'},
            },
        }
