# -*- coding: utf-8 -*-
"""Remove Items wizard — take undelivered items off a Shopify order.

For every selected line it:

1. pulls the removed quantity off the open outgoing move FIRST (so the ordered
   quantity write below procures nothing — no phantom corrective return),
2. reduces the sale line's ordered quantity (never below what is delivered),
   clawing back the adjacent Shopify discount line(s) proportionally, and
3. posts one credit note per source invoice for the invoiced portion.

The Shopify refund is then handled by the connector's removal queue, gated by
the **Sync Order Removals** setting (``shopify_connector_by_luumos.sync_order_removal``):

* OFF (default) — the Odoo credit note owns the refund; nothing is enqueued and
  a chatter note says so (the inbound refund path adopts the credit note when
  staff refund in Shopify).
* ON — one ``luumos.shopify.order.removal.queue.line`` per credit note, whose
  ``_process_outbound`` posts ``refundCreate`` and stamps the credit note's
  refund GID (double credit-note guard).
"""
import logging

from markupsafe import Markup

from odoo import api, fields, models, _
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)

# Move states that count as "not validated" — anything but done / cancel.
OPEN_MOVE_STATES = ('draft', 'waiting', 'confirmed', 'assigned')
REMOVAL_SYNC_PARAM = 'shopify_connector_by_luumos.sync_order_removal'


