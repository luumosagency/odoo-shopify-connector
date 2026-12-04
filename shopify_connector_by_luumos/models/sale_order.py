# -*- coding: utf-8 -*-
"""sale.order extensions for the Shopify connector.

Note on field naming: fields on STANDARD Odoo models use the `luumos_shopify_*` prefix
so they never collide with the bare `shopify_*` columns other Shopify
integrations commonly add to sale.order. Where such columns exist they are
read (never written) by the migration backfills on luumos.shopify.instance, always
behind a ``'shopify_order_id' in SaleOrder._fields`` guard because this module
does not depend on any other Shopify module.
"""
import json
import logging
import uuid
from contextlib import contextmanager

from markupsafe import Markup

from odoo import _, api, fields, models
from odoo.exceptions import UserError
from odoo.service.model import PG_CONCURRENCY_EXCEPTIONS_TO_RETRY
from odoo.tools import float_compare, float_is_zero

from .mixins.luumos_shopify_queue_constants import PRIORITY_CRON

_logger = logging.getLogger(__name__)

# Shopify financial statuses, normalised to lowercase snake_case. GraphQL
# (`displayFinancialStatus`) yields uppercase (PAID, PARTIALLY_PAID, …) while the
# REST/webhook shape yields lowercase (paid, partially_paid, …) — both fold onto
# these constants via `_luumos_shopify_normalise_financial_status`.
LUUMOS_SHOPIFY_STATUS_PAID = 'paid'
LUUMOS_SHOPIFY_STATUS_PARTIALLY_PAID = 'partially_paid'
LUUMOS_SHOPIFY_STATUS_PENDING = 'pending'
LUUMOS_SHOPIFY_STATUS_AUTHORIZED = 'authorized'
LUUMOS_SHOPIFY_STATUS_REFUNDED = 'refunded'
LUUMOS_SHOPIFY_STATUS_PARTIALLY_REFUNDED = 'partially_refunded'
LUUMOS_SHOPIFY_STATUS_VOIDED = 'voided'
LUUMOS_SHOPIFY_STATUS_EXPIRED = 'expired'

# Statuses that may produce an invoice when the gateway asks for one.
LUUMOS_SHOPIFY_INVOICEABLE_STATUSES = (LUUMOS_SHOPIFY_STATUS_PAID, LUUMOS_SHOPIFY_STATUS_PARTIALLY_PAID)

# Shopify order risk levels (RiskAssessmentResult), folded to the four buckets we
# store. Ranked so the most severe assessment wins when an order carries several.
LUUMOS_SHOPIFY_RISK_LEVELS = [('none', 'None'), ('low', 'Low'), ('medium', 'Medium'), ('high', 'High')]
LUUMOS_SHOPIFY_RISK_RANK = {'none': 0, 'low': 1, 'medium': 2, 'high': 3}

# A Shopify risk recommendation of ACCEPT (or an absent/NONE recommendation) means
# "not risky" — everything else (INVESTIGATE / CANCEL) holds the order for review.
# An order carrying no risks (the deprecated `order.risks` list was empty) is NOT
# risky, which maps onto the modern `NONE` recommendation.
LUUMOS_SHOPIFY_RISK_ACCEPT_RECOMMENDATIONS = ('accept', 'none')

# AUTO order EXPORT on confirmation is intentionally OFF. The outbound handler
# `luumos.shopify.order.queue.line._process_outbound` now EXISTS (it pushes newly-added
# order lines onto the Shopify order via an order edit), so an enqueued outbound
# line no longer dead-letters. But firing it automatically from `action_confirm`
# would try to export EVERY confirmed order — including orders we just imported
# FROM Shopify — so order export stays an EXPLICIT operation: the gear-menu action
# `action_luumos_shopify_export_order` and the manual-operation wizard. Flip this to True
# (and rely on `luumos_shopify_auto_sync_orders` + the `luumos_shopify_skip_outbound` import guard)
# only if auto-export-on-confirm is later desired.
LUUMOS_SHOPIFY_ORDER_EXPORT_ENABLED = False
# `payment_state` values that mean "nothing left to register".
LUUMOS_SHOPIFY_SETTLED_PAYMENT_STATES = ('paid', 'in_payment', 'reversed')


