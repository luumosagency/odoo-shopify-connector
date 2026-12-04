# -*- coding: utf-8 -*-
"""Shopify return queue, OUTBOUND half — Odoo → Shopify.

The inbound half (``luumos_shopify_return_queue.py``, same model) turns a Shopify return
into an Odoo receipt and its credit lines. THIS half is the way back: once the
goods are in and the credit note is posted, Shopify still has to be told — the
money has to move and the return has to be closed — or, when the return is
called off, cancelled.

It carries four payload types (``create`` / ``exchange`` / ``close`` /
``cancel``), plus two retry lanes:

* ``create``   — ``returnCreate``: Odoo raised the return, Shopify is told.
* ``exchange`` — ``returnCreate`` carrying ``exchangeLineItems``, then
  ``returnProcess`` with NO money and ``returnClose``. The swap, end to end.
* ``close``    — ``returnProcess`` with ``financialTransfer.issueRefund`` for ONE
  Shopify return, then (inline, once the refund is confirmed) ``returnClose``.
* ``cancel``   — ``returnCancel``.
* ``finish``   — ``returnClose`` on its own. Enqueued by ``close`` when the money
  went through but closing did not, and by the exchange lanes when the swap was
  processed but not closed; safe to retry forever because it moves none.
* ``exchange_finish`` — ``returnProcess`` + ``returnClose`` for an exchange whose
  return already EXISTS. Enqueued when the create succeeded but processing did
  not. It never calls ``returnCreate``, which is what makes it safe to retry.

Nothing enqueues any of them yet: the callers move behind an instance switch in
the next release.

WHY ONE LINE PER RETURN
--------------------------------
One Odoo credit note can span SEVERAL Shopify returns. Building ONE payload,
taking the return id from the first line and sending every line item against
it makes Shopify reject the items belonging to a sibling return (*"Return line
item was not found." field: input.returnLineItems[1].id*) — R1 and R2 went out
as one request against R1.

Here the SPLIT is the implementation: ``_luumos_shopify_enqueue_close`` groups the credit
note's lines by their Shopify return and creates one queue line per return, each
carrying its own line items and its own share of the money. That also buys
per-return retry, per-return dead-lettering and — because the drain runs each
line in its own savepoint — the guarantee that a sibling return's failure can
never roll back a refund that already left Shopify.

WHY THE CLOSE IS A SEPARATE CALL
-----------------------------------------
``returnProcess`` and ``returnClose`` used to live in ONE GraphQL document.
GraphQL executes root fields unconditionally and in order, so a refund that
FAILED still had its return closed a microsecond later, leaving a return
CLOSED with zero (or a 0.00) refund on the order — a customer unpaid against a
return Shopify calls finished. The close here is a second call, fired only once a refund matching this return's
share has been found and stamped.

WHY A CLOSE FAILURE NEVER RAISES
--------------------------------
The drain wraps each line in a savepoint, so an exception rolls back everything
this line wrote — including the refund stamp. Raising AFTER Shopify has paid the
customer would therefore erase the only record that it paid, and the retry would
refund a second time. So once the money has moved this handler stops raising:
it stamps, registers the refund payment, enqueues a ``finish`` line if closing
failed, and reports the trouble in the result summary and the instance log.
"""
import json
import logging

from odoo import _, api, models

from ...services.graphql_client import ShopifyAPIError
from ...services.graphql_ops.return_sync import (
    EXCHANGE_PRICING, ORDER_FULFILLMENT_LINE_ITEMS, ORDER_OPEN_RETURNS,
    ORDER_REFUNDS, RETURN_CANCEL, RETURN_CLOSE, RETURN_CREATE,
    RETURN_CREATE_EXCHANGE, RETURN_EXCHANGE_STATE, RETURN_PROCESS_EXCHANGE,
    RETURN_PROCESS_REFUND, RETURN_SYNC_STATE,
)
from ...services.refund_split import (
    allocate_refund, describe_parts, order_transactions_input,
)

_logger = logging.getLogger(__name__)

# Shopify ReturnStatus values this queue reasons about.
RETURN_STATUS_CLOSED = 'CLOSED'
RETURN_STATUS_CANCELED = 'CANCELED'  # Shopify's spelling, one L.
RETURN_STATUS_DECLINED = 'DECLINED'
# A return in one of these is finished as far as we are concerned: nothing left
# to process, nothing left to close.
RETURN_STATUS_TERMINAL = (RETURN_STATUS_CLOSED, RETURN_STATUS_CANCELED,
                          RETURN_STATUS_DECLINED)

RETURN_STATUS_OPEN = 'OPEN'

# Shopify's ReturnReason enum. `sale.order.line.luumos_shopify_return_reason` is a plain
# Char — it is written by the return IMPORT from whatever Shopify sent, and by
# the Odoo-side return flows from their own vocabularies — so anything not in
# this set is coerced to UNKNOWN rather than sent. An invalid enum member is
# rejected by GraphQL before the mutation runs, which would fail the whole
# return over a label.
RETURN_REASONS = frozenset((
    'COLOR', 'DEFECTIVE', 'NOT_AS_DESCRIBED', 'OTHER', 'SIZE_TOO_LARGE',
    'SIZE_TOO_SMALL', 'STYLE', 'UNKNOWN', 'UNWANTED', 'WRONG_ITEM',
))
RETURN_REASON_FALLBACK = 'UNKNOWN'

# ---------------------------------------------------------------------- #
#  Exchange pricing                                              #
# ---------------------------------------------------------------------- #
#
# An exchange is an even swap: the shopper paid for the replacement when they
# paid for the original. Shopify does not know that by itself on a DISCOUNTED
# order, so the replacement needs an ``appliedDiscount`` that brings it back to
# what was actually paid. As the Shopify admin shows it:
#
#   * No discount. List 57.00, paid 57.00. Return item −57.00 /
#     exchange item +57.00 / subtotal 0.00 / expected refund 0.00. Shopify
#     offsets the swap by itself and nothing extra is needed: ``computed``
#     yields 0.00 here and omits ``appliedDiscount`` entirely.
#   * ORDER-level discount. List 57.00, order discount 11.40, paid
#     45.60. Shopify says it itself: "This order includes order discounts that
#     are not applied to exchange items" -> "Expected amount to collect CHF
#     11.40".
#   * LINE-level discount. List 75.00 struck to 65.00, paid 65.00.
#     Return item −65.00 / exchange item +75.00 -> "Expected amount to collect
#     CHF 10.00". This is the common case on stores that discount per line
#     item.
#
# The two book differently — an ORDER discount credits the return at the
# UNdiscounted price and claws the discount back separately, a LINE discount
# credits the return at the DISCOUNTED price and adds the exchange at full list
# — but both leave the shopper owing exactly ``current - paid``, so one rule
# fixes both. Without it the shopper is billed the discount they were already
# granted, on every discounted exchange.
#
# ``none`` sends no discount and is correct ONLY on undiscounted orders.
# ``full`` is kept as a safety valve and is a MONEY BUG on a store whose return
# credit is the paid price: a 100% ``appliedDiscount`` makes the exchange item worth
# 0.00, so the deduction is 0.00 against a 57.00 return credit and Shopify
# refunds the full 57.00 to a shopper owed nothing — on every exchange,
# silently, because the mutation succeeds.
#
# Odoo is the price master: the discount is computed from
# the REPLACEMENT LINE'S OWN price and its Odoo discount line, and Shopify's
# contextual price is fetched only to be CHECKED against it.
EXCHANGE_DISCOUNT_PARAM = 'shopify_connector_by_luumos.exchange_applied_discount'
EXCHANGE_DISCOUNT_DEFAULT = 'computed'
EXCHANGE_DISCOUNT_MODES = ('computed', 'none', 'full')
EXCHANGE_DISCOUNT_DESCRIPTION = 'Exchange — even swap'
EXCHANGE_COMPUTED_DISCOUNT_DESCRIPTION = 'Exchange — original price honoured'

# Credit note ↔ Shopify refund pairing by amount (same tolerance as the
# order-cancel queue, so the two flows agree on what "the same money" means).
AMOUNT_TOLERANCE = 0.05


