# -*- coding: utf-8 -*-
"""Split one refund across the payments of a Shopify order.

Policy: every part of a refund goes back where it came
from, gift card and store credit included. Cash payments are refunded first,
largest first, then gift cards and store credit. A refund that one cash
payment covers on its own still goes to that one payment, exactly as before.

``returnProcess`` takes a list of ``orderTransactions``, so the whole refund
stays one Shopify refund (one refund id on the credit note) with one
transaction per payment it comes out of.

What each payment can still give back is read live from Shopify: the money-in
amount minus every refund already charged to it (``parentTransaction``).
Odoo's own payment rows do not know about refunds made in Shopify,
and Shopify's ``maximumRefundableV2`` is only filled on suggested refunds.

Pure functions only.
"""

MONEY_IN_KINDS = ('SALE', 'CAPTURE')
REFUND_KIND = 'REFUND'
#: A refund still settling has already claimed its share of the payment.
REFUND_CLAIM_STATUSES = ('SUCCESS', 'PENDING')
NON_CASH_GATEWAYS = ('gift_card', 'store_credit')
TOLERANCE = 0.005


def is_non_cash_gateway(gateway):
    """True for a gift card or store credit: refunded after every cash payment."""
    name = (gateway or '').lower()
    return any(key in name for key in NON_CASH_GATEWAYS)


def _amount_in(money_set, currency):
    """The amount of ``money_set`` in ``currency``, presentment first; None if absent."""
    for key in ('presentmentMoney', 'shopMoney'):
        money = (money_set or {}).get(key) or {}
        if money.get('currencyCode') == currency and money.get('amount') is not None:
            try:
                return float(money['amount'])
            except (TypeError, ValueError):
                return None
    return None


def refundable_transactions(transactions, currency):
    """``[{'gid', 'gateway', 'refundable'}]`` for every payment with money left.

    ``transactions`` is the order's ``transactions`` list as Shopify returns it
    (``id kind status gateway amountSet parentTransaction { id }``). Only
    successful SALE / CAPTURE transactions count; what each can still refund
    is its amount minus the REFUND transactions already charged to it.
    A transaction with no amount in ``currency`` is left out.
    """
    claimed = {}
    for txn in transactions or []:
        if (txn.get('kind') or '').upper() != REFUND_KIND:
            continue
        if (txn.get('status') or '').upper() not in REFUND_CLAIM_STATUSES:
            continue
        parent = (txn.get('parentTransaction') or {}).get('id')
        amount = _amount_in(txn.get('amountSet'), currency)
        if parent and amount:
            claimed[parent] = claimed.get(parent, 0.0) + amount
    out = []
    for txn in transactions or []:
        if (txn.get('kind') or '').upper() not in MONEY_IN_KINDS:
            continue
        if (txn.get('status') or '').upper() != 'SUCCESS':
            continue
        amount = _amount_in(txn.get('amountSet'), currency)
        if amount is None:
            continue
        left = round(amount - claimed.get(txn.get('id'), 0.0), 2)
        if left > TOLERANCE:
            out.append({'gid': txn.get('id'), 'gateway': txn.get('gateway') or '',
                        'refundable': left})
    return out


def allocate_refund(transactions, amount, currency):
    """``(parts, shortfall)`` for refunding ``amount`` ``currency``.

    ``parts`` is ``[{'gid', 'gateway', 'amount'}]``, cash first, largest
    first, then gift card and store credit, largest first. ``shortfall`` is
    what no payment can cover (0.0 when the refund is fully covered). The
    caller sends nothing unless the shortfall is zero.
    """
    candidates = refundable_transactions(transactions, currency)
    candidates.sort(key=lambda c: (is_non_cash_gateway(c['gateway']), -c['refundable']))
    left = round(float(amount or 0.0), 2)
    parts = []
    for cand in candidates:
        if left <= TOLERANCE:
            break
        take = round(min(cand['refundable'], left), 2)
        if take <= TOLERANCE:
            continue
        parts.append({'gid': cand['gid'], 'gateway': cand['gateway'], 'amount': take})
        left = round(left - take, 2)
    return parts, (left if left > TOLERANCE else 0.0)


def order_transactions_input(parts, currency):
    """``issueRefund.orderTransactions`` for ``parts``."""
    return [{
        'transactionAmount': {'amount': part['amount'], 'currencyCode': currency},
        'parentId': part['gid'],
    } for part in parts]


def describe_parts(parts, currency):
    """``"PayPal EUR 50.00 + gift_card EUR 81.05"`` for logs and notes."""
    return ' + '.join('%s %s %.2f' % (p['gateway'] or '?', currency, p['amount'])
                      for p in parts)
