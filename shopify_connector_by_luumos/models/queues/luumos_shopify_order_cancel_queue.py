# -*- coding: utf-8 -*-
"""Shopify order-cancel queue — OUTBOUND Odoo → Shopify cancellation.

The Shopify side of "Cancel in Shopify": the wizard cancels
the Odoo sale order and reverses its posted invoice(s) into posted credit notes,
then enqueues ONE line here. ``_process_outbound``:

1. re-reads the Shopify order; if it is already cancelled (a retry after the
   cancel job was accepted, or staff cancelled it in the admin meanwhile) the
   mutation is skipped — never a second ``orderCancel``;
   before cancelling, a fulfillment that holds only non-shipping lines (the
   Versandversicherung an app marks fulfilled at checkout) is cancelled, since
   Shopify refuses to cancel an order with outstanding fulfillments; a
   fulfillment with goods in it fails the line instead;
2. runs ``orderCancel`` (reason, refund to the original payment method(s),
   restock, optional customer notification + staff note) and polls the returned
   ``Job`` briefly — Shopify cancels asynchronously;
3. re-reads the order: every ``Refund`` Shopify booked is stamped onto the Odoo
   credit note(s) in ``luumos.shopify.external.id`` under ('refund', gid) so the returning
   ``refunds/create`` webhook adopts THIS credit note (double-CN guard, same as
   the removal queue), and
4. registers the refund payment on each posted credit note (journal from the
   ``luumos.shopify.payment.gateway`` mapping of the refund transaction's gateway,
   default journal otherwise) so the credit note reconciles to "Paid".

The returning ``orders/cancelled`` webhook is a no-op: the inbound order handler
skips orders already in state ``cancel``.

A Shopify order the job has not cancelled yet when we re-read raises a transient
error, so the line retries with backoff and step 1 then finds it cancelled.
"""
import json
import logging
import time

from odoo import _, fields, models

from ...services.graphql_client import ShopifyAPIError, ShopifyTransientError
from ...services.graphql_ops.order_cancel import (
    FULFILLMENT_CANCEL, JOB_STATUS, ORDER_CANCEL, ORDER_CANCEL_STATE, ORDER_FULFILLMENTS,
)
# The settled states AND the refund-payment registration live on
# luumos.shopify.payment.match.mixin: the cancel flow and the removal flow must settle a
# credit note by exactly the same rules.
from ..mixins.luumos_shopify_payment_match_mixin import SETTLED_PAYMENT_STATES

_logger = logging.getLogger(__name__)

# How many times / how long to poll the cancel job before re-reading the order.
JOB_POLL_ATTEMPTS = 4
JOB_POLL_SLEEP_SECONDS = 1.0
# Credit note ↔ Shopify refund pairing by amount.
AMOUNT_TOLERANCE = 0.05
# Fulfillments that no longer block orderCancel.
INACTIVE_FULFILLMENT_STATUSES = ('CANCELLED', 'ERROR', 'FAILURE')
# Shopify stamps ``cancelledAt`` before the refund money is visible on the order
# (a refund created in the same second can read back as 0.00).
# A paid order whose refund is not visible yet is retried this many times
# before the credit note is left open with a note.
REFUND_WAIT_ATTEMPTS = 3
MONEY_IN_KINDS = ('SALE', 'CAPTURE')


class LuumosShopifyOrderCancelQueue(models.Model):
    _name = 'luumos.shopify.order.cancel.queue'
    _inherit = 'luumos.shopify.queue.header.mixin'
    _description = 'Shopify Order Cancel Queue'

    line_ids = fields.One2many(
        'luumos.shopify.order.cancel.queue.line', 'luumos_shopify_queue_id', string='Lines')