class SaleOrder(models.Model):
    _inherit = 'sale.order'

    luumos_shopify_instance_id = fields.Many2one(
        'luumos.shopify.instance', string='Shopify Instance (Connector)', index=True, copy=False,
    )
    luumos_shopify_external_id = fields.Char(string='Shopify Order GID', index=True, copy=False)
    luumos_shopify_order_number = fields.Char(string='Shopify Order Number (Connector)', copy=False)
    luumos_shopify_show_open_in_shopify = fields.Boolean(
        compute='_compute_luumos_shopify_show_open_in_shopify',
        help='Show the "Shopify" smart button. Only orders linked to Shopify '
             'through this connector carry it.',
    )
    luumos_shopify_financial_status = fields.Char(copy=False)
    luumos_shopify_fulfillment_status = fields.Char(copy=False)
    luumos_shopify_tags = fields.Char(copy=False)
    luumos_shopify_payment_gateway = fields.Char(copy=False)
    luumos_shopify_pay_later = fields.Boolean(
        string='Pay Later', copy=False, readonly=True,
        help='Created in Shopify with payment terms: no payment and no payment '
             'method at import. The customer pays by bank transfer.',
    )
    luumos_shopify_transaction_ids = fields.One2many(
        'luumos.shopify.order.transaction', 'order_id', string='Shopify Payments',
        readonly=True, copy=False,
        help="Shopify's own money movements on this order — what it says was "
             'taken, refunded or merely authorised, and whether each has gone '
             'through.',
    )
    luumos_shopify_fulfillment_order_ids = fields.One2many(
        'luumos.shopify.order.fulfillment.order', 'order_id',
        string='Shopify Deliveries', readonly=True, copy=False,
        help="Shopify's own account of what it expects to be shipped and from "
             'where — one operation per location, from checkout to close.',
    )
    luumos_shopify_fulfillment_ids = fields.One2many(
        'luumos.shopify.order.fulfillment', 'order_id', string='Shopify Shipments',
        readonly=True, copy=False,
        help="Shopify's own shipments for this order — what it says left, from "
             'where, with which tracking, and where the parcel has got to.',
    )
    luumos_shopify_return_ids = fields.One2many(
        'luumos.shopify.order.return', 'order_id', string='Shopify Returns',
        readonly=True, copy=False,
        help="Shopify's own returns on this order, and where each one stands: "
             'requested, open, closed, declined or cancelled.',
    )
    luumos_shopify_risk_level = fields.Selection(
        LUUMOS_SHOPIFY_RISK_LEVELS, string='Shopify Risk Level', copy=False,
        help="Shopify's fraud risk level for this order (most severe assessment), "
             'imported from the order risk assessment. Informational only.',
    )
    luumos_shopify_risk_recommendation = fields.Char(
        string='Shopify Risk Recommendation', copy=False,
        help="Shopify's order risk recommendation (accept / investigate / cancel / "
             'none). Anything other than accept/none holds the order out of the auto '
             'invoice/payment workflow for manual review.',
    )
    luumos_shopify_is_locked = fields.Boolean(
        compute='_luumos_shopify_compute_is_locked', store=True,
        help='True if the order date falls inside an active luumos.shopify.lock.period for '
             'this instance, or the order is cancelled / fully returned and the '
             'instance locks such orders.',
    )
    luumos_shopify_lock_reason = fields.Selection(
        [('period', 'Lock Period'),
         ('cancelled', 'Cancelled'),
         ('returned', 'Fully Returned')],
        string='Lock Reason', compute='_luumos_shopify_compute_is_locked', store=True,
    )
    luumos_shopify_initial_sync_date = fields.Datetime(
        string='Shopify Initial Sync', readonly=True, copy=False,
        help='When this order was first synced with Shopify (import or export).')
    luumos_shopify_last_sync_date = fields.Datetime(
        string='Shopify Last Sync', readonly=True, copy=False,
        help='Most recent successful sync of this order with Shopify.')
    # Badge keys / colours for the Records > Orders list.
    luumos_shopify_return_status = fields.Selection([
        ('NO_RETURN', 'No Return'),
        ('RETURN_REQUESTED', 'Return Requested'),
        ('IN_PROGRESS', 'In Progress'),
        ('RETURNED', 'Returned'),
    ], string='Shopify Return Status', compute='_luumos_shopify_compute_return_status',
        store=True, copy=False,
        help='Derived from the Shopify return transfers of this order '
             '(incoming pickings carrying a Shopify Return ID, cancelled ones '
             'ignored): none → No Return; open → Return Requested; some '
             'received → In Progress; all received → Returned.')

    # Nothing else checks that the tax Odoo computed equals the
    # tax Shopify charged the customer. A Selection rather than a boolean so the
    # Records > Orders list can tell "checked and fine" apart from "never
    # checked" — an order imported before this shipped is not a silent pass.
    luumos_shopify_tax_status = fields.Selection([
        ('not_checked', 'Not Checked'),
        ('match', 'Tax OK'),
        ('mismatch', 'Tax Mismatch'),
    ], string='Shopify Tax Check', default='not_checked', copy=False, index=True,
        help='Result of comparing the tax Odoo computed on this order against '
             'the tax lines Shopify sent. Mismatch holds the order out of the '
             'automatic invoice/payment workflow.')
    luumos_shopify_shipping_address_key = fields.Char(
        string='Shopify Delivery Address Key', readonly=True, copy=False,
        help='The delivery address Shopify last sent for this order, in a '
             'comparable form. An order edit that changes it moves the open '
             'deliveries to the new address; an address customer care changed '
             'in Odoo is not touched by later Shopify updates.')
    luumos_shopify_tax_mismatch_note = fields.Text(
        string='Shopify Tax Mismatch', readonly=True, copy=False,
        help='What differs between Odoo and Shopify, line by line. Empty when '
             'the check passed.')

    @api.depends('picking_ids.state', 'picking_ids.luumos_shopify_return_id')
    def _luumos_shopify_compute_return_status(self):
        for order in self:
            returns = order.picking_ids.filtered(
                lambda p: p.luumos_shopify_return_id and p.state != 'cancel')
            if not returns:
                status = 'NO_RETURN'
            elif all(p.state == 'done' for p in returns):
                status = 'RETURNED'
            elif any(p.state == 'done' for p in returns):
                status = 'IN_PROGRESS'
            else:
                status = 'RETURN_REQUESTED'
            order.luumos_shopify_return_status = status

    _sql_constraints = [
        ('luumos_shopify_external_id_uniq',
         'unique(luumos_shopify_instance_id, luumos_shopify_external_id)',
         'A sale order with this Shopify external ID already exists for this instance.'),
    ]

    @api.depends(
        'luumos_shopify_instance_id', 'date_order', 'state',
        # A period added, moved or switched off after the order was
        # saved must reach it — before, only orders written later saw it.
        'luumos_shopify_instance_id.lock_period_ids.active',
        'luumos_shopify_instance_id.lock_period_ids.date_from',
        'luumos_shopify_instance_id.lock_period_ids.date_to',
        'luumos_shopify_instance_id.luumos_shopify_lock_cancelled_orders',
        'luumos_shopify_instance_id.luumos_shopify_lock_returned_orders',
        'order_line.product_uom_qty', 'order_line.product_id',
        'order_line.display_type', 'picking_ids.state',
    )
    def _luumos_shopify_compute_is_locked(self):
        Period = self.env['luumos.shopify.lock.period']
        periods_by_instance = {}
        for instance in self.luumos_shopify_instance_id:
            periods_by_instance[instance.id] = [
                (p.date_from, p.date_to)
                for p in Period.search([('luumos_shopify_instance_id', '=', instance.id),
                                        ('active', '=', True)])]
        for order in self:
            order.luumos_shopify_lock_reason = order._luumos_shopify_lock_reason(
                periods_by_instance.get(order.luumos_shopify_instance_id.id, []))
            order.luumos_shopify_is_locked = bool(order.luumos_shopify_lock_reason)

    def _luumos_shopify_lock_reason(self, periods):
        """Why this order is locked, or False. A lock period wins."""
        self.ensure_one()
        instance = self.luumos_shopify_instance_id
        if not instance:
            return False
        if self.date_order:
            day = self.date_order.date()
            if any(date_from <= day <= date_to for date_from, date_to in periods):
                return 'period'
        if instance.luumos_shopify_lock_cancelled_orders and self.state == 'cancel':
            return 'cancelled'
        if instance.luumos_shopify_lock_returned_orders and self._luumos_shopify_is_fully_returned():
            return 'returned'
        return False

    def _luumos_shopify_is_fully_returned(self):
        """Every product line is offset by return lines and no transfer is open.

        Counted the way the return flow counts it (`_luumos_shopify_returnable_by_line`):
        a qty-2 line returned one unit at a time is returned only once
        both negative lines exist. Service lines (shipping, discounts) are not
        goods and never block it. An open transfer — the return receipt not yet
        validated, or a delivery still pending — means the return is not
        finished, so the lock starts when the last transfer is done.
        """
        self.ensure_one()
        if self.state == 'cancel':
            return False
        goods = self.order_line.filtered(
            lambda l: not l.display_type and l.product_id
            and l.product_id.type != 'service')
        if not goods.filtered(lambda l: l.product_uom_qty < 0):
            return False
        positive = goods.filtered(lambda l: l.product_uom_qty > 0)
        if not positive:
            return False
        remaining = self._luumos_shopify_returnable_by_line(goods)
        if any(remaining.get(l.id, 0.0) > 0 for l in positive):
            return False
        return all(p.state in ('done', 'cancel') for p in self.picking_ids)

    def _luumos_shopify_stamp_sync(self):
        """Record the initial (first time only) + last sync timestamps."""
        now = fields.Datetime.now()
        for rec in self:
            vals = {'luumos_shopify_last_sync_date': now}
            if not rec.luumos_shopify_initial_sync_date:
                vals['luumos_shopify_initial_sync_date'] = now
            rec.with_context(luumos_shopify_bypass_lock=True).write(vals)

    def write(self, vals):
        protected_fields = {
            'order_line', 'amount_total', 'partner_id',
            'pricelist_id', 'currency_id', 'date_order',
        }
        if not self.env.context.get('luumos_shopify_bypass_lock') and protected_fields & set(vals.keys()):
            blocked = ', '.join(sorted(protected_fields & set(vals.keys())))
            for order in self:
                if not order.luumos_shopify_is_locked:
                    continue
                if order.luumos_shopify_lock_reason == 'cancelled':
                    raise UserError(_(
                        'Order %(order)s is cancelled and locked. Edits to %(fields)s '
                        'are blocked. Set it to Quotation, or switch off "Lock '
                        'Cancelled Orders" (Shopify instance → Lock Periods).',
                        order=order.name, fields=blocked))
                if order.luumos_shopify_lock_reason == 'returned':
                    raise UserError(_(
                        'Order %(order)s is fully returned and locked. Edits to '
                        '%(fields)s are blocked. Switch off "Lock Returned Orders" '
                        '(Shopify instance → Lock Periods) to override.',
                        order=order.name, fields=blocked))
                raise UserError(_(
                    'Order %s is in a Shopify lock period. Edits to %s are blocked. '
                    'Adjust the lock period (Shopify → Lock Periods) to override.'
                ) % (order.name, blocked))
        return super().write(vals)

    luumos_shopify_pending_queue_count = fields.Integer(
        string='Pending Shopify Queue Lines',
        compute='_luumos_shopify_compute_pending_queue_count',
        help='Non-terminal Shopify order queue lines for this order '
             '(pending / claimed / retrying / paused).')

    @api.depends('luumos_shopify_external_id', 'luumos_shopify_instance_id')
    def _luumos_shopify_compute_pending_queue_count(self):
        Line = self.env['luumos.shopify.order.queue.line'].sudo()
        for order in self:
            count = 0
            if order.luumos_shopify_external_id and order.luumos_shopify_instance_id:
                count = Line.search_count([
                    ('luumos_shopify_instance_id', '=', order.luumos_shopify_instance_id.id),
                    ('external_id', '=', order.luumos_shopify_external_id),
                    ('state', 'in', ('pending', 'claimed', 'retrying', 'paused')),
                ])
            order.luumos_shopify_pending_queue_count = count

    def _luumos_shopify_pending_queue_lines(self):
        """Non-terminal order queue line(s) for the selected order(s)."""
        Line = self.env['luumos.shopify.order.queue.line'].sudo()
        gids = [g for g in self.mapped('luumos_shopify_external_id') if g]
        instances = self.mapped('luumos_shopify_instance_id').ids
        if not gids or not instances:
            return Line.browse()
        return Line.search([
            ('luumos_shopify_instance_id', 'in', instances),
            ('external_id', 'in', gids),
            ('state', 'in', ('pending', 'claimed', 'retrying', 'paused')),
        ])

    def action_luumos_shopify_process_queue(self):
        """Process this order's draft (non-terminal) Shopify queue line(s) now.

        Button shown on the order only while such lines exist
        (`luumos_shopify_pending_queue_count`). Runs them on demand via the queue line's
        own Process-Now path, then reloads so the result (and the button's
        disappearance) is reflected.
        """
        lines = self._luumos_shopify_pending_queue_lines()
        if not lines:
            raise UserError(_('No draft Shopify queue line to process for this order.'))
        lines.action_luumos_shopify_process_now()
        return {'type': 'ir.actions.client', 'tag': 'reload'}

    def action_luumos_shopify_sync_order(self):
        """Gear-menu action — manually re-import each order from Shopify.

        Enqueues a fresh inbound order queue line per selected order (the same
        work unit a webhook / the Manual Operation wizard would create), then
        opens the created line(s): one in its form, several in a scoped list.
        """
        Line = self.env['luumos.shopify.order.queue.line'].sudo()
        Queue = self.env['luumos.shopify.order.queue'].sudo()
        lines = Line.browse()
        for order in self:
            instance = order._luumos_shopify_resolve_instance()
            if not instance or not order.luumos_shopify_external_id:
                continue
            header = Queue.create({
                'luumos_shopify_instance_id': instance.id, 'trigger_source': 'manual',
            })
            line = Line._luumos_shopify_enqueue(
                instance, direction='inbound', external_id=order.luumos_shopify_external_id,
                trigger_source='manual', queue=header,
            )
            if not header.line_ids:
                header.unlink()
            if line:
                lines |= line
        if not lines:
            raise UserError(_(
                'No Shopify order to sync — the selected order(s) have no Shopify '
                'GID or resolvable active instance.'))
        action = {
            'type': 'ir.actions.act_window',
            'name': _('Shopify Order Queue'),
            'res_model': lines._name,
            'target': 'current',
        }
        if len(lines) == 1:
            action.update({'res_id': lines.id, 'view_mode': 'form'})
        else:
            action.update({'domain': [('id', 'in', lines.ids)], 'view_mode': 'list,form'})
        return action

    def action_luumos_shopify_export_order(self):
        """Gear-menu action — export newly-added order lines to Shopify.

        Enqueues a fresh OUTBOUND order queue line per selected order. Its
        ``_process_outbound`` diffs the order's lines against Shopify and pushes
        every product line not yet on Shopify onto the linked Shopify order via an
        order edit (the added products are CHARGED — no replacement discount).

        A DISTINCT ``source_event_id`` is minted per click so a repeat export does
        not collapse onto a prior (done) line — each press is genuinely new work
        (``_luumos_shopify_enqueue`` treats a truthy event id as one specific delivery).
        Opens the created line(s): one in its form, several in a scoped list.

        An order that already has an export WAITING is not queued again.
        Two lines queued for one order both diff the order against Shopify from
        the same un-mapped state, so both add the same product and the Shopify
        order ends up holding it twice. The handler claims what Shopify already
        has rather than adding it again, so the duplicate would not survive — but
        a second press is almost always impatience rather than new work, and the
        honest answer is to say the export is already queued.
        """
        Line = self.env['luumos.shopify.order.queue.line'].sudo()
        Queue = self.env['luumos.shopify.order.queue'].sudo()
        lines = Line.browse()
        waiting = []
        for order in self:
            instance = order._luumos_shopify_resolve_instance()
            if not instance or not order.luumos_shopify_external_id:
                continue
            if Line.search_count([
                ('res_model', '=', 'sale.order'), ('res_id', '=', order.id),
                ('direction', '=', 'outbound'),
                ('state', 'in', ('pending', 'claimed', 'in_progress', 'retrying')),
            ]):
                waiting.append(order.name)
                continue
            header = Queue.create({
                'luumos_shopify_instance_id': instance.id, 'trigger_source': 'manual',
            })
            line = Line._luumos_shopify_enqueue(
                instance, direction='outbound', res_model='sale.order',
                res_id=order.id, external_id=order.luumos_shopify_external_id,
                source_event_id='order-export:%s:%s' % (order.id, uuid.uuid4().hex),
                trigger_source='manual', queue=header,
            )
            if not header.line_ids:
                header.unlink()
            if line:
                lines |= line
        if not lines:
            if waiting:
                raise UserError(_(
                    'An export is already queued for %(orders)s — it has not been '
                    'processed yet. Wait for it to run (or process the queue) '
                    'instead of queueing a second one.'
                ) % {'orders': ', '.join(waiting)})
            raise UserError(_(
                'No Shopify order to export — the selected order(s) have no Shopify '
                'GID or resolvable active instance.'))
        action = {
            'type': 'ir.actions.act_window',
            'name': _('Shopify Order Queue'),
            'res_model': lines._name,
            'target': 'current',
        }
        if len(lines) == 1:
            action.update({'res_id': lines.id, 'view_mode': 'form'})
        else:
            action.update({'domain': [('id', 'in', lines.ids)], 'view_mode': 'list,form'})
        return action

    @api.depends('luumos_shopify_external_id')
    def _compute_luumos_shopify_show_open_in_shopify(self):
        for order in self:
            order.luumos_shopify_show_open_in_shopify = bool(
                order.luumos_shopify_external_id)

    def action_luumos_shopify_open_in_shopify(self):
        """Smart button — open this order in the Shopify admin, new tab.

        The numeric order id is the last part of the `luumos_shopify_external_id` GID
        ("gid://shopify/Order/1234567890" → "1234567890").
        """
        self.ensure_one()
        if not self.luumos_shopify_external_id:
            raise UserError(_(
                'Order "%s" is not linked to Shopify (no Shopify Order GID).')
                % self.display_name)
        instance = self._luumos_shopify_resolve_instance()
        if not instance or not instance.luumos_shopify_shop_domain:
            raise UserError(_(
                'Cannot resolve a Shopify shop domain for "%s". Set its Shopify '
                'Instance (with a shop domain).') % self.display_name)
        numeric_id = self.luumos_shopify_external_id.split('/')[-1]
        url = 'https://%s/admin/orders/%s' % (instance.luumos_shopify_shop_domain, numeric_id)
        return {'type': 'ir.actions.act_url', 'url': url, 'target': 'new'}

    def _luumos_shopify_resolve_instance(self):
        """Find the active luumos.shopify.instance an order should sync to.

        Returns a singleton instance recordset, or empty if the order is not
        Shopify-bound. Order is considered bound when:
        - It already has a luumos_shopify_instance_id, OR
        - It has a luumos_shopify_external_id, OR
        - It matches an instance's order-name prefix.
        """
        Instance = self.env['luumos.shopify.instance']
        if self.luumos_shopify_instance_id and self.luumos_shopify_instance_id.state == 'active':
            return self.luumos_shopify_instance_id
        candidates = Instance.search([
            ('state', '=', 'active'),
            ('company_id', '=', self.company_id.id),
        ])
        if not candidates:
            return Instance.browse()
        if self.luumos_shopify_external_id:
            for inst in candidates:
                if self.env['luumos.shopify.external.id']._luumos_shopify_resolve(
                    inst, 'order', self.luumos_shopify_external_id,
                ) == self:
                    return inst
        for inst in candidates:
            prefix = inst.luumos_shopify_order_name_prefix
            if prefix and self.name and self.name.startswith(prefix):
                return inst
        return Instance.browse()

    def _luumos_shopify_mark_cancelled_in_shopify(self):
        """Record that SHOPIFY has cancelled these orders.

        Call this only where Shopify's cancellation is confirmed: the inbound
        handler reading ``cancelledAt``, and the outbound cancel job once
        Shopify has stamped it. Deliberately NOT called from
        ``_luumos_shopify_cancel_to_credit_note`` — the Cancel in Shopify wizard runs
        that FIRST and enqueues the Shopify call afterwards, so at that moment
        the Shopify order is still open while the job is pending or has failed.
        """
        for order in self:
            if order.luumos_shopify_financial_status != 'Cancelled':
                order.sudo().write({'luumos_shopify_financial_status': 'Cancelled'})

    # ------------------------------------------------------------------ #
    #  Releasing the delivery's Shopify links                    #
    # ------------------------------------------------------------------ #
    #
    # A delivery outlives the order it shipped: cancelling an order cancels its
    # pickings but keeps them, deleting an order does not delete them at all,
    # and a VALIDATED one cannot be deleted even by hand. Left alone, the
    # Shopify fulfillment GID stays stamped on a delivery that answers to
    # nobody, and the next import of that same Shopify order walks into it —
    # the unique constraint on the mapper and an echo guard that matches the
    # wrong delivery. This module claims a GID exclusively, so it has to hand it
    # back.
    #
    # Scope is the fulfillment pair only, deliberately. A ``return`` link on a
    # picking is NOT re-created by an order reimport, so dropping it would
    # destroy the only record of which Shopify return that picking answers.

    _LUUMOS_SHOPIFY_DELIVERY_LINKS_RELEASED_ON_EXIT = ('fulfillment', 'fulfillment_order')

    def _luumos_shopify_release_delivery_links(self, reason):
        """Hand the Shopify fulfillment links on these orders' deliveries back.

        Clears the stamp fields and drops the mapper rows, so the Shopify
        objects are unclaimed and a later reimport links them to the delivery it
        creates. Never raises: an order has to stay cancellable (and deletable)
        even when the Shopify bookkeeping cannot be tidied.
        """
        Mapper = self.env['luumos.shopify.external.id'].sudo()
        for order in self:
            pickings = order.picking_ids
            if not pickings:
                continue
            try:
                with self.env.cr.savepoint():
                    rows = Mapper.search([
                        ('res_model', '=', 'stock.picking'),
                        ('res_id', 'in', pickings.ids),
                        ('external_type', 'in',
                         list(self._LUUMOS_SHOPIFY_DELIVERY_LINKS_RELEASED_ON_EXIT)),
                    ])
                    stamped = pickings.filtered(
                        lambda p: p.luumos_shopify_fulfillment_id or p.luumos_shopify_fulfillment_order_id)
                    if not rows and not stamped:
                        continue
                    released = sorted(
                        set(rows.mapped('external_id'))
                        | {gid for gid in stamped.mapped('luumos_shopify_fulfillment_id') if gid}
                    )
                    rows.unlink()
                    if stamped:
                        stamped.sudo().write({
                            'luumos_shopify_fulfillment_id': False,
                            'luumos_shopify_fulfillment_order_id': False,
                        })
                    _logger.info(
                        'shopify_connector_by_luumos: released Shopify fulfillment link(s) %s from '
                        'the deliveries of order %s (%s) — the Shopify objects are free '
                        'for a reimport to claim again.',
                        ', '.join(released) or '-', order.name, reason,
                    )
            except Exception:  # noqa: BLE001 — tidying must never block the order.
                _logger.exception(
                    'shopify_connector_by_luumos: could not release the Shopify fulfillment '
                    'links on the deliveries of order %s (%s).', order.name, reason,
                )

    def _action_cancel(self):
        """Odoo's documented post-cancel hook (``action_cancel`` may first open
        the mail wizard, so overriding that one would miss half the callers)."""
        result = super()._action_cancel()
        self._luumos_shopify_release_delivery_links('order cancelled')
        return result

    def unlink(self):
        # BEFORE the orders go — ``picking_ids`` walks the order lines, and the
        # deliveries themselves stay behind.
        self._luumos_shopify_release_delivery_links('order deleted')
        return super().unlink()

    # ------------------------------------------------------------------ #
    #  Deliveries at an external warehouse go first                      #
    # ------------------------------------------------------------------ #
    #
    # A delivery already sent to a warehouse (3PL) is cancelled there before
    # Odoo cancels or changes it; the warehouse may refuse once it is picking.
    # The warehouse side is a set of extension points on stock.picking
    # (``_luumos_shopify_3pl_*``), no-ops unless a bridge module implements them.

    _LUUMOS_SHOPIFY_CANCEL_ACTIVITY_PARAM = 'shopify_connector_by_luumos.cancel_activity_user_id'

    def _luumos_shopify_3pl_pickings(self, pickings):
        """The deliveries in ``pickings`` that are at an external warehouse."""
        return pickings.filtered(
            lambda p: p.state not in ('done', 'cancel') and p._luumos_shopify_3pl_applies())

    def _luumos_shopify_cancel_deliveries_first(self):
        """Cancel this order's open deliveries before the order itself.

        The deliveries at a warehouse are checked there before anything
        changes, then cancelled there and in Odoo. Returns ``(status,
        blocked)``:

        * ``'ok'``: every open delivery is cancelled, the order may follow;
        * ``'blocked'``: the warehouse refuses or cannot be reached for
          ``blocked`` ({picking: 'too_late'|'error'}); nothing was changed;
        * ``'partial'``: the warehouse changed status between the check and
          the cancel. The other deliveries are cancelled and must stay so;
          ``blocked`` stay open and the order must not be cancelled.
        """
        self.ensure_one()
        pickings = self.picking_ids.filtered(lambda p: p.state not in ('done', 'cancel'))
        if not pickings:
            return 'ok', {}
        status, blocked, _released = self._luumos_shopify_3pl_release_pickings(
            pickings, reason='Customer cancellation, Odoo %s' % self.name)
        if status == 'blocked':
            return 'blocked', blocked
        to_cancel = pickings - pickings.browse([p.id for p in blocked])
        if to_cancel:
            to_cancel.with_context(
                skip_cancel_activity=True, **to_cancel._luumos_shopify_3pl_skip_cancel_context(),
            ).action_cancel()
        return ('partial', blocked) if blocked else ('ok', {})

    def _luumos_shopify_3pl_release_pickings(self, pickings, reason=None):
        """Cancel ``pickings`` at their warehouse before Odoo changes them.

        All of them are checked first, so a refusal changes nothing. Returns
        ``(status, blocked, released)`` with status as in
        ``_luumos_shopify_cancel_deliveries_first``. ``released`` are the deliveries
        the warehouse cancelled: after a change that keeps them, hand them to
        ``_luumos_shopify_3pl_resend``.
        """
        at_3pl = self._luumos_shopify_3pl_pickings(pickings)
        released = self.env['stock.picking']
        if not at_3pl:
            return 'ok', {}, released
        blocked = at_3pl._luumos_shopify_3pl_cancel_blockers()
        if blocked:
            return 'blocked', blocked, released
        for picking in at_3pl:
            result = picking._luumos_shopify_3pl_try_cancel(reason=reason or (
                'Order changed, Odoo %s: the delivery is sent again with the '
                'remaining lines' % (picking.sale_id.name or picking.name)))
            if result in ('too_late', 'error'):
                blocked[picking] = result
            elif result == 'cancelled':
                released |= picking
        if blocked:
            return ('partial' if released else 'blocked'), blocked, released
        return 'ok', {}, released

    def _luumos_shopify_3pl_apply_change(self, pickings, apply):
        """Change this order while its deliveries in ``pickings`` are released.

        ``apply(context)`` makes the change, with ``context`` holding the
        bridge's skip keys. The deliveries the warehouse cancelled are sent
        again afterwards. Returns ``{}`` when the change was made, else the
        blocked deliveries (nothing changed).
        """
        self.ensure_one()
        status, blocked, released = self._luumos_shopify_3pl_release_pickings(pickings)
        if status == 'blocked':
            return blocked
        apply(pickings._luumos_shopify_3pl_skip_cancel_context())
        if released:
            released._luumos_shopify_3pl_resend()
        for picking in blocked:
            # Only after a status change between the check and the cancel:
            # the warehouse still has this delivery's old content.
            picking.message_post(
                body=_('The order changed, but the warehouse could not cancel this '
                       'delivery, so it still has the old content. Check it with '
                       'the warehouse.'),
                message_type='comment', subtype_xmlid='mail.mt_note')
        return {}

    @api.model
    def _luumos_shopify_3pl_blocked_message(self, blocked):
        pickings = self.env['stock.picking'].browse([p.id for p in blocked])
        return pickings._luumos_shopify_3pl_blocked_message(blocked)

    @api.model
    def _luumos_shopify_cancel_todo_users_setting(self):
        """The users set in Settings › Shopify › Cancel To-Dos For.

        Stored as comma-separated user ids in one parameter; a single id (the
        former one-user setting) reads the same. Archived or deleted users drop
        out.
        """
        raw = self.env['ir.config_parameter'].sudo().get_param(
            self._LUUMOS_SHOPIFY_CANCEL_ACTIVITY_PARAM) or ''
        ids = [int(part) for part in raw.split(',') if part.strip().isdigit()]
        return self.env['res.users'].browse(ids).exists().filtered('active')

    def _luumos_shopify_cancel_activity_users(self):
        """Who gets the To-Do when the warehouse is too late: every user set in Settings ›
        Shopify › Cancel To-Dos For, else the salesperson, else the current user."""
        return (self._luumos_shopify_cancel_todo_users_setting()
                or self.user_id or self.env.user)

    def _luumos_shopify_schedule_cancel_todo(self, summary, note):
        """One To-Do per Cancel To-Dos For user on this order."""
        activities = self.env['mail.activity']
        for user in self._luumos_shopify_cancel_activity_users():
            activities |= self.activity_schedule(
                'mail.mail_activity_data_todo',
                summary=summary,
                note=note,
                user_id=user.id,
            )
        return activities

    def _luumos_shopify_report_3pl_block(self, blocked, cancelling=False, summary=None, detail=None):
        """Chatter note + one open To-Do on the order when the warehouse kept a delivery.

        A repeated import of the same order must not stack notes and To-Dos:
        while one with the same summary is open, nothing is added.
        """
        self.ensure_one()
        message = self._luumos_shopify_3pl_blocked_message(blocked)
        too_late = any(result == 'too_late' for result in blocked.values())
        if summary is None:
            summary = (_('Not cancelled: the warehouse is already picking, use the return process')
                       if too_late else
                       _('Not cancelled: the warehouse could not be reached, cancel again later'))
        open_todo = self.activity_ids.filtered(lambda a: a.summary == summary)
        if open_todo:
            return open_todo
        body = Markup('<p>%s</p><p>%s</p>') % (
            detail or (_('The order was not cancelled.') if cancelling
                       else _('The order was not changed.')),
            message)
        self.message_post(body=body, message_type='comment',
                          subtype_xmlid='mail.mt_note')
        return self._luumos_shopify_schedule_cancel_todo(summary, body)

    def _luumos_shopify_cc_todo(self, summary, detail):
        """Chatter note + one open To-Do for CC on the order.

        Deduplicated on the summary: while a To-Do with the same summary is
        open, nothing is added, so a cron retrying every few minutes does not
        stack notes and To-Dos.
        """
        self.ensure_one()
        open_todo = self.activity_ids.filtered(lambda a: a.summary == summary)
        if open_todo:
            return open_todo
        body = Markup('<p>%s</p>') % detail
        self.message_post(body=body, message_type='comment',
                          subtype_xmlid='mail.mt_note')
        return self._luumos_shopify_schedule_cancel_todo(summary, body)

    def _luumos_shopify_lower_line_qty(self, line, vals, source):
        """Write a lower quantity coming from Shopify on ``line``."""
        return self._luumos_shopify_change_line_qty(line, vals, source)

    def _luumos_shopify_change_line_qty(self, line, vals, source):
        """Write a quantity coming from Shopify on ``line``, lower or higher.

        A delivery already at a warehouse is cancelled there and sent again
        with the new quantity. When the warehouse refuses (already picking) or
        cannot be reached, an import must not fail: the quantity stays, CC
        gets a To-Do, and False is returned.
        """
        self.ensure_one()
        writer = line.with_context(luumos_shopify_bypass_lock=True)
        old_qty = line.product_uom_qty
        new_qty = vals.get('product_uom_qty')
        pickings = line.move_ids.picking_id
        if (new_qty is not None and new_qty > old_qty
                and line.product_id.type == 'consu'):
            # Odoo adds the extra units to the open delivery.
            pickings |= self.picking_ids
        blocked = self._luumos_shopify_3pl_apply_change(
            pickings, lambda ctx: writer.with_context(**ctx).write(vals))
        if not blocked:
            return True
        lower = new_qty is not None and new_qty < old_qty
        message = self._luumos_shopify_3pl_blocked_message(blocked)
        _logger.info('shopify_connector_by_luumos: %s of %s on %s kept: %s',
                     source, line.product_id.display_name, self.name, message)
        text = (_('%(source)s lowers %(product)s to %(qty)s in Shopify, but Odoo '
                  'kept %(old)s because the warehouse could not change the delivery.')
                if lower else
                _('%(source)s raises %(product)s to %(qty)s in Shopify, but Odoo '
                  'kept %(old)s because the warehouse could not change the delivery. '
                  'Send the extra units separately.'))
        body = Markup('<p>%s</p><p>%s</p>') % (
            text % {'source': source, 'product': line.product_id.display_name,
                    'qty': new_qty, 'old': old_qty},
            message)
        self.message_post(body=body, message_type='comment',
                          subtype_xmlid='mail.mt_note')
        summary = (_('Shopify lowered a quantity that the warehouse still ships') if lower
                   else _('Shopify raised a quantity that the warehouse no longer takes'))
        if not self.activity_ids.filtered(lambda a: a.summary == summary):
            self._luumos_shopify_schedule_cancel_todo(summary, body)
        return False

    def _luumos_shopify_add_lines(self, commands, products, source):
        """Add order lines coming from Shopify (``commands``: ``(0, 0, vals)``).

        Like ``_luumos_shopify_change_line_qty``: a delivery already at a warehouse is
        sent again with the new lines; when the warehouse refuses, nothing is
        added and CC gets a To-Do.
        """
        self.ensure_one()
        writer = self.with_context(luumos_shopify_bypass_lock=True)
        pickings = (self.picking_ids if any(p.type == 'consu' for p in products)
                    else self.env['stock.picking'])
        blocked = self._luumos_shopify_3pl_apply_change(
            pickings, lambda ctx: writer.with_context(**ctx).write({'order_line': commands}))
        if not blocked:
            return True
        names = ', '.join(products.mapped('display_name'))
        message = self._luumos_shopify_3pl_blocked_message(blocked)
        _logger.info('shopify_connector_by_luumos: %s adding %s on %s refused: %s',
                     source, names, self.name, message)
        body = Markup('<p>%s</p><p>%s</p>') % (
            _('%(source)s adds %(products)s in Shopify, but Odoo did not add it '
              'because the warehouse could not change the delivery. Send it '
              'separately.') % {'source': source, 'products': names},
            message)
        self.message_post(body=body, message_type='comment',
                          subtype_xmlid='mail.mt_note')
        summary = _('Shopify added items that the warehouse no longer takes')
        if not self.activity_ids.filtered(lambda a: a.summary == summary):
            self._luumos_shopify_schedule_cancel_todo(summary, body)
        return False

    def _luumos_shopify_cancel_to_credit_note(self, reason=None, message=None):
        """Cancel a Shopify order in Odoo, reversing posted invoices to credit notes.

        When a Shopify order is cancelled, we mirror it in Odoo by

        * if any delivery is already ``done`` → do NOT cancel (goods shipped); just
          annotate the pickings and return False (the cancel can't be honoured
          cleanly);
        * else cancel the order, zero out shipping/delivery lines,
        * cancel any DRAFT invoices, and reverse any POSTED invoices into posted
          credit notes (``account.move.reversal`` → ``out_refund``).

        Returns True when the cancel was applied, False when it was blocked by an
        already-shipped delivery. Idempotent-ish: re-running on an already
        cancelled order is a no-op for the sale.order state.

        NOTE: this is exposed as a method rather than auto-fired from the order
        UPDATE path. Deciding a Shopify order is "cancelled" from a webhook/refetch
        requires reading ``cancelledAt`` / ``displayFinancial/FulfillmentStatus``
        and is destructive (it reverses accounting), so the order handler should
        call this explicitly once that cancellation signal is wired (see REPORT).
        """
        self.ensure_one()
        reason = reason or _('Cancelled in Shopify store')
        # ``message`` is what the invoices / pickings get on their chatter; the
        # inbound path keeps the Shopify-store wording, the Cancel in Shopify
        # wizard says who cancelled from Odoo and why.
        message = message or _('Order %s cancelled in the Shopify store.') % self.name
        reverse_date = fields.Datetime.now()

        # Goods already shipped → cannot cleanly cancel; annotate + bail.
        done_pickings = self.picking_ids.filtered(lambda p: p.state == 'done')
        if done_pickings:
            for picking in done_pickings:
                picking.message_post(
                    body=_('Order %s was cancelled in the Shopify store, but this '
                           'delivery is already done — not reversed.') % self.name)
            _logger.info(
                'shopify_connector_by_luumos: order %s cancelled in Shopify but has done '
                'deliveries — skipping Odoo cancel.', self.name)
            return False

        # Deliveries at a warehouse go first: it may already be picking them.
        # Callers that cannot take a UserError run this step themselves first;
        # here it is a no-op for them (no open delivery left).
        status, blocked = self._luumos_shopify_cancel_deliveries_first()
        if status == 'blocked':
            raise UserError(self._luumos_shopify_3pl_blocked_message(blocked))
        if status == 'partial':
            self._luumos_shopify_report_3pl_block(blocked, cancelling=True)
            return False

        # Cancel the order (bypass the interactive cancel warning).
        if self.state != 'cancel':
            self.with_context(disable_cancel_warning=True, luumos_shopify_bypass_lock=True).action_cancel()

        # Zero out shipping / delivery-service lines so no residual charge remains.
        delivery_lines = self.order_line.filtered(
            lambda l: l.product_id and l.product_id.type == 'service' and l.is_delivery
        ) if 'is_delivery' in self.order_line._fields else self.order_line.browse()
        if delivery_lines:
            delivery_lines.with_context(luumos_shopify_bypass_lock=True).write({'product_uom_qty': 0})

        # Draft invoices → cancel; posted invoices → reverse into posted credit notes.
        for invoice in self.invoice_ids.filtered(lambda i: i.state == 'draft'):
            invoice.message_post(body=message)
            invoice.button_cancel()

        posted = self.invoice_ids.filtered(
            lambda i: i.state == 'posted' and i.move_type == 'out_invoice')
        AccountMove = self.env['account.move']
        reversed_count = 0
        for invoice in posted:
            # IDEMPOTENCY (critical): Shopify RETRIES webhooks, and reversing a
            # posted invoice leaves that invoice 'posted' — so without this guard
            # a second delivery of orders/cancelled would mint a DUPLICATE credit
            # note. Skip any invoice that already has a reversal pointing at it.
            if AccountMove.sudo().search_count([('reversed_entry_id', '=', invoice.id)]):
                _logger.info(
                    'shopify_connector_by_luumos: invoice %s already reversed for order %s '
                    '— skipping duplicate credit note.', invoice.name, self.name)
                continue
            invoice.message_post(body=message)
            reversal = self.env['account.move.reversal'].with_context(
                active_model='account.move', active_ids=invoice.ids,
            ).create({
                'date': reverse_date.date(),
                'reason': reason,
                'journal_id': invoice.journal_id.id,
            })
            result = reversal.refund_moves()
            refund = self.env['account.move'].browse(result['res_id'])
            if refund.exists() and refund.state == 'draft':
                refund.auto_post = 'no'
                refund.action_post()
            reversed_count += 1

        self.write({'luumos_shopify_financial_status': 'Cancelled'})
        _logger.info('shopify_connector_by_luumos: order %s cancelled + invoices reversed (%d credit notes).',
                     self.name, reversed_count)
        return True

    # ------------------------------------------------------------------ #
    #  Order risk / fraud gate                                            #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_is_risky(self):
        """True when Shopify's risk recommendation holds the order for review.

        A risky order is still imported + confirmed, but EXCLUDED from the auto
        invoice/payment workflow. The 2024-04+ Admin API collapsed that list into a single
        ``order.risk.recommendation`` enum (``ACCEPT`` / ``INVESTIGATE`` /
        ``CANCEL`` / ``NONE``); ``luumos_shopify_risk_recommendation`` stores it lowercased.

        ``accept`` — and the ``none`` / empty case, meaning "order carries no
        risks" — are the ONLY non-risky recommendations; anything else is risky.
        """
        self.ensure_one()
        recommendation = (self.luumos_shopify_risk_recommendation or '').strip().lower()
        return bool(recommendation) and recommendation not in LUUMOS_SHOPIFY_RISK_ACCEPT_RECOMMENDATIONS

    def _luumos_shopify_hold_risky_for_review(self):
        """Risky-order path: CONFIRM the order but HOLD it out of invoice/payment.

        The gate the order queue calls instead of ``_luumos_shopify_apply_payment_workflow``
        when ``_luumos_shopify_is_risky()``. A risky order behaves exactly like a non-risky
        one UP TO confirmation — so it still imports + confirms — but
        the invoice/payment steps are skipped for manual fraud review. Reuses the
        workflow's own confirm step (``date_order`` preservation, outbound-skip,
        lock bypass, per-step savepoint) so nothing about the confirm diverges.

        Returns a summary dict with the same shape as the payment workflow.
        """
        self.ensure_one()
        summary = {
            'status': 'risky-held',
            'confirmed': False,
            'pickings_validated': 0,
            'invoices_posted': 0,
            'payments_registered': 0,
            'skipped': ['risky-hold-for-review'],
            'errors': [],
        }
        # Confirm only — no picking / invoice / payment. `_luumos_shopify_workflow_confirm`
        # is self-guarded (per-step savepoint), so a confirm failure can't roll
        # back or dead-letter the freshly imported order — except a Postgres
        # concurrency error, which re-raises so the queue line retries.
        self._luumos_shopify_workflow_confirm(summary)
        confirmed = self._luumos_shopify_workflow_is_confirmed(summary)
        if confirmed:
            log_text = _('Order %s flagged RISKY by Shopify (risk_level=%s, '
                         'recommendation=%s) — confirmed and HELD OUT of the auto '
                         'invoice/payment workflow for manual review.')
        else:
            log_text = _('Order %s flagged RISKY by Shopify (risk_level=%s, '
                         'recommendation=%s) — the confirm FAILED, so it is still a '
                         'draft: confirm it by hand. HELD OUT of the auto '
                         'invoice/payment workflow for manual review.')
        self._luumos_shopify_workflow_log(
            log_text % (self.name, self.luumos_shopify_risk_level or 'n/a',
                        self.luumos_shopify_risk_recommendation or 'n/a'),
            level='warning' if confirmed else 'error',
        )
        self._luumos_shopify_post_risky_review_note(confirmed=confirmed)
        _logger.info(
            'shopify_connector_by_luumos: order %s held for manual review — risky '
            '(risk_level=%s, recommendation=%s); auto invoice/payment skipped.',
            self.name, self.luumos_shopify_risk_level or 'n/a',
            self.luumos_shopify_risk_recommendation or 'n/a',
        )
        return summary

    def _luumos_shopify_post_risky_review_note(self, confirmed=True):
        """Best-effort chatter note flagging the order for manual fraud review.

        ``confirmed`` False means the confirm step failed: the note then says the
        order is still a draft instead of claiming it was confirmed.
        Never raises: a messaging failure must not dead-letter the order line.
        """
        self.ensure_one()
        if confirmed:
            body = _('Shopify flagged this order as RISKY (risk level: %s, '
                     'recommendation: %s). It has been confirmed but held out of '
                     'the automatic invoice/payment workflow — please review '
                     'before invoicing.')
        else:
            body = _('Shopify flagged this order as RISKY (risk level: %s, '
                     'recommendation: %s). The automatic confirm FAILED, so it is '
                     'still a draft — confirm it by hand. It is held out of the '
                     'automatic invoice/payment workflow — please review before '
                     'invoicing.')
        try:
            with self.env.cr.savepoint():
                self.message_post(
                    body=body % (self.luumos_shopify_risk_level or 'n/a',
                                 self.luumos_shopify_risk_recommendation or 'n/a'),
                )
        except Exception:  # noqa: BLE001 — a review note must never break import.
            _logger.exception(
                'shopify_connector_by_luumos: could not post risky-order review note on %s.',
                self.name,
            )
        return True

    # ------------------------------------------------------------------ #
    #  Tax verification gate                                     #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_hold_tax_mismatch_for_review(self):
        """Tax-mismatch path: CONFIRM the order but HOLD it out of invoice/payment.

        Same shape as ``_luumos_shopify_hold_risky_for_review`` and for the same reason:
        the goods still have to ship, so the order imports and confirms, but an
        invoice is a tax document and must not be raised automatically from
        figures we have just proven do not agree with what the customer was
        charged. A member of staff fixes the tax mapping (or the tax code on the
        Odoo tax) and invoices by hand.

        Returns a summary dict with the same shape as the payment workflow.
        """
        self.ensure_one()
        summary = {
            'status': 'tax-mismatch-held',
            'confirmed': False,
            'pickings_validated': 0,
            'invoices_posted': 0,
            'payments_registered': 0,
            'skipped': ['tax-mismatch-hold-for-review'],
            'errors': [],
        }
        self._luumos_shopify_workflow_confirm(summary)
        confirmed = self._luumos_shopify_workflow_is_confirmed(summary)
        if confirmed:
            log_text = _('Order %s: Odoo tax does not match what Shopify charged — '
                         'confirmed and HELD OUT of the auto invoice/payment '
                         'workflow. %s')
        else:
            log_text = _('Order %s: Odoo tax does not match what Shopify charged — '
                         'the confirm FAILED, so it is still a draft: confirm it by '
                         'hand. HELD OUT of the auto invoice/payment workflow. %s')
        self._luumos_shopify_workflow_log(
            log_text % (self.name, self.luumos_shopify_tax_mismatch_note or ''),
            level='warning' if confirmed else 'error',
        )
        self._luumos_shopify_post_tax_mismatch_note(confirmed=confirmed)
        _logger.warning(
            'shopify_connector_by_luumos: order %s held for tax review; auto invoice/payment '
            'skipped. %s', self.name, self.luumos_shopify_tax_mismatch_note or '',
        )
        return summary

    def _luumos_shopify_is_tax_held(self):
        """True while the order is flagged as a tax mismatch and the hold is on.

        The UPDATE path asks this before re-running the payment workflow: the
        CREATE path decided to hold the order, so a later Shopify update (paid,
        fulfilled, edited) must not invoice it behind the hold.
        """
        self.ensure_one()
        return (self.luumos_shopify_tax_status == 'mismatch'
                and bool(self.luumos_shopify_instance_id.luumos_shopify_hold_on_tax_mismatch))

    def _luumos_shopify_keep_tax_hold(self):
        """UPDATE path for a tax-held order: confirm a draft, never invoice.

        No repeat chatter note — the hold note was posted when the order was
        imported. Staff invoice by hand once the tax is sorted.
        """
        self.ensure_one()
        summary = {
            'status': 'tax-mismatch-held',
            'confirmed': False,
            'pickings_validated': 0,
            'invoices_posted': 0,
            'payments_registered': 0,
            'skipped': ['tax-mismatch-hold-for-review'],
            'errors': [],
        }
        self._luumos_shopify_workflow_confirm(summary)
        _logger.info(
            'shopify_connector_by_luumos: order %s update — still held for tax review; '
            'auto invoice/payment skipped.', self.name,
        )
        return summary

    def _luumos_shopify_post_tax_mismatch_note(self, confirmed=True):
        """Best-effort chatter note describing the tax mismatch.

        ``confirmed`` False means the confirm step failed: the note then says the
        order is still a draft instead of claiming it was confirmed.
        Never raises: a messaging failure must not dead-letter the order line.
        """
        self.ensure_one()
        if confirmed:
            body = _('The tax Odoo computed on this order does not match the '
                     'tax Shopify charged. It has been confirmed but held out '
                     'of the automatic invoice/payment workflow — check the '
                     'tax mapping before invoicing.\n\n%s')
        else:
            body = _('The tax Odoo computed on this order does not match the '
                     'tax Shopify charged. The automatic confirm FAILED, so it is '
                     'still a draft — confirm it by hand. It is held out of the '
                     'automatic invoice/payment workflow — check the tax mapping '
                     'before invoicing.\n\n%s')
        try:
            with self.env.cr.savepoint():
                self.message_post(
                    body=body % (self.luumos_shopify_tax_mismatch_note or ''),
                )
        except Exception:  # noqa: BLE001 — a review note must never break import.
            _logger.exception(
                'shopify_connector_by_luumos: could not post tax-mismatch note on %s.',
                self.name,
            )
        return True

    # ------------------------------------------------------------------ #
    #  Payment posting / auto-workflow                                    #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _luumos_shopify_normalise_financial_status(financial_status):
        """Fold a Shopify financial status onto the lowercase snake_case form.

        Accepts the GraphQL enum shape (``PAID``, ``PARTIALLY_PAID``) and the
        webhook/REST shape (``paid``, ``partially_paid``), plus hyphenated
        variants. Returns ``''`` when the status is absent.
        """
        return (financial_status or '').strip().lower().replace('-', '_')

    @staticmethod
    def _luumos_shopify_workflow_is_confirmed(summary):
        """True when the workflow confirmed the order, or found it confirmed."""
        return bool(summary.get('confirmed')) or 'already-confirmed' in summary.get('skipped', [])

    @contextmanager
    def _luumos_shopify_workflow_step(self, summary, step):
        """Run one workflow step inside its own savepoint, never propagating.

        Each step of ``_luumos_shopify_apply_payment_workflow`` is individually guarded:
        a failure to (say) validate the picking must not prevent the invoice from
        being created, and must never roll back the successfully imported order.
        Failures are recorded on ``summary['errors']`` and logged.

        The one exception is a Postgres concurrency error (serialization
        failure, deadlock, lock not available — another transaction touched
        the same rows). It is transient, but retrying inside this transaction
        is pointless because its snapshot is stale. So it re-raises after the
        savepoint rollback: the queue line rolls the whole import back and
        retries it in a fresh transaction, instead of leaving the order
        silently in draft.
        """
        try:
            with self.env.cr.savepoint():
                yield
        except PG_CONCURRENCY_EXCEPTIONS_TO_RETRY as exc:
            _logger.warning(
                'shopify_connector_by_luumos: payment workflow step "%s" on order %s hit a '
                'concurrency error (%s) — re-raising so the queue line retries.',
                step, self.name, exc,
            )
            raise
        except Exception as exc:  # noqa: BLE001 — deliberate: never re-raise.
            summary['errors'].append('%s: %s' % (step, exc))
            _logger.exception(
                'shopify_connector_by_luumos: payment workflow step "%s" failed on order %s.',
                step, self.name,
            )
            self._luumos_shopify_workflow_log(
                _('Payment workflow step "%s" failed on %s') % (step, self.name),
                level='error', message=str(exc),
            )

    def _luumos_shopify_workflow_log(self, summary_text, level='info', message=None):
        """Best-effort ``luumos.shopify.log`` entry; silent when the order has no instance.

        ``luumos.shopify.log.luumos_shopify_instance_id`` is required, so an order without an
        instance (a manual order, or a test fixture) simply skips the log rather
        than raising inside an error handler.
        """
        self.ensure_one()
        instance = self.luumos_shopify_instance_id
        if not instance:
            return False
        try:
            with self.env.cr.savepoint():
                return self.env['luumos.shopify.log'].sudo()._luumos_shopify_log(
                    instance, summary_text, level=level,
                    direction='inbound', message=message,
                )
        except Exception:  # noqa: BLE001 — logging must never break the flow.
            _logger.exception('shopify_connector_by_luumos: could not write luumos.shopify.log entry.')
            return False

    def _luumos_shopify_apply_payment_workflow(self, gateway, financial_status, transactions=None):
        """Drive confirm → picking → invoice → payment from the gateway mapping.

        This is the consumer the ``luumos.shopify.payment.gateway`` mapping was built for:
        ``auto_validate_picking``, ``auto_create_invoice``, ``journal_id`` and
        ``payment_method_line_id`` finally do something. Called from the order
        CREATE path right after the rounding reconciliation.

        Status → action matrix (status normalised case-insensitively):

        ============================  =========  =======  =======  =======
        financial status              confirm    picking  invoice  payment
        ============================  =========  =======  =======  =======
        paid                          yes        flag     flag     yes
        partially_paid                yes        flag     flag     NO (manual)
        pending / authorized          yes        flag     no       no
        refunded / partially_refunded yes        flag     no       no
        voided / expired              yes        flag     no       no
        (unknown / empty)             yes        flag     no       no
        ============================  =========  =======  =======  =======

        "flag" = only when the gateway mapping enables it; "yes" in the invoice
        column additionally requires ``auto_create_invoice``.

        ROBUSTNESS: the whole body runs inside a savepoint and swallows every
        exception (each step additionally inside its own nested savepoint). A
        payment or accounting failure must NEVER roll back — or dead-letter — an
        order that was otherwise imported cleanly; the failure is recorded on
        ``luumos.shopify.log`` and the order is left for manual follow-up.

        IDEMPOTENCY: re-running is safe. Confirm is skipped unless the order is
        draft/sent, done/cancelled pickings are skipped, an order that already has
        a non-cancelled customer invoice is never invoiced again, and invoices
        whose ``payment_state`` is already settled (or whose residual is zero) are
        never paid again.

        Returns a summary dict (also handy for tests)::

            {'status': 'paid', 'confirmed': True, 'pickings_validated': 1,
             'invoices_posted': 1, 'payments_registered': 1,
             'skipped': [...], 'errors': [...]}
        """
        self.ensure_one()
        status = self._luumos_shopify_normalise_financial_status(financial_status)
        summary = {
            'status': status,
            'confirmed': False,
            'pickings_validated': 0,
            'invoices_posted': 0,
            'payments_registered': 0,
            'skipped': [],
            'errors': [],
        }

        # Confirm ALWAYS — confirmation needs no gateway mapping. Own savepoint
        # so a confirm failure can't roll back the freshly imported order.
        try:
            with self.env.cr.savepoint():
                self._luumos_shopify_workflow_confirm(summary)
        except PG_CONCURRENCY_EXCEPTIONS_TO_RETRY:
            raise  # transient — the queue line retries the import.
        except Exception as exc:  # noqa: BLE001 — deliberate: never re-raise.
            summary['errors'].append(str(exc))
            _logger.exception('shopify_connector_by_luumos: order confirm failed on %s.', self.name)

        if not gateway and self._luumos_shopify_is_free_order(status):
            # A fully discounted order is never charged, so Shopify reports no
            # payment gateway for it and never will — there was no tender. The
            # order was therefore confirmed and left un-invoiced forever
            #. Invoice it: it IS paid, its residual is already zero, so
            # there is nothing for the payment step to do and no journal to need.
            summary['skipped'].append('free-order-no-gateway')
            try:
                with self.env.cr.savepoint():
                    self._luumos_shopify_workflow_invoice(gateway, status, summary)
            except PG_CONCURRENCY_EXCEPTIONS_TO_RETRY:
                raise  # transient — the queue line retries the import.
            except Exception as exc:  # noqa: BLE001 — deliberate: never re-raise.
                summary['errors'].append(str(exc))
                _logger.exception(
                    'shopify_connector_by_luumos: free-order invoicing failed on %s.', self.name)
                self._luumos_shopify_workflow_log(
                    _('Invoicing the fully discounted order %s failed') % self.name,
                    level='error', message=str(exc),
                )
            else:
                _logger.info(
                    'shopify_connector_by_luumos: order %s is fully discounted (total 0, '
                    'status=%s) — invoiced with no gateway mapping: %s',
                    self.name, status or 'unknown', summary,
                )
            return summary

        if not gateway and self._luumos_shopify_pay_later_applies(status):
            # A pay-later order has no gateway until it is paid, so there is
            # no mapping to route it. It is invoiced now; the bank transfer is
            # reconciled in Odoo and marks the order paid in Shopify.
            summary['skipped'].append('pay-later-no-gateway')
            try:
                with self.env.cr.savepoint():
                    self._luumos_shopify_workflow_invoice(gateway, status, summary, pay_later=True)
            except PG_CONCURRENCY_EXCEPTIONS_TO_RETRY:
                raise  # transient — the queue line retries the import.
            except Exception as exc:  # noqa: BLE001 — deliberate: never re-raise.
                summary['errors'].append(str(exc))
                _logger.exception(
                    'shopify_connector_by_luumos: pay-later invoicing failed on %s.', self.name)
                self._luumos_shopify_workflow_log(
                    _('Invoicing the pay-later order %s failed') % self.name,
                    level='error', message=str(exc),
                )
            return summary

        if not gateway:
            # Confirmed, but auto invoice + payment need the gateway → journal
            # mapping — skip them and tell the operator how to enable them.
            summary['skipped'].append('no-gateway-mapping')
            _logger.info(
                'shopify_connector_by_luumos: order %s confirmed but not invoiced — no '
                'payment-gateway mapping (financial status=%s).',
                self.name, status or 'unknown',
            )
            self._luumos_shopify_workflow_log(
                _('Order %s confirmed, but NOT invoiced: no payment-gateway '
                  'mapping for its Shopify gateway. Add one under Shopify → '
                  'Mappings → Payment Gateways (with a journal + "Auto-create '
                  'Invoice") to enable automatic invoicing and payment.') % self.name,
                level='warning',
            )
            return summary

        # Gateway present → picking / invoice / payment.
        try:
            with self.env.cr.savepoint():
                self._luumos_shopify_workflow_validate_picking(gateway, summary)
                moves = self._luumos_shopify_workflow_invoice(gateway, status, summary)
                self._luumos_shopify_workflow_register_payment(
                    gateway, status, moves, summary, transactions=transactions)
        except PG_CONCURRENCY_EXCEPTIONS_TO_RETRY:
            raise  # transient — the queue line retries the import.
        except Exception as exc:  # noqa: BLE001 — deliberate: never re-raise.
            summary['errors'].append(str(exc))
            _logger.exception(
                'shopify_connector_by_luumos: payment workflow failed on order %s '
                '(gateway=%s, status=%s) — order import kept.',
                self.name, gateway.luumos_shopify_gateway_code, status,
            )
            self._luumos_shopify_workflow_log(
                _('Payment workflow failed on %s') % self.name,
                level='error', message=str(exc),
            )
            return summary

        _logger.info(
            'shopify_connector_by_luumos: payment workflow on %s (gateway=%s, status=%s) → %s',
            self.name, gateway.luumos_shopify_gateway_code, status or 'unknown', summary,
        )
        return summary

    def _luumos_shopify_pay_later_applies(self, status):
        """True for a pay-later order still pending, on an instance that invoices
        them."""
        self.ensure_one()
        return bool(
            self.luumos_shopify_pay_later
            and status == LUUMOS_SHOPIFY_STATUS_PENDING
            and self.luumos_shopify_instance_id.luumos_shopify_pay_later_sync)

    def _luumos_shopify_pay_later_paid_in_odoo(self, gateway):
        """True when a pay-later order's Shopify payment is the manual record
        of a payment Odoo books itself."""
        self.ensure_one()
        return bool(
            self.luumos_shopify_pay_later
            and self.luumos_shopify_instance_id.luumos_shopify_pay_later_sync
            and (gateway.luumos_shopify_gateway_code or '').strip().lower() == 'manual')

    def _luumos_shopify_mark_paid_due(self):
        """True when this pay-later order is paid in Odoo but not in Shopify.

        Every customer invoice must be settled: a partial payment leaves the
        Shopify order pending.
        """
        self.ensure_one()
        if not (self.luumos_shopify_pay_later and self.luumos_shopify_external_id
                and self.luumos_shopify_instance_id.luumos_shopify_pay_later_sync):
            return False
        if (self.luumos_shopify_financial_status or '').lower() not in (
                LUUMOS_SHOPIFY_STATUS_PENDING, LUUMOS_SHOPIFY_STATUS_PARTIALLY_PAID):
            return False
        invoices = self.invoice_ids.filtered(
            lambda m: m.move_type == 'out_invoice' and m.state == 'posted')
        return bool(invoices) and all(
            m.payment_state in LUUMOS_SHOPIFY_SETTLED_PAYMENT_STATES for m in invoices)

    def _luumos_shopify_settlement_partial_ids(self):
        """Ids of the reconciliations that settle this order's invoices."""
        self.ensure_one()
        lines = self.invoice_ids.filtered(
            lambda m: m.move_type == 'out_invoice' and m.state == 'posted').line_ids
        return (lines.matched_credit_ids | lines.matched_debit_ids).ids

    def _luumos_shopify_enqueue_mark_paid(self):
        """Queue the Shopify mark-as-paid of each order that is due."""
        Line = self.env['luumos.shopify.order.queue.line'].sudo()
        lines = Line.browse()
        for order in self.filtered(lambda o: o._luumos_shopify_mark_paid_due()):
            lines |= Line._luumos_shopify_enqueue(
                order.luumos_shopify_instance_id,
                direction='outbound',
                res_model='sale.order',
                res_id=order.id,
                external_id=order.luumos_shopify_external_id,
                payload={'operation': 'mark_paid'},
                trigger_source='hook',
                # One line per settlement: a later re-reconciliation has new
                # partials, so it is new work, not a repeat of a done line.
                source_event_id='op:mark_paid:%s:%s' % (
                    order.id, max(order._luumos_shopify_settlement_partial_ids() or [0])),
            )
        return lines

    def _luumos_shopify_is_free_order(self, status):
        """True for a PAID order with nothing to charge — a 100% discount.

        Shopify reports no payment gateway on an order it never charged: a
        100%-off code, a staff or gift order, a cart fully covered by a
        discount. The workflow routes invoicing through the gateway mapping, so
        such an order confirmed and then stopped, with no mapping to add that
        would ever fix it.

        Deliberately narrow — zero total AND Shopify saying `paid`. An order
        whose total came out zero because the import mispriced it would not be
        `paid` at zero: the rounding reconciliation runs first and lifts Odoo's
        total to the figure the customer was actually charged, so a zero total
        beside a `paid` status is a genuinely free order.
        """
        self.ensure_one()
        if status != LUUMOS_SHOPIFY_STATUS_PAID:
            return False
        currency = self.currency_id or self.company_id.currency_id
        return bool(currency) and currency.is_zero(self.amount_total)

    def _luumos_shopify_workflow_confirm(self, summary):
        """Step a — confirm a draft/sent order.

        ``luumos_shopify_skip_outbound`` stops ``action_confirm`` from enqueuing an
        outbound order line (there is no outbound handler yet, so those lines
        dead-letter); ``luumos_shopify_bypass_lock`` keeps a lock period from blocking the
        confirmation writes.
        """
        if self.state not in ('draft', 'sent'):
            summary['skipped'].append('already-confirmed')
            return
        with self._luumos_shopify_workflow_step(summary, 'confirm'):
            # Odoo's _prepare_confirmation_values() stamps date_order = now() on
            # confirmation, which would overwrite the real Shopify order date on
            # an imported (possibly historical) order. Snapshot and restore it.
            original_date_order = self.date_order
            self.with_context(
                luumos_shopify_skip_outbound=True, luumos_shopify_bypass_lock=True,
            ).action_confirm()
            if original_date_order and self.date_order != original_date_order:
                self.with_context(luumos_shopify_bypass_lock=True).write({
                    'date_order': original_date_order,
                })
            summary['confirmed'] = True

    def _luumos_shopify_workflow_validate_picking(self, gateway, summary):
        """Step b — validate outgoing pickings when the gateway asks for it.

        Conservative on purpose: only outgoing pickings that are neither ``done``
        nor ``cancel`` are touched, quantities are set from the demand, and a
        backorder/immediate-transfer wizard returned by ``button_validate`` is
        processed rather than left dangling. Each picking is guarded separately so
        one stuck delivery doesn't block the rest.
        """
        if not gateway.auto_validate_picking:
            summary['skipped'].append('auto_validate_picking-off')
            return
        pickings = self.picking_ids.filtered(
            lambda p: p.state not in ('done', 'cancel')
            and p.picking_type_id.code == 'outgoing'
        )
        if not pickings:
            summary['skipped'].append('no-open-outgoing-picking')
            return
        for picking in pickings:
            with self._luumos_shopify_workflow_step(summary, 'picking:%s' % picking.name):
                picking.action_assign()
                for move in picking.move_ids:
                    if move.state in ('done', 'cancel'):
                        continue
                    if 'quantity' in move._fields and not move.quantity:
                        move.quantity = move.product_uom_qty
                    if 'picked' in move._fields:
                        move.picked = True
                result = picking.button_validate()
                # Odoo returns an act_window dict for the backorder / immediate
                # transfer confirmation wizards — process it so the transfer lands.
                if isinstance(result, dict) and result.get('res_model'):
                    wizard = self.env[result['res_model']].with_context(
                        **(result.get('context') or {})
                    ).create({})
                    if hasattr(wizard, 'process'):
                        wizard.process()
                if picking.state == 'done':
                    summary['pickings_validated'] += 1

    def _luumos_shopify_workflow_invoice(self, gateway, status, summary, pay_later=False):
        """Step c — create + post the customer invoice.

        Only for ``paid`` / ``partially_paid`` and only when the gateway enables
        ``auto_create_invoice``. Bills whatever is still TO INVOICE: on first run
        that is the whole order; after a Shopify order edit RAISES a quantity
        an already-invoiced order has a delta to bill, so we post
        a SECOND invoice for just that delta. Idempotent: guarding on
        ``invoice_status == 'to invoice'`` means ``_create_invoices`` is never
        called with nothing to bill (it raises otherwise) and a replay of a
        fully-invoiced order is a no-op — it just reuses the posted invoice(s) for
        the payment step. Returns the posted ``account.move`` recordset step d
        registers payment against.
        """
        Move = self.env['account.move']
        # A free order has NO gateway, so there is no mapping flag to honour and
        # the caller's free-order branch is the authority. A mapping
        # that exists and says no still means no.
        free_order = not gateway and self._luumos_shopify_is_free_order(status)
        if not gateway.auto_create_invoice and not free_order and not pay_later:
            summary['skipped'].append('auto_create_invoice-off')
            return Move.browse()
        # A pay-later order is invoiced while still pending.
        if status not in LUUMOS_SHOPIFY_INVOICEABLE_STATUSES and not pay_later:
            summary['skipped'].append('status-not-invoiceable:%s' % (status or 'unknown'))
            return Move.browse()

        existing = self.invoice_ids.filtered(
            lambda m: m.move_type == 'out_invoice' and m.state != 'cancel')
        # `_create_invoices` only ever bills the un-invoiced quantity, so the
        # `invoice_status` guard both prevents a "nothing to invoice" error and
        # lets a Way-b quantity increase book its delta invoice.
        if (self.invoice_status == 'to invoice' and existing
                and self._luumos_shopify_reinvoice_is_credit_note_echo()):
            # A credit note took the quantity back and Shopify took no more
            # money: billing it again doubles the revenue and books a payment
            # that never happened.
            summary['skipped'].append('reinvoice-after-credit-note')
            self._luumos_shopify_report_reinvoice_blocked()
            new_moves = Move.browse()
        elif self.invoice_status == 'to invoice':
            with self._luumos_shopify_workflow_step(summary, 'create-invoice'):
                new_moves = self._create_invoices()
        else:
            if existing:
                summary['skipped'].append('invoice-already-complete')
            new_moves = Move.browse()

        moves = existing | new_moves
        for move in moves.filtered(lambda m: m.state == 'draft'):
            with self._luumos_shopify_workflow_step(summary, 'post-invoice:%s' % (move.name or move.id)):
                move.action_post()
                summary['invoices_posted'] += 1
        return moves.filtered(lambda m: m.state == 'posted')

    def _luumos_shopify_reinvoice_is_credit_note_echo(self):
        """True when the order is "to invoice" only because of a credit note.

        A credit note written on an order line lowers its invoiced quantity,
        so the line reads "to invoice" again although nothing new was sold.
        That is the case when every open line was already billed in full by a
        posted invoice, and Shopify did not take the money a second invoice
        would stand for. A raised quantity has unbilled quantity and
        is not held back; neither is a line that was removed and added again,
        because Shopify charged for it.
        """
        self.ensure_one()
        lines = self.order_line.filtered(
            lambda l: not l.display_type and l.qty_to_invoice > 0)
        if not lines:
            return False
        rounding = self.currency_id.rounding or 0.01
        to_bill = 0.0
        for line in lines:
            billed = sum(line.invoice_lines.filtered(
                lambda il: il.move_id.state == 'posted'
                and il.move_id.move_type == 'out_invoice').mapped('quantity'))
            if float_compare(billed, line.product_uom_qty,
                             precision_rounding=line.product_uom.rounding) < 0:
                return False
            if line.product_uom_qty:
                to_bill += line.price_total * line.qty_to_invoice / line.product_uom_qty
        received = self._luumos_shopify_net_received()
        if received is None:
            return True
        posted = self.invoice_ids.filtered(lambda m: m.state == 'posted')
        invoiced = (
            sum(posted.filtered(lambda m: m.move_type == 'out_invoice').mapped('amount_total'))
            - sum(posted.filtered(lambda m: m.move_type == 'out_refund').mapped('amount_total')))
        return float_compare(invoiced + to_bill, received,
                             precision_rounding=rounding) > 0

    def _luumos_shopify_net_received(self):
        """What Shopify took minus what it gave back, in the order currency.

        None when Shopify's transactions are not on the order, or are in
        another currency: then the money says nothing.
        """
        self.ensure_one()
        rows = self.luumos_shopify_transaction_ids.filtered(lambda t: t.status == 'success')
        if not rows or any(row.currency_id != self.currency_id for row in rows):
            return None
        taken = sum(rows.filtered(lambda t: t.kind in ('sale', 'capture')).mapped('amount'))
        returned = sum(rows.filtered(lambda t: t.kind == 'refund').mapped('amount'))
        return taken - returned

    def _luumos_shopify_report_reinvoice_blocked(self):
        """Log + one open To-Do: the order was not invoiced a second time."""
        self.ensure_one()
        summary = _('Not invoiced again: check the credit note on this order')
        detail = _(
            'This order shows "to invoice" because a credit note was written '
            'on a line that is already invoiced, and Shopify took no further '
            'payment. It was not invoiced again. If the credit note is a '
            'price reduction, remove the order line from the credit note '
            'line so the order reads invoiced.')
        self._luumos_shopify_workflow_log(
            _('Order %s was not invoiced a second time: a credit note reopened '
              'an invoiced line and Shopify took no further payment.') % self.name,
            level='warning')
        return self._luumos_shopify_cc_todo(summary, detail)

    def _luumos_shopify_workflow_register_payment(self, gateway, status, moves, summary,
                                         transactions=None):
        """Step d — register payment on the posted invoice(s).

        ONLY for ``paid`` and only when the mapping carries a ``journal_id``:
        ``partially_paid`` deliberately stops at the invoice (Shopify does not
        tell us how much landed, so the residual is a human decision), and
        pending/authorized/refunded/voided never reach here.

        Two shapes:

        * **Split tender** — the order was paid with more than one successful
          money-in transaction (a gift card drawn down first, then TWINT / PayPal
          / Stripe / invoice for the remainder). We register ONE
          ``account.payment`` per tender on ITS OWN gateway journal.
          All-or-nothing (see ``_luumos_shopify_register_split_tender_payments``): if any
          tender's gateway is unmapped, or the tender amounts do not reconcile the
          invoice to zero, the split rolls back and we fall through to —
        * **Single payment** — one full-residual payment on the order-level
          gateway journal (the behaviour before split tender, unchanged).

        Idempotent: invoices already fully paid (settled ``payment_state`` or zero
        residual) are filtered out before either path runs.
        """
        if status == LUUMOS_SHOPIFY_STATUS_PARTIALLY_PAID:
            summary['skipped'].append('partially_paid-manual-payment-required')
            self._luumos_shopify_workflow_log(
                _('Order %s is PARTIALLY PAID in Shopify — invoice created, '
                  'payment must be registered manually.') % self.name,
                level='warning',
            )
            return
        if status != LUUMOS_SHOPIFY_STATUS_PAID:
            summary['skipped'].append('status-not-payable:%s' % (status or 'unknown'))
            return
        if self._luumos_shopify_pay_later_paid_in_odoo(gateway):
            # The money of a pay-later order is the bank transfer reconciled in
            # Odoo. A "manual" payment in Shopify only records that, so it must
            # not book a second payment on a guessed journal.
            summary['skipped'].append('pay-later-payment-booked-in-odoo')
            return
        if not gateway.journal_id:
            summary['skipped'].append('no-journal-on-gateway')
            _logger.info(
                'shopify_connector_by_luumos: gateway "%s" has no journal — order %s invoiced '
                'but payment not registered.', gateway.luumos_shopify_gateway_code, self.name,
            )
            return

        payable = moves.filtered(
            lambda m: m.state == 'posted'
            and m.payment_state not in LUUMOS_SHOPIFY_SETTLED_PAYMENT_STATES
            and m.amount_residual
        )
        if not payable:
            # IDEMPOTENCY: re-processing must not double-pay.
            summary['skipped'].append('nothing-to-pay')
            return

        # SPLIT TENDER first. Only bites when >1 successful money-in tender is
        # present; single-tender orders (the overwhelming majority) fall straight
        # through to the single-payment path below with no behaviour change.
        if self._luumos_shopify_register_split_tender_payments(payable, transactions, summary):
            return

        with self._luumos_shopify_workflow_step(summary, 'register-payment'):
            wizard_vals = {
                'journal_id': gateway.journal_id.id,
                # The payment memo carries the Shopify order reference so the payment traces
                # back to the store order, and the payment is dated to the
                # invoice rather than "today".
                'communication': self.luumos_shopify_order_number or self.name,
                'payment_date': (payable[:1].invoice_date
                                 or fields.Date.context_today(self)),
            }
            # Book the payment in the currency the customer was charged in
            #. Left alone, the register wizard computes
            # `journal_id.currency_id or source_currency_id or company_currency`,
            # so a gateway journal with its Currency pinned to CHF silently
            # converts a EUR invoice and books a CHF payment — the invoice reads
            # paid, but the money leg is in the wrong currency and the FX
            # difference is invented at import time rather than at bank
            # reconciliation. Odoo accepts a foreign-currency payment on a pinned
            # journal, so pinning the figure is safe.
            wizard_vals.update(
                self._luumos_shopify_payment_currency_vals(payable, gateway.journal_id))
            # Only pass a payment method line that actually belongs to this
            # journal. A line tied to a different journal — or an orphaned line
            # that renders as "… (False)" — makes the register wizard raise,
            # which the step savepoint swallows, so the invoice posts but NO
            # payment is ever created. When it doesn't match, drop it and let the
            # wizard fall back to the journal's own default inbound line.
            pml = gateway.payment_method_line_id
            if pml and pml.journal_id == gateway.journal_id:
                wizard_vals['payment_method_line_id'] = pml.id
            elif pml:
                summary['skipped'].append('payment-method-line-journal-mismatch')
                _logger.warning(
                    'shopify_connector_by_luumos: gateway "%s" payment method line "%s" is '
                    'not on journal "%s" — ignoring it for order %s (using the '
                    'journal default inbound line).', gateway.luumos_shopify_gateway_code,
                    pml.display_name, gateway.journal_id.name, self.name,
                )
            wizard = self.env['account.payment.register'].with_context(
                active_model='account.move', active_ids=payable.ids,
            ).create(wizard_vals)
            wizard.action_create_payments()
            summary['payments_registered'] += len(payable)

    # ------------------------------------------------------------------ #
    #  Split tender (gift card + a second gateway, etc.)                  #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_register_split_tender_payments(self, payable, transactions, summary):
        """Register one payment per successful money-in tender, or decline.

        Each Shopify tender (a gift card drawn down first, then TWINT / PayPal / Stripe
        / invoice for the remainder) becomes its own ``account.payment`` on the
        journal mapped to THAT tender's gateway, so each reconciles against the
        real-world settlement it represents.

        ALL-OR-NOTHING: paying what we can per tender and letting a full payment
        cover any remainder would risk a mis-journalled remainder. We only commit the split when EVERY tender maps
        to a journal AND the tenders reconcile the invoice to zero. Any gap rolls
        the whole thing back inside a savepoint and returns ``False`` so the caller
        registers a single full payment instead (the known-safe pre-split path),
        after logging exactly which gateway mapping is missing.

        Returns ``True`` only when the split fully settled the invoice; ``False``
        otherwise (including the common single-tender case, which is not a split).
        """
        self.ensure_one()
        tenders = self._luumos_shopify_success_money_in_tenders(transactions)
        if len(tenders) < 2:
            return False  # not a split — let the single-payment path run.

        # Multi-invoice split-tender is out of scope: applying every tender to
        # every invoice would over-pay. Rare enough to hand to the single path,
        # which pays each invoice its own full residual.
        if len(payable) != 1:
            summary['skipped'].append('split-tender-multi-invoice-skipped')
            return False
        invoice = payable

        instance = self.luumos_shopify_instance_id
        if not instance:
            return False

        # Resolve every tender's own gateway mapping UP FRONT. A single unmapped
        # or journal-less gateway means we cannot place the tenders correctly, so
        # abandon the split before writing anything.
        resolved = []  # [(txn, gateway_mapping)]
        for txn in tenders:
            code = (txn.get('gateway') or '').strip()
            gateway_map = self._luumos_shopify_resolve_tender_gateway(instance, code)
            if not gateway_map or not gateway_map.journal_id:
                summary['skipped'].append(
                    'split-tender-unmapped-gateway:%s' % (code or 'unknown'))
                _logger.warning(
                    'shopify_connector_by_luumos: order %s was paid with %s tenders but '
                    'gateway "%s" has no mapped journal — registering a single '
                    'full payment instead. Add a Shopify → Configuration → '
                    'Mappings → Payment Gateway row (with a journal) for "%s" to '
                    'enable the per-tender split.',
                    self.name, len(tenders), code or 'unknown', code or 'unknown',
                )
                return False
            resolved.append((txn, gateway_map))

        currency = invoice.currency_id
        try:
            # Own savepoint (NOT _luumos_shopify_workflow_step, which swallows): a mismatch
            # anywhere must leave the ledger untouched for the fallback.
            with self.env.cr.savepoint():
                created = self.env['account.payment']
                for txn, gateway_map in resolved:
                    residual = invoice.amount_residual
                    if float_is_zero(residual, precision_rounding=currency.rounding):
                        break
                    amount = self._luumos_shopify_tender_amount(txn, currency)
                    if amount is None:
                        raise ValueError(
                            'tender amount unavailable in %s' % currency.name)
                    # Never overpay: cap at the remaining residual (a gift card can
                    # legitimately exceed a small remainder).
                    pay_amount = min(amount, residual)
                    if float_is_zero(pay_amount, precision_rounding=currency.rounding):
                        continue
                    payment = self._luumos_shopify_register_one_tender_payment(
                        invoice, gateway_map, pay_amount)
                    self._luumos_shopify_stamp_tender_payment(payment, txn, gateway_map, instance)
                    created |= payment
                    invoice.invalidate_recordset(
                        ['amount_residual', 'payment_state', 'matched_payment_ids'])
                # The tenders MUST settle the invoice; a leftover residual means the
                # split does not describe this order — roll back to one payment.
                if not float_is_zero(invoice.amount_residual,
                                     precision_rounding=currency.rounding):
                    raise ValueError(
                        'tenders did not settle invoice %s (residual %s %s)'
                        % (invoice.name, invoice.amount_residual, currency.name))
                summary['payments_registered'] += len(created)
                summary['split_tender'] = len(created)
            self._luumos_shopify_workflow_log(
                _('Order %(order)s paid via %(n)s split tenders — one payment per '
                  'gateway registered.') % {'order': self.name, 'n': len(created)},
            )
            return True
        except PG_CONCURRENCY_EXCEPTIONS_TO_RETRY:
            raise  # transient — the queue line retries the import.
        except Exception as exc:  # noqa: BLE001 — decline → single-payment fallback.
            # The savepoint reverted the DB, but the ORM cache can still hold the
            # post-reconcile residual (0). Invalidate so the single-payment
            # fallback and its register wizard see the restored full residual.
            payable.invalidate_recordset(
                ['amount_residual', 'payment_state', 'matched_payment_ids'])
            summary['skipped'].append('split-tender-fallback:%s' % exc)
            _logger.warning(
                'shopify_connector_by_luumos: split-tender payment abandoned on order %s '
                '(%s) — registering a single full payment instead.', self.name, exc,
            )
            return False

    def _luumos_shopify_payment_currency_vals(self, moves, journal):
        """Register-wizard values pinning the payment to the invoice currency.

        The wizard's own `_compute_currency_id` is
        `journal_id.currency_id or source_currency_id or company_currency`, so a
        journal with its Currency set wins over the invoice — a EUR order
        settling as a converted CHF payment.

        Only the single-batch path reads `wizard.currency_id`; with invoices in
        several currencies the wizard builds one payment per batch from that
        batch's own currency, which is already right. So pin only when every
        payable invoice agrees, and otherwise return nothing and leave Odoo to it.
        """
        currency = moves.currency_id
        if len(currency) != 1:
            return {}
        journal_currency = journal.currency_id
        if journal_currency and journal_currency != currency:
            _logger.info(
                'shopify_connector_by_luumos: order %s books a %s payment on a journal '
                'pinned to %s — paying in the invoice currency.',
                self.name, currency.name, journal_currency.name,
            )
        return {'currency_id': currency.id}

    def _luumos_shopify_register_one_tender_payment(self, invoice, gateway_map, amount):
        """Register ONE partial payment of ``amount`` on ``invoice``.

        Posts on the tender gateway's own journal and reconciles against the
        invoice (the register wizard does both). Returns the created
        ``account.payment`` (found by diffing the invoice's matched payments, the
        version-stable way to recover what the wizard just made).

        Reuses the single-payment path's guard: only pass a payment method line
        that actually belongs to the journal, else let the wizard fall back to the
        journal's own default inbound line.
        """
        wizard_vals = {
            'journal_id': gateway_map.journal_id.id,
            'amount': amount,
            'communication': self.luumos_shopify_order_number or self.name,
            'payment_date': invoice.invoice_date or fields.Date.context_today(self),
        }
        # Same currency pin as the single-payment path. It matters more
        # here: `amount` is already expressed in the INVOICE currency by
        # `_luumos_shopify_tender_amount`, so letting the journal decide the currency would
        # read a EUR figure as CHF and settle the wrong amount.
        wizard_vals.update(
            self._luumos_shopify_payment_currency_vals(invoice, gateway_map.journal_id))
        pml = gateway_map.payment_method_line_id
        if pml and pml.journal_id == gateway_map.journal_id:
            wizard_vals['payment_method_line_id'] = pml.id
        before = invoice.matched_payment_ids
        wizard = self.env['account.payment.register'].with_context(
            active_model='account.move', active_ids=invoice.ids,
        ).create(wizard_vals)
        wizard.action_create_payments()
        invoice.invalidate_recordset(['matched_payment_ids'])
        return invoice.matched_payment_ids - before

    def _luumos_shopify_stamp_tender_payment(self, payment, txn, gateway_map, instance):
        """Stamp a per-tender payment with ITS OWN Shopify transaction identity.

        Same fields the post-import ``_luumos_shopify_apply_payment_details`` writes, but
        from this tender's transaction rather than the order's single primary — so
        each payment traces back to the exact Shopify tender it settled. Because we
        stamp ``luumos_shopify_payment_id`` here, that later best-effort pass finds nothing
        to overwrite and leaves these payments alone.
        """
        if not payment:
            return
        payment.sudo().write({
            'luumos_shopify_instance_id': instance.id,
            'luumos_shopify_order_id': self.id,
            'luumos_shopify_order_number': self.luumos_shopify_order_number or self.name,
            'luumos_shopify_payment_id': txn.get('id'),
            'luumos_shopify_gateway': txn.get('gateway'),
            'luumos_shopify_authorization_key': txn.get('authorizationCode'),
            'luumos_shopify_gateway_payment_id': self._luumos_shopify_tender_receipt_charge_id(txn),
            'luumos_shopify_initial_payment_id': (txn.get('parentTransaction') or {}).get('id')
            or txn.get('id'),
        })
        payment.sudo()._luumos_shopify_stamp_sync()

    @staticmethod
    def _luumos_shopify_success_money_in_tenders(transactions):
        """Successful money-IN tenders (SALE / CAPTURE, status SUCCESS).

        FAILURE tenders (a declined attempt before the paid one) and REFUND
        tenders (money-OUT) are excluded. Enum case is
        tolerated for the GraphQL (UPPERCASE) and webhook (lowercase) shapes.
        """
        out = []
        for txn in (transactions or []):
            kind = (txn.get('kind') or '').strip().upper()
            status = (txn.get('status') or '').strip().upper()
            if kind in ('SALE', 'CAPTURE') and status == 'SUCCESS':
                out.append(txn)
        return out

    @staticmethod
    def _luumos_shopify_tender_amount(txn, currency):
        """This tender's amount in ``currency`` (the invoice currency), or None.

        Prefers ``presentmentMoney`` (the currency the customer was charged in,
        which the invoice is issued in) and falls back to ``shopMoney``; returns
        None when neither is expressed in the invoice currency, so a currency
        mismatch declines the split rather than paying a wrong amount.
        """
        amount_set = txn.get('amountSet') or {}
        for key in ('presentmentMoney', 'shopMoney'):
            money = amount_set.get(key) or {}
            code = money.get('currencyCode')
            if code and currency and code == currency.name and money.get('amount') is not None:
                try:
                    return float(money['amount'])
                except (TypeError, ValueError):
                    return None
        return None

    def _luumos_shopify_resolve_tender_gateway(self, instance, code):
        """The active ``luumos.shopify.payment.gateway`` mapping for ``code`` on this order.

        Routed by the order's Shopify tags, like the order import.
        """
        return self.env['luumos.shopify.payment.gateway']._luumos_shopify_match(
            instance, code, self[:1].luumos_shopify_tags)

    @staticmethod
    def _luumos_shopify_tender_receipt_charge_id(txn):
        """Gateway charge id from ``receiptJson`` — best-effort, never raises."""
        receipt = txn.get('receiptJson')
        if isinstance(receipt, str) and receipt:
            try:
                receipt = json.loads(receipt)
            except (TypeError, ValueError):
                return False
        if not isinstance(receipt, dict):
            receipt = txn.get('receipt') if isinstance(txn.get('receipt'), dict) else {}
        return receipt.get('id') or False

    def action_luumos_shopify_open_removal_wizard(self):
        """Open the Shopify Remove Items wizard for this order."""
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': _('Remove Items'),
            'res_model': 'luumos.shopify.order.removal.wizard',
            'view_mode': 'form',
            'target': 'new',
            'context': {'active_id': self.id, 'active_model': 'sale.order'},
        }

    def action_luumos_shopify_open_replacement_wizard(self):
        """Open the Shopify Replace Items wizard for this order."""
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': _('Replace Items'),
            'res_model': 'luumos.shopify.order.replacement.wizard',
            'view_mode': 'form',
            'target': 'new',
            'context': {'active_id': self.id, 'active_model': 'sale.order'},
        }

    def action_luumos_shopify_open_cancel_wizard(self):
        """Open the Cancel in Shopify wizard for this order."""
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': _('Cancel in Shopify'),
            'res_model': 'luumos.shopify.order.cancel.wizard',
            'view_mode': 'form',
            'target': 'new',
            'context': {'active_id': self.id, 'active_model': 'sale.order'},
        }

    def action_confirm(self):
        result = super().action_confirm()
        if not LUUMOS_SHOPIFY_ORDER_EXPORT_ENABLED:
            # Order EXPORT is not built (see the constant's comment): enqueuing
            # here would dead-letter every confirmed order. Dormant until the
            # export handler lands.
            return result
        if self.env.context.get('luumos_shopify_skip_outbound'):
            # Import-time confirmation (payment workflow): do NOT enqueue an
            # outbound order line — re-exporting an order we just imported is
            # nonsense even once the export handler exists.
            return result
        if not self.env['ir.config_parameter'].sudo().get_param('shopify_connector_by_luumos.sync_order'):
            return result
        for order in self:
            instance = order._luumos_shopify_resolve_instance()
            if instance and instance.luumos_shopify_auto_sync_orders:
                self.env['luumos.shopify.order.queue.line']._luumos_shopify_enqueue(
                    instance,
                    direction='outbound',
                    res_model='sale.order',
                    res_id=order.id,
                    external_id=order.luumos_shopify_external_id,
                    priority=PRIORITY_CRON,
                    trigger_source='hook',
                )
        return result

    # ------------------------------------------------------------------ #
    #  Return credit lines                                       #
    # ------------------------------------------------------------------ #
    #
    # A return picking alone is an unfinished return: the goods are back but
    # nothing credits the customer. The standing rule is negative sale line ->
    # credit note -> Shopify refund, and the outbound close payload is built by
    # walking credit note line -> sale_line_ids -> ReturnLineItem GID — so the
    # negative line is also the record that has to carry that GID.
    #
    # Two deliberate design choices:
    #
    # * the origin line is a real FK (``luumos_shopify_return_origin_line_id``) instead of
    #   COPYING the positive line's Shopify LineItem GID onto the negative line.
    #   A copy would leave two rows claiming the same LineItem id, and neither
    #   could be trusted.
    # * replay is idempotent on the ReturnLineItem GID, so re-importing a return
    #   never mints a second set of credit lines.

    def _luumos_shopify_adjacent_service_lines(self, all_order_lines, order_line):
        """The service lines that belong to ``order_line``, by position.

        A Shopify order carries per-item service lines — above all the discount
        line ``shopifydiscountproduct`` — immediately AFTER the product line they
        apply to. There is no foreign key; adjacency is the only link, so at most
        the next two lines are considered and the walk stops at the first line
        that does not qualify.

        Shopify's own charge lines (``shopify*``) are excluded: shipping and
        handling are charged once for the order, not per item. The discount
        product is the deliberate exception — it is not a charge, it is part of
        what the shopper paid for that item.

        One rule on purpose: the return path (which mirrors these lines as credits), the
        exchange path (which reads them to know what was paid) and the Shopify
        push (which sends the difference) must not disagree about which lines
        belong to a product.

        A free ``[Replacement]`` line (Replace Items wizard) sits right after
        the line it replaces, i.e. between a product and its discount (otherwise
        the discount would never be credited). It is stepped over without counting
        towards the two lines, and never owns a service line of its own.
        """
        services = []
        if order_line not in all_order_lines:
            return services
        if order_line.luumos_shopify_is_replacement:
            return services
        line_index = all_order_lines.index(order_line)
        svc_index = line_index
        while len(services) < 2:
            svc_index += 1
            if svc_index >= len(all_order_lines):
                break
            svc_line = all_order_lines[svc_index]
            if svc_line.luumos_shopify_is_replacement:
                continue
            code = (svc_line.product_id.default_code or '').strip().lower()
            blocked = code.startswith('shopify') and code != 'shopifydiscountproduct'
            # ``product_id.type`` is the core field; no dependency on a
            # module-specific "is service" flag.
            is_service = svc_line.product_id.type == 'service'
            # A credit line is never the adjacent service line of a product —
            # negative lines are appended at the end of the order and would
            # otherwise sit next to whatever was minted before them.
            if svc_line.product_uom_qty <= 0 or not is_service or blocked:
                break
            services.append(svc_line)
        return services

    def _luumos_shopify_returnable_by_line(self, all_order_lines):
        """Units still returnable per positive line, oldest line first.

        Counting "is this line already returned" as a boolean is wrong the moment
        a line has qty > 1: a customer who buys two and returns them one at a
        time gets the second return silently dropped. Existing negative lines are
        consumed against the positive lines oldest-first, which is how the rest
        of the stack already reasons about an order.
        """
        remaining = {l.id: l.product_uom_qty
                     for l in all_order_lines if l.product_uom_qty > 0}
        for line in all_order_lines:
            if line.product_uom_qty >= 0:
                continue
            to_consume = -line.product_uom_qty
            for pos in all_order_lines:
                if to_consume <= 0:
                    break
                if pos.product_id != line.product_id or pos.product_uom_qty <= 0:
                    continue
                take = min(to_consume, remaining.get(pos.id, 0.0))
                if take <= 0:
                    continue
                remaining[pos.id] -= take
                to_consume -= take
        return remaining

    def _luumos_shopify_create_return_lines(self, return_items):
        """Mint the negative sale lines a return's credit note is raised from.

        ``return_items`` is a list of dicts:
        ``{'product', 'quantity', 'return_line_gid', 'return_gid', 'reason'}``.

        Returns the created ``sale.order.line`` records (product lines and their
        adjacent service credits). Never raises: a return whose goods are already
        fully credited simply creates nothing — the picking still stands.
        """
        self.ensure_one()
        SaleLine = self.env['sale.order.line']
        all_order_lines = list(self.order_line)
        max_seq = max((l.sequence for l in all_order_lines), default=10)
        remaining = self._luumos_shopify_returnable_by_line(all_order_lines)
        # Idempotent replay: a ReturnLineItem already credited is never credited
        # twice, however the line got there (this handler, or a returns-app
        # bridge that ran first).
        already = {l.luumos_shopify_return_line_id for l in all_order_lines
                   if l.luumos_shopify_return_line_id}

        all_vals = []
        for item in return_items:
            product = item.get('product')
            quantity = int(item.get('quantity') or 0)
            return_line_gid = item.get('return_line_gid') or ''
            if not product or quantity <= 0:
                continue
            if return_line_gid and return_line_gid in already:
                _logger.info(
                    'shopify_connector_by_luumos: return line %s is already credited on %s '
                    '— not minting a second negative line.', return_line_gid, self.name)
                continue

            candidates = [l for l in all_order_lines
                          if l.product_id == product
                          and l.product_uom_qty > 0
                          and remaining.get(l.id, 0.0) > 0]
            origin = candidates[0] if candidates else None
            if not origin:
                _logger.info(
                    'shopify_connector_by_luumos: %s on return %s has no returnable line left '
                    'on %s — credit line skipped.',
                    product.display_name, return_line_gid or '?', self.name)
                continue

            # Never credit more than is still returnable on that line.
            quantity = int(min(quantity, remaining[origin.id]))
            if quantity <= 0:
                continue
            remaining[origin.id] -= quantity
            if return_line_gid:
                already.add(return_line_gid)
            orig_qty = origin.product_uom_qty

            max_seq += 1
            all_vals.append({
                'order_id': self.id,
                'product_id': product.id,
                'company_id': self.company_id.id,
                'product_uom': product.uom_id.id,
                'product_uom_qty': -quantity,
                'price_unit': origin.price_unit,
                'tax_id': origin.tax_id.ids,
                'analytic_distribution': origin.analytic_distribution,
                'sequence': max_seq,
                'luumos_shopify_return_origin_line_id': origin.id,
                'luumos_shopify_return_line_id': return_line_gid,
                'luumos_shopify_return_id': item.get('return_gid') or '',
                'luumos_shopify_return_reason': item.get('reason') or '',
            })

            for svc in self._luumos_shopify_adjacent_service_lines(all_order_lines, origin):
                scaled = (svc.price_unit / orig_qty * quantity) if orig_qty else 0.0
                max_seq += 1
                all_vals.append({
                    'order_id': self.id,
                    'name': svc.name,
                    'product_id': svc.product_id.id,
                    'company_id': self.company_id.id,
                    'product_uom_qty': -1,
                    'price_unit': scaled,
                    'tax_id': svc.tax_id.ids,
                    'analytic_distribution': svc.analytic_distribution,
                    'sequence': max_seq,
                    'luumos_shopify_return_origin_line_id': svc.id,
                    'luumos_shopify_return_id': item.get('return_gid') or '',
                    'luumos_shopify_return_reason': item.get('reason') or '',
                })

        if not all_vals:
            return SaleLine
        # ``skip_procurement`` (core sale_stock hook): a negative line on a
        # confirmed order otherwise launches the stock rule and spawns a SECOND
        # incoming transfer, Customers -> Stock, beside the real return receipt
        # into the mapped return location, which someone would have to cancel
        # by hand. The goods are received by the
        # return picking, which is the one that knows the right destination.
        return SaleLine.with_context(skip_procurement=True).create(all_vals)


