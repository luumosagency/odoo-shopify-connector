# -*- coding: utf-8 -*-
"""Shopify order-removal queue — OUTBOUND Odoo → Shopify refund.

The PERMANENT home for the Shopify side of an order-item removal: when a customer
had item(s) removed from an order, the order-removal wizard books an Odoo
credit note AND enqueues one line here to post the matching Shopify ``Refund`` via
``refundCreate``.

DOUBLE-CREDIT-NOTE GUARD (interplay with the inbound refund adopter)
--------------------------------------------------------------------
Posting a refund on Shopify makes Shopify fire a ``refunds/create`` webhook back to
us, which the inbound ``luumos.shopify.refund.queue.line`` handler would otherwise turn into
a SECOND Odoo credit note. Two cooperating defences stop that:

* the inbound handler's ``_luumos_shopify_adopt_existing_credit_note`` adopts a free posted
  ``out_refund`` on the order whose total matches the refunded amount, and
* THIS outbound handler, right after ``refundCreate`` succeeds, stamps
  ``luumos.shopify.external.id._luumos_shopify_set(instance, credit_note, 'refund', refund_gid)`` when
  the payload carries ``credit_note_id`` — so the returning webhook resolves EXACTLY
  to this credit note via the inbound idempotency check (``_luumos_shopify_resolve`` on
  ('refund', gid)) and skips CN creation entirely, rather than relying on the
  amount-match heuristic alone.
"""
import hashlib
import json
import logging

from odoo import _, fields, models

from ...services.graphql_client import ShopifyAPIError
from ...services.graphql_ops.order_removal import ORDER_SUGGESTED_REFUND, REFUND_CREATE

_logger = logging.getLogger(__name__)


class LuumosShopifyOrderRemovalQueue(models.Model):
    _name = 'luumos.shopify.order.removal.queue'
    _inherit = 'luumos.shopify.queue.header.mixin'
    _description = 'Shopify Order Removal Queue'

    line_ids = fields.One2many(
        'luumos.shopify.order.removal.queue.line', 'luumos_shopify_queue_id', string='Lines')