class LuumosShopifyReturnQueueLineOutbound(models.Model):
    """The OUTBOUND half of ``luumos.shopify.return.queue.line`` (18.0.2.71.0).

    No ``_name``, on purpose: one model carries the whole return leg and the
    mixin dispatches on ``direction`` to ``_process_inbound`` (the import, in
    ``luumos_shopify_return_queue.py``) or ``_process_outbound`` (everything below).
    This half lives in its own file only because it is the larger one by an
    order of magnitude — it is not a second queue.
    """
    _inherit = 'luumos.shopify.return.queue.line'

    def _luumos_shopify_chatter_wanted(self):
        """Outbound outcomes go on the linked record; imports stay quiet.

        An outbound line mirrors a decision somebody made in Odoo — posting a
        credit note, validating a return receipt, cancelling a return — and
        whoever made it expects the answer on that record, not in the queue.
        The inbound half is a webhook-driven import of Shopify's own returns,
        so it keeps the mixin's silence: a note per imported return would
        drown the chatter of the very pickings it creates.
        """
        self.ensure_one()
        return self.direction == 'outbound' or super()._luumos_shopify_chatter_wanted()

    # ------------------------------------------------------------------ #
    #  Enqueue API                                                       #
    # ------------------------------------------------------------------ #

    @api.model
    def _luumos_shopify_enqueue_close(self, instance, credit_note, *, notify_customer=False,
                             trigger_source='manual', priority=None):
        """Queue the Shopify close of ``credit_note`` — ONE line per return.

        Returns ``(lines, problems)``: the queue lines created and a list of
        human-readable problems that stopped some part of the credit note from
        being queued at all (see ``_luumos_shopify_split_credit_note``). Callers decide
        whether a problem is worth a UserError; nothing here raises.
        """
        Line = self.sudo()
        split = self._luumos_shopify_split_credit_note(instance, credit_note)
        lines = Line.browse()
        # ONE header for the whole credit note, however many returns it spans,
        # so the split reads as one batch in the Queues view.
        queue = self.env[self._luumos_shopify_header_model].sudo().create({
            'luumos_shopify_instance_id': instance.id, 'trigger_source': trigger_source,
        }) if split['groups'] else None
        for group in split['groups']:
            payload = {
                'type': 'close',
                'credit_note_id': credit_note.id,
                'return_gid': group['return_gid'],
                'return_line_items': group['line_items'],
                'amount': group['amount'],
                'currency': credit_note.currency_id.name,
                'notify_customer': bool(notify_customer),
                'sale_line_ids': group['sale_line_ids'],
                # Kept for the audit trail: which returns this credit note was
                # split across, so one line's payload explains the whole shape.
                'sibling_return_gids': [g['return_gid'] for g in split['groups']],
            }
            kwargs = {'priority': priority} if priority is not None else {}
            # `_luumos_shopify_enqueue` wakes the drain cron for a hook or a button, so
            # the close goes out within seconds, not at the next tick.
            lines |= Line._luumos_shopify_enqueue(
                instance, direction='outbound', queue=queue,
                res_model='account.move', res_id=credit_note.id,
                external_id=group['return_gid'], payload=payload,
                trigger_source=trigger_source, **kwargs
            )
        return lines, split['problems']

    @api.model
    def _luumos_shopify_enqueue_create(self, instance, sale_lines, *, picking=None,
                              return_shipping_fee=0.0, trigger_source='manual'):
        """Queue ``returnCreate`` for return lines Odoo raised itself.

        ``sale_lines`` are the NEGATIVE sale order lines standing for the
        returned goods — the same lines the credit note is later raised from.
        Returns ``(line, problems)``; nothing here raises, so a caller can show
        the problems and still let the queue do what it can.
        """
        return self._luumos_shopify_enqueue_return_batch(
            instance, sale_lines, 'create', picking=picking,
            return_shipping_fee=return_shipping_fee,
            trigger_source=trigger_source)

    @api.model
    def _luumos_shopify_enqueue_exchange(self, instance, sale_lines, *, picking=None,
                                return_shipping_fee=0.0, notify_customer=False,
                                trigger_source='manual'):
        """Queue the SWAP: ``returnCreate`` + ``exchangeLineItems``, then finish it.

        Same ``sale_lines`` as a create — the negative lines for the goods
        coming back. What makes it an exchange is what is going OUT: the
        replacement lines tagged with ``picking`` (see
        ``sale.order.line.luumos_shopify_exchange_return_picking_id``). A ``picking`` is
        therefore REQUIRED here, where a plain create can do without one: there
        is no other link between the two halves of a swap.
        """
        problems = []
        if not picking:
            problems.append(_(
                'An exchange needs the return transfer: the replacement lines '
                'are found by the transfer they are tagged against.'))
            return self.sudo().browse(), problems
        line, more = self._luumos_shopify_enqueue_return_batch(
            instance, sale_lines, 'exchange', picking=picking,
            return_shipping_fee=return_shipping_fee,
            notify_customer=notify_customer, trigger_source=trigger_source)
        return line, problems + more

    @api.model
    def _luumos_shopify_enqueue_return_batch(self, instance, sale_lines, kind, *,
                                    picking=None, return_shipping_fee=0.0,
                                    notify_customer=False,
                                    trigger_source='manual'):
        """Shared body of ``_luumos_shopify_enqueue_create`` / ``_luumos_shopify_enqueue_exchange``.

        The event id is EXPLICIT and derived from the exact set of sale lines.
        ``returnCreate`` is not idempotent — every successful call mints another
        Shopify return — so a second press of the button must dedup into the
        line that already ran (the auto-derived key would too, but only while a
        picking is on the line; two unrelated return batches on the SAME order
        with no picking would otherwise collide onto one key and the second
        would be silently swallowed).
        """
        Line = self.sudo()
        problems = []
        lines = sale_lines.filtered(lambda s: s.product_uom_qty < 0)
        if not lines:
            problems.append(_('No returned (negative) sale order line to send.'))
            return Line.browse(), problems

        order = lines.order_id[:1]
        already = lines.filtered(lambda s: s.luumos_shopify_return_line_id)
        if already:
            # Not a problem to report as a defect: it is the ordinary shape of
            # a return that came FROM Shopify. Queueing a create for it would
            # ask Shopify to return the same goods twice.
            problems.append(_(
                'Already returned on Shopify, not queued again: %s'
            ) % ', '.join(already.mapped('display_name')[:5]))
            lines -= already
        if not lines:
            return Line.browse(), problems

        payload = {
            'type': kind,
            'order_id': order.id,
            'sale_line_ids': sorted(lines.ids),
            'picking_id': picking.id if picking else False,
            'return_shipping_fee': float(return_shipping_fee or 0.0),
            'currency': (order.currency_id or instance.company_id.currency_id).name,
            'notify_customer': bool(notify_customer),
        }
        res_model, res_id = ('stock.picking', picking.id) if picking else ('sale.order', order.id)
        # Wakes the drain cron: the Create Return wizard used to send
        # the return before it closed, so it must not wait for the next tick.
        line = Line._luumos_shopify_enqueue(
            instance, direction='outbound',
            res_model=res_model, res_id=res_id,
            external_id=order.luumos_shopify_external_id or None,
            payload=payload,
            source_event_id='luumos-shopify-return-%s-%s' % (kind, ','.join(
                str(i) for i in sorted(lines.ids))),
            trigger_source=trigger_source,
        )
        return line, problems

    @api.model
    def _luumos_shopify_enqueue_cancel(self, instance, return_gid, *, picking=None, order=None,
                              trigger_source='manual'):
        """Queue ``returnCancel`` for ``return_gid``."""
        res_model, res_id = 'stock.picking', (picking.id if picking else False)
        if not res_id and order:
            res_model, res_id = 'sale.order', order.id
        return self.sudo()._luumos_shopify_enqueue(
            instance, direction='outbound',
            res_model=res_model if res_id else None, res_id=res_id or None,
            external_id=return_gid,
            payload={'type': 'cancel', 'return_gid': return_gid},
            trigger_source=trigger_source,
        )

    def _luumos_shopify_enqueue_finish(self, return_gid, reason=''):
        """Queue a bare ``returnClose`` retry for a return whose money is done.

        The event id is explicit and carries THIS line's id: the auto-derived
        key is (instance, entity, external_id, res_model#res_id), which is the
        very key the close line that is running right now already holds, so an
        auto-keyed finish would dedup into that close line and never run.
        """
        return self.sudo()._luumos_shopify_enqueue_line(
            self.luumos_shopify_instance_id, direction='outbound',
            res_model=self.res_model, res_id=self.res_id,
            external_id=return_gid,
            payload={'type': 'finish', 'return_gid': return_gid, 'reason': reason},
            source_event_id='luumos-shopify-finish-%s-%s' % (return_gid, self.id),
            trigger_source='hook',
        )

    def _luumos_shopify_enqueue_exchange_finish(self, return_gid, payload, reason=''):
        """Queue the process+close retry for an exchange that EXISTS on Shopify.

        The whole point is that it never calls ``returnCreate`` again: a retry
        that re-ran the create would mint a second return and ship a second
        free replacement, so such a line could only be marked
        ``failed_permanent`` to wait for a human. Splitting the
        finish out makes the ordinary transient failure — a timeout in the
        middle of ``returnProcess`` — recover by itself.

        The event id is explicit and carries THIS line's id, for the same reason
        ``_luumos_shopify_enqueue_finish``'s does: the auto-derived key is the one the
        line running right now already holds, so an auto-keyed finish would
        dedup into it and never run.
        """
        return self.sudo()._luumos_shopify_enqueue_line(
            self.luumos_shopify_instance_id, direction='outbound',
            res_model=self.res_model, res_id=self.res_id,
            external_id=return_gid,
            payload=dict(payload, type='exchange_finish',
                         return_gid=return_gid, reason=reason),
            source_event_id='luumos-shopify-exchange-finish-%s-%s' % (return_gid, self.id),
            trigger_source='hook',
        )

    # ------------------------------------------------------------------ #
    #  Outbound handler                                                  #
    # ------------------------------------------------------------------ #

    def _process_outbound(self):
        """Dispatch on ``payload['type']``.

        PAYLOAD CONTRACT (JSON in ``payload``)::

            {"type": "close",
             "credit_note_id": <account.move id, posted out_refund>,
             "return_gid": "gid://shopify/Return/<n>",
             "return_line_items": [{"id": "gid://shopify/ReturnLineItem/<n>",
                                    "quantity": <int>}, ...],
             "amount": <float, this return's share of the credit note>,
             "currency": <ISO code>,
             "notify_customer": <bool>,
             "sale_line_ids": [<sale.order.line ids this line settles>]}

            {"type": "finish", "return_gid": ..., "reason": <str>}

            {"type": "cancel", "return_gid": ...}

            {"type": "create" | "exchange",
             "order_id": <sale.order id>,
             "sale_line_ids": [<NEGATIVE sale.order.line ids to return>],
             "picking_id": <stock.picking id or False; REQUIRED for exchange>,
             "return_shipping_fee": <float>,
             "currency": <ISO code>,
             "notify_customer": <bool>}

            {"type": "exchange_finish",
             "return_gid": "gid://shopify/Return/<n>",
             "order_id": <sale.order id>,
             "picking_id": <stock.picking id or False>,
             "notify_customer": <bool>,
             "pending": {"<ProductVariant GID>": [{"sol_id": <int>,
                                                   "quantity": <int>,
                                                   "current": <float>,
                                                   "amount": <float>,
                                                   "paid": <float>,
                                                   "verify": <bool>}, ...]},
             "reason": <str>}
        """
        self.ensure_one()
        try:
            payload = json.loads(self.payload or '{}')
        except ValueError as exc:
            raise ValueError('Return-sync payload not parseable: %s' % exc)

        kind = (payload.get('type') or '').lower()
        if kind == 'close':
            return self._luumos_shopify_run_close(payload)
        if kind == 'finish':
            return self._luumos_shopify_run_finish(payload)
        if kind == 'cancel':
            return self._luumos_shopify_run_cancel(payload)
        if kind == 'create':
            return self._luumos_shopify_run_create(payload)
        if kind == 'exchange':
            return self._luumos_shopify_run_exchange(payload)
        if kind == 'exchange_finish':
            return self._luumos_shopify_run_exchange_finish(payload)
        raise ValueError('Unknown return-sync payload type %r.' % kind)

    # ------------------------------------------------------------------ #
    #  create — Odoo raised the return, Shopify has to be told           #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_create_context(self, payload):
        """``(instance, order, sale_lines, picking)`` for a create / exchange line."""
        kind = payload.get('type') or 'create'
        order = self.env['sale.order'].sudo().browse(
            int(payload.get('order_id') or 0)).exists()
        if not order:
            raise ValueError('Return-sync %s line has no sale order.' % kind)
        sale_lines = self.env['sale.order.line'].sudo().browse(
            payload.get('sale_line_ids') or []).exists()
        if not sale_lines:
            raise ValueError(
                'Return-sync %s line has no returned sale order lines.' % kind)
        picking = self.env['stock.picking'].sudo().browse(
            int(payload.get('picking_id') or 0)).exists()
        return self.luumos_shopify_instance_id, order, sale_lines, picking

    def _luumos_shopify_create_replay_guard(self, order, sale_lines):
        """The guard that keeps one Odoo return from becoming two Shopify ones.

        A line already carrying a ReturnLineItem GID has been returned on
        Shopify — by this queue, by the return import, or by a returns app. Sending
        it again asks Shopify to take the same goods back a second time, and
        there is no undo. Returns a done-summary when the whole batch is
        already there, ``None`` when none of it is, and RAISES in between.
        """
        stamped = sale_lines.filtered(lambda s: s.luumos_shopify_return_line_id)
        if not stamped:
            return None
        if stamped == sale_lines:
            def _summary_done():
                return ('Every returned line already carries a Shopify return '
                        'line (%s) — nothing created.'
                        % ', '.join(sorted(set(sale_lines.mapped('luumos_shopify_return_id')))))
            _logger.info('shopify_connector_by_luumos: %s', _summary_done())
            return {'actual_cost': 5, 'summary': self._luumos_shopify_safe_summary(_summary_done)}
        # Half the batch is already on Shopify. Sending the rest would split one
        # Odoo return across two Shopify returns, and sending all of it would
        # duplicate the stamped half. Neither is ours to choose.
        raise ShopifyAPIError(
            'Return create for %s covers lines that are already returned on '
            'Shopify (%s) and lines that are not. Split the return, or drop '
            'the lines Shopify already has, and queue it again — nothing was '
            'sent.' % (order.name, ', '.join(stamped.mapped('display_name')[:5])))

    def _luumos_shopify_run_create(self, payload):
        """``returnCreate`` for goods Odoo is taking back.

        NOTHING here may be retried once Shopify has answered with a return:
        ``returnCreate`` is not idempotent, so a second run does not repair a
        half-written state, it mints a SECOND return against the same goods and
        the customer can send them back twice. The mutation is therefore the
        last thing that may raise; everything after it records and reports.
        """
        instance, order, sale_lines, picking = self._luumos_shopify_create_context(payload)
        done = self._luumos_shopify_create_replay_guard(order, sale_lines)
        if done is not None:
            return done

        order_gid = self._luumos_shopify_order_gid(instance, order)
        client = instance._luumos_shopify_get_client()

        # (2) Resolve every line's FulfillmentLineItem id.
        return_line_items, problem = self._luumos_shopify_build_return_line_items(
            client, order, order_gid, sale_lines)
        if problem:
            # Nothing has been sent, so this IS safe to retry once the
            # fulfillment exists — a human presses Retry.
            raise ShopifyAPIError(problem)

        return_input = {'orderId': order_gid, 'returnLineItems': return_line_items}
        fee = float(payload.get('return_shipping_fee') or 0.0)
        if fee > 0:
            return_input['returnShippingFee'] = {'amount': {
                'amount': fee,
                'currencyCode': payload.get('currency') or order.currency_id.name,
            }}

        response = client.execute(RETURN_CREATE, {'returnInput': return_input})
        data = ((response or {}).get('data') or {}).get('returnCreate') or {}
        user_errors = data.get('userErrors') or []
        if user_errors:
            message = '; '.join(
                str(err.get('message') or '') for err in user_errors if err)
            # A returns app (AfterShip, for example) can create the return at
            # RMA approval and races this queue. Shopify then rejects us with an
            # invalid-quantity error although a matching return EXISTS — failing
            # would leave Odoo holding a return Shopify knows nothing about, and
            # no retry could ever succeed. Adopt that return's ids instead.
            if 'invalid quantity' in message.lower():
                adopted = self._luumos_shopify_adopt_open_return(
                    client, instance, order, sale_lines, picking)
                if adopted:
                    def _summary_adopted():
                        return ('Shopify already had an open return for these '
                                'goods (%s) — adopted its ids instead of creating '
                                'a second one.' % adopted)
                    _logger.info('shopify_connector_by_luumos: %s', _summary_adopted())
                    return {'actual_cost': 20,
                            'summary': self._luumos_shopify_safe_summary(_summary_adopted)}
            raise ShopifyAPIError(
                'returnCreate for %s failed and Shopify created no return: %s'
                % (order.name, message or user_errors))

        node = data.get('return') or {}
        if not node.get('id'):
            raise ShopifyAPIError(
                'returnCreate for %s reported no error and no return — nothing '
                'to stamp.' % order.name)

        # ---- From here the return EXISTS on Shopify: never raise again. ----
        return self._luumos_shopify_settle_after_create(instance, order, picking, node, sale_lines)

    def _luumos_shopify_settle_after_create(self, instance, order, picking, node, sale_lines):
        """Stamp the new return onto Odoo. Records everything; raises nothing.

        A raise here rolls the savepoint back — including the ids that are the
        ONLY record that the return exists — and the retry would create a second
        one. The stamps are also what makes the inbound side idempotent: the
        ``returns/create`` webhook Shopify is about to send dedups on the
        external-id map for the picking and on ``luumos_shopify_return_line_id`` for the
        credit lines, so without them Shopify's own echo mints a duplicate
        return transfer and a duplicate set of negative lines.
        """
        return_gid = node.get('id')
        notes = []
        try:
            with self.env.cr.savepoint():
                matched = self._luumos_shopify_stamp_created_return(
                    instance, order, picking, node, sale_lines)
                unmatched = sale_lines - matched
                if unmatched:
                    notes.append(
                        'no return line came back for %s'
                        % ', '.join(unmatched.mapped('display_name')[:5]))
        except Exception as exc:  # noqa: BLE001 — see the docstring.
            _logger.critical(
                'shopify_connector_by_luumos: Shopify return %s was created for %s but '
                'stamping it onto Odoo failed: %s. The return EXISTS on Shopify '
                '— do not re-run this line, stamp it by hand.',
                return_gid, order.name, exc, exc_info=True)
            notes.append('stamping the ids onto Odoo failed: %s' % exc)
        else:
            self._luumos_shopify_close_notes_posted_first(matched)

        def _summary():
            text = 'Created Shopify return %s for %s.' % (
                node.get('name') or return_gid, order.name)
            return text + (' Trouble: %s.' % '; '.join(notes) if notes else '')

        _logger.info('shopify_connector_by_luumos: %s', _summary())
        return {'actual_cost': 20, 'summary': self._luumos_shopify_safe_summary(_summary)}

    def _luumos_shopify_stamp_created_return(self, instance, order, picking, node, sale_lines):
        """Write the new return's ids onto the lines, the picking and its moves.

        Returns the sale lines that were matched to a Shopify return line.
        """
        return_gid = node.get('id')
        by_line_item = {}
        for sol in sale_lines:
            origin = sol._luumos_shopify_return_origin()
            if origin and origin.luumos_shopify_line_id:
                by_line_item.setdefault(origin.luumos_shopify_line_id, self.env['sale.order.line'])
                by_line_item[origin.luumos_shopify_line_id] |= sol

        matched = self.env['sale.order.line']
        for item in ((node.get('returnLineItems') or {}).get('nodes')) or []:
            line_item_gid = (((item or {}).get('fulfillmentLineItem') or {})
                             .get('lineItem') or {}).get('id')
            candidates = by_line_item.get(line_item_gid) or self.env['sale.order.line']
            candidates -= matched
            # Prefer the line whose quantity Shopify agrees with; one Shopify
            # line item can carry several Odoo credit lines (part-returns).
            quantity = int(item.get('quantity') or 0)
            exact = candidates.filtered(
                lambda s: int(round(abs(s.product_uom_qty))) == quantity)
            sol = (exact or candidates)[:1]
            if not sol:
                continue
            sol.write({
                'luumos_shopify_return_id': return_gid,
                'luumos_shopify_return_line_id': item.get('id'),
                'luumos_shopify_return_status': RETURN_STATUS_OPEN,
            })
            matched |= sol
            self._luumos_shopify_stamp_return_move(picking, sol, item.get('id'))

        if picking:
            if not picking.luumos_shopify_return_id:
                picking.luumos_shopify_return_id = return_gid
            if not picking.luumos_shopify_instance_id:
                picking.luumos_shopify_instance_id = instance.id
            # THE interlock with the inbound queue: `returns/create` is about to
            # arrive for the return we just made, and its only dedup is this map.
            self.env['luumos.shopify.external.id'].sudo()._luumos_shopify_set(
                instance, picking, 'return', return_gid)
        return matched

    @api.model
    def _luumos_shopify_close_notes_posted_first(self, sale_lines):
        """Queue the close for credit notes posted before the return existed.

        The credit note is usually posted while the ``create`` line still waits
        in the queue. ``account.move.action_post`` then finds no ReturnLineItem
        GID on its lines and queues nothing, and the customer is never
        refunded. Now that the GIDs are stamped, the same
        posting hook runs again for those notes. It is gated per instance and
        swallows its own errors; the return exists on Shopify, so this never
        raises either.
        """
        try:
            notes = sale_lines.invoice_lines.move_id.filtered(
                lambda m: m.move_type == 'out_refund' and m.state == 'posted')
            notes._luumos_shopify_maybe_enqueue_close()
        except Exception:  # noqa: BLE001 — see the docstring.
            _logger.exception(
                'shopify_connector_by_luumos: queueing the close after creating the '
                'Shopify return failed for %s. Use "Close and Refund" on '
                'the credit note.', sale_lines.order_id.mapped('name'))

    @api.model
    def _luumos_shopify_stamp_return_move(self, picking, sol, return_line_gid):
        """Give the receiving move its ReturnLineItem GID, if there is one."""
        if not picking or not return_line_gid:
            return
        origin = sol._luumos_shopify_return_origin()
        move = picking.move_ids.filtered(
            lambda m: m.product_id == sol.product_id and not m.luumos_shopify_return_line_id)[:1]
        if not move:
            return
        vals = {'luumos_shopify_return_line_id': return_line_gid}
        if origin:
            vals['luumos_shopify_return_sale_line_id'] = origin.id
            if origin.luumos_shopify_line_id:
                vals['luumos_shopify_line_id'] = origin.luumos_shopify_line_id
        move.write(vals)

    def _luumos_shopify_build_return_line_items(self, client, order, order_gid, sale_lines):
        """``(returnLineItems, problem)`` — the create payload, or why not.

        ``problem`` names the ACTUAL obstacle rather than one vague message for
        two very different situations: Shopify having no fulfillment for this
        order at all must be distinguishable from a missing local link.
        """
        unlinked = sale_lines.filtered(
            lambda s: not s._luumos_shopify_return_origin().luumos_shopify_line_id)
        if unlinked:
            return [], _(
                'Return create skipped for %(order)s: no Shopify line item is '
                'known for %(lines)s — the returned line is not linked back to '
                'the line it was sold on, so there is nothing to return against.'
            ) % {'order': order.name,
                 'lines': ', '.join(unlinked.mapped('display_name')[:5])}

        fulfillment_map = self._luumos_shopify_fulfillment_line_items(client, order_gid)
        items, missing = [], self.env['sale.order.line']
        for sol in sale_lines:
            fulfillment_gid = fulfillment_map.get(
                sol._luumos_shopify_return_origin().luumos_shopify_line_id)
            if not fulfillment_gid:
                missing |= sol
                continue
            items.append({
                'fulfillmentLineItemId': fulfillment_gid,
                'quantity': int(round(abs(sol.product_uom_qty))),
                'returnReason': self._luumos_shopify_return_reason(sol),
                # Shopify types this as String, so a raw False is
                # rejected before the mutation runs. No note is the honest
                # payload for a return whose reason is free text —
                # inventing one would put a made-up reason to the customer.
                'returnReasonNote': sol.luumos_shopify_return_note or '',
            })
        if missing:
            return [], _(
                'Return create skipped for %(order)s: Shopify has no fulfillment '
                'line item for %(lines)s. The delivery most likely was never '
                'synced to Shopify, so those goods cannot be returned there until '
                'it is. Nothing was sent.'
            ) % {'order': order.name,
                 'lines': ', '.join(missing.mapped('display_name')[:5])}
        return items, ''

    def _luumos_shopify_fulfillment_line_items(self, client, order_gid):
        """``{LineItem GID: FulfillmentLineItem GID}`` for one order."""
        response = client.execute(ORDER_FULFILLMENT_LINE_ITEMS, {'orderId': order_gid})
        order_node = ((response or {}).get('data') or {}).get('order') or {}
        mapping = {}
        for fulfillment in order_node.get('fulfillments') or []:
            nodes = ((fulfillment or {}).get('fulfillmentLineItems') or {}).get('nodes') or []
            for item in nodes:
                line_item_gid = ((item or {}).get('lineItem') or {}).get('id')
                if line_item_gid and item.get('id'):
                    # First fulfillment wins: a line item split across two
                    # fulfillments can be returned against either.
                    mapping.setdefault(line_item_gid, item['id'])
        return mapping

    def _luumos_shopify_adopt_open_return(self, client, instance, order, sale_lines, picking):
        """Stamp an EXISTING open Shopify return instead of duplicating.

        Returns the adopted return's GID, or False. Adopts only when EVERY line
        of this batch is matched by ONE open return: a partial match would leave
        half the goods claimed by a return and half by nothing, which is worse
        than the failure it is trying to avoid.
        """
        order_gid = self._luumos_shopify_order_gid(instance, order)
        try:
            response = client.execute(ORDER_OPEN_RETURNS, {'orderId': order_gid})
        except Exception:  # noqa: BLE001 — adoption is best-effort.
            _logger.exception(
                'shopify_connector_by_luumos: could not read existing returns for %s.', order.name)
            return False
        returns = (((response or {}).get('data') or {}).get('order') or {}).get(
            'returns', {}).get('nodes') or []
        wanted = {}
        for sol in sale_lines:
            origin = sol._luumos_shopify_return_origin()
            if origin and origin.luumos_shopify_line_id:
                wanted.setdefault(origin.luumos_shopify_line_id, self.env['sale.order.line'])
                wanted[origin.luumos_shopify_line_id] |= sol
        if not wanted:
            return False

        for node in returns:
            if (node.get('status') or '').upper() != RETURN_STATUS_OPEN:
                continue
            claimed = self.env['sale.order.line']
            pairs = []
            for item in ((node.get('returnLineItems') or {}).get('nodes')) or []:
                line_item_gid = (((item or {}).get('fulfillmentLineItem') or {})
                                 .get('lineItem') or {}).get('id')
                candidates = (wanted.get(line_item_gid) or self.env['sale.order.line']) - claimed
                quantity = int(item.get('quantity') or 0)
                sol = candidates.filtered(
                    lambda s: int(round(abs(s.product_uom_qty))) == quantity)[:1]
                if not sol:
                    continue
                claimed |= sol
                pairs.append((sol, item.get('id')))
            if claimed != sale_lines:
                continue
            for sol, return_line_gid in pairs:
                sol.write({
                    'luumos_shopify_return_id': node.get('id'),
                    'luumos_shopify_return_line_id': return_line_gid,
                    'luumos_shopify_return_status': RETURN_STATUS_OPEN,
                })
                self._luumos_shopify_stamp_return_move(picking, sol, return_line_gid)
            if picking:
                if not picking.luumos_shopify_return_id:
                    picking.luumos_shopify_return_id = node.get('id')
                self.env['luumos.shopify.external.id'].sudo()._luumos_shopify_set(
                    instance, picking, 'return', node.get('id'))
            _logger.info(
                'shopify_connector_by_luumos: adopted existing Shopify return %s for %s '
                'instead of creating a second one.', node.get('id'), order.name)
            self._luumos_shopify_close_notes_posted_first(claimed)
            return node.get('id')
        return False

    @api.model
    def _luumos_shopify_return_reason(self, sol):
        """A valid Shopify ReturnReason for this line, never a rejected one."""
        reason = (sol.luumos_shopify_return_reason or '').strip().upper()
        return reason if reason in RETURN_REASONS else RETURN_REASON_FALLBACK

    def _luumos_shopify_order_gid(self, instance, order):
        """The Shopify Order GID for ``order``, from the map or the order itself."""
        gid = self.env['luumos.shopify.external.id'].sudo()._luumos_shopify_lookup(
            instance, 'sale.order', order.id, 'order')
        gid = gid or order.luumos_shopify_external_id
        if not gid:
            raise ShopifyAPIError(
                '%s is not mapped to a Shopify order, so nothing can be returned '
                'against it.' % order.name)
        return self._luumos_shopify_as_gid(gid, 'Order')

    # ------------------------------------------------------------------ #
    #  exchange — goods for goods, no money                     #
    # ------------------------------------------------------------------ #
    #
    # An exchange is a `create` that also carries `exchangeLineItems`, and then
    # processes ITSELF with no refund and closes. It shares the create path's
    # context, replay guard and returnLineItems builder rather than growing a
    # second copy that would drift away from them.
    #
    # The single hard requirement is that no refund transaction is ever
    # created. The shopper paid for the replacement when they paid for the
    # original, and the Odoo credit note is offset against the replacement
    # invoice, not paid out. `financialTransfer` is therefore absent from the
    # payload — Shopify documents processing a return without refunding — and
    # the response's `refunds` is CHECKED rather than trusted.

    def _luumos_shopify_run_exchange(self, payload):
        """``returnCreate`` + ``exchangeLineItems``, then process and close.

        Everything that can refuse, refuses BEFORE the mutation. A return
        created without its exchange item leaves the shopper with neither the
        replacement nor a refund, and one created with the wrong discount bills
        or credits them the difference — and ``returnCreate`` cannot be replayed
        to correct either.
        """
        instance, order, sale_lines, picking = self._luumos_shopify_create_context(payload)
        if not picking:
            raise ValueError(
                'Return-sync exchange line has no return transfer, so the '
                'replacement lines cannot be found.')
        done = self._luumos_shopify_create_replay_guard(order, sale_lines)
        if done is not None:
            return done

        order_gid = self._luumos_shopify_order_gid(instance, order)
        client = instance._luumos_shopify_get_client()

        return_line_items, problem = self._luumos_shopify_build_return_line_items(
            client, order, order_gid, sale_lines)
        if problem:
            raise ShopifyAPIError(problem)

        exchange_items, pending, problem, notes = self._luumos_shopify_build_exchange_line_items(
            client, instance, order, order_gid, picking)
        if problem:
            # Nothing has been sent, so this IS safe to retry once the mapping,
            # the price or the discount line is fixed.
            raise ShopifyAPIError(
                'Exchange NOT sent to Shopify for %s: %s. Nothing was created.'
                % (order.name, problem))

        return_input = {'orderId': order_gid, 'returnLineItems': return_line_items,
                        # "The new line items to be added to the order" —
                        # Shopify puts the replacement on the ORIGINAL order,
                        # which is what lets it be fulfilled off the same sale
                        # order and keeps the shopper on one order.
                        'exchangeLineItems': exchange_items}
        fee = float(payload.get('return_shipping_fee') or 0.0)
        if fee > 0:
            return_input['returnShippingFee'] = {'amount': {
                'amount': fee,
                'currencyCode': payload.get('currency') or order.currency_id.name,
            }}

        response = client.execute(RETURN_CREATE_EXCHANGE, {'returnInput': return_input})
        data = ((response or {}).get('data') or {}).get('returnCreate') or {}
        user_errors = data.get('userErrors') or []
        if user_errors:
            message = '; '.join(
                str(err.get('message') or '') for err in user_errors if err)
            # NEVER adopt an existing open return on an exchange, even
            # on the invalid-quantity error the create path adopts on. A return
            # created by someone else carries no exchangeLineItems, so adopting
            # it would mark this line done while Shopify holds no replacement at
            # all — the shopper would get neither the goods nor the money.
            raise ShopifyAPIError(
                'returnCreate (exchange) for %s failed and Shopify created no '
                'return: %s' % (order.name, message or user_errors))

        node = data.get('return') or {}
        if not node.get('id'):
            raise ShopifyAPIError(
                'returnCreate (exchange) for %s reported no error and no return '
                '— nothing to stamp.' % order.name)

        # ---- From here the return EXISTS on Shopify: never raise again. ----
        return self._luumos_shopify_settle_after_exchange(
            instance, order, picking, node, sale_lines, pending,
            bool(payload.get('notify_customer')), payload, notes)

    def _luumos_shopify_settle_after_exchange(self, instance, order, picking, node,
                                     sale_lines, pending, notify_customer,
                                     payload, notes):
        """Stamp the return, then process and close the swap. Raises nothing.

        A raise here rolls the savepoint back — including the ids that are the
        ONLY record that the return and the replacement exist — and the retry
        would call ``returnCreate`` again, minting a second return and shipping
        a second free replacement. So everything after the mutation records and
        reports; what can usefully be retried is re-queued as its own line.
        """
        return_gid = node.get('id')
        notes = list(notes)
        try:
            with self.env.cr.savepoint():
                matched = self._luumos_shopify_stamp_created_return(
                    instance, order, picking, node, sale_lines)
                unmatched = sale_lines - matched
                if unmatched:
                    notes.append('no return line came back for %s'
                                 % ', '.join(unmatched.mapped('display_name')[:5]))
        except Exception as exc:  # noqa: BLE001 — see the docstring.
            _logger.critical(
                'shopify_connector_by_luumos: Shopify exchange return %s was created for '
                '%s but stamping it onto Odoo failed: %s. The return EXISTS on '
                'Shopify — do not re-run this line, stamp it by hand.',
                return_gid, order.name, exc, exc_info=True)
            notes.append('stamping the ids onto Odoo failed: %s' % exc)

        closed = False
        try:
            with self.env.cr.savepoint():
                closed, retryable, more = self._luumos_shopify_finish_exchange(
                    instance, order, return_gid,
                    (node.get('returnLineItems') or {}).get('nodes') or [],
                    ((node.get('exchangeLineItems') or {}).get('nodes') or []),
                    pending, notify_customer)
                notes.extend(more)
                if not closed and retryable:
                    self._luumos_shopify_enqueue_exchange_finish(
                        return_gid,
                        {'order_id': order.id,
                         'picking_id': picking.id if picking else False,
                         'notify_customer': notify_customer,
                         'pending': pending},
                        reason='; '.join(more) or 'processing the exchange failed')
                    notes.append('queued a retry of the process/close step')
        except Exception as exc:  # noqa: BLE001 — see the docstring.
            _logger.critical(
                'shopify_connector_by_luumos: Shopify exchange return %s exists for %s but '
                'finishing it failed: %s. Do NOT re-run this line — it would '
                'create a second return and ship a second free replacement.',
                return_gid, order.name, exc, exc_info=True)
            notes.append('finishing the exchange failed: %s' % exc)

        def _summary():
            text = 'Created Shopify exchange return %s for %s%s.' % (
                node.get('name') or return_gid, order.name,
                ' and closed it' if closed else '')
            return text + (' Trouble: %s.' % '; '.join(notes) if notes else '')

        (_logger.info if closed and not notes else _logger.warning)(
            'shopify_connector_by_luumos: %s', _summary())
        return {'actual_cost': 40, 'summary': self._luumos_shopify_safe_summary(_summary)}

    def _luumos_shopify_run_exchange_finish(self, payload):
        """Process + close an exchange whose return already EXISTS on Shopify.

        Never calls ``returnCreate``, which is the whole point: a retry that
        re-ran the create could only be marked ``failed_permanent`` to wait
        for a human. Re-reading the return's
        UNPROCESSED quantities is what makes this replayable — a partially
        processed return is never double-processed.
        """
        instance = self.luumos_shopify_instance_id
        return_gid = self._luumos_shopify_as_gid(
            payload.get('return_gid') or self.external_id, 'Return')
        if not return_gid:
            raise ValueError('Return-sync exchange_finish line has no Return GID.')
        order = self.env['sale.order'].sudo().browse(
            int(payload.get('order_id') or 0)).exists()
        client = instance._luumos_shopify_get_client()

        response = client.execute(RETURN_EXCHANGE_STATE, {'id': return_gid})
        state = ((response or {}).get('data') or {}).get('return')
        if not state:
            raise ShopifyAPIError(
                'Shopify return %s not found — it may have been deleted, or this '
                'instance cannot see it.' % return_gid)
        status = (state.get('status') or '').upper()
        if status in RETURN_STATUS_TERMINAL:
            def _already():
                return 'Shopify exchange return %s is already %s.' % (
                    state.get('name') or return_gid, status)
            return {'actual_cost': 5, 'summary': self._luumos_shopify_safe_summary(_already)}

        pending = {
            variant_gid: [dict(entry) for entry in entries]
            for variant_gid, entries in (payload.get('pending') or {}).items()
        }
        closed, retryable, notes = self._luumos_shopify_finish_exchange(
            instance, order, return_gid,
            (state.get('returnLineItems') or {}).get('nodes') or [],
            (state.get('exchangeLineItems') or {}).get('nodes') or [],
            pending, bool(payload.get('notify_customer')))
        if not closed and retryable:
            # Nothing was written that a rollback would destroy — the process
            # step is what writes, and it did not get that far. Raising is how
            # this lane asks for its next attempt.
            raise ShopifyAPIError(
                'Exchange return %s could not be processed: %s'
                % (return_gid, '; '.join(notes) or 'no reason given'))

        def _summary():
            head = ('Closed Shopify exchange return %s.' % return_gid if closed
                    else 'Shopify exchange return %s was processed but NOT '
                         'closed.' % return_gid)
            return head + (' Trouble: %s.' % '; '.join(notes) if notes else '')

        (_logger.info if closed and not notes else _logger.warning)(
            'shopify_connector_by_luumos: %s', _summary())
        return {'actual_cost': 30, 'summary': self._luumos_shopify_safe_summary(_summary)}

    def _luumos_shopify_finish_exchange(self, instance, order, return_gid, return_nodes,
                               exchange_nodes, pending, notify_customer):
        """``returnProcess`` with NO money, stamp, then ``returnClose``.

        Returns ``(closed, retryable, notes)``. ``retryable`` is False for the
        two failures a retry cannot mend: money that moved on a swap, and a
        replacement Shopify prices differently from Odoo. Both need a human
        looking at the Shopify order, and re-running would only re-assert the
        same thing while the return stays open — which is exactly where it
        should stay, because an OPEN return with a wrong price is visible and a
        closed one is final.
        """
        notes = []
        line_items = []
        for item in return_nodes:
            gid = (item or {}).get('id')
            quantity = int((item or {}).get('quantity') or 0)
            if gid and quantity > 0:
                # No `dispositions`: Odoo owns inventory truth and syncs
                # stock levels TO Shopify — the Odoo return transfer IS the
                # stock movement, so a Shopify-side restock is redundant at
                # best and a transient double-count at worst. Sending no
                # disposition creates no disposition record, which is not a
                # restock either; the whole connector is consistent about this
                # (the refund path's process payload carries none either).
                line_items.append({'id': gid, 'quantity': quantity})
        if not line_items:
            notes.append('no return line item came back to process, so the '
                         'return was left OPEN rather than closed')
            return False, False, notes

        # Process the EXCHANGE half too. Until this was added, Shopify processed
        # the returned goods and left the replacement "unreleased": the return
        # line went to processedQuantity 1 while the exchange item stayed at 0,
        # the order dropped to a current total of 0.00 against a
        # 135.00 payment, and the admin offered a "Refund owed CHF 135.00"
        # button on an order that owed nothing.
        #
        # `unprocessedQuantity` rather than `quantity`, so a partially processed
        # return is never double-processed — which is what makes this lane
        # replayable at all.
        exchange_items = []
        for node in exchange_nodes:
            gid = (node or {}).get('id')
            if not gid:
                continue
            qty = node.get('unprocessedQuantity')
            if qty is None:
                qty = node.get('quantity') or 0
            if int(qty) > 0:
                exchange_items.append({'id': gid, 'quantity': int(qty)})

        process_input = {
            'returnId': return_gid,
            'returnLineItems': line_items,
            # No `financialTransfer` key at all. Do not "fix" this by adding an
            # empty one — an even swap owes the shopper nothing, and one wrong
            # transfer would send money back to a card that was never
            # overcharged.
            'notifyCustomer': bool(notify_customer),
        }
        if exchange_items:
            process_input['exchangeLineItems'] = exchange_items

        client = instance._luumos_shopify_get_client()
        response = client.execute(RETURN_PROCESS_EXCHANGE, {'processInput': process_input})
        data = ((response or {}).get('data') or {}).get('processReturn') or {}
        user_errors = data.get('userErrors') or []
        if user_errors:
            notes.append('returnProcess rejected the exchange: %s. No money '
                         'moved; the Shopify return is still open.'
                         % '; '.join(str(e.get('message') or '') for e in user_errors if e))
            return False, True, notes

        processed = data.get('return') or {}
        paid_out = self._luumos_shopify_exchange_payouts(processed)
        if paid_out:
            # Orphan-refund recovery is the precedent for not trusting a call's
            # own report:
            # returnProcess is not atomic and has committed money it then
            # denied. Here the assertion is the reverse one — that it moved NO
            # money — and it is deliberately about the AMOUNT and the
            # TRANSACTIONS, not about a refund record existing. Shopify ALWAYS
            # mints a Refund on an exchange as the accounting vehicle for the
            # returned goods, 0.00 with no transactions, and an "any refund is an alarm" check aborted before
            # returnClose and stranded a half-finished return.
            message = (
                'returnProcess moved money on an EXCHANGE, which owes the '
                'shopper nothing: refund(s) %s. No refund was requested — the '
                'payload carries no financialTransfer. Check the Shopify order '
                'now.' % ', '.join(paid_out))
            _logger.critical('shopify_connector_by_luumos: %s (order %s)',
                             message, order.name if order else '-')
            notes.append(message)
            return False, False, notes

        # Stamp HERE, off the PROCESS response, and before the close. It is
        # `exchangeLineItems.lineItems` on the create response that is
        # structurally always null — Shopify mints the order line only when the
        # item is released during processing.
        verified, more = self._luumos_shopify_stamp_exchange_lines(order, processed, pending)
        notes.extend(more)
        if not verified:
            # Shopify bills the replacement at a different figure than Odoo says
            # was paid. Do NOT close: an open return with a wrong price is
            # visible, a closed one is final.
            return False, False, notes

        closed, close_error = self._luumos_shopify_close_return(client, return_gid)
        if not closed:
            notes.append('the swap was processed but returnClose failed: %s'
                         % close_error)
            # Closing moves no money, so the plain `finish` lane can retry it
            # forever — the same lane the refund path uses.
            self._luumos_shopify_enqueue_finish(return_gid, reason=close_error or '')
            notes.append('queued a close retry')
            return False, False, notes
        return True, False, notes

    @api.model
    def _luumos_shopify_exchange_payouts(self, processed):
        """Refunds on a processed exchange that actually MOVED money.

        A refund only means money if it carries a non-zero total or any
        transaction. Both are checked, and the amounts are named in the alarm so
        whoever reads it can tell a bookkeeping entry from a real payout.
        """
        paid_out = []
        for edge in ((processed.get('refunds') or {}).get('edges') or []):
            node = (edge or {}).get('node') or {}
            if not node.get('id'):
                continue
            money = (node.get('totalRefundedSet') or {}).get('shopMoney') or {}
            try:
                amount = float(money.get('amount') or 0.0)
            except (TypeError, ValueError):
                # An unreadable amount is treated as money: fail loud, not open.
                amount = -1.0
            transactions = (node.get('transactions') or {}).get('nodes') or []
            if amount == 0.0 and not transactions:
                continue
            paid_out.append('%s (%s %s, %d transaction(s))' % (
                node['id'], money.get('amount'),
                money.get('currencyCode') or '', len(transactions)))
        return paid_out

    def _luumos_shopify_stamp_exchange_lines(self, order, processed, pending):
        """Write the new Shopify order line ids onto the replacement sale lines.

        This is not bookkeeping. ``sale.order.line.luumos_shopify_line_id`` is the ORDER
        IMPORT'S DUPLICATE GUARD: processing an exchange makes Shopify ADD a
        line item to the original order, the order-update webhook then arrives
        and ``_luumos_shopify_add_new_order_lines`` creates a sale line for every line
        item whose GID it does not already know. Whoever writes the id first
        decides whether there is one replacement line or two.

        A stamp that lands after the import has created the line costs a
        duplicate sale line, a second stock move (two items on one delivery), a
        duplicate invoice and a doubled order total.

        Returns ``(verified, notes)``. A MISSING id never fails the exchange —
        the return and the replacement already exist and ``returnCreate`` cannot
        be replayed, so the only useful thing left is to say so loudly enough
        that someone fills it in. A WRONG PRICE does fail it.
        """
        notes = []
        verified = True
        Line = self.env['sale.order.line'].sudo()
        for node in ((processed.get('exchangeLineItems') or {}).get('nodes') or []):
            if not node:
                continue
            candidates = pending.get(node.get('variantId') or '') or []
            if not candidates:
                continue
            line_items = node.get('lineItems') or []
            if not line_items:
                continue
            gid = (line_items[0] or {}).get('id')
            if not gid:
                continue
            entry = candidates.pop(0)
            sol = Line.browse(int(entry.get('sol_id') or 0)).exists()
            if sol and not sol.luumos_shopify_line_id:
                sol.luumos_shopify_line_id = gid
            ok, message = self._luumos_shopify_verify_exchange_line_total(
                order, sol, entry, line_items[0])
            if not ok:
                verified = False
                notes.append(message)
        missing = [entry for entries in pending.values() for entry in entries]
        if missing:
            names = []
            for entry in missing[:5]:
                sol = Line.browse(int(entry.get('sol_id') or 0)).exists()
                names.append(sol.product_id.display_name if sol
                             else 'sale line %s' % entry.get('sol_id'))
            message = (
                'Exchange created in Shopify but no new order line id came back '
                'for %s. The order import dedups on '
                'sale.order.line.luumos_shopify_line_id, so the next order-update '
                'webhook will create a SECOND replacement line — fill the id in '
                'by hand from the Shopify order.' % ', '.join(names))
            _logger.error('shopify_connector_by_luumos: %s (order %s)',
                          message, order.name if order else '-')
            notes.append(message)
        return verified, notes

    def _luumos_shopify_verify_exchange_line_total(self, order, sol, entry, line_item):
        """Assert Shopify bills the replacement at what Odoo says was paid.

        ``appliedDiscount`` is sent as a fixed amount; the admin labels it "per
        unit", the API documents only "fixed amount", and quantity-1 tests
        cannot tell the two apart. So the
        arithmetic is checked against the order line Shopify actually created,
        on EVERY exchange — single-unit lines included, because the expected
        figure is Odoo's and any drift between the two systems is worth
        stopping on.

        Expected line total: ``(list − per-unit discount) × quantity``, i.e.
        what the shopper paid for the returned item(s). Presentment money, to
        match what the discount was computed in.
        """
        if not entry.get('verify'):
            return True, ''
        name = (sol.product_id.display_name if sol
                else 'sale line %s' % entry.get('sol_id'))
        money = ((line_item.get('discountedTotalSet') or {})
                 .get('presentmentMoney') or {})
        try:
            actual = float(money.get('amount'))
        except (TypeError, ValueError):
            _logger.warning(
                'shopify_connector_by_luumos: exchange on %s — Shopify returned no '
                'readable discountedTotalSet for %s, so the line total could '
                'not be verified.', order.name if order else '-', name)
            return True, ''
        quantity = int(entry.get('quantity') or 1)
        current = float(entry.get('current') or 0.0)
        amount = float(entry.get('amount') or 0.0)
        expected = round((current - amount) * quantity, 2)
        if abs(actual - expected) <= 0.01:
            return True, ''
        per_line = round(current * quantity - amount, 2)
        message = (
            'Exchange discount arithmetic is off on %s: expected a line total '
            'of %.2f for %s x %s (list %.2f, per-unit discount %.2f, paid '
            '%.2f), Shopify created %.2f. %sThe Shopify return is left OPEN — '
            'fix the exchange line\'s price in the Shopify admin, then close '
            'the return.' % (
                order.name if order else '-', expected, quantity, name,
                current, amount, float(entry.get('paid') or 0.0), actual,
                ('This matches a PER-LINE reading of the discount (%.2f), so '
                 'the amount must be multiplied by the quantity. ' % per_line)
                if abs(actual - per_line) <= 0.01 else ''))
        _logger.error('shopify_connector_by_luumos: %s', message)
        return False, message

    # ------------------------------------------------------------------ #
    #  exchange — the replacement payload                                #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_build_exchange_line_items(self, client, instance, order, order_gid,
                                         picking):
        """``(items, pending, problem, notes)`` — the swap, or why not to send it.

        ``pending`` maps variant GID -> one JSON entry per line sent under it,
        in send order, so the process response can be written back and checked
        (and so the retry lane can carry it in its payload).

        Anything unresolved must stop the line BEFORE the mutation: a return
        created without its exchange item gives the shopper neither the
        replacement nor a refund, and one created with the wrong discount bills
        or credits them the difference. Neither can be repaired by re-running.
        """
        pairs, notes = self._luumos_shopify_exchange_replacement_pairs(order, picking)
        resolved = []
        unmapped = []
        for sol, discount_per_unit in pairs:
            quantity = int(sol.product_uom_qty)
            if quantity <= 0:
                # Never send a zero/negative `quantity: Int!` — the returned
                # goods travel as returnLineItems, not as exchange items.
                continue
            variant_gid = self.env['luumos.shopify.external.id'].sudo()._luumos_shopify_variant_gid(
                instance, sol.product_id)
            if not variant_gid:
                unmapped.append(sol.product_id.display_name)
                continue
            resolved.append((sol, variant_gid, quantity, discount_per_unit))
        if unmapped:
            return [], {}, ('no Shopify variant is mapped for %s'
                            % ', '.join(unmapped[:5])), notes
        if not resolved:
            return [], {}, ('no replacement sale order line is linked to return '
                            'transfer %s' % (picking.display_name or '-')), notes

        mode = self._luumos_shopify_exchange_discount_mode()
        pricing = {}
        if mode == 'computed':
            pricing, problem = self._luumos_shopify_exchange_pricing(
                client, order, order_gid, picking, resolved)
            if problem:
                return [], {}, problem, notes

        items = []
        pending = {}
        for sol, variant_gid, quantity, discount_per_unit in resolved:
            item = {'variantId': variant_gid, 'quantity': quantity}
            current = amount = paid = 0.0
            if mode == 'full':
                # Over-refunds the shopper on THIS store — read the comment on
                # EXCHANGE_DISCOUNT_PARAM before enabling it anywhere.
                item['appliedDiscount'] = {
                    'description': EXCHANGE_DISCOUNT_DESCRIPTION,
                    'value': {'percentage': 100.0},
                }
            elif mode == 'computed':
                # Odoo's list price (checked equal to Shopify's above) and
                # Odoo's discount line: the swap is even by construction.
                current = round(sol.price_unit, 2)
                paid = round(current - discount_per_unit, 2)
                owed = pricing['owed_per_unit']
                amount = round(discount_per_unit - owed, 2)
                if amount > 0:
                    item['appliedDiscount'] = {
                        'description': EXCHANGE_COMPUTED_DISCOUNT_DESCRIPTION,
                        # Decimal — sent as a fixed 2dp string so no float repr
                        # (11.399999999999999) can reach Shopify.
                        'value': {'amount': {
                            'amount': '%.2f' % amount,
                            'currencyCode': pricing['currency'],
                        }},
                    }
                else:
                    if amount < 0:
                        # The replacement is cheaper today than what was paid,
                        # so Shopify shows a residual credit on the return (real
                        # case: paid 135.00, the variant is 130.00 today ->
                        # 5.00 credit). DISPLAY ONLY, and it must stay
                        # that way: returnProcess carries no financialTransfer,
                        # so no refund can be issued. Do not reach for
                        # restockingFee to "clear" it — that input takes only a
                        # percentage, and it is customer-facing labelled
                        # "restocking fee" on a swap where the shopper is not
                        # being penalised.
                        notes.append(
                            '%s costs %.2f today against %.2f paid, so Shopify '
                            'shows a residual credit of %.2f (intentional — no '
                            'refund is issued on an exchange)'
                            % (sol.product_id.display_name, current,
                               paid + owed, abs(amount)))
                    amount = 0.0
            items.append(item)
            pending.setdefault(variant_gid, []).append({
                'sol_id': sol.id,
                'quantity': quantity,
                'current': current,
                'amount': amount,
                'paid': paid,
                # Only the computed mode knows what the line total should be.
                'verify': mode == 'computed',
            })
        return items, pending, '', notes

    @api.model
    def _luumos_shopify_exchange_discount_mode(self):
        """``computed`` / ``none`` / ``full`` — see EXCHANGE_DISCOUNT_PARAM.

        Anything else is a typo in the system parameter, and guessing which was
        meant would be guessing with the shopper's money. Fall back to the
        default and say so.
        """
        raw = (self.env['ir.config_parameter'].sudo().get_param(
            EXCHANGE_DISCOUNT_PARAM, EXCHANGE_DISCOUNT_DEFAULT) or '').strip().lower()
        if raw not in EXCHANGE_DISCOUNT_MODES:
            _logger.warning(
                'shopify_connector_by_luumos: %s is %r, which is not one of %s — falling '
                'back to %r.', EXCHANGE_DISCOUNT_PARAM, raw,
                ', '.join(EXCHANGE_DISCOUNT_MODES), EXCHANGE_DISCOUNT_DEFAULT)
            return EXCHANGE_DISCOUNT_DEFAULT
        return raw

    def _luumos_shopify_exchange_replacement_lines(self, order, picking):
        """Every sale line tagged as a replacement for THIS return transfer.

        Extension point: a bridge that tags exchange lines its own way (a
        returns app, for example) adds its lines to the result.
        """
        Line = self.env['sale.order.line']
        if not order or not picking:
            return Line
        return order.order_line.filtered(
            lambda s: s.luumos_shopify_exchange_return_picking_id == picking)

    def _luumos_shopify_exchange_replacement_pairs(self, order, picking):
        """``([(product line, per-unit discount)], notes)``, read from ODOO.

        The Odoo pricelist is the price master: the
        replacement line's ``price_unit`` IS the list price, and the tagged
        discount line beside it IS what the shopper is owed back so the swap
        stays even. Reading both from Odoo removes the pairing guess an earlier
        version had to make from Shopify's per-line paid prices — the
        replacement was created against a specific returned line, and its
        discount line records that decision.

        A discount line is matched to its product by the shared adjacency rule,
        the same one the return credit note and the exchange invoice use, so all
        three agree.
        """
        notes = []
        tagged = self._luumos_shopify_exchange_replacement_lines(order, picking)
        # `product_id.type` is the core service test and the one this module
        # uses everywhere.
        products = tagged.filtered(lambda s: s.product_id.type != 'service')
        discounts = tagged - products
        all_order_lines = list(order.order_line)
        pairs = []
        seen = self.env['sale.order.line']
        for sol in products:
            quantity = sol.product_uom_qty or 1.0
            total = 0.0
            for svc in order._luumos_shopify_adjacent_service_lines(all_order_lines, sol):
                if svc in discounts and svc not in seen:
                    total += -svc.price_unit * (svc.product_uom_qty or 1.0)
                    seen |= svc
            pairs.append((sol, round(total / quantity, 2)))
        stray = discounts - seen
        if stray and len(products) == 1:
            # The TAG already says these lines belong to this exchange;
            # adjacency only has to answer WHICH replacement they belong to.
            # With a single replacement there is nothing left to disambiguate.
            #
            # This is the repair case, and it is the common one: a discount line
            # added by hand after the replacement line already exists lands at
            # the default sequence, which puts it beside the ORIGINAL order line
            # rather than beside the replacement — the replacement is then last
            # and has no service line after it at all. Before this, such a line
            # was dropped and Shopify was billed the full list price, leaving
            # the shopper with an outstanding balance they do not owe.
            sol, per_unit = pairs[0]
            quantity = sol.product_uom_qty or 1.0
            extra = sum(-svc.price_unit * (svc.product_uom_qty or 1.0)
                        for svc in stray)
            pairs[0] = (sol, round(per_unit + extra / quantity, 2))
            notes.append(
                '%d tagged discount line(s) were not adjacent to the '
                'replacement and have been attributed to it, the only '
                'replacement of this exchange: %s'
                % (len(stray), ', '.join('%.2f' % svc.price_unit for svc in stray)))
            _logger.info('shopify_connector_by_luumos: exchange on %s: %s',
                         order.name, notes[-1])
            seen |= stray
            stray = discounts - seen
        if stray:
            notes.append(
                '%d tagged discount line(s) sit next to no replacement line and '
                'are ignored for the Shopify discount: %s'
                % (len(stray), ', '.join('%.2f' % s.price_unit for s in stray)))
            _logger.warning('shopify_connector_by_luumos: exchange on %s: %s',
                            order.name, notes[-1])
        return pairs, notes

    def _luumos_shopify_exchange_owed_per_unit(self, picking, units):
        """What the shopper has ALREADY paid towards this swap, per unit.

        If the shopper HAS already paid an upgrade difference, that part must
        not be discounted again. The amounts come from
        ``stock.picking._luumos_shopify_exchange_checkout_amounts`` (0.00 unless a
        returns-app bridge knows what its checkout collected).

        A returns checkout can also collect the return label fee on exchanges.
        That money paid for the label and not for the swap: left in, it shrinks
        ``appliedDiscount`` by the fee and Shopify shows the fee as due on a
        discounted exchange. Only what exceeds the fee counts here.
        """
        if not picking:
            return 0.0
        paid, fee = picking._luumos_shopify_exchange_checkout_amounts()
        return max((paid or 0.0) - (fee or 0.0), 0.0) / (units or 1)

    def _luumos_shopify_exchange_pricing(self, client, order, order_gid, picking, resolved):
        """Check Shopify's price of each replacement against ODOO's, by market.

        Returns ``(context, problem)``; a non-empty problem means the caller must
        not send the mutation at all. Refusing is the right failure: an exchange
        sent with the wrong discount either bills the shopper for a discount
        they were already granted or credits them twice, and ``returnCreate``
        cannot be replayed to correct it.

        Nothing here is READ from Shopify INTO the price. The list price is the
        replacement line's ``price_unit`` and the discount is its Odoo discount
        line. Shopify's contextual price for the order's market is fetched only
        to be COMPARED: if the store lists the variant at a different price than
        Odoo does, ``appliedDiscount`` would be applied to the wrong base and the
        shopper billed or credited the spread — so the line fails before the
        mutation, naming both prices, and someone aligns them.
        """
        # The contextual price must be ASKED FOR by market, and the market
        # follows the delivery country — so the country is an input and cannot
        # be read out of the answer. Odoo supplies it; Shopify's own copy is
        # then checked against it below.
        country = (order.partner_shipping_id.country_id.code or '').upper()
        if not country:
            return {}, ('the delivery address carries no country, so the market '
                        'to price the replacement in cannot be determined')
        variant_ids = sorted({variant_gid for _sol, variant_gid, _q, _d in resolved})
        response = client.execute(EXCHANGE_PRICING, {
            'orderId': order_gid,
            'variantIds': variant_ids,
            'country': country,
        })
        data = (response or {}).get('data') or {}
        if not data:
            return {}, 'the Shopify price lookup returned no data'
        order_node = data.get('order') or {}

        # The country priced against must be the one Shopify ships to, or the
        # lookup answered a different question than the one asked.
        shopify_country = ((order_node.get('shippingAddress') or {})
                           .get('countryCodeV2') or '').upper()
        if shopify_country and shopify_country != country:
            return {}, ('the delivery country differs between Odoo (%s) and '
                        'Shopify (%s), so the replacement would be priced in the '
                        'wrong market. Align the address and retry.'
                        % (country, shopify_country))

        # Presentment, not shop money: this is the currency the shopper is
        # billed in and the one Shopify applies `appliedDiscount` in. Odoo's
        # figures are in the order currency; they can only be compared and sent
        # as they are when that is the same money.
        currency = (order_node.get('presentmentCurrencyCode') or '').upper()
        if not currency:
            return {}, 'Shopify returned no presentment currency for this order'
        odoo_currency = (order.currency_id.name or '').upper()
        if odoo_currency != currency:
            return {}, ('Odoo prices this order in %s but Shopify bills it in '
                        '%s, so the Odoo list price and discount cannot be '
                        'applied as they are. Create this exchange in the '
                        'Shopify admin by hand.' % (odoo_currency, currency))

        current_by_variant = {}
        mispriced = []
        for node in data.get('nodes') or []:
            if not node or not node.get('id'):
                continue
            money = ((node.get('contextualPricing') or {}).get('price')) or {}
            if money.get('amount') is None:
                continue
            node_currency = (money.get('currencyCode') or '').upper()
            if node_currency and node_currency != currency:
                mispriced.append('%s priced in %s' % (node['id'], node_currency))
                continue
            try:
                current_by_variant[node['id']] = float(money['amount'])
            except (TypeError, ValueError):
                continue
        if mispriced:
            return {}, ('Shopify priced the replacement in a different currency '
                        'than the order is billed in (%s): %s'
                        % (currency, ', '.join(mispriced)))
        missing = [gid for gid in variant_ids if gid not in current_by_variant]
        if missing:
            return {}, ('Shopify returned no current price for variant(s) %s'
                        % ', '.join(missing))

        # THE check: Odoo is the master, and Shopify must agree before a
        # discount computed from Odoo's list price is applied onto Shopify's.
        disagree = []
        for sol, variant_gid, _quantity, _discount in resolved:
            odoo_list = round(sol.price_unit, 2)
            shopify_list = round(current_by_variant[variant_gid], 2)
            if abs(odoo_list - shopify_list) > 0.01:
                disagree.append('%s: Odoo %.2f vs Shopify %.2f %s' % (
                    sol.product_id.display_name, odoo_list, shopify_list, currency))
        if disagree:
            return {}, ('Shopify does not list the replacement at Odoo\'s price '
                        '(%s). The Odoo pricelist is the master — align the '
                        'Shopify price (or the replacement line) and retry'
                        % '; '.join(disagree))

        units = sum(q for _sol, _gid, q, _d in resolved) or 1
        return {
            'currency': currency,
            'current': current_by_variant,
            'owed_per_unit': self._luumos_shopify_exchange_owed_per_unit(picking, units),
        }, ''

    # ------------------------------------------------------------------ #
    #  close — the money leg                                             #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_run_close(self, payload):
        instance = self.luumos_shopify_instance_id
        credit_note = self.env['account.move'].sudo().browse(
            int(payload.get('credit_note_id') or 0)).exists()
        if not credit_note:
            raise ValueError('Return-sync close line has no credit note.')
        return_gid = self._luumos_shopify_as_gid(payload.get('return_gid') or self.external_id, 'Return')
        if not return_gid:
            raise ValueError('Return-sync close line has no Shopify Return GID.')
        line_items = payload.get('return_line_items') or []
        if not line_items:
            raise ValueError('Return-sync close line carries no return line items.')
        amount = float(payload.get('amount') or 0.0)
        currency = payload.get('currency') or credit_note.currency_id.name

        client = instance._luumos_shopify_get_client()

        # (1) Orphan-refund guard, the blunt half: a credit note that already carries the
        # refund for THIS return must never go through returnProcess again. The
        # payload rebuilds issueRefund on every run with no such check, so a
        # human pressing Process Now on a red line would have refunded twice.
        known_refunds = credit_note._luumos_shopify_refund_gids()
        already = payload.get('refund_gid')
        if already and already in known_refunds:
            return self._luumos_shopify_close_only(
                client, instance, return_gid, credit_note,
                'the refund for this return was already stamped (%s)' % already)

        # (2) The cheap pre-flight: a return Shopify already considers finished
        # needs neither money nor a close. This is what makes a replay safe.
        state = self._luumos_shopify_read_return_state(client, return_gid)
        status = (state.get('status') or '').upper()
        if status in RETURN_STATUS_TERMINAL:
            def _summary_terminal():
                return ('Shopify return %s is already %s — nothing processed, '
                        'nothing closed.' % (state.get('name') or return_gid, status))
            _logger.info('shopify_connector_by_luumos: %s', _summary_terminal())
            return {'actual_cost': 10,
                    'summary': self._luumos_shopify_safe_summary(_summary_terminal)}

        # (2b) An exchange owes the shopper goods, not money. The
        # exchange lane owns the swap (returnProcess with exchangeLineItems, no
        # refund). A credit note must never refund it, paid order or not: the
        # credit note of an exchange is offset by the replacement's invoice.
        # Until now only the unpaid branch below checked this, so a paid
        # exchange still OPEN on Shopify (its swap failed or not run yet) would
        # have been refunded in full from its exchange credit note.
        if (((state or {}).get('exchangeLineItems') or {}).get('nodes')):
            raise ShopifyAPIError(
                'Return %s is an exchange: a credit note never refunds it. '
                'Nothing was sent. The exchange queue line finishes the swap '
                'without money.' % return_gid)

        # (3) returnProcess WITH the money.
        # Split the refund across the order's payments as Shopify
        # sees them now — cash first, largest first, then gift card / store
        # credit, each capped at what it can still give back. One payment that
        # covers the note on its own still takes all of it. An explicit parent
        # in the payload, or a state read without (or with no) transactions,
        # keeps the single-parent path below; so does an order that received nothing
        # (the unpaid close).
        live = (None if payload.get('parent_transaction_gid')
                else ((state or {}).get('order') or {}).get('transactions'))
        if live and not self._luumos_shopify_order_received_nothing(state):
            parts, shortfall = allocate_refund(live, amount, currency)
            if shortfall:
                raise ShopifyAPIError(
                    'The payments on the order of %s can still give back only '
                    '%s %.2f of %s %.2f (%.2f short), so nothing was sent. Check '
                    'the credit note amount, or refund the rest in Shopify admin.'
                    % (return_gid, currency, amount - shortfall, currency, amount,
                       shortfall))
            order_transactions = order_transactions_input(parts, currency)
            if len(parts) > 1:
                _logger.info('shopify_connector_by_luumos: refund for %s split across %s.',
                             credit_note.display_name, describe_parts(parts, currency))
        else:
            try:
                parent_gid = self._luumos_shopify_parent_transaction_gid(credit_note, payload)
            except ShopifyAPIError:
                # No money-in transaction is the normal state of an UNPAID
                # order (an invoice order still waiting for the bank transfer).
                # Nothing to refund and nothing owed back: when Shopify confirms
                # the order received 0.00, process the return without money so
                # the customer's debt shrinks. Anything else — a partial capture,
                # a payment Odoo has not imported — keeps the refusal.
                if not self._luumos_shopify_order_received_nothing(state):
                    raise
                if (((state or {}).get('exchangeLineItems') or {}).get('nodes')):
                    # Never from a credit note: the exchange lane owns the swap.
                    raise ShopifyAPIError(
                        'Return %s is an exchange: it is never processed without '
                        'money from a credit note. Nothing was sent.' % return_gid)
                return self._luumos_shopify_run_close_unpaid(
                    client, instance, credit_note, return_gid, payload, line_items,
                    state)
            order_transactions = [{
                'transactionAmount': {'amount': amount, 'currencyCode': currency},
                'parentId': parent_gid,
            }]
        variables = {'processInput': {
            'returnId': return_gid,
            'returnLineItems': [
                {'id': self._luumos_shopify_as_gid(item.get('id'), 'ReturnLineItem'),
                 'quantity': int(item.get('quantity') or 0)}
                for item in line_items
            ],
            'financialTransfer': {'issueRefund': {
                'orderTransactions': order_transactions}},
            'notifyCustomer': bool(payload.get('notify_customer')),
        }}
        response = client.execute(RETURN_PROCESS_REFUND, variables)
        data = ((response or {}).get('data') or {}).get('processReturn') or {}
        user_errors = data.get('userErrors') or []

        refund = None
        recovered = False
        if user_errors:
            # returnProcess is NOT atomic — it can commit the refund and THEN
            # reject its own returnLineItems payload, and Shopify keeps the
            # refund: the line goes red while the customer has been paid. Ask
            # the order before calling this a failure.
            refund = self._luumos_shopify_recover_orphan_refund(
                client, instance, credit_note, amount, currency)
            recovered = bool(refund)
            if not refund:
                raise ShopifyAPIError(
                    'returnProcess for %s failed and Shopify booked no matching '
                    'refund (%s %s): %s' % (return_gid, amount, currency, user_errors))
        else:
            refund = self._luumos_shopify_match_process_refund(data, amount, currency)
            if not refund:
                # No money came back. NOTHING has changed on Shopify that we can
                # see, so raising is safe here — and closing would leave the
                # customer unpaid against a finished return.
                raise ShopifyAPIError(
                    'returnProcess for %s reported success but no refund matching '
                    '%s %s came back — the return was NOT closed.'
                    % (return_gid, amount, currency))

        # ---- From here on the money HAS moved: never raise again. ----------
        return self._luumos_shopify_settle_after_refund(
            client, instance, credit_note, return_gid, refund, payload,
            amount, currency, recovered=recovered)

    @staticmethod
    def _luumos_shopify_order_received_nothing(state):
        """True only when Shopify reports exactly 0.00 received.

        ``state`` is the ``RETURN_SYNC_STATE`` read. A missing or unreadable
        amount is NOT zero: the moneyless close is opt-in by evidence.
        """
        order = (state or {}).get('order') or {}
        money = ((order.get('totalReceivedSet') or {}).get('shopMoney')) or {}
        try:
            return abs(float(money.get('amount'))) < 0.005
        except (TypeError, ValueError):
            return False

    def _luumos_shopify_run_close_unpaid(self, client, instance, credit_note, return_gid,
                                payload, line_items, state):
        """Process and close a return on an order that paid nothing.

        ``returnProcess`` WITHOUT ``financialTransfer`` — the object is
        optional, and the same document the exchange path relies on. Shopify
        books the returned items as a Refund with no transaction, which lowers
        the order's current total and so its outstanding amount. That refund
        is stamped on the credit note (the refunds webhook would otherwise
        import it as a second note), the return is closed, and the note is
        applied to the order's open invoice — the same debt, lowered in Odoo.
        """
        order = credit_note.luumos_shopify_order_id or credit_note.line_ids.sale_line_ids.order_id[:1]
        variables = {'processInput': {
            'returnId': return_gid,
            'returnLineItems': [
                {'id': self._luumos_shopify_as_gid(item.get('id'), 'ReturnLineItem'),
                 'quantity': int(item.get('quantity') or 0)}
                for item in line_items
            ],
            'notifyCustomer': bool(payload.get('notify_customer')),
        }}
        response = client.execute(RETURN_PROCESS_REFUND, variables)
        data = ((response or {}).get('data') or {}).get('processReturn') or {}
        user_errors = data.get('userErrors') or []
        if user_errors:
            # No money can have moved: there was no transfer to make.
            raise ShopifyAPIError(
                'returnProcess (no money, unpaid order) for %s failed: %s'
                % (return_gid, user_errors))

        # ---- Shopify has processed the return: never raise again. ----------
        notes = ['order %s received nothing in Shopify (%s): return processed '
                 'without a money transfer' % (
                     ((state or {}).get('order') or {}).get('name') or order.display_name,
                     ((state or {}).get('order') or {}).get('displayFinancialStatus') or '?')]
        refund = self._luumos_shopify_unpaid_refund(data, order)
        if refund:
            credit_note._luumos_shopify_record_refund(instance, refund['gid'])
            notes.append('credit note %s ↔ Shopify refund %s (no transaction)'
                         % (credit_note.display_name, refund['gid']))
        else:
            notes.append('the refund Shopify booked could not be identified — '
                         'not stamped on %s' % credit_note.display_name)

        closed, close_error = self._luumos_shopify_close_return(client, return_gid)
        if closed:
            notes.append('Shopify return %s closed' % return_gid)
            self._luumos_shopify_mark_lines_closed(payload)
        else:
            self._luumos_shopify_enqueue_finish(return_gid, reason=close_error)
            notes.append('returnClose failed (%s) — a Finish line was queued to '
                         'close it; the Shopify return is still open' % close_error)
            self._luumos_shopify_log_close_trouble(instance, credit_note, return_gid, close_error)

        try:
            with self.env.cr.savepoint():
                applied = credit_note._luumos_shopify_apply_to_open_invoices(order)
            notes.append('credit note applied to %s' % (
                ', '.join(applied.mapped('name')) or 'no open invoice'))
        except Exception as exc:  # noqa: BLE001 — Shopify is done; never raise.
            _logger.exception('shopify_connector_by_luumos: applying %s to the open invoice '
                              'failed.', credit_note.display_name)
            notes.append('applying the credit note to the open invoice failed '
                         '(%s) — reconcile it by hand' % exc)

        _logger.info('shopify_connector_by_luumos: return-sync close (unpaid) %s — %s',
                     return_gid, '; '.join(notes))

        def _summary():
            return '; '.join(notes)

        return {'actual_cost': 20, 'summary': self._luumos_shopify_safe_summary(_summary)}

    def _luumos_shopify_unpaid_refund(self, data, order):
        """The moneyless Refund on this return no credit note owns yet.

        ``None`` unless exactly one qualifies — guessing would stamp a refund
        another credit note pays for.
        """
        taken = set()
        if order:
            siblings = order.invoice_ids | self.env['account.move'].sudo().search(
                [('luumos_shopify_order_id', '=', order.id), ('move_type', '=', 'out_refund')])
            for move in siblings:
                taken |= move._luumos_shopify_refund_gids()
        edges = (((data.get('return') or {}).get('refunds') or {}).get('edges')) or []
        nodes = [edge.get('node') or {} for edge in edges]
        free = [n for n in nodes if n.get('id') and n['id'] not in taken]
        if len(free) != 1:
            return None
        return self._luumos_shopify_refund_dict(free[0])

    def _luumos_shopify_settle_after_refund(self, client, instance, credit_note, return_gid,
                                   refund, payload, amount, currency, recovered=False):
        """Stamp, pay, close. Records everything; raises nothing."""
        notes = []
        if recovered:
            notes.append('returnProcess reported an error but Shopify had already '
                         'committed refund %s — stamped it instead of failing'
                         % refund['gid'])

        # (a) Stamp the refund so the returning refunds/create webhook adopts THIS
        #     credit note instead of minting a second one.
        stamped = credit_note._luumos_shopify_record_refund(instance, refund['gid'])
        notes.append('credit note %s ↔ Shopify refund %s (%.2f %s)%s' % (
            credit_note.display_name, refund['gid'], refund['amount'],
            refund.get('currency') or currency,
            '' if stamped == 'primary' else ' [additional refund on this note]'))

        # (b) The connector owns the money leg, and the refund webhook will now
        #     recognise this credit note and skip it — so the refund payment has
        #     to be registered here or the note stays open forever.
        paid = self.env['luumos.shopify.payment.match.mixin']._luumos_shopify_register_refund_payment(
            instance, credit_note, refund, refund.get('gateway'),
            _('Shopify refund %s (return %s)') % (refund['gid'], return_gid),
            job_line=self)
        if paid:
            notes.append('refund payment %.2f registered and reconciled' % paid)

        # (c) Only NOW, with the refund confirmed, is it safe to close.
        closed, close_error = self._luumos_shopify_close_return(client, return_gid)
        if closed:
            notes.append('Shopify return %s closed' % return_gid)
            self._luumos_shopify_mark_lines_closed(payload)
        else:
            # The money moved, the close did not. Raising would roll back (a) and
            # (b) and the retry would refund a second time, so instead queue a
            # bare returnClose — it moves no money and can retry freely.
            self._luumos_shopify_enqueue_finish(return_gid, reason=close_error)
            notes.append('the refund went through but returnClose failed (%s) — '
                         'a Finish line was queued to close it; the Shopify '
                         'return is still open' % close_error)
            self._luumos_shopify_log_close_trouble(instance, credit_note, return_gid, close_error)

        _logger.info('shopify_connector_by_luumos: return-sync close %s — %s',
                     return_gid, '; '.join(notes))

        def _summary():
            return '; '.join(notes)

        return {'actual_cost': 20, 'summary': self._luumos_shopify_safe_summary(_summary)}

    def _luumos_shopify_close_only(self, client, instance, return_gid, credit_note, why):
        """Skip the money, just make sure the return ends closed."""
        closed, close_error = self._luumos_shopify_close_return(client, return_gid)
        if not closed:
            self._luumos_shopify_log_close_trouble(instance, credit_note, return_gid, close_error)

        def _summary():
            tail = ('return closed' if closed
                    else 'returnClose failed (%s) — the return is still open' % close_error)
            return 'No refund sent: %s; %s.' % (why, tail)

        return {'actual_cost': 10, 'summary': self._luumos_shopify_safe_summary(_summary)}

    # ------------------------------------------------------------------ #
    #  finish / cancel                                                   #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_run_finish(self, payload):
        """``returnClose`` on its own — the retry lane for a close that failed.

        Moves no money, so it is safe to raise here: a retry costs nothing.
        """
        instance = self.luumos_shopify_instance_id
        return_gid = self._luumos_shopify_as_gid(payload.get('return_gid') or self.external_id, 'Return')
        client = instance._luumos_shopify_get_client()
        state = self._luumos_shopify_read_return_state(client, return_gid)
        status = (state.get('status') or '').upper()
        if status in RETURN_STATUS_TERMINAL:
            def _already():
                return 'Shopify return %s is already %s.' % (
                    state.get('name') or return_gid, status)
            return {'actual_cost': 5, 'summary': self._luumos_shopify_safe_summary(_already)}
        closed, close_error = self._luumos_shopify_close_return(client, return_gid)
        if not closed:
            raise ShopifyAPIError(
                'returnClose for %s failed: %s' % (return_gid, close_error))

        def _summary():
            tail = ' (retry of: %s)' % payload['reason'] if payload.get('reason') else ''
            return 'Closed Shopify return %s%s.' % (return_gid, tail)

        return {'actual_cost': 10, 'summary': self._luumos_shopify_safe_summary(_summary)}

    def _luumos_shopify_run_cancel(self, payload):
        instance = self.luumos_shopify_instance_id
        return_gid = self._luumos_shopify_as_gid(payload.get('return_gid') or self.external_id, 'Return')
        if not return_gid:
            raise ValueError('Return-sync cancel line has no Shopify Return GID.')
        client = instance._luumos_shopify_get_client()

        state = self._luumos_shopify_read_return_state(client, return_gid)
        status = (state.get('status') or '').upper()
        if status == RETURN_STATUS_CANCELED:
            def _already():
                return 'Shopify return %s was already cancelled.' % (
                    state.get('name') or return_gid)
            return {'actual_cost': 5, 'summary': self._luumos_shopify_safe_summary(_already)}
        if status == RETURN_STATUS_CLOSED:
            # Refusing beats "cancelling" something Shopify considers finished:
            # a closed return has been refunded, and the operator needs to know
            # that the cancel they asked for is not the operation they want.
            raise ShopifyAPIError(
                'Shopify return %s is CLOSED (already processed) and cannot be '
                'cancelled. Reverse it in the Shopify admin if that is really '
                'what is meant.' % return_gid)

        response = client.execute(RETURN_CANCEL, {'returnId': return_gid})
        data = ((response or {}).get('data') or {}).get('returnCancel') or {}
        user_errors = data.get('userErrors') or []
        if user_errors:
            raise ShopifyAPIError('returnCancel userErrors: %s' % user_errors)
        new_status = ((data.get('return') or {}).get('status') or '').upper()
        if new_status != RETURN_STATUS_CANCELED:
            raise ShopifyAPIError(
                'returnCancel for %s returned status %r, expected CANCELED.'
                % (return_gid, new_status or 'none'))

        _logger.info('shopify_connector_by_luumos: cancelled Shopify return %s', return_gid)

        def _summary():
            return 'Cancelled Shopify return %s.' % return_gid

        return {'actual_cost': 10, 'summary': self._luumos_shopify_safe_summary(_summary)}

    # ------------------------------------------------------------------ #
    #  Shopify calls                                                     #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_read_return_state(self, client, return_gid):
        response = client.execute(RETURN_SYNC_STATE, {'id': return_gid})
        state = ((response or {}).get('data') or {}).get('return')
        if not state:
            raise ShopifyAPIError(
                'Shopify return %s not found — it may have been deleted, or this '
                'instance cannot see it.' % return_gid)
        return state

    def _luumos_shopify_close_return(self, client, return_gid):
        """``(closed, error)``. True only when Shopify confirms CLOSED."""
        try:
            response = client.execute(RETURN_CLOSE, {'returnId': return_gid})
        except Exception as exc:  # noqa: BLE001 — the caller decides, never raises on.
            _logger.exception('shopify_connector_by_luumos: returnClose failed for %s.', return_gid)
            return False, str(exc)
        data = ((response or {}).get('data') or {}).get('closeReturn') or {}
        user_errors = data.get('userErrors') or []
        if user_errors:
            return False, str(user_errors)
        status = ((data.get('return') or {}).get('status') or '').upper()
        if status != RETURN_STATUS_CLOSED:
            return False, 'returnClose returned status %r' % (status or 'none')
        return True, ''

    def _luumos_shopify_recover_orphan_refund(self, client, instance, credit_note, amount, currency):
        """The refund returnProcess committed before it rejected itself.

        Never claims a refund another credit note of this order already owns —
        partial returns leave several same-amount refunds on one order.
        """
        order = credit_note.luumos_shopify_order_id or credit_note.line_ids.sale_line_ids.order_id[:1]
        order_gid = self.env['luumos.shopify.external.id'].sudo()._luumos_shopify_lookup(
            instance, 'sale.order', order.id, 'order') if order else False
        if not order_gid:
            return None
        try:
            response = client.execute(ORDER_REFUNDS, {'orderId': order_gid})
        except Exception:  # noqa: BLE001 — recovery is best-effort.
            _logger.exception(
                'shopify_connector_by_luumos: orphan-refund recovery could not read refunds '
                'for %s.', order.display_name)
            return None
        # Both links matter: `invoice_ids` walks the sale lines, while
        # `luumos_shopify_order_id` catches a credit note raised outside that chain (the
        # manual refund wizard, a note whose lines were re-pointed).
        siblings = order.invoice_ids | self.env['account.move'].sudo().search(
            [('luumos_shopify_order_id', '=', order.id), ('move_type', '=', 'out_refund')])
        taken = set()
        for move in siblings:
            taken |= move._luumos_shopify_refund_gids()
        for node in ((response or {}).get('data') or {}).get('order', {}).get('refunds') or []:
            gid = node.get('id')
            if not gid or gid in taken:
                continue
            if not self._luumos_shopify_refund_matches(node, amount, currency):
                continue
            _logger.info(
                'shopify_connector_by_luumos: recovered orphan Shopify refund %s for credit '
                'note %s.', gid, credit_note.display_name)
            return self._luumos_shopify_refund_dict(node)
        return None

    # ------------------------------------------------------------------ #
    #  Refund reading / matching                                         #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_match_process_refund(self, data, amount, currency):
        """The refund returnProcess booked for this return, or None."""
        edges = (((data.get('return') or {}).get('refunds') or {}).get('edges')) or []
        nodes = [edge.get('node') or {} for edge in edges]
        for node in nodes:
            if node.get('id') and self._luumos_shopify_refund_matches(node, amount, currency):
                return self._luumos_shopify_refund_dict(node)
        return None

    @staticmethod
    def _luumos_shopify_refund_money(node):
        """``[(amount, currency), ...]`` a refund can be recognised by.

        Both money spaces AND the REFUND transactions, because each covers a
        case the others do not: an EUR order on a CHF store writes its credit
        note in PRESENTMENT currency, so the shop amount never matches it
       , and ``totalRefundedSet`` still reads 0.00 on a gateway that
        has not settled while the transaction amounts are already exact
       .
        """
        out = []

        def _add(money_set):
            for key in ('presentmentMoney', 'shopMoney'):
                money = (money_set or {}).get(key) or {}
                if money.get('amount') is None:
                    continue
                try:
                    out.append((float(money['amount']), money.get('currencyCode')))
                except (TypeError, ValueError):
                    continue

        _add(node.get('totalRefundedSet'))
        sums = {}
        refund_txns = 0
        for txn in ((node.get('transactions') or {}).get('nodes')) or []:
            if (txn.get('kind') or '').upper() != 'REFUND':
                continue
            refund_txns += 1
            _add(txn.get('amountSet'))
            for key in ('presentmentMoney', 'shopMoney'):
                money = ((txn.get('amountSet') or {}).get(key)) or {}
                try:
                    value = float(money.get('amount'))
                except (TypeError, ValueError):
                    continue
                pair = (key, money.get('currencyCode'))
                sums[pair] = sums.get(pair, 0.0) + value
        # A split refund has one transaction per payment; while the
        # gateway settles, only their sum matches the credit note.
        if refund_txns > 1:
            for (_key, code), value in sums.items():
                out.append((round(value, 2), code))
        return out

    def _luumos_shopify_refund_matches(self, node, amount, currency):
        for value, code in self._luumos_shopify_refund_money(node):
            if code and currency and code != currency:
                continue
            if abs(value - amount) <= AMOUNT_TOLERANCE:
                return True
        return False

    def _luumos_shopify_refund_dict(self, node):
        """``{gid, amount, currency, gateway}`` — the shape the payment mixin wants."""
        amount, currency = 0.0, None
        money = self._luumos_shopify_refund_money(node)
        if money:
            amount, currency = money[0]
        gateway = None
        for txn in ((node.get('transactions') or {}).get('nodes')) or []:
            if (txn.get('kind') or '').upper() == 'REFUND' and txn.get('gateway'):
                gateway = txn['gateway']
                break
        return {'gid': node.get('id'), 'amount': amount,
                'currency': currency, 'gateway': gateway}

    # ------------------------------------------------------------------ #
    #  Payload building — the per-return split                           #
    # ------------------------------------------------------------------ #

    @api.model
    def _luumos_shopify_split_credit_note(self, instance, credit_note):
        """Group ``credit_note`` into one close payload per Shopify return.

        Returns ``{'groups': [...], 'problems': [...]}``. Each group carries the
        return GID, its ``returnLineItems``, its share of the money and the sale
        lines it settles.

        An unstamped line is one of two very different things, and calling
        both "discount / adjustment, refunded by proration" would hide a real
        defect behind reassuring wording. A proration line is EXPECTED: Shopify never mints a
        ReturnLineItem for the discount line, it prorates the discount into the
        refund itself. A PRODUCT line with no return line id is a defect, and it
        is named as one.
        """
        groups = {}
        problems = []
        prorated = []
        unstamped = self.env['sale.order.line']

        for inv_line in credit_note.invoice_line_ids:
            sale_lines = inv_line.sale_line_ids
            if not sale_lines:
                continue
            # `product_id.type` is the core service test. A service line never
            # has a ReturnLineItem — Shopify prorates it into the refund — but
            # it is REPORTED as that, never dropped in silence, so that a real unstamped product cannot hide among them.
            goods = sale_lines.filtered(lambda s: s.product_id.type != 'service')
            prorated.extend((sale_lines - goods).mapped('display_name'))
            if not goods:
                continue
            shares = self._luumos_shopify_inv_line_shares(inv_line, goods)
            for sol in goods:
                return_line_gid = sol._luumos_shopify_return_line_gid()
                return_gid = sol._luumos_shopify_return_gid()
                if not return_line_gid or not return_gid:
                    if self._luumos_shopify_is_proration_line(sol):
                        prorated.append(sol.display_name)
                    else:
                        unstamped |= sol
                    continue
                qty, money = shares[sol.id]
                group = groups.setdefault(return_gid, {
                    'return_gid': return_gid, 'line_items': [],
                    'amount': 0.0, 'sale_line_ids': [],
                })
                group['line_items'].append({'id': return_line_gid, 'quantity': qty})
                group['amount'] += money
                group['sale_line_ids'].append(sol.id)

        if prorated:
            problems.append(_(
                'Not sent as return line items (no Shopify return line id — '
                'discount / adjustment lines are refunded by proration): %s'
            ) % ', '.join(prorated[:5]))
        if unstamped:
            problems.append(self._luumos_shopify_unstamped_products_message(unstamped))

        ordered = [groups[key] for key in sorted(groups)]
        self._luumos_shopify_spread_residual(credit_note, ordered)
        return {'groups': ordered, 'problems': problems}

    @api.model
    def _luumos_shopify_inv_line_shares(self, inv_line, sale_lines):
        """``{sale_line_id: (quantity, money)}`` for one credit note line.

        The normal shape is one credit note line per sale line, and then the
        line's own quantity and tax-inclusive total are used verbatim. When one
        credit note line was raised from SEVERAL sale lines they are split by
        quantity, and the last line absorbs the rounding so the parts still sum
        to the whole.
        """
        total = abs(inv_line.price_total)
        quantities = {sol.id: int(round(abs(sol.product_uom_qty))) or 1 for sol in sale_lines}
        if len(sale_lines) == 1:
            sol = sale_lines
            qty = int(round(abs(inv_line.quantity))) or quantities[sol.id]
            return {sol.id: (qty, total)}
        grand = sum(quantities.values()) or 1
        shares, spent = {}, 0.0
        for index, sol in enumerate(sale_lines):
            if index == len(sale_lines) - 1:
                money = round(total - spent, 2)
            else:
                money = round(total * quantities[sol.id] / grand, 2)
                spent += money
            shares[sol.id] = (quantities[sol.id], money)
        return shares

    @api.model
    def _luumos_shopify_spread_residual(self, credit_note, groups):
        """Make the per-return amounts add up to the credit note exactly.

        Everything the returns do NOT account for — the proration/discount
        lines, shipping, rounding — is spread across them in proportion to what
        they do account for, and the LAST return absorbs the remainder. Shopify
        prorates a discount into the refund by exactly this logic, and with one
        return (the overwhelming case) the result is simply the credit note
        total.
        """
        if not groups:
            return
        total = abs(credit_note.amount_total)
        base = sum(group['amount'] for group in groups)
        if base <= 0:
            even = round(total / len(groups), 2)
            for group in groups:
                group['amount'] = even
        else:
            spent = 0.0
            for group in groups[:-1]:
                group['amount'] = round(total * group['amount'] / base, 2)
                spent += group['amount']
            groups[-1]['amount'] = round(total - spent, 2)

    @api.model
    def _luumos_shopify_is_proration_line(self, sol):
        """True when an unstamped line is the EXPECTED proration case.

        Identified the way the rest of the connector identifies the discount
        product — ``shopify_connector_by_luumos.discount_product_id``, the same config the
        order importer builds discount lines against, else the
        ``shopifydiscountproduct`` default code — so a close and a credit note
        cannot disagree about which product is the discount. A zero-price line
        is treated the same way: it costs the customer nothing, so there is no
        money to close against it.
        """
        if not sol:
            return False
        product = sol.product_id
        discount_product = self.env['luumos.shopify.order.queue.line']._luumos_shopify_config_product(
            'discount_product_id')
        if discount_product and product and product in discount_product:
            return True
        if (product.default_code or '').strip().lower() == 'shopifydiscountproduct':
            return True
        return not sol.price_unit

    @api.model
    def _luumos_shopify_unstamped_products_message(self, unstamped):
        """Name the product lines that block the close, and say what to do."""
        names = []
        for sol in unstamped:
            if sol.display_name not in names:
                names.append(sol.display_name)
        listed = ', '.join(names[:5])
        if len(names) > 5:
            listed += _(', … (%s more)') % (len(names) - 5)
        if all(not sol._luumos_shopify_return_gid() for sol in unstamped):
            remedy = _(
                'The Shopify return was never created for these lines — they '
                'carry no Shopify return id at all, so there is nothing to '
                'close. Create the return in Shopify first, then queue the '
                'close again.')
        else:
            remedy = _(
                'The Shopify return exists but its return line id was never '
                'written back onto the credit line. Stamp luumos_shopify_return_line_id '
                'on the line(s) above, then queue the close again.')
        return _(
            'Cannot close: %(count)s product line(s) carry no Shopify return '
            'line id: %(listed)s. These are PRODUCT lines, not discount / '
            'adjustment lines — they are not refunded by proration. %(remedy)s'
        ) % {'count': len(unstamped), 'listed': listed, 'remedy': remedy}

    # ------------------------------------------------------------------ #
    #  Odoo-side bookkeeping                                             #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_parent_transaction_gid(self, credit_note, payload):
        """The Shopify OrderTransaction the refund is charged back to.

        ``issueRefund`` needs a parent: the money-in transaction the money comes
        out of. The order import stamps it on
        ``account.payment.luumos_shopify_payment_id``; a payment created elsewhere may
        only carry an optional ``shopify_payment_id`` link, which is read
        through a soft feature-detect so this module never depends on the
        module that defines it.
        """
        explicit = payload.get('parent_transaction_gid')
        if explicit:
            return self._luumos_shopify_as_gid(explicit, 'OrderTransaction')
        order = credit_note.luumos_shopify_order_id or credit_note.line_ids.sale_line_ids.order_id[:1]
        Payment = self.env['account.payment'].sudo()
        payments = Payment.search([
            ('luumos_shopify_order_id', '=', order.id),
            ('payment_type', '=', 'inbound'),
            ('state', '!=', 'cancel'),
        ], order='amount desc') if order else Payment.browse()
        for payment in payments:
            if payment.luumos_shopify_payment_id:
                return self._luumos_shopify_as_gid(payment.luumos_shopify_payment_id, 'OrderTransaction')
        # Optional `account.payment.shopify_payment_id` (defined by another
        # module): a Many2one onto a record whose own Char holds the numeric id.
        if 'shopify_payment_id' in Payment._fields:
            for payment in payments:
                legacy = payment.shopify_payment_id
                raw = getattr(legacy, 'shopify_payment_id', legacy) if legacy else None
                if raw and isinstance(raw, str):
                    return self._luumos_shopify_as_gid(raw, 'OrderTransaction')
        raise ShopifyAPIError(
            'No Shopify payment transaction found for %s — the refund has no '
            'parent transaction to come out of, so nothing was sent. Register '
            'the customer payment (or stamp its Shopify OrderTransaction GID) '
            'first.' % (order.display_name if order else credit_note.display_name))

    def _luumos_shopify_mark_lines_closed(self, payload):
        """Write Shopify's CLOSED back onto the credit lines we processed.

        Without this write-back, negative lines sit at OPEN forever while
        Shopify has long closed the return — and that stale OPEN is what the
        return importer and the return wizard read.
        """
        ids = [int(x) for x in (payload.get('sale_line_ids') or []) if x]
        if not ids:
            return
        lines = self.env['sale.order.line'].sudo().browse(ids).exists()
        if lines:
            lines.write({'luumos_shopify_return_status': RETURN_STATUS_CLOSED})

    def _luumos_shopify_log_close_trouble(self, instance, credit_note, return_gid, error):
        try:
            with self.env.cr.savepoint():
                self.env['luumos.shopify.log'].sudo()._luumos_shopify_log(
                    instance,
                    _('Shopify refunded credit note %(note)s but return %(gid)s could '
                      'not be closed: %(error)s') % {
                          'note': credit_note.display_name, 'gid': return_gid,
                          'error': error},
                    level='error', direction='outbound', message=str(error),
                    job_line=self,
                )
        except Exception:  # noqa: BLE001
            _logger.exception('shopify_connector_by_luumos: could not write luumos.shopify.log.')
