# -*- coding: utf-8 -*-
"""Shopify transaction ↔ ``account.payment`` matcher.

The inbound order path (``luumos.shopify.order.queue.line._luumos_shopify_apply_payment_details``)
stamps payments by these rules, kept here in one place:

* ``_luumos_shopify_stamp_order_payments`` — the core: walk the order's payments and
  stamp each unstamped one with ITS OWN successful transaction (amount match in
  the payment currency), never re-using a transaction another payment
  already claimed. Both directions are covered: inbound payments match money-IN
  (SALE/CAPTURE) transactions, outbound refund payments — the ones settling a
  credit note — match money-OUT (REFUND) ones. Returns a stats dict and does NOT swallow
  exceptions — each caller decides (the live path logs + swallows so audit
  metadata never dead-letters an import; the backfill isolates per order).
* the transaction helpers (``_luumos_shopify_transaction_nodes``,
  ``_luumos_shopify_success_money_in_txns``, ``_luumos_shopify_txn_amount``,
  ``_luumos_shopify_receipt_charge_id``, ``_luumos_shopify_initial_txn_id``, …).

``strict`` (backfill): when no amount matches, the live path stamps the next
unclaimed transaction so a payment is never left without audit detail. A
migration must not guess — in strict mode the fallback is only taken when it is
unambiguous (exactly one unstamped payment and exactly one unclaimed money-in
transaction); otherwise the payment is left blank and reported as unmatched.
"""
import json
import logging

from odoo import _, models
from odoo.tools import float_compare

_logger = logging.getLogger(__name__)


SETTLED_PAYMENT_STATES = ('paid', 'in_payment', 'reversed')


