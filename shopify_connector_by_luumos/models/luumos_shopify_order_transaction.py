# -*- coding: utf-8 -*-
"""luumos.shopify.order.transaction — Shopify's own money movements on the order.

Shopify records every movement of money on an order as a transaction: the SALE
that took it, the REFUND that gave some back, the AUTHORIZATION that only
reserved it — each with its own status, which is where *pending* lives. The
connector already read them (``ORDER_HYDRATE`` → ``Order.transactions``) but
only to stamp one ``account.payment``, so Shopify's own account of the order did
not survive the import and "has that refund actually gone through?" could only
be answered in Shopify.

One row per Shopify transaction, keyed on its GID. Read-only by contract: this
model mirrors what Shopify says and Odoo never authors a transaction here, which
is why there is no outbound path and no manager create button.
"""
from odoo import fields, models

# Shopify's OrderTransactionKind / OrderTransactionStatus (Admin GraphQL
# 2026-04), lowercased. Shopify may add a value; `_luumos_shopify_enum` stores an
# unrecognised one as False rather than crashing the write, the same rule the
# order's risk level follows.
LUUMOS_SHOPIFY_TXN_KINDS = [
    ('sale', 'Sale'),
    ('capture', 'Capture'),
    ('authorization', 'Authorization'),
    ('emv_authorization', 'EMV Authorization'),
    ('refund', 'Refund'),
    ('suggested_refund', 'Suggested Refund'),
    ('void', 'Void'),
    ('change', 'Change'),
]
LUUMOS_SHOPIFY_TXN_STATUSES = [
    ('success', 'Success'),
    ('pending', 'Pending'),
    ('awaiting_response', 'Awaiting Response'),
    ('failure', 'Failure'),
    ('error', 'Error'),
    ('unknown', 'Unknown'),
]


class LuumosShopifyOrderTransaction(models.Model):
    _name = 'luumos.shopify.order.transaction'
    _inherit = ['luumos.shopify.order.mirror.mixin']
    _description = 'Shopify Order Transaction'
    # Newest first, the order the Shopify admin shows and the one that puts the
    # refund people are chasing at the top.
    _order = 'luumos_shopify_created_at desc, id desc'

    luumos_shopify_external_id = fields.Char(
        string='Shopify Payment',
        help='The Shopify transaction GID — the identity this row is keyed on.')
    luumos_shopify_payment_name = fields.Char(
        string='Payment Name',
        help="Shopify's own payment reference for the transaction "
             '(OrderTransaction.paymentId), the one its payouts quote.')
    luumos_shopify_gateway = fields.Char(string='Gateway')
    luumos_shopify_gateway_payment_id = fields.Char(
        string='Gateway Payment ID',
        help='The charge id at the gateway itself (a Stripe pi_/ch_ and the '
             'like), read from the transaction receipt.')
    kind = fields.Selection(LUUMOS_SHOPIFY_TXN_KINDS, string='Kind', index=True)
    status = fields.Selection(LUUMOS_SHOPIFY_TXN_STATUSES, string='Status', index=True)
    amount = fields.Monetary(string='Amount', currency_field='currency_id')
    currency_id = fields.Many2one('res.currency', string='Currency')
    # Not plain "Created on": that is `create_date`'s label, and two fields on
    # one model sharing a label is an ir.model warning on install. The list
    # column still reads "Created on".
    luumos_shopify_created_at = fields.Datetime(string='Created on Shopify')
    luumos_shopify_processed_at = fields.Datetime(string='Processed on Shopify')
    payment_id = fields.Many2one(
        'account.payment', string='Payment', ondelete='set null',
        help='The Odoo payment this Shopify transaction settled, when the '
             'import could match one.')

    _sql_constraints = [
        ('luumos_shopify_order_txn_uniq', 'unique(order_id, luumos_shopify_external_id)',
         'This Shopify transaction is already recorded on the order.'),
    ]
