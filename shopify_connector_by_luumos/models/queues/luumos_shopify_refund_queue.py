# -*- coding: utf-8 -*-
"""Shopify refund queue — inbound Refund → Odoo credit note.

A Shopify ``Refund`` fires when a merchant returns money to a customer. This
handler turns it into an Odoo credit note (``account.move`` of type
``out_refund``) built by REVERSING the order's posted customer invoice and then
keeping only the refunded line items.

Business rules:

* Idempotency-first — resolve the ORDER via ``luumos.shopify.external.id`` ('order'), then
  dedup the REFUND via ``luumos.shopify.external.id`` ('refund') before writing. Replaying
  a refund line never mints a second credit note.
* Invoice-gated — a credit note is a reversal of a POSTED ``out_invoice``. With no
  posted invoice we RAISE a retryable error so the line self-heals once the
  invoice is created/posted (surfaced as a reprocessable failure).
* Line matching — each Shopify refund line carries the original ``LineItem`` GID;
  we match it to the reversed move's lines via the sale line's stored line-item
  GID (``luumos_shopify_line_id``, when present) else by product, and delete the move lines
  that were NOT refunded. Quantities are clamped to the refunded quantity.
* Multi-gateway split — a refund can span several transactions (one per gateway).
  Each successful ``kind='REFUND'`` transaction carries its own gateway + amount;
  we register ONE refund payment per transaction on the credit note, routed to that
  gateway's journal / payment method line via ``luumos.shopify.payment.gateway`` (skipping
  ``gift_card``), so the per-gateway split is reflected in Odoo — not merely
  logged. An unmapped gateway falls back
  to the wizard's default journal (money is never silently dropped), and the payment
  step is savepoint-guarded so an accounting hiccup never dead-letters a correctly
  built credit note.
"""
import logging

from odoo import _, fields, models

from ...services.graphql_ops.refund import REFUND_HYDRATE
from ...services.shopify_datetime import luumos_shopify_parse_datetime

_logger = logging.getLogger(__name__)

# Credit-note total is allowed to drift this much from the summed Shopify refund
# transaction amounts before we log a reconciliation warning (same €0.05 order
# tolerance the order handler uses). Also the split-payment sum-check tolerance.
REFUND_RECONCILE_TOLERANCE = 0.05

# `payment_state` values that mean "nothing left to register" (kept in sync with
# sale_order.LUUMOS_SHOPIFY_SETTLED_PAYMENT_STATES — duplicated here so the refund handler
# does not import the order module).
LUUMOS_SHOPIFY_SETTLED_PAYMENT_STATES = ('paid', 'in_payment', 'reversed')

# Shopify gateway code for store-credit / gift-card refunds — NOT a real money
# movement, so it is excluded from split refund payments.
LUUMOS_SHOPIFY_GIFT_CARD_GATEWAY = 'gift_card'


class LuumosShopifyRefundQueue(models.Model):
    _name = 'luumos.shopify.refund.queue'
    _inherit = 'luumos.shopify.queue.header.mixin'
    _description = 'Shopify Refund Queue'

    line_ids = fields.One2many('luumos.shopify.refund.queue.line', 'luumos_shopify_queue_id', string='Lines')