class LuumosShopifyOrderRemovalWizard(models.TransientModel):
    _name = 'luumos.shopify.order.removal.wizard'
    _description = 'Shopify Remove Items Wizard'

    sale_order_id = fields.Many2one('sale.order', required=True, readonly=True)
    luumos_shopify_instance_id = fields.Many2one(
        related='sale_order_id.luumos_shopify_instance_id', readonly=True)
    payment_id = fields.Many2one(
        'account.payment', string='Original Payment', readonly=True,
        help='The money-in payment the connector registered for this order.')
    currency_id = fields.Many2one('res.currency', compute='_compute_payment_amount')
    amount = fields.Monetary(compute='_compute_payment_amount')
    line_ids = fields.One2many(
        'luumos.shopify.order.removal.wizard.line', 'wizard_id', string='Products')

    @api.depends('payment_id', 'sale_order_id')
    def _compute_payment_amount(self):
        for wiz in self:
            pay = wiz.payment_id
            wiz.currency_id = (pay.currency_id if pay else False) or wiz.sale_order_id.currency_id
            wiz.amount = pay.amount if pay else 0.0

    @api.model
    def default_get(self, fields_list):
        res = super().default_get(fields_list)
        order_id = self.env.context.get('active_id')
        if not order_id or self.env.context.get('active_model', 'sale.order') != 'sale.order':
            return res
        order = self.env['sale.order'].browse(order_id)
        res['sale_order_id'] = order.id
        lines = []
        for sol in order.order_line:
            if sol.display_type or sol.product_id.type == 'service':
                continue
            available = sol.product_uom_qty - sol.qty_delivered
            if available <= 0:
                continue
            # At least one outgoing move that is not validated (or cancelled).
            if not any(m.state != 'done' and m.location_dest_id.usage == 'customer'
                       for m in sol.move_ids):
                continue
            lines.append((0, 0, {
                'sale_order_line_id': sol.id,
                'available_to_remove': available,
                'qty_to_remove': 0.0,  # operator opts in per line
            }))
        res['line_ids'] = lines
        payment = self.env['account.payment'].search(
            [('luumos_shopify_order_id', '=', order.id)], limit=1)
        if payment:
            res['payment_id'] = payment.id
        return res

    # ------------------------------------------------------------------ #
    #  Confirmation                                                      #
    # ------------------------------------------------------------------ #
    def action_confirm_removal(self):
        self.ensure_one()
        order = self.sale_order_id
        if not order.luumos_shopify_instance_id:
            raise UserError(_('This is not a Shopify order.'))
        lines_to_process = self.line_ids.filtered(lambda l: l.qty_to_remove > 0)
        if not lines_to_process:
            raise UserError(_('Please set a quantity to remove for at least one line.'))

        # Deliveries at a warehouse go first. The removal cuts the moves
        # itself, and once it has cancelled all of them the delivery is no longer
        # open, so the warehouse would never hear of it and would ship it.
        # Checked before anything changes; the released deliveries are sent to
        # the warehouse again with what is left.
        pickings = lines_to_process.sale_order_line_id.move_ids.filtered(
            lambda m: m.state in OPEN_MOVE_STATES
            and m.location_dest_id.usage == 'customer').picking_id
        status, blocked, released = order._luumos_shopify_3pl_release_pickings(pickings)
        if status == 'blocked':
            raise UserError(order._luumos_shopify_3pl_blocked_message(blocked))
        lines_to_process = lines_to_process.with_context(**pickings._luumos_shopify_3pl_skip_cancel_context())
        credit_plan = self._apply_removals(lines_to_process)
        if released:
            released._luumos_shopify_3pl_resend()
        if blocked:
            # Only after a status change between the check and the cancel:
            # the warehouse still has the old quantities.
            order._luumos_shopify_report_3pl_block(
                blocked,
                summary=_('Items removed in Odoo, but the warehouse ships the old quantities'),
                detail=_('The items were removed in Odoo, but the warehouse could '
                         'not cancel the delivery and still has the old quantities.'))
        self._post_removal_summary(order, lines_to_process, credit_plan)
        for invoice, plan in credit_plan.items():
            plan['credit_note'] = self._create_credit_note(invoice, plan['qtys'], plan['reasons'])
        self._enqueue_shopify_refund(order, credit_plan)
        return {'type': 'ir.actions.act_window_close'}

    def _apply_removals(self, wizard_lines):
        """Cut the moves + ordered quantities; return the credit plan
        ``{invoice: {'qtys': {sale_line_id: qty}, 'reasons': {str}}}``."""
        credit_plan = {}
        for wline in wizard_lines:
            sol = wline.sale_order_line_id
            if not sol:
                continue
            # Recompute server-side: ``available_to_remove`` is readonly in the
            # view, so the client never sends it back (it would arrive as 0).
            ordered = sol.product_uom_qty
            available = ordered - sol.qty_delivered
            qty = min(wline.qty_to_remove, available)
            if qty <= 0:
                continue
            factor = (qty / ordered) if ordered else 0.0
            reason = wline.reason_id.name or ''
            discount_lines = self._related_discount_lines(sol)

            # 1. Move first (see module docstring), 2. ordered quantity.
            #
            # `price_unit` is re-asserted in the SAME write: it is a stored
            # compute with readonly=False that depends on `product_uom_qty`, so
            # changing the quantity re-prices the line off the pricelist and
            # throws away what the customer was ACTUALLY charged (a 75.00 line
            # came back as the product's 1.00 list price).
            # An explicit value in the same write wins over the recompute, so
            # the removed line keeps its real price as history.
            self._reduce_delivery_qty(sol, qty)
            sol.write({
                'product_uom_qty': max(ordered - qty, sol.qty_delivered),
                'price_unit': sol.price_unit,
            })

            # 3. Credit plan for the invoiced portion (+ proportional discount).
            line_credit = {}
            product_credit = min(qty, sol.qty_invoiced)
            if product_credit > 0:
                line_credit[sol.id] = product_credit
            for dsol in discount_lines:
                d_remove = dsol.product_uom_qty * factor
                if d_remove <= 0:
                    continue
                dsol.write({
                    'product_uom_qty': max(dsol.product_uom_qty - d_remove, 0.0),
                    'price_unit': dsol.price_unit,  # same re-pricing trap as above
                })
                d_credit = min(d_remove, dsol.qty_invoiced)
                if d_credit > 0:
                    line_credit[dsol.id] = line_credit.get(dsol.id, 0.0) + d_credit
            if not line_credit:
                continue
            invoice = sol.invoice_lines.filtered(
                lambda l: l.move_id.move_type == 'out_invoice'
                and l.move_id.state == 'posted').mapped('move_id')[:1]
            if not invoice:
                continue
            plan = credit_plan.setdefault(invoice, {'qtys': {}, 'reasons': set()})
            for line_id, credit in line_credit.items():
                plan['qtys'][line_id] = plan['qtys'].get(line_id, 0.0) + credit
            if reason:
                plan['reasons'].add(reason)
        return credit_plan

    def _post_removal_summary(self, order, wizard_lines, credit_plan):
        """Chatter: which items were removed, why, and whether a credit note
        follows — every step of a removal must be visible on the order."""
        items = []
        for wline in wizard_lines:
            sol = wline.sale_order_line_id
            if not sol:
                continue
            items.append('%s × %s (%s)' % (
                sol.product_id.display_name, wline.qty_to_remove,
                wline.reason_id.name or _('no reason')))
        if not items:
            return
        body = _('Items removed from the order by %(user)s: %(items)s. Open delivery '
                 'quantities were reduced accordingly.') % {
            'user': self.env.user.name, 'items': '; '.join(items)}
        if credit_plan:
            body += ' ' + _('A credit note follows for the invoiced portion.')
        else:
            body += ' ' + _('Nothing invoiced for these items, so no credit note '
                            'and no Shopify refund.')
        order.message_post(body=Markup('<p>%s</p>') % body)

    # ------------------------------------------------------------------ #
    #  Helpers                                                           #
    # ------------------------------------------------------------------ #
    def _reduce_delivery_qty(self, sol, qty):
        """Reduce (or cancel) the open outgoing moves of ``sol`` by ``qty``."""
        open_moves = sol.move_ids.filtered(
            lambda m: m.state in OPEN_MOVE_STATES
            and m.location_dest_id.usage == 'customer').sorted('id')
        to_remove = qty
        for move in open_moves:
            if to_remove <= 0:
                break
            cut = min(move.product_uom_qty, to_remove)
            new_demand = move.product_uom_qty - cut
            if new_demand <= 0:
                move._action_cancel()
                # Zero the demand too: a warehouse bridge may send every move
                # with product_uom_qty > 0 regardless of state, and a cancelled
                # move still showing demand 1 would be sent to the warehouse.
                move.with_context(check_move_validity=False).product_uom_qty = 0
            else:
                move.product_uom_qty = new_demand
            to_remove -= cut

    def _discount_product(self):
        raw = self.env['ir.config_parameter'].sudo().get_param(
            'shopify_connector_by_luumos.discount_product_id')
        if not raw:
            return self.env['product.product']
        try:
            product = self.env['product.product'].browse(int(raw))
        except (TypeError, ValueError):
            return self.env['product.product']
        return product if product.exists() else self.env['product.product']

    def _related_discount_lines(self, sol):
        """Discount-product service lines in the service block right after
        ``sol`` (the order importer places a line's discount there)."""
        discount_product = self._discount_product()
        related = self.env['sale.order.line']
        if not discount_product:
            return related
        started = False
        for line in sol.order_id.order_line:
            if line.id == sol.id:
                started = True
                continue
            if not started or line.display_type:
                continue
            if line.product_id.type != 'service':
                break
            if line.product_id == discount_product:
                related |= line
        return related

    def _create_credit_note(self, invoice, qtys, reasons):
        """Reverse ``invoice`` into a POSTED credit note holding only the removed
        lines at their removed quantities; left open (not reconciled)."""
        order = self.sale_order_id
        reasons_text = ', '.join(sorted(r for r in reasons if r))
        reversal = self.env['account.move.reversal'].with_context(
            active_model='account.move', active_ids=invoice.ids,
        ).create({
            'reason': reasons_text or _('Item removal'),
            'journal_id': invoice.journal_id.id,
            'date': fields.Date.context_today(self),
        })
        reversal.reverse_moves()
        credit_note = reversal.new_move_ids
        if not credit_note:
            return self.env['account.move']

        delete_lines = self.env['account.move.line']
        for ml in credit_note.invoice_line_ids:
            matched = ml.sale_line_ids.filtered(lambda s: s.id in qtys)
            if matched:
                ml.quantity = qtys[matched[0].id]
            else:
                delete_lines += ml
        if delete_lines:
            delete_lines.with_context(check_move_validity=False).unlink()
        credit_note.action_post()
        # Posting a reversal auto-reconciles it against the invoice ("Paid");
        # undo that so it stays an open customer credit.
        credit_note.line_ids.filtered(
            lambda l: l.account_id.account_type in ('asset_receivable', 'liability_payable')
            and l.reconciled).remove_move_reconcile()

        order.message_post(body=Markup(_(
            "Credit note posted for item removal: "
            "<a href='#' data-oe-model='account.move' data-oe-id='%d'>%s</a>"
        )) % (credit_note.id, credit_note.display_name))
        return credit_note

    def _enqueue_shopify_refund(self, order, credit_plan):
        """Enqueue the Shopify refund on the connector's removal queue, gated by
        the Sync Order Removals setting. Returns the header or False."""
        instance = order.luumos_shopify_instance_id
        order_gid = order.luumos_shopify_external_id
        if not order_gid:
            _logger.warning(
                'shopify_connector_by_luumos: sale order %s has a Shopify instance but no '
                'order GID; skipping the Shopify refund enqueue.', order.name)
            order.message_post(body=Markup('<p>%s</p>') % _(
                'Shopify refund NOT queued: this order has no Shopify order GID. '
                'The Odoo credit note owns the refund; refund the customer in '
                'Shopify by hand if needed.'))
            return False
        enabled = self.env['ir.config_parameter'].sudo().get_param(
            REMOVAL_SYNC_PARAM) in ('1', 'True', 'true')
        if not enabled:
            order.message_post(body=Markup('<p>%s</p>') % _(
                'The Odoo credit note is the only refund: nothing was sent to '
                'Shopify. Switch on "Item Removals" in Settings > Shopify to '
                'refund removed items in Shopify too.'))
            return False

        Line = self.env['luumos.shopify.order.removal.queue.line']
        header = self.env['luumos.shopify.order.removal.queue'].create({
            'luumos_shopify_instance_id': instance.id,
            'trigger_source': 'manual',
        })
        for idx, (invoice, plan) in enumerate(credit_plan.items()):
            refund_line_items = []
            for sol_id, qty in plan.get('qtys', {}).items():
                sol = self.env['sale.order.line'].browse(sol_id)
                if not sol.luumos_shopify_line_id:
                    _logger.warning(
                        'shopify_connector_by_luumos: sale order line %d has no Shopify line '
                        'GID; skipped from the refund payload.', sol_id)
                    continue
                refund_line_items.append({
                    'line_item_gid': sol.luumos_shopify_line_id,
                    'quantity': int(qty),
                    'restock': False,  # removals never restock
                })
            if not refund_line_items:
                continue
            reasons_text = ', '.join(sorted(r for r in plan.get('reasons', set()) if r))
            credit_note = plan.get('credit_note') or self.env['account.move']
            payload = {
                'credit_note_id': credit_note.id or None,
                # Odoo is the master of what the customer gets back: the queue
                # sends this amount as the refund's money leg (parent = the
                # original Shopify payment). Without it Shopify refunds 0.00.
                'amount': credit_note.amount_total if credit_note else None,
                'currency': credit_note.currency_id.name if credit_note else None,
                'note': reasons_text or _('Item removal'),
                'refund_line_items': refund_line_items,
            }
            # One source_event_id per credit note: multi-invoice removals must
            # not collapse onto one deduped line; a retry of the same CN dedups.
            Line._luumos_shopify_enqueue(
                instance,
                direction='outbound',
                res_model='sale.order',
                res_id=order.id,
                external_id=order_gid,
                payload=payload,
                trigger_source='manual',
                queue=header,
                source_event_id='luumos_shopify_order_removal:%s:%s'
                % (order.id, credit_note.id or ('plan%d' % idx)),
            )
        if not header.line_ids:
            header.unlink()
            order.message_post(body=Markup('<p>%s</p>') % _(
                'Shopify refund NOT queued: none of the removed lines carries a '
                'Shopify line item id, or an identical refund is already queued. '
                'The Odoo credit note owns the refund.'))
            return False
        order.message_post(body=Markup(_(
            "Shopify refund sync queued: "
            "<a href='#' data-oe-model='luumos.shopify.order.removal.queue' data-oe-id='%(qid)d'>%(qname)s</a>"
        )) % {'qid': header.id, 'qname': header.name})
        return header


