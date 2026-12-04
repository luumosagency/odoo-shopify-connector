# -*- coding: utf-8 -*-
"""shpfy.order.reason — why an item was removed from / replaced on a Shopify
order, or why the whole order was cancelled.

Owned by the connector so the Remove Items / Replace Items / Cancel in Shopify
wizards need neither the AfterShip return-reason table nor the Studio
``x_delivery_tags`` model. ``code`` is the short tag written on the replacement
delivery's Studio delivery tags when that field exists (keeps the warehouse's
existing tag-based flow).

Cancel in Shopify (18.0.2.44.0) reuses this table: a reason is offered by the
cancel wizard when ``for_cancel`` is set (existing removal reasons such as
"Customer cancelled" / "Out of stock" opt in) or when ``applies_to`` is
``cancel`` (cancel-only reasons such as "Fraudulent order"). Each such reason
maps to Shopify's ``OrderCancelReason`` enum via ``shpfy_cancel_reason``.
"""
from odoo import api, fields, models

from ..services.graphql_ops.order_cancel import SHPFY_CANCEL_REASONS


class ShpfyOrderReason(models.Model):
    _name = 'shpfy.order.reason'
    _description = 'Shopify Order Removal / Replacement / Cancel Reason'
    _order = 'sequence, name'

    name = fields.Char(required=True, translate=True)
    code = fields.Char(
        required=True,
        help='Short machine tag (e.g. humanerror). Written as a delivery tag on a '
             'replacement delivery when the Studio delivery-tags field exists.')
    applies_to = fields.Selection([
        ('replacement', 'Replacement'),
        ('removal', 'Removal'),
        ('both', 'Removal + Replacement'),
        ('cancel', 'Cancel only'),
    ], required=True, default='both')
    for_cancel = fields.Boolean(
        string='Cancel in Shopify',
        compute='_compute_for_cancel', store=True, readonly=False,
        help='Offer this reason in the "Cancel in Shopify" wizard as well.')
    shpfy_cancel_reason = fields.Selection(
        SHPFY_CANCEL_REASONS, string='Shopify Cancel Reason', default='OTHER',
        help='The reason sent to Shopify (OrderCancelReason) when this reason is '
             'used to cancel an order in Shopify.')
    sequence = fields.Integer(default=10)
    active = fields.Boolean(default=True)

    _sql_constraints = [
        ('shpfy_order_reason_code_uniq', 'unique(code)',
         'A reason with this code already exists.'),
    ]

    @api.depends('applies_to')
    def _compute_for_cancel(self):
        # A cancel-only reason is always offered by the cancel wizard; any other
        # reason keeps whatever the operator ticked.
        for reason in self:
            reason.for_cancel = True if reason.applies_to == 'cancel' else bool(reason.for_cancel)