class LuumosShopifyRefundQueueLine(models.Model):
    _name = 'luumos.shopify.refund.queue.line'
    _inherit = 'luumos.shopify.queue.line.mixin'
    _description = 'Shopify Refund Queue Line'

    _luumos_shopify_entity_type = 'refund'
    _luumos_shopify_header_model = 'luumos.shopify.refund.queue'
    _luumos_shopify_sync_param = 'shopify_connector_by_luumos.sync_refund'
    _luumos_shopify_purge_param = 'shopify_connector_by_luumos.shopify_refund_queue_dlt'

    luumos_shopify_queue_id = fields.Many2one(
        'luumos.shopify.refund.queue', required=True, ondelete='cascade', index=True,
    )

    # ------------------------------------------------------------------ #
    #  Hydrate seam                                                       #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_hydrate_query(self):
        """Return ``(query, variables)`` for a full refund-by-GID fetch."""
        self.ensure_one()
        return REFUND_HYDRATE, {'id': self.external_id}

    # ------------------------------------------------------------------ #
    #  Inbound handler                                                    #
    # ------------------------------------------------------------------ #

    def _process_inbound(self):
        """Import a Shopify refund → an Odoo credit note.

        Idempotency-first: resolve the order via ``external.id`` ('order'); dedup
        the refund via ``external.id`` ('refund'). Builds a reversal of the order's
        posted invoice keeping only the refunded lines.

        Returns ``res_model``/``res_id`` for the credit note alongside the cost,
        so the line ends up LINKED to it.
        """
        self.ensure_one()
        instance = self.luumos_shopify_instance_id
        Mapper = self.env['luumos.shopify.external.id'].sudo()

        body = self._luumos_shopify_hydrate()
        if not body:
            raise ValueError('Refund line has neither payload body nor external_id to fetch from.')

        refund_gid = (body.get('admin_graphql_api_id') or body.get('id') or self.external_id)
        if not refund_gid:
            raise ValueError('Refund has no external id (admin_graphql_api_id / id).')

        # --- Idempotency: already imported this refund? ---
        existing = Mapper._luumos_shopify_resolve(instance, 'refund', refund_gid)
        if not existing:
            # A multi-return close books one Shopify refund per return
            # against ONE credit note, and the mapper holds only the first of
            # them. The rest live on `account.move.luumos_shopify_extra_refund_ids`.
            # Without this lookup the `refunds/create` webhook for refund #2
            # would find nothing mapped and mint a SECOND credit note for money
            # the first one already accounts for.
            existing = self.env['account.move'].sudo().search([
                ('luumos_shopify_extra_refund_ids', 'like', refund_gid),
            ], limit=1).filtered(lambda m: refund_gid in m._luumos_shopify_refund_gids())
        if existing and existing.exists():
            _logger.info('shopify_connector_by_luumos: refund %s already mapped to %s — skipping.',
                         refund_gid, existing.display_name)
            return {'actual_cost': self._luumos_shopify_hydrate_cost(body),
                    'res_model': existing._name, 'res_id': existing.id}

        # --- Resolve the parent order. ---
        order = self._luumos_shopify_resolve_refund_order(instance, body)
        # Shopify may have emailed the customer about this refund.
        self._luumos_shopify_schedule_mail_events(order)

        # --- Adopt an already-issued Odoo credit note instead of duplicating. ---
        # An Odoo-side CN may already exist for this order: created by the
        # sale_order_removal wizard, or a human staff refund booked in Odoo
        # (external refunds are human actions). Building another here would double
        # the credit. If a free (un-mapped) posted CN matches the refunded amount,
        # adopt it; otherwise build the reversal as usual.
        credit_note = self._luumos_shopify_adopt_existing_credit_note(instance, order, body)
        adopted = bool(credit_note)
        if not adopted:
            credit_note = self._luumos_shopify_build_credit_note(order, body, refund_gid)

        # --- Record the mapping so replays are idempotent. ---
        Mapper._luumos_shopify_set(instance, credit_note, 'refund', refund_gid)
        # Mirror the link onto the move so the credit note SHOWS which Shopify
        # refund it settles (the mapping table stays authoritative).
        credit_note._luumos_shopify_stamp_refund(instance, refund_gid, order=order)

        # --- Settle the credit note with the money Shopify actually sent back. ---
        # Runs for the ADOPTED note too. It used to sit inside
        # _luumos_shopify_build_credit_note, so the Odoo-first flow — validate a portal
        # return in Odoo, post the credit note, then refund in Shopify — mapped
        # the refund onto the existing note and left it "not paid" forever.
        # Safe on both paths: each registration skips an unposted or
        # already-settled note and clamps to the live residual, so adopting a note
        # a human had already settled registers nothing.
        # Fully isolated: a payment failure must NEVER dead-letter a good credit note.
        try:
            with self.env.cr.savepoint():
                self._luumos_shopify_register_split_refund_payments(
                    credit_note, body, refund_gid, order=order)
        except Exception:  # noqa: BLE001 — deliberate: never re-raise past a good note.
            _logger.exception(
                'shopify_connector_by_luumos: split refund payment registration failed for %s — '
                'credit note %s kept.', refund_gid, credit_note.name,
            )
            self._luumos_shopify_refund_log(
                _('Refund %s: split payment registration failed — credit note %s kept '
                  'for manual follow-up.') % (refund_gid, credit_note.name),
                level='error',
            )

        _logger.info(
            'shopify_connector_by_luumos: %s credit note %s (total=%.2f) for Shopify refund %s on order %s',
            'adopted' if adopted else 'created', credit_note.name,
            credit_note.amount_total, refund_gid, order.name,
        )
        return {'actual_cost': self._luumos_shopify_hydrate_cost(body),
                'res_model': 'account.move', 'res_id': credit_note.id}

    def _luumos_shopify_adopt_existing_credit_note(self, instance, order, body):
        """Return an already-posted credit note this refund should ADOPT (map to)
        rather than duplicate — or an empty move when there is none.

        The connector-side marker for the sale_order_removal ⇄ connector
        coordination: when a refund arrives and Odoo already holds a posted
        ``out_refund`` for the same order that is NOT yet tied to any Shopify
        refund and whose total matches the refunded amount, that CN *is* this
        refund. Adopting it (the caller writes the refund→CN mapping) stops the
        double credit note — whether the CN came from the removal wizard or a
        human staff refund. Amount match within ``REFUND_RECONCILE_TOLERANCE``;
        the oldest free candidate wins so repeated equal-amount refunds each adopt
        a distinct CN deterministically.
        """
        Mapper = self.env['luumos.shopify.external.id'].sudo()
        refund_total = self._luumos_shopify_refund_total(body)
        if not refund_total:
            return self.env['account.move']
        candidates = order.invoice_ids.filtered(
            lambda m: m.move_type == 'out_refund' and m.state == 'posted'
        ).sorted('id')
        for cn in candidates:
            # Already tied to another Shopify refund → not free to adopt.
            if Mapper._luumos_shopify_lookup(instance, 'account.move', cn.id, 'refund'):
                continue
            if abs(cn.amount_total - refund_total) <= REFUND_RECONCILE_TOLERANCE:
                return cn
        return self.env['account.move']

    # ------------------------------------------------------------------ #
    #  Order resolution                                                   #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_resolve_refund_order(self, instance, body):
        """Resolve the sale.order a refund belongs to via external.id ('order').

        The order GID comes from the refund's ``order`` block. Falls back to the
        stored ``luumos_shopify_external_id`` search (same two-step the order handler uses).
        A missing order is RETRYABLE — the order import may not have landed yet.
        """
        Mapper = self.env['luumos.shopify.external.id'].sudo()
        order_block = body.get('order') or {}
        order_ref = (order_block.get('id') or order_block.get('admin_graphql_api_id')
                     or body.get('order_id'))
        if not order_ref:
            raise ValueError('Refund %s carries no parent order id.' % (body.get('id')))
        # Refund webhooks are REST-shaped: order_id is NUMERIC, but the map keys on
        # the Admin GID — normalise so the lookup hits.
        order_gid = self._luumos_shopify_as_gid(order_ref, 'Order')

        order = Mapper._luumos_shopify_resolve(instance, 'order', order_gid)
        if not order:
            order = self.env['sale.order'].sudo().search([
                ('luumos_shopify_instance_id', '=', instance.id),
                ('luumos_shopify_external_id', '=', order_gid),
            ], limit=1)
        if not order or not order.exists():
            raise ValueError(
                'Refund %s references order %s which is not yet imported/linked — '
                'retrying so the credit note self-heals once the order lands.'
                % (body.get('id'), order_gid)
            )
        return order

    # ------------------------------------------------------------------ #
    #  Credit-note construction                                           #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_build_credit_note(self, order, body, refund_gid):
        """Reverse the order's posted invoice, keeping only the refunded lines.

        1. Pick the posted ``out_invoice`` on the order (retryable if none).
        2. Reverse it via ``account.move.reversal`` → a draft ``out_refund``.
        3. Keep only lines whose Shopify line item was refunded; clamp qty to the
           refunded quantity; drop the rest.
        4. Post the credit note and reconcile against the summed refund txn amount.
        """
        invoice = self._luumos_shopify_pick_posted_invoice(order)

        refunded_qty_by_gid = self._luumos_shopify_refunded_qty_by_gid(body)

        note = body.get('note') or _('Shopify refund %s') % refund_gid
        reversal_date = (self._luumos_shopify_parse_dt(body.get('createdAt'))
                         or self._luumos_shopify_parse_dt(body.get('created_at'))
                         or fields.Datetime.now())

        move_reversal = self.env['account.move.reversal'].sudo().with_context(
            active_model='account.move', active_ids=invoice.ids, check_move_validity=False,
        ).create({
            'reason': note,
            'journal_id': invoice.journal_id.id,
            'date': reversal_date.date() if hasattr(reversal_date, 'date') else reversal_date,
        })
        move_reversal.reverse_moves()
        credit_note = move_reversal.new_move_ids
        credit_note.ensure_one()

        # Make the refund AMOUNT exact.
        matched = False
        if refunded_qty_by_gid:
            # Line-detail refund: keep only the refunded lines, clamp quantities.
            matched = self._luumos_shopify_prune_credit_note_lines(credit_note, refunded_qty_by_gid)
        if not matched:
            # Either a pure monetary refund (no line breakdown), or line detail
            # we could not correlate to a single move line. Credit the money
            # Shopify returned — never the whole invoice on a guess.
            self._luumos_shopify_apply_monetary_refund_total(credit_note, body)

        # Post (draft → action_post) unless line pruning emptied it.
        # `invoice_line_ids` is already domain-filtered to product/section/note,
        # and a REAL line carries display_type == 'product' — it is NOT False
        # (that is `sale.order.line`). Testing `not l.display_type` here matched
        # nothing, so every imported refund took the "no lines" branch below and
        # was left in draft, unposted and unreconciled.
        real_lines = credit_note.invoice_line_ids.filtered(
            lambda l: l.display_type == 'product')
        if not real_lines:
            _logger.warning(
                'shopify_connector_by_luumos: refund %s matched no invoice lines on order %s — '
                'leaving credit note %s in draft for manual review.',
                refund_gid, order.name, credit_note.name,
            )
            return credit_note

        if credit_note.state == 'draft':
            credit_note.with_context(check_move_validity=False).action_post()

        self._luumos_shopify_reconcile_refund_total(credit_note, body, refund_gid)

        # NOTE: the refund PAYMENTS are registered by the caller, not here — an
        # adopted credit note needs them just as much as a built one.

        # Reduce the SO line quantities for the refunded items so the order
        # reflects the adjusted quantities (unfulfilled lines only). Isolated:
        # a failure here must never dead-letter a good credit note.
        try:
            with self.env.cr.savepoint():
                self._luumos_shopify_reduce_order_lines(order, refunded_qty_by_gid)
        except Exception:  # noqa: BLE001 — deliberate: never re-raise past a built note.
            _logger.exception(
                'shopify_connector_by_luumos: could not reduce order lines for refund %s — '
                'credit note %s kept.', refund_gid, credit_note.name,
            )
        return credit_note

    def _luumos_shopify_pick_posted_invoice(self, order):
        """Return the order's posted customer invoice to reverse.

        RETRYABLE raise when there is none posted yet — a refund can arrive before
        the invoice is created/validated.
        """
        invoices = order.invoice_ids.filtered(
            lambda m: m.move_type == 'out_invoice' and m.state == 'posted'
        )
        if not invoices:
            raise ValueError(
                'Order %s has no POSTED customer invoice — a Shopify refund needs one '
                'to reverse. Retrying so the credit note self-heals once the invoice '
                'is created and posted.' % order.name
            )
        # Reverse the most recent posted invoice (newest is the safest
        # single-invoice choice when several exist).
        return invoices.sorted(key=lambda m: (m.invoice_date or m.date, m.id), reverse=True)[0]

    def _luumos_shopify_prune_credit_note_lines(self, credit_note, refunded_qty_by_gid):
        """Keep only refunded lines on the reversed move; clamp their quantities.

        Returns True when the refund's line detail actually correlated with this
        note — at least one move line carried a Shopify line-item GID the refund
        names. False means nothing correlated (an order whose sale lines
        never got a ``luumos_shopify_line_id``); the caller then credits the refunded
        MONEY rather than guessing which lines to keep.

        Matching is on the sale line's stored line-item GID (``luumos_shopify_line_id``).
        Once ANY line matches, the matching is trustworthy for this note, so a
        line the refund does not name is dropped — including one we cannot
        identify at all, such as the shipping line on a refund that returned
        goods only (``refund_shipping_lines: []``). Keeping it credited the
        customer for shipping Shopify never refunded.
        """
        if not refunded_qty_by_gid:
            # No per-line detail (e.g. shipping-only / adjustment-only refund):
            # the caller falls back to the monetary total.
            return False
        Line = self.env['account.move.line'].sudo()
        matched, unidentified, to_delete = Line, Line, Line
        for move_line in credit_note.invoice_line_ids:
            # A real invoice line is display_type == 'product' (see the note in
            # _luumos_shopify_build_credit_note); only sections/notes are skipped here.
            if move_line.display_type != 'product':
                continue
            gid = self._luumos_shopify_move_line_shopify_gid(move_line)
            if gid is None:
                unidentified |= move_line
                continue
            if gid not in refunded_qty_by_gid:
                to_delete |= move_line
                continue
            matched |= move_line
            refunded_qty = refunded_qty_by_gid.get(gid)
            if refunded_qty and move_line.quantity and refunded_qty < move_line.quantity:
                move_line.with_context(check_move_validity=False).quantity = refunded_qty
        if not matched:
            # Nothing correlated — delete nothing on a guess.
            return False
        to_delete |= unidentified
        if to_delete:
            to_delete.with_context(check_move_validity=False).unlink()
        return True

    @staticmethod
    def _luumos_shopify_move_line_shopify_gid(move_line):
        """Best-effort Shopify LineItem GID for a credit-note move line.

        Reads a ``luumos_shopify_line_id`` on the linked sale line when the field is present
        (populated by a future order-line enhancement). Returns None when we can't
        identify the line so the caller leaves it in place rather than dropping it.
        """
        sale_lines = move_line.sale_line_ids
        for sale_line in sale_lines:
            gid = getattr(sale_line, 'luumos_shopify_line_id', False)
            if gid:
                return gid
        return None

    def _luumos_shopify_reduce_order_lines(self, order, refunded_qty_by_gid):
        """Reduce SO line quantities by the refunded quantities.

        A Shopify refund that removes/reduces a line on an UNFULFILLED order
        shrinks the Odoo order line to match, so the order total tracks the
        adjusted amount (invoice − credit note = order total). Only lines not yet
        delivered (``qty_delivered == 0``) are reduced — a fulfilled line keeps
        its quantity (goods already shipped: that is a return, not an order edit).
        Matched to the refund via the SO line's ``luumos_shopify_line_id``.
        """
        if not refunded_qty_by_gid:
            return
        for line in order.order_line:
            gid = line.luumos_shopify_line_id
            if not gid or gid not in refunded_qty_by_gid:
                continue
            if line.qty_delivered:
                continue  # fulfilled — do not shrink the ordered quantity
            new_qty = max(0.0, line.product_uom_qty - refunded_qty_by_gid[gid])
            if new_qty != line.product_uom_qty:
                # The delivery may already be picked at the warehouse.
                order._luumos_shopify_lower_line_qty(
                    line, {'product_uom_qty': new_qty}, _('A Shopify refund'))

    def _luumos_shopify_reconcile_refund_total(self, credit_note, body, refund_gid):
        """Log when the credit-note total diverges from the summed refund txns.

        A multi-gateway split refund carries several transactions; their summed
        ``amountSet`` is the money actually returned. We compare it to the built
        credit-note total and warn on drift beyond tolerance — we do NOT force
        the total, because
        the line-accurate reversal is the accounting source of truth.
        """
        txn_total = 0.0
        for txn in self._luumos_shopify_transaction_nodes(body):
            if (txn.get('status') or '').upper() in ('SUCCESS', 'PENDING', '') \
                    and (txn.get('kind') or '').upper() in ('REFUND', ''):
                txn_total += self._luumos_shopify_txn_amount(txn)
        # Fall back to the header total when no refund transactions are itemised.
        if not txn_total:
            txn_total = self._luumos_shopify_amount(body.get('totalRefundedSet'))
        if not txn_total:
            return
        drift = round(txn_total - credit_note.amount_total, 2)
        if abs(drift) > REFUND_RECONCILE_TOLERANCE:
            _logger.warning(
                'shopify_connector_by_luumos: refund %s credit-note total %.2f diverges from '
                'summed Shopify refund transactions %.2f (drift %.2f) — review split '
                'refund / adjustments.',
                refund_gid, credit_note.amount_total, txn_total, drift,
            )

    def _luumos_shopify_apply_monetary_refund_total(self, credit_note, body):
        """No per-line detail on the refund → constrain the credit note to the total.

        A pure monetary refund (Shopify ``order_adjustments`` / shipping-only, with
        no ``refundLineItems``) must credit only the money returned, not the full
        invoice. When the refunded total is below the full reversal we collapse the
        reversed product lines to a single tax-free adjustment line for exactly the
        refunded amount; a full refund (total within tolerance of the reversal) is
        left as the untouched line-accurate reversal.
        """
        refund_total = self._luumos_shopify_refund_total(body)
        if not refund_total:
            # No monetary signal at all — keep the full reversal (safest default).
            return
        if refund_total >= credit_note.amount_total - REFUND_RECONCILE_TOLERANCE:
            # Full (or over-) refund: the whole reversal is already correct.
            return
        product_lines = credit_note.invoice_line_ids.filtered(
            lambda l: l.display_type == 'product')
        if not product_lines:
            return
        keep = product_lines[0]
        drop = product_lines - keep
        keep.with_context(check_move_validity=False).write({
            'quantity': 1.0,
            'price_unit': refund_total,
            'tax_ids': [(5, 0, 0)],
            'name': body.get('note') or _('Shopify partial refund'),
        })
        if drop:
            drop.with_context(check_move_validity=False).unlink()

    def _luumos_shopify_refund_total(self, body):
        """The money Shopify actually returned: summed refund txns else header total."""
        total = 0.0
        for txn in self._luumos_shopify_transaction_nodes(body):
            if (txn.get('kind') or '').upper() in ('REFUND', '') \
                    and (txn.get('status') or '').upper() in ('SUCCESS', 'PENDING', ''):
                total += self._luumos_shopify_txn_amount(txn)
        if not total:
            total = self._luumos_shopify_amount(body.get('totalRefundedSet'))
        return total

    def _luumos_shopify_successful_refund_txns(self, body):
        """Strictly successful refund transactions (one per gateway split)."""
        out = []
        for txn in self._luumos_shopify_transaction_nodes(body):
            if (txn.get('kind') or '').upper() != 'REFUND':
                continue
            if (txn.get('status') or '').upper() != 'SUCCESS':
                continue
            out.append(txn)
        return out

    # ------------------------------------------------------------------ #
    #  Per-gateway split refund payments                                  #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_register_split_refund_payments(self, credit_note, body, refund_gid,
                                              order=None):
        """Register ONE refund payment per successful Shopify transaction.

        A refund can span several gateways; each successful ``kind='REFUND'`` transaction carries its
        own gateway + amount. We register one (possibly partial) payment on the
        credit note per transaction, routed to that gateway's journal / payment
        method line via ``luumos.shopify.payment.gateway`` — skipping ``gift_card`` (store
        credit, not a real money movement).

        ROBUSTNESS / MONEY-SAFETY:
        * an unmapped gateway (or one without a journal) falls back to the wizard's
          default journal and is logged — money is never silently dropped;
        * every payment is savepoint-guarded (see ``_luumos_shopify_register_one_refund_payment``);
        * a sum-check compares the money registered against the non-gift_card
          transaction total and logs on drift beyond tolerance.

        IDEMPOTENCY: the whole refund is deduped upstream on the refund GID, so this
        only runs on a first import; each registration additionally clamps to the
        live residual so a re-entry cannot double-pay.
        """
        instance = self.luumos_shopify_instance_id
        Gateway = self.env['luumos.shopify.payment.gateway'].sudo()
        txns = self._luumos_shopify_successful_refund_txns(body)

        if not txns:
            # No itemised transactions: one fallback payment for the whole residual.
            amount = credit_note.amount_residual or self._luumos_shopify_refund_total(body)
            if amount and amount > 0:
                self._luumos_shopify_register_one_refund_payment(
                    credit_note, amount, self.env['account.journal'],
                    self.env['account.payment.method.line'], 'default', refund_gid,
                    order=order,
                )
            return

        expected = 0.0     # non-gift_card money we intend to register
        registered = 0.0
        fallbacks = []
        for txn in txns:
            gateway_code = (txn.get('gateway') or '').strip()
            amount = self._luumos_shopify_txn_amount(txn)
            if amount <= 0:
                continue
            if gateway_code.lower() == LUUMOS_SHOPIFY_GIFT_CARD_GATEWAY:
                _logger.info(
                    'shopify_connector_by_luumos: refund %s — skipping gift_card portion %.2f '
                    '(store credit, not a money movement).', refund_gid, amount,
                )
                continue
            expected += amount
            mapping = Gateway._luumos_shopify_match(
                instance, gateway_code, order.luumos_shopify_tags if order else None)
            journal = mapping.journal_id if mapping else self.env['account.journal']
            method_line = (mapping.payment_method_line_id if mapping
                           else self.env['account.payment.method.line'])
            if not journal:
                fallbacks.append(gateway_code or 'unknown')
            registered += self._luumos_shopify_register_one_refund_payment(
                credit_note, amount, journal, method_line,
                gateway_code or 'default', refund_gid, order=order, txn=txn,
            )

        if fallbacks:
            self._luumos_shopify_refund_log(
                _('Refund %s: gateway(s) %s unmapped or without a journal — refund '
                  'payment registered on the default journal instead.')
                % (refund_gid, ', '.join(fallbacks)),
                level='warning',
            )
        drift = round(expected - registered, 2)
        if abs(drift) > REFUND_RECONCILE_TOLERANCE:
            self._luumos_shopify_refund_log(
                _('Refund %s: registered split payments total %.2f diverge from the '
                  'intended Shopify transaction total %.2f (drift %.2f) — review.')
                % (refund_gid, registered, expected, drift),
                level='warning',
            )

    def _luumos_shopify_register_one_refund_payment(self, credit_note, amount, journal,
                                           method_line, label, refund_gid,
                                           order=None, txn=None):
        """Register ONE (possibly partial) refund payment on the credit note.

        Guards double-pay by clamping to the LIVE residual and skipping when nothing
        is left to pay. Routes to ``journal`` when given, else lets the register
        wizard pick the company default. Runs inside a savepoint; a failure is
        logged and swallowed (returns 0.0) so a correctly-built credit note is never
        dead-lettered by an accounting hiccup. Returns the amount actually paid.
        """
        if credit_note.state != 'posted':
            return 0.0
        if credit_note.payment_state in LUUMOS_SHOPIFY_SETTLED_PAYMENT_STATES:
            return 0.0
        credit_note.invalidate_recordset(['amount_residual', 'payment_state'])
        residual = credit_note.amount_residual
        if not residual or residual <= 0:
            return 0.0
        pay_amount = min(amount, residual)
        if pay_amount <= 0:
            return 0.0
        before_ids = set(credit_note.matched_payment_ids.ids)
        try:
            with self.env.cr.savepoint():
                wizard_vals = {
                    'amount': pay_amount,
                    'communication': _('Shopify refund %s') % refund_gid,
                }
                if journal:
                    wizard_vals['journal_id'] = journal.id
                    # Only route via the mapping's method line when it is compatible
                    # with an outbound (customer refund) payment on this journal.
                    if method_line and method_line in journal.outbound_payment_method_line_ids:
                        wizard_vals['payment_method_line_id'] = method_line.id
                wizard = self.env['account.payment.register'].sudo().with_context(
                    active_model='account.move', active_ids=credit_note.ids,
                ).create(wizard_vals)
                wizard.action_create_payments()
            # Carry the Shopify identity onto the payment we just made. Without
            # this the credit note's payment shows no gateway, no transaction and
            # no order — the invoice side has carried them since the first import
            # and nothing ever back-filled the refund side.
            self.env['luumos.shopify.payment.match.mixin']._luumos_shopify_stamp_refund_payments(
                self.luumos_shopify_instance_id, credit_note, before_ids,
                order=order or credit_note.luumos_shopify_order_id,
                txn=txn or {'gateway': label if label != 'default' else False},
            )
            return pay_amount
        except Exception as exc:  # noqa: BLE001 — deliberate: never dead-letter the note.
            _logger.exception(
                'shopify_connector_by_luumos: refund %s payment (%s, %.2f) failed — credit note '
                '%s kept.', refund_gid, label, pay_amount, credit_note.name,
            )
            self._luumos_shopify_refund_log(
                _('Refund %s: payment on journal "%s" for %.2f failed: %s')
                % (refund_gid, journal.display_name if journal else 'default',
                   pay_amount, exc),
                level='error', message=str(exc),
            )
            return 0.0

    def _luumos_shopify_refund_log(self, summary_text, level='info', message=None):
        """Best-effort ``luumos.shopify.log`` entry for the refund line; silent with no instance."""
        self.ensure_one()
        instance = self.luumos_shopify_instance_id
        if not instance:
            return False
        try:
            with self.env.cr.savepoint():
                return self.env['luumos.shopify.log'].sudo()._luumos_shopify_log(
                    instance, summary_text, level=level,
                    direction='inbound', message=message, job_line=self,
                )
        except Exception:  # noqa: BLE001 — logging must never break the flow.
            _logger.exception('shopify_connector_by_luumos: could not write luumos.shopify.log for refund.')
            return False

    # ------------------------------------------------------------------ #
    #  Payload normalisation helpers (GraphQL nodes / webhook lists)      #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_refunded_qty_by_gid(self, body):
        """``{LineItem GID: refunded qty}`` from EITHER payload shape.

        GraphQL nests the original line under ``lineItem`` and its ``id`` is
        already an Admin GID. The REST ``refunds/create`` webhook — which is what
        ``_luumos_shopify_hydrate`` returns for this queue, since it does not force the
        full fetch — nests it under ``line_item`` with a NUMERIC ``id`` and the
        GID in ``admin_graphql_api_id``. Reading only the GraphQL key left this
        map empty on every webhook-borne refund, so the reversal was never pruned
        to the refunded lines and the customer was credited the whole invoice
       .
        """
        out = {}
        for node in self._luumos_shopify_refund_line_nodes(body):
            li = node.get('lineItem') or node.get('line_item') or {}
            ref = (li.get('admin_graphql_api_id') or li.get('id')
                   or node.get('line_item_id'))
            if not ref:
                continue
            gid = self._luumos_shopify_as_gid(ref, 'LineItem')
            out[gid] = out.get(gid, 0.0) + float(node.get('quantity') or 0.0)
        return out

    def _luumos_shopify_txn_amount(self, txn):
        """The money on ONE refund transaction, in either payload shape.

        GraphQL: ``amountSet { shopMoney { amount } }``. REST webhook: a flat
        ``amount`` string. Reading only the GraphQL key valued every
        webhook-borne refund at 0.00 — which silently disabled BOTH the
        adopt-an-existing-credit-note path (it returns early on a zero total, so
        a second credit note was minted) and the refund payment registration
        (every transaction was skipped as ``amount <= 0``, leaving the note
        "not paid" forever).
        """
        money_set = txn.get('amountSet')
        if money_set:
            return self._luumos_shopify_amount(money_set)
        try:
            return float(txn.get('amount') or 0.0)
        except (TypeError, ValueError):
            return 0.0

    @staticmethod
    def _luumos_shopify_refund_line_nodes(body):
        items = body.get('refundLineItems')
        if isinstance(items, dict):
            return items.get('nodes') or []
        if isinstance(items, list):
            return items
        return body.get('refund_line_items') or []

    @staticmethod
    def _luumos_shopify_transaction_nodes(body):
        txns = body.get('transactions')
        if isinstance(txns, dict):
            return txns.get('nodes') or []
        if isinstance(txns, list):
            return txns
        return []

    @staticmethod
    def _luumos_shopify_amount(money_set):
        if not money_set:
            return 0.0
        if 'shopMoney' in money_set:
            money_set = money_set.get('shopMoney') or {}
        try:
            return float(money_set.get('amount') or 0.0)
        except (TypeError, ValueError):
            return 0.0

    def _luumos_shopify_parse_dt(self, value):
        """Parse a Shopify ISO-8601 datetime → naive UTC for Odoo, or False.

        Delegates to the shared parser — see the note there; the
        inline version never parsed a `T` separator and always answered False.
        """
        return luumos_shopify_parse_datetime(value)

    @staticmethod
    def _luumos_shopify_hydrate_cost(data):
        cost = ((data.get('extensions') or {}).get('cost') or {}) if isinstance(data, dict) else {}
        return int(cost.get('actualQueryCost') or 0)
