# -*- coding: utf-8 -*-
"""Cancel in Shopify wizard — cancel an unfulfilled Shopify order from Odoo.

Odoo is the master of the cancellation: the wizard

1. cancels the sale order and reverses its posted invoice(s) into POSTED credit
   notes (``sale.order._luumos_shopify_cancel_to_credit_note``, the same routine the
   inbound ``orders/cancelled`` webhook uses — shipped orders are refused),
2. posts a chatter note saying who cancelled, why, and what follows, and
3. enqueues ONE ``luumos.shopify.order.cancel.queue.line`` whose ``_process_outbound``
   runs Shopify's ``orderCancel`` (refund to the original payment method +
   restock), stamps the credit note with the Shopify refund GID (double
   credit-note guard) and registers + reconciles the refund payment.

Gated by the **Sync Order Cancels** setting (``shopify_connector_by_luumos.sync_order_cancel``):
OFF refuses BEFORE anything is cancelled in Odoo, so the button never half-cancels
(Odoo cancelled, Shopify untouched). An Odoo-only cancel stays the standard
Cancel button.
"""
import logging

from markupsafe import Markup

from odoo import api, fields, models, _
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)

CANCEL_SYNC_PARAM = 'shopify_connector_by_luumos.sync_order_cancel'


class LuumosShopifyOrderCancelWizard(models.TransientModel):
    _name = 'luumos.shopify.order.cancel.wizard'
    _description = 'Cancel in Shopify Wizard'

    sale_order_id = fields.Many2one('sale.order', required=True, readonly=True)
    luumos_shopify_instance_id = fields.Many2one(
        related='sale_order_id.luumos_shopify_instance_id', readonly=True)
    reason_id = fields.Many2one(
        'luumos.shopify.order.reason', string='Reason', required=True,
        domain=[('for_cancel', '=', True)],
        default=lambda self: self._default_reason())
    luumos_shopify_cancel_reason = fields.Selection(
        related='reason_id.luumos_shopify_cancel_reason', string='Shopify Reason', readonly=True)
    refund = fields.Boolean(
        string='Refund in Shopify', default=True,
        help='Refund the customer to the original payment method(s) on Shopify. '
             'The Odoo credit note is then matched with that refund and '
             'reconciled automatically.')
    restock = fields.Boolean(
        string='Restock in Shopify', default=True,
        help='Put the items back into Shopify inventory.')
    notify_customer = fields.Boolean(
        string='Notify Customer', default=False,
        help='Let Shopify send the customer its order-cancelled email.')
    staff_note = fields.Char(
        string='Staff Note', help='Internal note stored on the Shopify order.')
    currency_id = fields.Many2one(
        related='sale_order_id.currency_id', readonly=True)
    amount_invoiced = fields.Monetary(
        compute='_compute_amounts', string='Invoiced',
        help='Posted invoice total that will be reversed into a credit note.')
    amount_paid = fields.Monetary(
        compute='_compute_amounts', string='Paid in Odoo',
        help='Money-in payment the connector registered for this order.')
    has_done_picking = fields.Boolean(compute='_compute_amounts')
    warning = fields.Char(compute='_compute_amounts')

    @api.model
    def _default_reason(self):
        return self.env['luumos.shopify.order.reason'].search(
            [('for_cancel', '=', True)], order='sequence, name', limit=1)

    @api.depends('sale_order_id')
    def _compute_amounts(self):
        for wiz in self:
            order = wiz.sale_order_id
            posted = order.invoice_ids.filtered(
                lambda i: i.state == 'posted' and i.move_type == 'out_invoice')
            wiz.amount_invoiced = sum(posted.mapped('amount_total'))
            payments = self.env['account.payment'].search(
                [('luumos_shopify_order_id', '=', order.id), ('state', 'in', ('posted', 'paid', 'in_process'))])
            wiz.amount_paid = sum(payments.mapped('amount'))
            wiz.has_done_picking = bool(order.picking_ids.filtered(lambda p: p.state == 'done'))
            warning = ''
            if wiz.has_done_picking:
                warning = _('A delivery of this order is already done — it cannot be '
                            'cancelled. Use a return instead.')
            elif not order.luumos_shopify_external_id:
                warning = _('This order has no Shopify order id, so it cannot be '
                            'cancelled in Shopify.')
            elif not posted:
                warning = _('No posted invoice: no credit note will be created; the '
                            'Shopify refund (if any) is booked on Shopify only.')
            wiz.warning = warning

    @api.model
    def default_get(self, fields_list):
        res = super().default_get(fields_list)
        order_id = self.env.context.get('active_id')
        if order_id and self.env.context.get('active_model', 'sale.order') == 'sale.order':
            res['sale_order_id'] = order_id
        return res

    # ------------------------------------------------------------------ #
    #  Confirmation                                                      #
    # ------------------------------------------------------------------ #
    def action_confirm_cancel(self):
        self.ensure_one()
        order = self.sale_order_id
        instance = order.luumos_shopify_instance_id
        if not instance:
            raise UserError(_('This is not a Shopify order.'))
        if order.state == 'cancel':
            raise UserError(_('This order is already cancelled.'))
        if not order.luumos_shopify_external_id:
            raise UserError(_('This order has no Shopify order id, so it cannot be '
                              'cancelled in Shopify. Use the standard Cancel button '
                              'for an Odoo-only cancellation.'))
        if order.picking_ids.filtered(lambda p: p.state == 'done'):
            raise UserError(_('A delivery of this order is already done. A shipped '
                              'order cannot be cancelled — create a return instead.'))
        enabled = self.env['ir.config_parameter'].sudo().get_param(
            CANCEL_SYNC_PARAM) in ('1', 'True', 'true')
        if not enabled:
            raise UserError(_('Nothing was cancelled: "Cancellations" is off in the '
                              'Settings > Shopify (Order Changes Made in Odoo). Switch '
                              'it on to cancel orders in Shopify from Odoo, or use '
                              'the standard Cancel button to cancel in Odoo only.'))

        # Deliveries at a warehouse go first. Checked before anything
        # changes, so a refusal leaves the order exactly as it was. Only a
        # status change between the check and the cancel leaves some deliveries
        # cancelled: that must be kept, so no UserError then.
        status, blocked = order._luumos_shopify_cancel_deliveries_first()
        if status == 'blocked':
            raise UserError(order._luumos_shopify_3pl_blocked_message(blocked))
        if status == 'partial':
            order._luumos_shopify_report_3pl_block(blocked, cancelling=True)
            return {
                'type': 'ir.actions.client',
                'tag': 'display_notification',
                'params': {
                    'title': _('Not cancelled'),
                    'message': order._luumos_shopify_3pl_blocked_message(blocked),
                    'type': 'warning',
                    'sticky': True,
                    'next': {'type': 'ir.actions.act_window_close'},
                },
            }
        before = order.invoice_ids.filtered(
            lambda i: i.state == 'posted' and i.move_type == 'out_refund')
        reason_label = self.reason_id.name
        message = _('Order %(order)s cancelled by %(user)s from Odoo (reason: %(reason)s); '
                    'the cancellation is pushed to Shopify.') % {
            'order': order.name, 'user': self.env.user.name, 'reason': reason_label}
        applied = order._luumos_shopify_cancel_to_credit_note(
            reason=_('Order cancelled: %s') % reason_label, message=message)
        if not applied:
            raise UserError(_('The order could not be cancelled (a delivery is done).'))

        order.invalidate_recordset(['invoice_ids'])
        credit_notes = order.invoice_ids.filtered(
            lambda i: i.state == 'posted' and i.move_type == 'out_refund') - before
        self._post_cancel_summary(order, credit_notes)
        self._enqueue_shopify_cancel(order, credit_notes)
        # Stay on the order: the queue line wakes its drain cron, so
        # Shopify is told within seconds and the outcome lands in the chatter.
        return {'type': 'ir.actions.act_window_close'}

    def _post_cancel_summary(self, order, credit_notes):
        parts = [_('Cancelled in Odoo by %(user)s — reason: %(reason)s (Shopify: %(enum)s).') % {
            'user': self.env.user.name, 'reason': self.reason_id.name,
            'enum': self.luumos_shopify_cancel_reason or 'OTHER'}]
        if credit_notes:
            links = ', '.join(
                "<a href='#' data-oe-model='account.move' data-oe-id='%d'>%s</a>"
                % (cn.id, cn.display_name) for cn in credit_notes)
            parts.append(_('Credit note(s) posted: %s.') % links)
        else:
            parts.append(_('No posted invoice, so no credit note.'))
        flags = []
        flags.append(_('refund to the original payment method') if self.refund
                     else _('NO Shopify refund'))
        flags.append(_('restock') if self.restock else _('no restock'))
        if self.notify_customer:
            flags.append(_('customer notified by Shopify'))
        parts.append(_('Shopify cancellation queued with %s.') % ', '.join(flags))
        if self.refund and credit_notes:
            parts.append(_('Once Shopify confirms the refund, the credit note is matched '
                           'with it and the refund payment is registered and reconciled.'))
        order.message_post(body=Markup('<p>%s</p>') % Markup(' ').join(
            Markup(p) if 'data-oe-model' in p else p for p in parts))

    def _enqueue_shopify_cancel(self, order, credit_notes):
        instance = order.luumos_shopify_instance_id
        header = self.env['luumos.shopify.order.cancel.queue'].create({
            'luumos_shopify_instance_id': instance.id,
            'trigger_source': 'manual',
        })
        payload = {
            'credit_note_ids': credit_notes.ids,
            'reason': self.luumos_shopify_cancel_reason or 'OTHER',
            'reason_name': self.reason_id.name,
            'refund': bool(self.refund),
            'restock': bool(self.restock),
            'notify_customer': bool(self.notify_customer),
            'staff_note': self.staff_note or '',
            'amount': sum(credit_notes.mapped('amount_total')) if credit_notes else 0.0,
            'currency': order.currency_id.name,
        }
        line = self.env['luumos.shopify.order.cancel.queue.line']._luumos_shopify_enqueue(
            instance,
            direction='outbound',
            res_model='sale.order',
            res_id=order.id,
            external_id=order.luumos_shopify_external_id,
            payload=payload,
            trigger_source='manual',
            queue=header,
            source_event_id='luumos_shopify_order_cancel:%s' % order.id,
        )
        if not header.line_ids:
            header.unlink()
            order.message_post(body=Markup('<p>%s</p>') % _(
                'Shopify cancellation NOT queued again: an identical cancel request '
                'for this order is already queued.'))
            return False
        order.message_post(body=Markup(_(
            "Shopify cancellation queued: "
            "<a href='#' data-oe-model='%(model)s' data-oe-id='%(lid)d'>%(lname)s</a>"
        )) % {'model': line._name, 'lid': line.id, 'lname': line.display_name})
        return line
