# -*- coding: utf-8 -*-
"""account.move extensions — the Shopify link on a credit note.

A Shopify credit note is created by two flows: the refund queue (a Shopify refund
arrives) and the order-cancel queue (a cancellation whose money leg comes back
as one or more refunds). Both record the link in ``luumos.shopify.external.id`` — correct,
but invisible: a member of staff looking at the credit note has no way to see
which Shopify refund it settles without querying the mapping table.

These fields mirror that mapping onto the move itself so the form can show it,
exactly as ``account.payment`` does for the money-in leg. They are a DISPLAY
mirror, not the source of truth — ``luumos.shopify.external.id`` stays authoritative for
idempotency and resolution, and nothing reads back from here.

Only refund-shaped moves are stamped. An ordinary customer invoice carries no
Shopify identity of its own (Shopify has no invoice object), so the tab stays
hidden on every move that is not a Shopify credit note.
"""
import logging

from odoo import _, api, fields, models
from odoo.exceptions import UserError
from odoo.service.model import PG_CONCURRENCY_EXCEPTIONS_TO_RETRY

_logger = logging.getLogger(__name__)


class AccountMove(models.Model):
    _inherit = 'account.move'

    luumos_shopify_instance_id = fields.Many2one(
        'luumos.shopify.instance', string='Shopify Instance (Connector)', index=True, copy=False,
    )
    luumos_shopify_refund_id = fields.Char(
        string='Shopify Refund ID', index=True, copy=False,
        help='Shopify Refund GID this credit note settles. Mirrors the '
             'luumos.shopify.external.id mapping so it is visible on the document.')
    luumos_shopify_order_id = fields.Many2one(
        'sale.order', string='Shopify Order', index=True, copy=False,
        help='Sales order the refunded Shopify order was imported as.')
    # One credit note can span SEVERAL Shopify returns, and closing it
    # then books one refund per return. `luumos_shopify_refund_id` and the
    # `luumos.shopify.external.id` row both hold exactly ONE refund per credit note (the
    # mapper's `luumos_shopify_record_uniq` constraint makes sure of it), so the
    # ADDITIONAL refunds are recorded here. The inbound refund handler consults
    # both, which is what stops `refunds/create` minting a second credit note
    # for refund #2 of a split close.
    luumos_shopify_extra_refund_ids = fields.Char(
        string='Additional Shopify Refund GIDs', copy=False,
        help='Comma-separated Shopify Refund GIDs this credit note settles '
             'BESIDES the one in Shopify Refund ID. Only a multi-return close '
             'ever fills this in.')
    luumos_shopify_initial_sync_date = fields.Datetime(
        string='Initial Sync', readonly=True, copy=False,
        help='When this credit note was first linked to its Shopify refund.')
    luumos_shopify_last_sync_date = fields.Datetime(
        string='Last Sync', readonly=True, copy=False,
        help='Most recent time the Shopify refund link was written on this move.')
    luumos_shopify_can_close_return = fields.Boolean(
        compute='_compute_luumos_shopify_can_close_return',
        help='Posted credit note with at least one line Shopify still holds '
             'open as a return. Shows "Close and Refund".')

    def _compute_luumos_shopify_can_close_return(self):
        for move in self:
            move.luumos_shopify_can_close_return = bool(
                move.move_type == 'out_refund' and move.state == 'posted'
                and move._luumos_shopify_closeable_return_lines()
                and move._luumos_shopify_return_instance())

    def _luumos_shopify_stamp_sync(self):
        """Record the initial (first time only) + last sync timestamps."""
        now = fields.Datetime.now()
        for rec in self:
            vals = {'luumos_shopify_last_sync_date': now}
            if not rec.luumos_shopify_initial_sync_date:
                vals['luumos_shopify_initial_sync_date'] = now
            rec.write(vals)

    def _luumos_shopify_stamp_refund(self, instance, refund_gid, order=None):
        """Mirror a Shopify refund link onto this credit note.

        Called right after ``luumos.shopify.external.id._luumos_shopify_set(... 'refund' ...)`` at
        each site that maps a credit note, so the mapping and its display mirror
        never drift. Idempotent: a replay rewrites the same values and only moves
        ``luumos_shopify_last_sync_date``.
        """
        for rec in self:
            vals = {}
            if instance and rec.luumos_shopify_instance_id != instance:
                vals['luumos_shopify_instance_id'] = instance.id
            if refund_gid and rec.luumos_shopify_refund_id != refund_gid:
                vals['luumos_shopify_refund_id'] = refund_gid
            source = order if order is not None else rec.line_ids.sale_line_ids.order_id[:1]
            if source and rec.luumos_shopify_order_id != source:
                vals['luumos_shopify_order_id'] = source.id
            if vals:
                rec.write(vals)
            rec._luumos_shopify_stamp_sync()

    def _luumos_shopify_refund_gids(self):
        """Every Shopify Refund GID this credit note settles.

        The primary one plus anything a multi-return close recorded in
        ``luumos_shopify_extra_refund_ids``. Used as the double-credit-note
        guard: a refund in this set has already been accounted for.
        """
        gids = set()
        for rec in self:
            if rec.luumos_shopify_refund_id:
                gids.add(rec.luumos_shopify_refund_id)
            for part in (rec.luumos_shopify_extra_refund_ids or '').split(','):
                part = part.strip()
                if part:
                    gids.add(part)
        return gids

    def _luumos_shopify_apply_to_open_invoices(self, order):
        """Reconcile this credit note against ``order``'s open invoices.

        The unpaid-order close lowers what the customer owes in Shopify; this
        is the same step in Odoo. Oldest invoice first, same currency,
        receivable lines on the same account only. Returns the invoices the
        note was applied to.
        """
        self.ensure_one()
        applied = self.env['account.move']
        if not order or self.state != 'posted' or self.payment_state in (
                'paid', 'in_payment', 'reversed'):
            return applied
        invoices = order.invoice_ids.filtered(
            lambda m: m.move_type == 'out_invoice' and m.state == 'posted'
            and m.payment_state in ('not_paid', 'partial')
            and m.currency_id == self.currency_id
        ).sorted(lambda m: (m.invoice_date or m.date, m.id))
        for invoice in invoices:
            note_lines = self.line_ids.filtered(
                lambda l: l.account_id.account_type == 'asset_receivable'
                and not l.reconciled)
            if not note_lines:
                break
            for note_line in note_lines:
                invoice_lines = invoice.line_ids.filtered(
                    lambda l: l.account_id == note_line.account_id
                    and not l.reconciled)
                if invoice_lines:
                    (note_line + invoice_lines).reconcile()
                    applied |= invoice
        return applied

    def _luumos_shopify_record_refund(self, instance, refund_gid, order=None):
        """Record ``refund_gid`` on this credit note; ``'primary'`` or ``'extra'``.

        The FIRST refund goes through the normal path — the ``luumos.shopify.external.id``
        mapping plus its mirror on the move — so nothing about the single-return
        case changes. A SECOND refund for the same credit note cannot be mapped
        (the mapper allows one external id per record and type), so it is
        appended to ``luumos_shopify_extra_refund_ids`` instead and stays visible to the
        inbound refund handler. Idempotent: re-recording a known refund is a
        no-op and returns how it is already held.
        """
        self.ensure_one()
        if not refund_gid:
            return 'none'
        if self.luumos_shopify_refund_id == refund_gid:
            return 'primary'
        if refund_gid in self._luumos_shopify_refund_gids():
            return 'extra'
        if not self.luumos_shopify_refund_id:
            self.env['luumos.shopify.external.id'].sudo()._luumos_shopify_set(
                instance, self, 'refund', refund_gid)
            self._luumos_shopify_stamp_refund(instance, refund_gid, order=order)
            return 'primary'
        existing = [p.strip() for p in (self.luumos_shopify_extra_refund_ids or '').split(',') if p.strip()]
        existing.append(refund_gid)
        self.write({'luumos_shopify_extra_refund_ids': ','.join(existing)})
        self._luumos_shopify_stamp_sync()
        return 'extra'

    # ------------------------------------------------------------------ #
    #  Outbound returns — closing the return this credit note pays for    #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_return_instance(self):
        """The Shopify instance that owns this credit note's return, or empty."""
        self.ensure_one()
        if self.luumos_shopify_instance_id and self.luumos_shopify_instance_id.state == 'active':
            return self.luumos_shopify_instance_id
        order = self.luumos_shopify_order_id or self.line_ids.sale_line_ids.order_id[:1]
        if order:
            return order._luumos_shopify_resolve_instance()
        return self.env['luumos.shopify.instance'].browse()

    def _luumos_shopify_closeable_return_lines(self):
        """The sale lines behind this credit note that Shopify still holds open.

        Walks credit note line -> ``sale_line_ids`` -> ReturnLineItem GID, the
        same walk the close payload is built from. A line with no GID is not a
        Shopify return line at all (a manual credit, a fee), and a line whose
        return is already closed has nothing left to do.
        """
        self.ensure_one()
        return self.line_ids.sale_line_ids.filtered(
            lambda s: s.luumos_shopify_return_line_id and s.luumos_shopify_return_status != 'CLOSED')

    def action_luumos_shopify_close_return(self):
        """Button: refund and close this credit note's Shopify return(s).

        Manual and ungated, like the transfer buttons: the per-instance switch
        governs the automatic trigger, not what an operator can ask for. One
        credit note can span SEVERAL returns — the queue splits it and
        this reports how many went out.
        """
        self.ensure_one()
        instance = self._luumos_shopify_return_instance()
        if not instance:
            raise UserError(_('This credit note is not linked to an active Shopify instance.'))
        if self.state != 'posted':
            raise UserError(_(
                'Post the credit note first — Shopify is told what was '
                'refunded, so the refund has to exist in Odoo.'))
        if not self._luumos_shopify_closeable_return_lines():
            raise UserError(_(
                'No line of this credit note carries an open Shopify return '
                'line. Either the goods were never returned on Shopify, or the '
                'return is closed already.'))
        lines, problems = self.env['luumos.shopify.return.queue.line'].sudo(
        )._luumos_shopify_enqueue_close(instance, self, trigger_source='manual')
        return self._luumos_shopify_close_feedback(lines, problems)

    def _luumos_shopify_maybe_enqueue_close(self, trigger_source='hook'):
        """Queue the close for every posted return credit note whose instance
        asks for it.

        Automatic, so it is gated per instance and never raises: posting a
        credit note in Odoo must not fail because Shopify is unreachable.
        """
        for move in self:
            try:
                with self.env.cr.savepoint():
                    if move.move_type != 'out_refund' or move.state != 'posted':
                        continue
                    instance = move._luumos_shopify_return_instance()
                    order = (move.luumos_shopify_order_id
                             or move.line_ids.sale_line_ids.order_id[:1])
                    if not instance or not instance._luumos_shopify_owns_returns_of(order):
                        continue
                    if move._luumos_shopify_is_exchange_credit_note():
                        # An exchange owes goods, not money.
                        continue
                    if not move._luumos_shopify_closeable_return_lines():
                        continue
                    self.env['luumos.shopify.return.queue.line'].sudo()._luumos_shopify_enqueue_close(
                        instance, move,
                        notify_customer=instance.luumos_shopify_refund_notify_customer,
                        trigger_source=trigger_source)
            except Exception as exc:  # noqa: BLE001 — see the docstring.
                _logger.exception(
                    'shopify_connector_by_luumos: queueing the Shopify close for %s '
                    'failed: %s. The credit note is posted; queue it by hand '
                    'with "Close and Refund".', move.display_name, exc)

    def _luumos_shopify_is_exchange_credit_note(self):
        """True for the credit note of an exchange's returned goods.

        Extension point, False by default: a returns-app bridge that builds
        exchanges with their own credit notes says which ones they are. The
        close runner also refuses any return Shopify reports with exchange
        items, so this is the cheap early skip, not the only guard.
        """
        self.ensure_one()
        return False

    def _invoice_paid_hook(self):
        """A pay-later order is marked paid in Shopify once its invoice is.

        Odoo calls this when an invoice becomes paid or in payment, for example
        when the bank transfer is reconciled with it. Queueing the Shopify call
        must never stop the payment from being booked.
        """
        result = super()._invoice_paid_hook()
        orders = self.filtered(lambda m: m.move_type == 'out_invoice') \
            .invoice_line_ids.sale_line_ids.order_id
        orders = orders.filtered('luumos_shopify_pay_later')
        if orders:
            self.env.flush_all()
            try:
                with self.env.cr.savepoint():
                    orders._luumos_shopify_enqueue_mark_paid()
            except PG_CONCURRENCY_EXCEPTIONS_TO_RETRY:
                raise
            except Exception:  # noqa: BLE001 — deliberate: the payment stands.
                _logger.exception(
                    'shopify_connector_by_luumos: could not queue the Shopify mark-as-paid '
                    'of %s.', ', '.join(orders.mapped('name')))
        return result

    def action_post(self):
        result = super().action_post()
        self.filtered(lambda m: m.move_type == 'out_refund')._luumos_shopify_maybe_enqueue_close()
        return result

    @api.model
    def _luumos_shopify_close_feedback(self, lines, problems):
        if problems:
            title, message = _('Not everything was queued'), '\n'.join(problems)
        elif not lines:
            title, message = _('Nothing to queue'), _(
                'No open Shopify return was found behind this credit note.')
        else:
            title = _('Queued for Shopify.')
            message = _('Closing %s Shopify return(s).') % len(lines)
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': title, 'message': message,
                'type': 'warning' if problems or not lines else 'success',
                'sticky': bool(problems),
            },
        }