class LuumosShopifyOrderCancelQueueLine(models.Model):
    _name = 'luumos.shopify.order.cancel.queue.line'
    _inherit = 'luumos.shopify.queue.line.mixin'
    _description = 'Shopify Order Cancel Queue Line'

    _luumos_shopify_entity_type = 'order_cancel'
    # A manual request goes out within seconds, not at the next tick.
    _luumos_shopify_drain_cron = 'shopify_connector_by_luumos.ir_cron_luumos_shopify_drain_order_cancel'
    _luumos_shopify_header_model = 'luumos.shopify.order.cancel.queue'
    _luumos_shopify_sync_param = 'shopify_connector_by_luumos.sync_order_cancel'
    _luumos_shopify_purge_param = 'shopify_connector_by_luumos.shopify_order_cancel_queue_dlt'

    luumos_shopify_queue_id = fields.Many2one(
        'luumos.shopify.order.cancel.queue', required=True, ondelete='cascade', index=True,
    )
    # Every outcome (done / retry / dead-letter) lands on the sale order chatter.
    _luumos_shopify_chatter_linked_record = True

    # ------------------------------------------------------------------ #
    #  Outbound handler                                                  #
    # ------------------------------------------------------------------ #

    def _process_outbound(self):
        """Cancel the Shopify order, then settle the Odoo credit note(s).

        PAYLOAD CONTRACT (JSON in ``payload``)::

            {
              "credit_note_ids": [<account.move ids>],   # posted out_refunds
              "reason": "CUSTOMER" | "INVENTORY" | "DECLINED" | "FRAUD" | "STAFF" | "OTHER",
              "reason_name": <str, the Odoo reason label>,
              "refund": <bool, refund to the original payment method(s)>,
              "restock": <bool>,
              "notify_customer": <bool>,
              "staff_note": <str>,
              "amount": <float, expected refund = credit note total>,
              "currency": <ISO code>
            }

        The line carries ``res_model='sale.order'``, ``res_id=<order id>`` and
        ``external_id=<order GID>``.
        """
        self.ensure_one()
        instance = self.luumos_shopify_instance_id
        if not self.external_id:
            raise ValueError('Order-cancel line missing order external_id (Order GID).')
        try:
            payload = json.loads(self.payload or '{}')
        except ValueError as exc:
            raise ValueError('Order-cancel payload not parseable: %s' % exc)

        order_gid = self._luumos_shopify_as_gid(self.external_id, 'Order')
        order = self.env['sale.order'].sudo().browse(self.res_id)
        order_name = order.name if order.exists() else order_gid
        client = instance._luumos_shopify_get_client()

        # 1. Already cancelled on Shopify? Then never send a second orderCancel.
        state = self._luumos_shopify_read_order_state(client, order_gid)
        already_cancelled = bool(state.get('cancelledAt'))
        job_note = None
        if already_cancelled:
            job_note = 'the Shopify order was already cancelled (%s)' % state.get('cancelledAt')
        else:
            # 2. Shopify refuses to cancel an order with outstanding fulfillments.
            #    A fulfillment of non-shipping lines only (the Versandversicherung
            #    an app marks fulfilled at checkout) is cancelled first, so the
            #    whole order, insurance included, is refunded.
            fulfillment_note = self._luumos_shopify_cancel_non_shipping_fulfillments(
                client, order_gid, order_name)
            # 3. orderCancel + brief job poll.
            job_id = self._luumos_shopify_run_order_cancel(client, order_gid, payload)
            self._luumos_shopify_poll_job(client, job_id)
            # 3. Re-read: the job must have stamped cancelledAt by now.
            state = self._luumos_shopify_read_order_state(client, order_gid)
            if not state.get('cancelledAt'):
                raise ShopifyTransientError(
                    'Shopify accepted the cancel job %s for order %s but the order is '
                    'not cancelled yet — retrying shortly.' % (job_id, order_name))
            job_note = 'cancel job %s' % job_id
            if fulfillment_note:
                job_note = '%s; %s' % (fulfillment_note, job_note)

        # 4. Stamp + settle the Odoo credit note(s) against Shopify's refund(s).
        refunds = self._luumos_shopify_money_refunds(state)
        pending = self._luumos_shopify_pending_refund_amounts(state)
        if (payload.get('refund', True) and not refunds and not pending
                and self._luumos_shopify_order_received_money(state)
                and self.attempt < REFUND_WAIT_ATTEMPTS):
            # The retry finds the order cancelled (step 1) and settles then.
            raise ShopifyTransientError(
                'Shopify cancelled order %s but its refund is not visible yet — '
                'retrying shortly.' % order_name)
        credit_notes = self._luumos_shopify_payload_credit_notes(payload)
        if not refunds and pending and payload.get('refund', True):
            settle_notes = ['the Shopify refund is still pending (%s) — the credit '
                            'note(s) stay open until Shopify completes it: %s' % (
                                ', '.join('%.2f %s' % (amount, currency or '')
                                          for amount, currency in pending),
                                ', '.join(credit_notes.mapped('display_name')))]
        else:
            settle_notes = self._luumos_shopify_settle_credit_notes(
                instance, credit_notes, refunds, state, payload, order_name)

        # Shopify has confirmed the cancellation (``cancelledAt`` above), so the
        # order is now cancelled on BOTH sides — record it on the order's
        # financial status.
        if order.exists():
            order._luumos_shopify_mark_cancelled_in_shopify()

        refunded = ((state.get('totalRefundedSet') or {}).get('shopMoney') or {})
        if refunds and not float(refunded.get('amount') or 0):
            # The order total lags behind its refunds right after the cancel.
            refunded = {'amount': '%.2f' % sum(r['amount'] for r in refunds),
                        'currencyCode': refunds[0].get('currency')}
        _logger.info(
            'shopify_connector_by_luumos: cancelled Shopify order %s (%s); refunded %s %s; %s',
            order_name, job_note, refunded.get('amount'), refunded.get('currencyCode'),
            '; '.join(settle_notes),
        )

        def _summary():
            parts = ['Cancelled Shopify order %s (%s)' % (order_name, job_note)]
            if payload.get('refund'):
                if refunded.get('amount') is not None:
                    parts.append('%s %s refunded to the customer on Shopify' % (
                        refunded.get('amount'), refunded.get('currencyCode') or ''))
            else:
                parts.append('no Shopify refund requested')
            if payload.get('restock'):
                parts.append('items restocked')
            parts.extend(settle_notes)
            return '; '.join(p for p in parts if p)

        return {'actual_cost': 10, 'summary': self._luumos_shopify_safe_summary(_summary)}

    # ------------------------------------------------------------------ #
    #  Shopify calls                                                     #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_read_order_state(self, client, order_gid):
        response = client.execute(ORDER_CANCEL_STATE, {'id': order_gid})
        state = ((response or {}).get('data') or {}).get('order')
        if not state:
            raise ShopifyAPIError('Shopify order %s not found (cannot cancel).' % order_gid)
        return state

    def _luumos_shopify_cancel_non_shipping_fulfillments(self, client, order_gid, order_name):
        """Cancel the fulfillments that hold only non-shipping lines.

        Returns a note for the summary, or None when there was nothing to cancel.
        A fulfillment with a line that ships (goods went out) is never touched:
        the line fails with a clear error instead, because cancelling the order
        would refund goods the customer has.
        """
        response = client.execute(ORDER_FULFILLMENTS, {'id': order_gid})
        order = ((response or {}).get('data') or {}).get('order') or {}
        to_cancel, shipped = [], []
        for fulfillment in order.get('fulfillments') or []:
            if (fulfillment.get('status') or '').upper() in INACTIVE_FULFILLMENT_STATUSES:
                continue
            nodes = (fulfillment.get('fulfillmentLineItems') or {}).get('nodes') or []
            line_items = [n.get('lineItem') or {} for n in nodes]
            if any(li.get('requiresShipping') for li in line_items):
                shipped.extend(li.get('name') or li.get('id') for li in line_items
                               if li.get('requiresShipping'))
            else:
                to_cancel.append((fulfillment.get('id'),
                                  [li.get('name') or li.get('id') for li in line_items]))
        if shipped:
            raise ShopifyAPIError(
                'Shopify order %s has shipped goods (%s), so it cannot be cancelled. '
                'Use Remove Items for the open lines or the return process.'
                % (order_name, ', '.join(shipped)))
        cancelled = []
        for fulfillment_id, names in to_cancel:
            result = client.execute(FULFILLMENT_CANCEL, {'id': fulfillment_id})
            data = ((result or {}).get('data') or {}).get('fulfillmentCancel') or {}
            user_errors = data.get('userErrors') or []
            if user_errors:
                raise ShopifyAPIError('fulfillmentCancel %s userErrors: %s'
                                      % (fulfillment_id, user_errors))
            cancelled.extend(names)
        if not cancelled:
            return None
        return 'cancelled the fulfillment of %s first (nothing shipped)' % ', '.join(cancelled)

    def _luumos_shopify_run_order_cancel(self, client, order_gid, payload):
        reason = (payload.get('reason') or 'OTHER').upper()
        variables = {
            'orderId': order_gid,
            'reason': reason,
            'restock': bool(payload.get('restock', True)),
            'notifyCustomer': bool(payload.get('notify_customer', False)),
            'staffNote': payload.get('staff_note') or None,
            'refundMethod': None,
        }
        if payload.get('refund', True):
            variables['refundMethod'] = {'originalPaymentMethodsRefund': True}
        result = client.execute(ORDER_CANCEL, variables)
        data = ((result or {}).get('data') or {}).get('orderCancel') or {}
        user_errors = data.get('orderCancelUserErrors') or []
        if user_errors:
            raise ShopifyAPIError('orderCancel userErrors: %s' % user_errors)
        job = data.get('job') or {}
        job_id = job.get('id')
        if not job_id:
            raise ShopifyAPIError('orderCancel returned no job id.')
        return job_id

    def _luumos_shopify_poll_job(self, client, job_id):
        """Wait briefly for the cancel job; returns True when it reported done."""
        for attempt in range(JOB_POLL_ATTEMPTS):
            response = client.execute(JOB_STATUS, {'id': job_id})
            job = ((response or {}).get('data') or {}).get('job') or {}
            if job.get('done'):
                return True
            if attempt < JOB_POLL_ATTEMPTS - 1:
                time.sleep(JOB_POLL_SLEEP_SECONDS)
        return False

    # ------------------------------------------------------------------ #
    #  Credit-note settlement                                            #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _luumos_shopify_money(money_set):
        """``(amount, currency)`` from a MoneyBag, presentment first."""
        money_set = money_set or {}
        for key in ('presentmentMoney', 'shopMoney'):
            money = money_set.get(key) or {}
            if money.get('amount') is not None:
                try:
                    return float(money['amount']), money.get('currencyCode')
                except (TypeError, ValueError):
                    continue
        return 0.0, None

    @staticmethod
    def _luumos_shopify_refund_txns(refund, status):
        """The REFUND transactions of ``refund`` in ``status``."""
        txns = refund.get('transactions') or {}
        nodes = txns.get('nodes') if isinstance(txns, dict) else txns
        return [t for t in nodes or []
                if (t.get('kind') or '').upper() == 'REFUND'
                and (t.get('status') or '').upper() == status]

    def _luumos_shopify_txn_total(self, txns):
        """``(amount, currency)`` summed over ``txns``, presentment first."""
        total, currency = 0.0, None
        for txn in txns:
            amount, txn_currency = self._luumos_shopify_money(txn.get('amountSet'))
            total += amount
            currency = currency or txn_currency
        return round(total, 2), currency

    def _luumos_shopify_money_refunds(self, state):
        """Shopify refunds that moved money, as ``[{gid, amount, currency, gateway}]``.

        Right after a cancel Shopify can return the refund with a
        ``totalRefundedSet`` of 0.00 although its REFUND transaction already
        succeeded. The SUCCESS transactions then give
        the amount. PENDING ones are not money moved and are not counted.
        """
        out = []
        for refund in state.get('refunds') or []:
            amount, currency = self._luumos_shopify_money(refund.get('totalRefundedSet'))
            success = self._luumos_shopify_refund_txns(refund, 'SUCCESS')
            if amount <= 0:
                amount, currency = self._luumos_shopify_txn_total(success)
            if amount <= 0:
                continue
            gateway = next((t['gateway'] for t in success if t.get('gateway')), None)
            if not gateway:
                txns = refund.get('transactions') or {}
                nodes = txns.get('nodes') if isinstance(txns, dict) else txns
                gateway = next((t['gateway'] for t in nodes or []
                                if (t.get('kind') or '').upper() == 'REFUND'
                                and t.get('gateway')), None)
            out.append({'gid': refund.get('id'), 'amount': amount,
                        'currency': currency, 'gateway': gateway})
        return out

    def _luumos_shopify_pending_refund_amounts(self, state):
        """``[(amount, currency)]`` of refunds that only have PENDING money."""
        out = []
        for refund in state.get('refunds') or []:
            if self._luumos_shopify_refund_txns(refund, 'SUCCESS'):
                continue
            amount, currency = self._luumos_shopify_txn_total(
                self._luumos_shopify_refund_txns(refund, 'PENDING'))
            if amount > 0:
                out.append((amount, currency))
        return out

    def _luumos_shopify_order_received_money(self, state):
        """True when the order took money (a SALE / CAPTURE that succeeded)."""
        return any(
            (t.get('kind') or '').upper() in MONEY_IN_KINDS
            and (t.get('status') or '').upper() == 'SUCCESS'
            and self._luumos_shopify_money(t.get('amountSet'))[0] > 0
            for t in state.get('transactions') or [])

    def _luumos_shopify_payload_credit_notes(self, payload):
        ids = [int(x) for x in (payload.get('credit_note_ids') or []) if x]
        if not ids:
            return self.env['account.move']
        return self.env['account.move'].sudo().browse(ids).exists().filtered(
            lambda m: m.move_type == 'out_refund')

    def _luumos_shopify_settle_credit_notes(self, instance, credit_notes, refunds, state,
                                   payload, order_name):
        """Stamp each credit note with its Shopify refund and register the payment.

        Pairing: a refund whose amount matches the credit note total (±0.05)
        first, then the remaining refunds in order. Returns human notes for the
        result summary.
        """
        notes = []
        if not credit_notes:
            notes.append('no Odoo credit note to settle')
            return notes
        if not refunds:
            if payload.get('refund', True):
                notes.append('Shopify booked no money refund — the credit note(s) stay '
                             'open: %s' % ', '.join(credit_notes.mapped('display_name')))
            else:
                notes.append('credit note(s) left open (no refund requested): %s'
                             % ', '.join(credit_notes.mapped('display_name')))
            return notes

        Mapper = self.env['luumos.shopify.external.id'].sudo()
        remaining = list(refunds)
        fallback_gateway = None
        primary = self.env['luumos.shopify.payment.match.mixin']._luumos_shopify_primary_money_in_txn(
            state.get('transactions') or [])
        if primary:
            fallback_gateway = primary.get('gateway')

        for credit_note in credit_notes:
            if not remaining:
                notes.append('credit note %s stays open: no Shopify refund left to '
                             'match' % credit_note.display_name)
                continue
            match = next((r for r in remaining
                          if abs(r['amount'] - credit_note.amount_total) <= AMOUNT_TOLERANCE),
                         remaining[0])
            remaining.remove(match)
            if match.get('gid'):
                Mapper._luumos_shopify_set(instance, credit_note, 'refund', match['gid'])
                credit_note._luumos_shopify_stamp_refund(instance, match['gid'])
            paid = self.env['luumos.shopify.payment.match.mixin']._luumos_shopify_register_refund_payment(
                instance, credit_note, match, fallback_gateway,
                _('Shopify refund %s (order %s cancelled)') % (match.get('gid'), order_name),
                job_line=self)
            note = 'credit note %s ↔ Shopify refund %s (%.2f %s)' % (
                credit_note.display_name, match.get('gid'), match['amount'],
                match.get('currency') or '')
            if paid:
                note += ', refund payment %.2f registered and reconciled' % paid
            elif credit_note.payment_state in SETTLED_PAYMENT_STATES:
                note += ', already settled'
            else:
                note += ', refund payment NOT registered (see log)'
            notes.append(note)
        return notes