class LuumosShopifyPaymentMatchMixin(models.AbstractModel):
    _name = 'luumos.shopify.payment.match.mixin'
    _description = 'Shopify transaction ↔ payment matcher'

    # ------------------------------------------------------------------ #
    #  Core                                                               #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_stamp_order_payments(self, instance, order, body, strict=False, dry_run=False):
        """Stamp the Shopify transaction detail onto ``order``'s payments.

        Multi-payment orders (a deposit paid first, then a new line added in Odoo
        and the balance paid later in Shopify): each
        unstamped payment is matched to its OWN successful transaction by amount,
        skipping transactions a previously-stamped payment already claimed, so the
        balance payment no longer inherits the deposit transaction's id.

        Inbound payments draw from the money-IN pool and outbound (credit-note
        refund) payments from the money-OUT one, so a credit note's refund
        payment carries the same Shopify detail as the invoice's payment.

        Returns a stats dict, summed over both directions::

            {'payments': <inbound + outbound payments on the order>,
             'stamped': n, 'already_linked': n, 'fallback': n, 'unmatched': n,
             'no_payments': bool, 'no_txns': bool}

        ``fallback`` counts payments stamped WITHOUT an amount match (live: next
        unclaimed transaction; strict: only the unambiguous 1 ↔ 1 case).
        ``unmatched`` counts payments left blank (strict mode only). Raises on
        write failure — callers isolate.
        """
        stats = {
            'payments': 0, 'stamped': 0, 'already_linked': 0, 'fallback': 0,
            'unmatched': 0, 'no_payments': False, 'no_txns': False,
        }
        txns = self._luumos_shopify_transaction_nodes(body)
        # A cancelled / rejected payment settled nothing: it never takes a
        # transaction id.
        payments = order.invoice_ids.matched_payment_ids.filtered(
            lambda p: p.payment_type in ('inbound', 'outbound')
            and p.state not in ('canceled', 'rejected')
        )
        stats['payments'] = len(payments)
        if not payments:
            stats['no_payments'] = True
            return stats
        # A refund payment can only ever be settled by a REFUND transaction, and
        # a customer payment by a SALE/CAPTURE one, so each direction is matched
        # against its own pool — the kinds are disjoint, which is what keeps a
        # refund from ever claiming the original sale's transaction.
        for direction, pool in (
            ('inbound', self._luumos_shopify_success_money_in_txns(txns)),
            ('outbound', self._luumos_shopify_success_money_out_txns(txns)),
        ):
            side = payments.filtered(lambda p, d=direction: p.payment_type == d)
            if not side:
                continue
            if not pool:
                stats['no_txns'] = True
                continue
            self._luumos_shopify_stamp_payment_side(
                instance, order, body, side, pool, txns, stats,
                strict=strict, dry_run=dry_run)
        return stats

    def _luumos_shopify_stamp_payment_side(self, instance, order, body, payments, pool,
                                  txns, stats, strict=False, dry_run=False):
        """Stamp one direction's payments from its own transaction pool.

        Accumulates into the caller's ``stats``. Split out of
        ``_luumos_shopify_stamp_order_payments`` so inbound and outbound run the identical
        claim-and-match rules rather than a copy of them.
        """
        # Transaction ids already carried by previously-stamped payments — never
        # assign one to a second payment (a re-import must not re-use the deposit
        # transaction for the balance payment).
        stamped_already = payments.filtered('luumos_shopify_payment_id')
        claimed = set(stamped_already.mapped('luumos_shopify_payment_id'))
        # ...nor one any OTHER payment already holds, shop-wide (a cancelled
        # duplicate, or a payment of the other direction): a
        # transaction id belongs to exactly one payment.
        pool_ids = [t.get('id') for t in pool if t.get('id')]
        if pool_ids:
            held = self.env['account.payment'].sudo().with_context(active_test=False).search_read(
                [('luumos_shopify_payment_id', 'in', pool_ids), ('id', 'not in', payments.ids)],
                ['luumos_shopify_payment_id'])
            claimed |= {r['luumos_shopify_payment_id'] for r in held}
        stats['already_linked'] += len(stamped_already)
        # Only stamp payments not already carrying our identity (idempotent,
        # and never overwrites a payment already tied to another transaction).
        targets = payments - stamped_already
        if not targets:
            return
        available = [t for t in pool if t.get('id') not in claimed]
        for payment in targets:
            txn = self._luumos_shopify_match_txn_to_payment(payment, available)
            matched = txn is not None
            if txn is None:
                if not strict:
                    # No amount match — stamp the next unclaimed transaction (else
                    # the first in the pool) so audit metadata is never left blank.
                    txn = available[0] if available else pool[0]
                elif len(targets) == 1 and len(available) == 1:
                    txn = available[0]
                else:
                    stats['unmatched'] += 1
                    continue
            available = [t for t in available if t.get('id') != txn.get('id')]
            if not dry_run:
                payment.sudo().write(self._luumos_shopify_payment_stamp_vals(instance, order, body, txn, txns))
                payment.sudo()._luumos_shopify_stamp_sync()
            stats['stamped'] += 1
            if not matched:
                stats['fallback'] += 1

    def _luumos_shopify_payment_stamp_vals(self, instance, order, body, txn, txns):
        """The ``account.payment`` values one transaction stamps (single source
        for the live import + the backfill)."""
        return {
            'luumos_shopify_instance_id': instance.id,
            'luumos_shopify_order_id': order.id,
            'luumos_shopify_order_number': body.get('name'),
            'luumos_shopify_payment_id': txn.get('id'),
            'luumos_shopify_gateway': txn.get('gateway'),
            'luumos_shopify_authorization_key': txn.get('authorizationCode'),
            'luumos_shopify_gateway_payment_id': self._luumos_shopify_receipt_charge_id(txn),
            'luumos_shopify_initial_payment_id': self._luumos_shopify_initial_txn_id(txn, txns),
        }

    def _luumos_shopify_stamp_refund_payments(self, instance, credit_note, before_ids,
                                     order=None, order_name=None, txn=None):
        """Stamp the Shopify identity onto the refund payment(s) just registered.

        Refund payments are created by ``account.payment.register``, which knows
        nothing about Shopify, so a credit note's payments would carry blank
        ``luumos_shopify_*`` audit fields while the invoice's payments carry the full
        detail. Nothing would repair them afterwards either: the order sync only
        stamps payments it can still see during an order import, and it does
        not re-run for a note settled long after. Stamping at CREATION time makes the two sides symmetric.

        ``before_ids`` is the payment ids the note carried BEFORE the register
        wizard ran; whatever is new is what we just created. ``txn`` — the
        Shopify REFUND transaction this payment mirrors — fills the
        per-transaction detail; without one the payment still gets its instance
        and order, so it is attributable and a later matcher pass can complete
        it. Best-effort: failing to write audit metadata must never undo a
        payment that has already moved money.
        """
        credit_note.invalidate_recordset(['matched_payment_ids'])
        payments = credit_note.matched_payment_ids.filtered(
            lambda p: p.id not in before_ids)
        if not payments:
            return self.env['account.payment']
        vals = {}
        if instance:
            vals['luumos_shopify_instance_id'] = instance.id
        if order:
            vals['luumos_shopify_order_id'] = order.id
        order_number = order_name or (order.luumos_shopify_order_number if order else False)
        if order_number:
            vals['luumos_shopify_order_number'] = order_number
        if txn:
            # A key absent from the refund payload is LEFT OUT rather than
            # blanked, so a later pass with a richer payload can still fill it.
            parent = txn.get('parentTransaction') or {}
            for key, value in (
                    ('luumos_shopify_payment_id', txn.get('id')),
                    ('luumos_shopify_gateway', txn.get('gateway')),
                    ('luumos_shopify_authorization_key', txn.get('authorizationCode')),
                    ('luumos_shopify_gateway_payment_id', self._luumos_shopify_receipt_charge_id(txn)),
                    ('luumos_shopify_initial_payment_id',
                     parent.get('id') if isinstance(parent, dict) else False),
            ):
                if value:
                    vals[key] = value
        try:
            with self.env.cr.savepoint():
                if vals:
                    payments.sudo().write(vals)
                payments.sudo()._luumos_shopify_stamp_sync()
        except Exception:  # noqa: BLE001 — audit metadata never undoes a payment.
            _logger.exception(
                'shopify_connector_by_luumos: could not stamp refund payment(s) %s on credit '
                'note %s.', payments.ids, credit_note.name)
        return payments

    def _luumos_shopify_match_txn_to_payment(self, payment, available):
        """The available money-in transaction whose amount equals ``payment``'s.

        Matched in the payment's own (invoice) currency, so a deposit + balance
        order stamps each payment with the transaction that actually settled it
        rather than always the first. Returns None when nothing matches,
        letting the caller fall back to the next unclaimed transaction.
        """
        currency = payment.currency_id
        for txn in available:
            amount = self._luumos_shopify_txn_amount(txn, currency)
            if (amount is not None and currency
                    and float_compare(amount, payment.amount,
                                      precision_rounding=currency.rounding) == 0):
                return txn
        return None

    # ------------------------------------------------------------------ #
    #  Transaction helpers                                                #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_transaction_nodes(self, body):
        """Normalise ``Order.transactions`` across GraphQL (plain list) + webhook.

        ``Order.transactions(first: N)`` returns a plain LIST of OrderTransaction
        in the Admin GraphQL schema (not a connection), so ORDER_HYDRATE yields a
        list directly. Tolerate a ``{nodes: [...]}`` wrapper and the snake_case
        webhook key defensively.
        """
        txns = body.get('transactions')
        if isinstance(txns, dict):
            return txns.get('nodes') or []
        if isinstance(txns, list):
            return txns
        return body.get('transactions') or []

    @staticmethod
    def _luumos_shopify_success_money_in_txns(txns):
        """All successful money-in transactions, in order.

        ``kind`` in (SALE, CAPTURE) and ``status`` == SUCCESS (enums are UPPERCASE
        in GraphQL; tolerate case + the lowercase webhook shape). FAILURE (a
        declined attempt) and REFUND (money-out) transactions are excluded.
        """
        out = []
        for txn in (txns or []):
            kind = (txn.get('kind') or '').strip().upper()
            status = (txn.get('status') or '').strip().upper()
            if kind in ('SALE', 'CAPTURE') and status == 'SUCCESS':
                out.append(txn)
        return out

    @staticmethod
    def _luumos_shopify_success_money_out_txns(txns):
        """All successful money-OUT transactions, in order.

        ``kind`` == REFUND and ``status`` == SUCCESS. These settle the credit
        note's outbound payment, which the money-in pool deliberately excludes.
        ``ORDER_HYDRATE`` already returns them — ``transactions(first: 20)`` is
        unfiltered — so no query or scope change is needed to see them.
        """
        out = []
        for txn in (txns or []):
            kind = (txn.get('kind') or '').strip().upper()
            status = (txn.get('status') or '').strip().upper()
            if kind == 'REFUND' and status == 'SUCCESS':
                out.append(txn)
        return out

    @classmethod
    def _luumos_shopify_primary_money_in_txn(cls, txns):
        """The primary (first) successful money-in transaction, or None."""
        money_in = cls._luumos_shopify_success_money_in_txns(txns)
        return money_in[0] if money_in else None

    @staticmethod
    def _luumos_shopify_txn_amount(txn, currency):
        """This transaction's amount in ``currency``, or None.

        Mirror of ``sale.order._luumos_shopify_tender_amount``: prefers ``presentmentMoney``
        (the currency the customer was charged in, which the invoice is issued in)
        and falls back to ``shopMoney``; None when neither is in ``currency`` so a
        currency mismatch declines the match rather than stamping a wrong tender.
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

    @staticmethod
    def _luumos_shopify_receipt_charge_id(txn):
        """Gateway charge id — ``json.loads(receiptJson).get('id')`` best-effort.

        The receipt's own ``id`` (a Stripe ``pi_``/``ch_`` id and
        the like). ``receiptJson`` is a JSON-encoded string in GraphQL; the webhook
        shape carries an already-parsed ``receipt`` dict. Returns False on any
        parse failure so a malformed receipt never breaks stamping.
        """
        receipt = txn.get('receiptJson')
        if isinstance(receipt, str) and receipt:
            try:
                receipt = json.loads(receipt)
            except (TypeError, ValueError):
                return False
        if not isinstance(receipt, dict):
            receipt = txn.get('receipt') if isinstance(txn.get('receipt'), dict) else {}
        return receipt.get('id') or False

    @staticmethod
    def _luumos_shopify_initial_txn_id(primary, txns):
        """Initial/authorization transaction id.

        ``parentTransaction.id`` when the primary transaction has a parent (a
        CAPTURE points back at its AUTHORIZATION); else the first AUTHORIZATION
        transaction; else the first transaction's id; else the primary's own id.
        """
        parent = primary.get('parentTransaction') or {}
        if isinstance(parent, dict) and parent.get('id'):
            return parent.get('id')
        for txn in (txns or []):
            if (txn.get('kind') or '').strip().upper() == 'AUTHORIZATION' and txn.get('id'):
                return txn.get('id')
        first = (txns or [{}])[0]
        return first.get('id') or primary.get('id') or False

    # ------------------------------------------------------------------ #
    #  Refund payment registration                                        #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_gateway_journal(self, instance, gateway_code, tags=None):
        """``(journal, method_line)`` from the instance's gateway mapping, or (None, None).

        ``tags`` are the order's Shopify tags, which pick between rows sharing
        one gateway code.
        """
        if not gateway_code:
            return None, None
        mapping = self.env['luumos.shopify.payment.gateway']._luumos_shopify_match(
            instance, gateway_code, tags)
        if not mapping:
            return None, None
        return (mapping.journal_id or None), (mapping.payment_method_line_id or None)

    def _luumos_shopify_register_refund_payment(self, instance, credit_note, refund,
                                       fallback_gateway, communication, job_line=None,
                                       tags=None, payment_date=None, txn=None):
        """Register the refund payment on ``credit_note`` and reconcile it.

        Shared by every flow that makes Shopify send money back: cancelling an
        order and removing items from one both leave an open credit note the
        customer has ALREADY been refunded for, and leaving it unpaid parks a
        phantom receivable on the books.

        ``refund`` carries at least ``amount``, optionally ``gateway`` (the
        Shopify gateway the money went back through — picks the journal) and
        ``gid``. ``communication`` becomes the payment memo.

        Clamps to the LIVE residual and skips settled notes, so a retry never
        double-pays. Runs in a savepoint: an accounting failure is logged on the
        instance log and returns 0.0 — the money has already left Shopify and
        that must never be dead-lettered over a journal problem.

        Optional, for callers that read the refund back from Shopify (e.g.
        settling a credit note created before the connector was installed):
        ``tags`` — the order's Shopify tags, when the sale order does not
        carry ``luumos_shopify_tags``; ``payment_date`` — the date Shopify processed
        the refund; ``txn`` — the REFUND transaction, stamped in full so its
        id marks it as booked.
        """
        if credit_note.state != 'posted':
            return 0.0
        if credit_note.payment_state in SETTLED_PAYMENT_STATES:
            return 0.0
        credit_note.invalidate_recordset(['amount_residual', 'payment_state'])
        residual = credit_note.amount_residual
        if not residual or residual <= 0:
            return 0.0
        pay_amount = min(refund['amount'], residual)
        if pay_amount <= 0:
            return 0.0
        if tags is None:
            tags = ','.join(filter(None, credit_note.invoice_line_ids.sale_line_ids
                                   .order_id.mapped('luumos_shopify_tags')))
        journal, method_line = self._luumos_shopify_gateway_journal(
            instance, refund.get('gateway'), tags)
        if not journal:
            journal, method_line = self._luumos_shopify_gateway_journal(
                instance, fallback_gateway, tags)
        before_ids = set(credit_note.matched_payment_ids.ids)
        try:
            with self.env.cr.savepoint():
                wizard_vals = {'amount': pay_amount, 'communication': communication}
                if payment_date:
                    wizard_vals['payment_date'] = payment_date
                if journal:
                    wizard_vals['journal_id'] = journal.id
                    if method_line and method_line in journal.outbound_payment_method_line_ids:
                        wizard_vals['payment_method_line_id'] = method_line.id
                wizard = self.env['account.payment.register'].sudo().with_context(
                    active_model='account.move', active_ids=credit_note.ids,
                ).create(wizard_vals)
                wizard.action_create_payments()
            # The cancel/removal flows hold no Shopify transaction (the refund is
            # one WE asked for), so stamp what we do know: instance, order and the
            # gateway the money went back through.
            self._luumos_shopify_stamp_refund_payments(
                instance, credit_note, before_ids,
                order=credit_note.luumos_shopify_order_id,
                txn=txn or {'gateway': refund.get('gateway') or fallback_gateway},
            )
            return pay_amount
        except Exception as exc:  # noqa: BLE001 — deliberate: never dead-letter the cancel.
            _logger.exception(
                'shopify_connector_by_luumos: refund payment %.2f on credit note %s failed (%s).',
                pay_amount, credit_note.name, communication)
            try:
                with self.env.cr.savepoint():
                    self.env['luumos.shopify.log'].sudo()._luumos_shopify_log(
                        instance,
                        _('Shopify refunded the customer, but the refund payment of %.2f on '
                          'credit note %s failed: %s') % (pay_amount, credit_note.name, exc),
                        level='error', direction='outbound', message=str(exc),
                        job_line=job_line,
                    )
            except Exception:  # noqa: BLE001
                _logger.exception('shopify_connector_by_luumos: could not write luumos.shopify.log.')
            return 0.0