class LuumosShopifyOrderRemovalWizardLine(models.TransientModel):
    _name = 'luumos.shopify.order.removal.wizard.line'
    _description = 'Shopify Remove Items Wizard Line'

    wizard_id = fields.Many2one(
        'luumos.shopify.order.removal.wizard', required=True, ondelete='cascade')
    sale_order_line_id = fields.Many2one(
        'sale.order.line', string='Order Line', ondelete='cascade')
    product_id = fields.Many2one(
        'product.product', string='Product',
        related='sale_order_line_id.product_id', store=True)
    qty_ordered = fields.Float(
        string='Ordered', digits='Product Unit of Measure',
        related='sale_order_line_id.product_uom_qty')
    qty_delivered = fields.Float(
        string='Delivered', digits='Product Unit of Measure',
        related='sale_order_line_id.qty_delivered')
    qty_invoiced = fields.Float(
        string='Invoiced', digits='Product Unit of Measure',
        related='sale_order_line_id.qty_invoiced')
    available_to_remove = fields.Float(
        string='Available', digits='Product Unit of Measure', readonly=True)
    qty_to_remove = fields.Float(
        string='To Remove', digits='Product Unit of Measure')
    reason_id = fields.Many2one(
        'luumos.shopify.order.reason', string='Reason',
        domain=[('applies_to', 'in', ('removal', 'both'))])