class SaleOrderLine(models.Model):
    _inherit = 'sale.order.line'

    # Shopify LineItem GID for this order line, captured on import. Lets the
    # refund handler correlate a refunded Shopify line back to the exact
    # order/invoice line — for line-accurate credit-note pruning AND for reducing
    # the SO line quantity when an item is refunded/removed.
    luumos_shopify_line_id = fields.Char(string='Shopify Line Item GID', index=True, copy=False)
    # Gift cards have no sellable product.product on Shopify, so the import books
    # them against the configured gift-card product (or a note line when none is
    # set) — which makes them indistinguishable from an ordinary service line
    # afterwards. This flag keeps them apart.
    luumos_shopify_is_gift_card = fields.Boolean(
        string='Gift Card Line', copy=False,
        help='This line was imported from a Shopify gift-card line item, not '
             'from a regular product variant.')
    # Zero-price line added by the Replace Items wizard.
    luumos_shopify_is_replacement = fields.Boolean(
        string='Replacement Line', copy=False,
        help='Zero-price line added by the Shopify Replace Items wizard; maps to '
             'the Shopify order-edit line item.')

    # --- Return credit line --------------------------------------
    # Set on the NEGATIVE line the return import mints. The credit note is
    # raised from this line, so this is where the outbound close payload's walk
    # (credit note line -> sale_line_ids -> ReturnLineItem GID) has to land.
    luumos_shopify_return_line_id = fields.Char(
        string='Shopify Return Line Item GID', index='btree_not_null', copy=False,
        help='ReturnLineItem this credit line settles. Also the replay guard: a '
             'return line already carrying a credit line is never credited twice.')
    luumos_shopify_return_id = fields.Char(
        string='Shopify Return GID', index='btree_not_null', copy=False,
        help='Return this credit line belongs to.')
    luumos_shopify_return_origin_line_id = fields.Many2one(
        'sale.order.line', string='Returned Line', index='btree_not_null',
        copy=False, ondelete='set null',
        help='The positive line these goods were sold on. A real foreign key ON '
             'PURPOSE: copying the positive line\'s Shopify LineItem GID onto '
             'the negative line instead would leave two rows claiming the same '
             'LineItem id.')
    luumos_shopify_return_reason = fields.Char(
        string='Return Reason', copy=False,
        help='Shopify return reason this line was returned under.')
    # The free-text note that rides along with the reason on an
    # OUTBOUND returnCreate. Shopify types `returnReasonNote` as String, so the
    # raw False of an empty field was rejected before the mutation even ran
    # ("Could not coerce value false to String") on every return whose reason
    # is free text (a warehouse return, for example) and is deliberately NOT mapped to an enum. The
    # payload builder sends '' when this is empty: no note is the honest
    # payload, and inventing one would put a made-up reason in front of the
    # customer.
    luumos_shopify_return_note = fields.Char(
        string='Return Reason Note', copy=False,
        help='Free-text note sent to Shopify alongside the return reason when '
             'the return is created from Odoo (the portal reason the customer '
             'picked, where one exists).')
    # --- Exchange replacement line --------------------------------
    # Set on the REPLACEMENT line(s) an exchange ships out: the product at
    # today's list price, and the `shopifydiscountproduct` line beside it that
    # brings the swap back to what the shopper originally paid. It names the
    # return transfer the swap answers, which is what lets the outbound exchange
    # find "the goods going out in exchange for the goods coming back" — there
    # is no other link between the two halves.
    #
    # A returns-app bridge that links exchanges its own way extends
    # ``luumos.shopify.return.queue.line._luumos_shopify_exchange_replacement_lines``.
    luumos_shopify_exchange_return_picking_id = fields.Many2one(
        'stock.picking', string='Exchange For Return', index='btree_not_null',
        copy=False, ondelete='set null',
        help='The return transfer this replacement line is the exchange for. '
             'Set on the replacement product line and on its discount line.')

    # Without writing Shopify's own status back, negative lines would sit at
    # OPEN forever while Shopify had long closed the return — and that stale
    # OPEN is what the return importer and the return wizard read. The outbound return-sync queue stamps it on close.
    #
    # NOTE the field of the same name on `sale.order` is a DIFFERENT thing: that
    # one is computed from Odoo's own return transfers. This one is Shopify's
    # verdict on the Return this credit line belongs to.
    luumos_shopify_return_status = fields.Char(
        string='Shopify Return Status', copy=False, index='btree_not_null',
        help="Shopify's own status for the Return this credit line belongs to "
             '(OPEN / CLOSED / CANCELED), written back when the return is '
             'processed and closed from Odoo.')

    # ------------------------------------------------------------------ #
    #  Return-leg id resolution                                  #
    # ------------------------------------------------------------------ #
    #
    # The outbound return operations (returnProcess / returnClose) address a
    # return LINE, and the payload is built by walking credit note line ->
    # sale_line_ids -> ReturnLineItem GID. Two id spaces answer that walk and
    # a migrated database may contain both:
    #
    # * native — the inbound return queue stamps the GID on the return
    #   ``stock.move`` (``luumos_shopify_return_line_id``) and points the move back here
    #   via ``luumos_shopify_return_sale_line_id``;
    # * migrated — another integration may have written a BARE NUMERIC
    #   ReturnLineItem id onto the negative return line as
    #   ``shopify_return_line_id``, and the Return header as
    #   ``shopify_return_id``.
    #
    # Reading those columns through ``_fields`` (never importing the module,
    # which ``shopify_connector_by_luumos`` does not depend on) is the same
    # soft feature-detect the line backfill uses. It is
    # deliberately a READER, not a data migration: re-stamping thousands of
    # historical return lines would risk pairing the wrong ReturnLineItem with
    # the wrong move, and "a wrong id is worse than a blank one".

    _LUUMOS_SHOPIFY_RETURN_LINE_GID_PREFIX = 'gid://shopify/ReturnLineItem/'
    _LUUMOS_SHOPIFY_RETURN_GID_PREFIX = 'gid://shopify/Return/'

    @api.model
    def _luumos_shopify_as_return_gid(self, value, prefix):
        """Normalise a bare numeric id to a full Admin GID."""
        raw = str(value or '').strip()
        if not raw:
            return ''
        if raw.startswith('gid://'):
            return raw
        return prefix + raw

    def _luumos_shopify_return_line_gid(self):
        """ReturnLineItem GID for this sale line, native id first.

        Returns '' when the line was never returned (or the return predates the
        id being captured) — the caller decides whether that is a refusal. Never
        raises and never guesses: an unmatched line yields nothing rather than
        some other line's id.
        """
        self.ensure_one()
        if self.luumos_shopify_return_line_id:
            return self.luumos_shopify_return_line_id
        move = self.env['stock.move'].sudo().search([
            ('luumos_shopify_return_sale_line_id', '=', self.id),
            ('luumos_shopify_return_line_id', '!=', False),
            ('state', '!=', 'cancel'),
        ], limit=1)
        if move:
            return move.luumos_shopify_return_line_id
        legacy = self._fields.get('shopify_return_line_id') and self.shopify_return_line_id
        return self._luumos_shopify_as_return_gid(legacy, self._LUUMOS_SHOPIFY_RETURN_LINE_GID_PREFIX)

    def _luumos_shopify_return_gid(self):
        """Return (header) GID this sale line was returned under, native id first."""
        self.ensure_one()
        if self.luumos_shopify_return_id:
            return self.luumos_shopify_return_id
        move = self.env['stock.move'].sudo().search([
            ('luumos_shopify_return_sale_line_id', '=', self.id),
            ('picking_id.luumos_shopify_return_id', '!=', False),
            ('state', '!=', 'cancel'),
        ], limit=1)
        if move:
            return move.picking_id.luumos_shopify_return_id
        legacy = (self._fields.get('shopify_return_id')
                  and self['shopify_return_id'])
        return self._luumos_shopify_as_return_gid(legacy, self._LUUMOS_SHOPIFY_RETURN_GID_PREFIX)

    def _luumos_shopify_return_origin(self):
        """The positive line these goods were sold on — the FK, then a copied id.

        This module links a credit line to its origin with a real foreign key.
        Data migrated from another integration may instead carry a COPY of the
        positive line's Shopify LineItem id on the negative line as
        ``shopify_line_id``. Such a return reaches the outbound payload with the
        link PRESENT but not in the foreign key, and the create would refuse it
        with "there is nothing to return against".

        That copy is what makes the line backfill skip these rows, and
        rightly so: two rows claim one LineItem id, so neither may be minted as
        a ``luumos_shopify_line_id``. It is not ambiguous for THIS question. The sign
        says which row is the goods and which is the credit, so the pair can be
        told apart without guessing — and only a single match on order, product
        and id is accepted; two candidates yield nothing and the caller's
        existing complaint stands.

        A READER, like the return-leg resolvers above, for the same reason: it
        re-pairs one line at the moment that line is being sent, instead of
        re-stamping thousands of historical rows on the strength of the same
        inference.
        """
        self.ensure_one()
        if self.luumos_shopify_return_origin_line_id:
            return self.luumos_shopify_return_origin_line_id
        Line = self.env['sale.order.line']
        if 'shopify_line_id' not in self._fields or self.product_uom_qty >= 0:
            return Line
        legacy = str(self.shopify_line_id or '').strip()
        if not legacy:
            return Line
        candidates = self.order_id.order_line.filtered(
            lambda s: s.product_uom_qty > 0
            and s.product_id == self.product_id
            and legacy in (str(s.shopify_line_id or '').strip(),
                           (s.luumos_shopify_line_id or '').rsplit('/', 1)[-1]))
        return candidates if len(candidates) == 1 else Line

    def _compute_product_updatable(self):
        """A line Shopify owns never offers its product for editing.

        Swapping the product on a line that exists as a Shopify LineItem would
        silently desync the two systems — Shopify keeps selling the variant it
        knows about. Odoo's own rule frees the product again as soon as the line
        is no longer invoiced, which is exactly what a removal does: it credited
        the line back, so ``qty_invoiced`` returned to 0 and the product became
        editable. That also changed how the cell renders (an editable field
        instead of a read-only link), which is why a removed line looked
        different from the discount line beside it.
        """
        super()._compute_product_updatable()
        for line in self:
            if line.luumos_shopify_line_id:
                line.product_updatable = False
