# -*- coding: utf-8 -*-
"""delivery.carrier extensions — connector fields use the luumos_shopify_* prefix."""
from odoo import fields, models


class DeliveryCarrier(models.Model):
    _inherit = 'delivery.carrier'

    luumos_shopify_carrier_name = fields.Char(
        string='Shopify Carrier Name',
        help='Name pushed to Shopify on fulfillment create. If empty, falls back to the Odoo carrier name.',
    )
    luumos_shopify_tracking_url_template = fields.Char(
        string='Tracking URL Template',
        help='Optional URL template with {tracking_number} placeholder. '
             'Used to construct the tracking URL on fulfillment create.',
    )
    luumos_shopify_map_to_carrier_id = fields.Many2one(
        'delivery.carrier',
        string='Map chosen shipping to carrier (Shopify)',
        help="When an imported Shopify order's chosen shipping line resolves to THIS "
             "delivery method, write the carrier set here onto the order and pin it, "
             "so automatic carrier routing does not overwrite the customer's explicit "
             "choice. Leave empty for every method that should be routed as usual — the field is a strict "
             "allowlist, so only mapped methods ever cause a carrier to be written. "
             "Point this at an operational carrier that carries the right Shopify Carrier "
             "Name / tracking, or at THIS same method when it is itself the operational "
             "carrier (map-to-self simply pins it).",
    )