class LuumosShopifyOrderRemovalQueueLine(models.Model):
    _name = 'luumos.shopify.order.removal.queue.line'
    _inherit = 'luumos.shopify.queue.line.mixin'
    _description = 'Shopify Order Removal Queue Line'

    _luumos_shopify_entity_type = 'order_removal'
    # A manual request goes out within seconds, not at the next tick.
    _luumos_shopify_drain_cron = 'shopify_connector_by_luumos.ir_cron_luumos_shopify_drain_order_removal'
    _luumos_shopify_header_model = 'luumos.shopify.order.removal.queue'
    _luumos_shopify_sync_param = 'shopify_connector_by_luumos.sync_order_removal'
    _luumos_shopify_purge_param = 'shopify_connector_by_luumos.shopify_order_removal_queue_dlt'

    luumos_shopify_queue_id = fields.Many2one(
        'luumos.shopify.order.removal.queue', required=True, ondelete='cascade', index=True,
    )
    # Every outcome (done / retry / dead-letter) lands on the sale order chatter.
    _luumos_shopify_chatter_linked_record = True

    # ------------------------------------------------------------------ #
    #  Outbound handler                                                  #
    # ------------------------------------------------------------------ #

    def _process_outbound(self):
        """Post a Shopify refund for the removed line items via ``refundCreate``.

        PAYLOAD CONTRACT (JSON in ``payload``)::

            {
              "credit_note_id": <account.move id, optional>,
              "amount": <float, optional — money to refund; defaults to the
                         credit note total, then to Shopify's suggestion>,
              "currency": <ISO code, optional>,
              "note": <str>,
              "refund_line_items": [
                {"line_item_gid": "<LineItem GID>",
                 "quantity": <int>, "restock": <bool>}
              ]
            }

        The line carries ``res_model='sale.order'``, ``res_id=<order id>`` and
        ``external_id=<order GID>``.

        MONEY LEG: ``refundLineItems`` alone only *removes* the items — Shopify
        books a 0.00 refund and the customer keeps paying the full order. The refund only moves money when the input
        also carries ``transactions`` with the original payment transaction as
        ``parentId``; ``_luumos_shopify_refund_money_leg`` asks ``suggestedRefund`` for
        that parent + gateway and pairs it with the Odoo amount.
        """
        self.ensure_one()
        instance = self.luumos_shopify_instance_id
        if not self.external_id:
            raise ValueError('Order-removal line missing order external_id (Order GID).')
        try:
            payload = json.loads(self.payload or '{}')
        except ValueError as exc:
            raise ValueError('Order-removal payload not parseable: %s' % exc)

        refund_line_items = payload.get('refund_line_items') or []
        if not refund_line_items:
            raise ValueError('Order-removal payload carries no refund_line_items.')

        order_gid = self._luumos_shopify_as_gid(self.external_id, 'Order')

        refund_line_items_input = []
        for item in refund_line_items:
            line_item_gid = item.get('line_item_gid')
            if not line_item_gid:
                raise ValueError('Order-removal refund line missing line_item_gid.')
            # Contract says a full LineItem GID; normalise a bare numeric anyway.
            line_item_gid = self._luumos_shopify_as_gid(line_item_gid, 'LineItem')
            refund_line_items_input.append({
                'lineItemId': line_item_gid,
                'quantity': int(item.get('quantity') or 1),
                'restockType': 'RETURN' if item.get('restock') else 'NO_RESTOCK',
            })

        refund_input = {
            'orderId': order_gid,
            'refundLineItems': refund_line_items_input,
            'note': payload.get('note') or 'Refund for removed product',
        }

        client = instance._luumos_shopify_get_client()
        money_leg, money_note = self._luumos_shopify_refund_money_leg(
            client, order_gid, refund_line_items_input, payload)
        if money_leg:
            # `currency` belongs to RefundInput, NOT to OrderTransactionInput —
            # Shopify rejects it there ("Field is not defined on
            # OrderTransactionInput", INVALID_VARIABLE, which dead-lettered every
            # money-refund removal). The money leg carries the currency up from
            # the payload / credit note / Shopify suggestion; lift it out of the
            # transaction and onto the refund before sending.
            refund_input['currency'] = money_leg.pop('currency')
            refund_input['transactions'] = [money_leg]

        result = client.execute(REFUND_CREATE, {
            'input': refund_input,
            'idempotencyKey': self._luumos_shopify_refund_idempotency_key(instance, order_gid, payload),
        })
        data = (result.get('data') or {}).get('refundCreate') or {}
        user_errors = data.get('userErrors') or []
        if user_errors:
            raise ShopifyAPIError('refundCreate userErrors: %s' % user_errors)

        refund = data.get('refund') or {}
        refund_gid = refund.get('id')
        if not refund_gid:
            raise ShopifyAPIError('refundCreate returned no refund id.')

        # --- Double-CN guard: stamp the Odoo credit note so the returning
        #     refunds/create webhook resolves to THIS CN (not a duplicate). ---
        credit_note = self._luumos_shopify_stamp_credit_note(instance, payload, refund_gid)

        order = self.env['sale.order'].sudo().browse(self.res_id)
        order_name = order.name if order.exists() else order_gid

        # Shopify has just sent the money back, so the credit note is settled in
        # fact — register and reconcile the refund payment, exactly as the order
        # cancel flow does. Without this the note stayed open at its full amount
        # and parked a phantom receivable on the books. Items-only
        # removals (no money leg) correctly leave the note open: nothing was paid.
        paid = 0.0
        if credit_note and money_leg:
            paid = self.env['luumos.shopify.payment.match.mixin']._luumos_shopify_register_refund_payment(
                instance, credit_note,
                {'amount': float(money_leg['amount']),
                 'gateway': money_leg.get('gateway'),
                 'gid': refund_gid},
                None,
                _('Shopify refund %s (items removed from order %s)')
                % (refund_gid, order_name),
                job_line=self,
            )
        refunded = ((refund.get('totalRefundedSet') or {}).get('shopMoney') or {})
        _logger.info(
            'shopify_connector_by_luumos: posted Shopify refund %s for order %s (%s %s)%s',
            refund_gid, order_name, refunded.get('amount'), refunded.get('currencyCode'),
            ' (stamped credit note %s)' % credit_note.display_name if credit_note else '',
        )

        def _summary():
            parts = ['Posted Shopify refund %s for order %s' % (refund_gid, order_name)]
            if refunded.get('amount') is not None:
                parts.append('%s %s refunded to the customer' % (
                    refunded.get('amount'), refunded.get('currencyCode') or ''))
            if money_note:
                parts.append(money_note)
            if credit_note:
                note = 'credit note %s' % credit_note.display_name
                if paid:
                    note += ' (refund payment %.2f registered and reconciled)' % paid
                elif money_leg:
                    note += ' (refund payment NOT registered — see log)'
                parts.append(note)
            return '; '.join(p for p in parts if p)

        return {'actual_cost': 10, 'summary': self._luumos_shopify_safe_summary(_summary)}

    # ------------------------------------------------------------------ #
    #  Money leg                                                         #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_refund_money_leg(self, client, order_gid, refund_line_items_input, payload):
        """Build the ``OrderTransactionInput`` that makes the refund move money.

        Returns ``(leg, note)``: ``leg`` is the transaction dict for
        ``RefundInput.transactions`` (or None when nothing is to be refunded)
        and ``note`` a short human explanation for the result summary.

        Amount precedence: the payload's ``amount`` (the wizard sends the credit
        note total — Odoo is the master of what the customer gets back) → the
        credit note's ``amount_total`` → Shopify's own ``suggestedRefund``
        amount. A zero amount means "remove the items only" (nothing invoiced),
        so no money leg is sent and the note says so.

        Parent transaction: the first ``suggestedTransactions`` entry Shopify
        proposes (gateway + parentTransaction of the original SALE/CAPTURE);
        when Shopify suggests none, the order's first successful money-in
        transaction. An order with NO captured payment at all (unpaid /
        invoice-paid order) gets an items-only refund — the Odoo credit note
        owns the refund there — and the note says so explicitly.
        """
        amount, currency = self._luumos_shopify_refund_amount_from_payload(payload)
        if amount is not None and amount <= 0:
            return None, 'nothing invoiced for these items, so no money was refunded'

        response = client.execute(ORDER_SUGGESTED_REFUND, {
            'id': order_gid,
            'refundLineItems': refund_line_items_input,
        })
        order_data = ((response or {}).get('data') or {}).get('order') or {}
        suggested = order_data.get('suggestedRefund') or {}
        suggestions = suggested.get('suggestedTransactions') or []

        parent_gid = gateway = None
        suggested_money = {}
        if suggestions:
            first = suggestions[0]
            parent_gid = (first.get('parentTransaction') or {}).get('id')
            gateway = first.get('gateway')
            suggested_money = ((first.get('amountSet') or {}).get('presentmentMoney')
                               or (first.get('amountSet') or {}).get('shopMoney') or {})
        if not parent_gid:
            primary = self.env['luumos.shopify.payment.match.mixin']._luumos_shopify_primary_money_in_txn(
                order_data.get('transactions') or [])
            if primary:
                parent_gid = primary.get('id')
                gateway = gateway or primary.get('gateway')
                suggested_money = suggested_money or (
                    (primary.get('amountSet') or {}).get('presentmentMoney')
                    or (primary.get('amountSet') or {}).get('shopMoney') or {})
        if not parent_gid:
            return None, ('the Shopify order has no captured payment, so no money was '
                          'refunded on Shopify — the Odoo credit note owns the refund')

        if amount is None:
            total = ((suggested.get('amountSet') or {}).get('presentmentMoney')
                     or (suggested.get('amountSet') or {}).get('shopMoney') or {})
            try:
                amount = float(total.get('amount'))
            except (TypeError, ValueError):
                amount = None
            currency = currency or total.get('currencyCode')
            if amount is None or amount <= 0:
                return None, 'Shopify suggested no refundable amount, so no money was refunded'
        currency = currency or suggested_money.get('currencyCode')
        if not currency:
            raise ShopifyAPIError(
                'Cannot post a money refund for %s: no currency on the payload, the '
                'credit note or the Shopify transaction.' % order_gid)

        if not gateway:
            # `gateway` is String! on OrderTransactionInput — omitting it fails
            # the whole mutation the same way a stray `currency` did,
            # and a GraphQL variable error is a much worse way to learn this
            # than a sentence naming the order.
            raise ShopifyAPIError(
                'Cannot post a money refund for %s: Shopify named no payment '
                'gateway on the suggested refund or on the captured '
                'transaction.' % order_gid)

        leg = {
            'orderId': order_gid,
            'parentId': parent_gid,
            'amount': '%.2f' % amount,
            'currency': currency,
            'kind': 'REFUND',
            'gateway': gateway,
        }
        return leg, None

    def _luumos_shopify_refund_amount_from_payload(self, payload):
        """``(amount, currency)`` from the payload, else the credit note, else
        ``(None, None)`` so the caller falls back to Shopify's suggestion."""
        currency = payload.get('currency') or None
        if payload.get('amount') is not None:
            try:
                return float(payload['amount']), currency
            except (TypeError, ValueError):
                pass
        credit_note_id = payload.get('credit_note_id')
        if credit_note_id:
            credit_note = self.env['account.move'].sudo().browse(int(credit_note_id))
            if credit_note.exists():
                return credit_note.amount_total, currency or credit_note.currency_id.name
        return None, currency

    def _luumos_shopify_refund_idempotency_key(self, instance, order_gid, payload):
        """STABLE key for refundCreate's ``@idempotent`` directive.

        Derived deterministically from the work unit — instance + order GID +
        the payload's credit-note id + THIS queue line's id — so a retry of the
        same line (network failure / requeue) reuses the key and Shopify
        deduplicates it (never a double refund); a genuinely different removal
        gets a fresh key. No random/time component, so it is reproducible.
        """
        self.ensure_one()
        components = '|'.join(str(x or '') for x in [
            instance.id, order_gid, payload.get('credit_note_id'), self.id,
        ])
        return hashlib.sha256(components.encode('utf-8')).hexdigest()

    def _luumos_shopify_stamp_credit_note(self, instance, payload, refund_gid):
        """Map the payload's credit note to ``refund_gid`` in ``luumos.shopify.external.id``.

        Returns the stamped ``account.move`` (or an empty recordset when the
        payload carries no ``credit_note_id`` / the note no longer exists). This is
        the connector-side half of the double-CN guard: the returning
        ``refunds/create`` webhook's inbound handler resolves ('refund', gid) →
        THIS credit note and skips building a second one.
        """
        credit_note_id = payload.get('credit_note_id')
        if not credit_note_id:
            return self.env['account.move']
        credit_note = self.env['account.move'].sudo().browse(int(credit_note_id))
        if not credit_note.exists():
            return self.env['account.move']
        self.env['luumos.shopify.external.id'].sudo()._luumos_shopify_set(
            instance, credit_note, 'refund', refund_gid)
        credit_note._luumos_shopify_stamp_refund(instance, refund_gid)
        return credit_note
