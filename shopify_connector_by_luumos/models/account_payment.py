# -*- coding: utf-8 -*-
"""account.payment extensions — Shopify payment detail fields.

Self-contained payment-detail columns on ``account.payment`` (Payment ID /
Gateway Payment ID / Authorization Key / Initial Payment ID / Order Number).
They are plain stored ``Char`` columns populated directly from the hydrated
Shopify ``Order.transactions`` when the order-import payment workflow registers a
customer payment (see ``luumos.shopify.order.queue.line._luumos_shopify_apply_payment_details``).

Field naming follows the module convention (``luumos_shopify_*``) so these never clash
with ``shopify_*`` columns another module may add to the model. All ``copy=False`` — a payment duplicate
must not inherit another order's Shopify identity.
"""
from odoo import fields, models


class AccountPayment(models.Model):
    _inherit = 'account.payment'

    luumos_shopify_instance_id = fields.Many2one(
        'luumos.shopify.instance', string='Shopify Instance (Connector)', index=True, copy=False,
    )
    luumos_shopify_order_id = fields.Many2one(
        'sale.order', string='Shopify Order', index=True, copy=False,
    )
    luumos_shopify_order_number = fields.Char(string='Shopify Order Number', copy=False)
    luumos_shopify_payment_id = fields.Char(
        string='Shopify Payment ID', copy=False,
        help='Shopify OrderTransaction GID of the primary money-in transaction '
             '(SALE/CAPTURE, SUCCESS) this payment settled.')
    luumos_shopify_gateway = fields.Char(
        string='Gateway', copy=False,
        help='Shopify payment gateway that processed the transaction '
             '(e.g. shopify_payments, paypal).')
    luumos_shopify_gateway_payment_id = fields.Char(
        string='Shopify Gateway Payment ID', copy=False,
        help="The gateway's own charge reference (e.g. a Stripe pi_/ch_ id), "
             'parsed from the transaction receipt.')
    luumos_shopify_authorization_key = fields.Char(
        string='Shopify Authorization Key', copy=False,
        help='Authorization code returned by the payment gateway for the transaction.')
    luumos_shopify_initial_payment_id = fields.Char(
        string='Shopify Initial Payment ID', copy=False,
        help='GID of the initial/authorization transaction this payment traces '
             'back to (parentTransaction when present, else the first transaction).')
    luumos_shopify_initial_sync_date = fields.Datetime(
        string='Initial Sync', readonly=True, copy=False,
        help='When this payment was first linked to its Shopify transaction '
             '(order import or fidelity backfill).')
    luumos_shopify_last_sync_date = fields.Datetime(
        string='Last Sync', readonly=True, copy=False,
        help='Most recent time the Shopify transaction details were written on this payment.')

    def _luumos_shopify_stamp_sync(self):
        """Record the initial (first time only) + last sync timestamps."""
        now = fields.Datetime.now()
        for rec in self:
            vals = {'luumos_shopify_last_sync_date': now}
            if not rec.luumos_shopify_initial_sync_date:
                vals['luumos_shopify_initial_sync_date'] = now
            rec.write(vals)
