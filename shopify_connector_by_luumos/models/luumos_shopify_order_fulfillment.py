# -*- coding: utf-8 -*-
"""luumos.shopify.order.fulfillment — Shopify's own account of what shipped.

A fulfillment is Shopify's shipment record: which items left, from where, with
which tracking, and whether Shopify considers it done, cancelled or failed. The
connector read all of that already — the order hydrate carries
``Order.fulfillments`` and the ``fulfillments/create|update`` webhooks carry it
again — but used it only to drive an Odoo picking to done. What survived on the
picking was ``luumos_shopify_last_status``, which is OUR sync result ('success',
'error', 'skipped'), not Shopify's. So "does Shopify have this as shipped, and
where is the parcel?" could only be answered in Shopify.

One row per Shopify fulfillment, keyed on its GID. Read-only by contract: Odoo
authors fulfillments through the fulfillment queue's OUTBOUND path, and this
model only ever records what comes back.

These are the SHIPMENTS block on the order, and it is empty until something
actually leaves. The Deliveries block above it is
:mod:`luumos_shopify_order_fulfillment_order` — the work Shopify created at checkout,
which is there from the first import.
"""
from odoo import api, fields, models

from ..services.shopify_datetime import luumos_shopify_parse_datetime

# Shopify's FulfillmentStatus (Admin GraphQL 2026-04), lowercased. OPEN and
# PENDING are deprecated in the schema but still arrive on older fulfillments
# and on the REST-shaped webhook body, so they are kept.
LUUMOS_SHOPIFY_FULFILLMENT_STATUSES = [
    ('success', 'Success'),
    ('cancelled', 'Cancelled'),
    ('error', 'Error'),
    ('failure', 'Failure'),
    ('open', 'Open'),
    ('pending', 'Pending'),
]
# FulfillmentDisplayStatus — the line the Shopify admin actually shows a human,
# which is the one worth reading: 'In transit' and 'Delivered' both sit under a
# status of SUCCESS.
LUUMOS_SHOPIFY_FULFILLMENT_DISPLAY_STATUSES = [
    ('submitted', 'Submitted'),
    ('confirmed', 'Confirmed'),
    ('label_purchased', 'Label purchased'),
    ('label_printed', 'Label printed'),
    ('label_voided', 'Label voided'),
    ('marked_as_fulfilled', 'Marked as fulfilled'),
    ('fulfilled', 'Fulfilled'),
    ('carrier_picked_up', 'Picked up by carrier'),
    ('in_transit', 'In transit'),
    ('out_for_delivery', 'Out for delivery'),
    ('attempted_delivery', 'Attempted delivery'),
    ('delayed', 'Delayed'),
    ('ready_for_pickup', 'Ready for pickup'),
    ('picked_up', 'Picked up'),
    ('delivered', 'Delivered'),
    ('not_delivered', 'Not delivered'),
    ('canceled', 'Canceled'),
    ('failure', 'Failure'),
]


class LuumosShopifyOrderFulfillment(models.Model):
    _name = 'luumos.shopify.order.fulfillment'
    _inherit = ['luumos.shopify.order.mirror.mixin']
    _description = 'Shopify Order Fulfillment'
    # Newest first, like the payments list and like the Shopify admin.
    _order = 'luumos_shopify_created_at desc, id desc'

    luumos_shopify_external_id = fields.Char(
        string='Shopify Fulfillment',
        help='The Shopify fulfillment GID — the identity this row is keyed on.')
    luumos_shopify_name = fields.Char(
        string='Reference',
        help="Shopify's own name for the shipment (#1001.1 and the like).")
    status = fields.Selection(
        LUUMOS_SHOPIFY_FULFILLMENT_STATUSES, string='Status', index=True,
        help='What Shopify says became of the fulfillment itself.')
    display_status = fields.Selection(
        LUUMOS_SHOPIFY_FULFILLMENT_DISPLAY_STATUSES, string='Delivery Status',
        help='Where the parcel is, as the Shopify admin words it.')
    luumos_shopify_location_name = fields.Char(
        string='Shipped From',
        help='The Shopify location the items left from.')
    tracking_company = fields.Char(string='Carrier')
    tracking_number = fields.Char(string='Tracking Number')
    tracking_url = fields.Char(string='Tracking Link')
    # Not plain "Created on" / "Delivered on": `create_date` already owns the
    # first label, and two fields sharing one is an ir.model warning on install.
    # The list columns carry the short labels.
    luumos_shopify_created_at = fields.Datetime(string='Created on Shopify')
    luumos_shopify_delivered_at = fields.Datetime(string='Delivered on Shopify')
    luumos_shopify_estimated_delivery_at = fields.Datetime(string='Estimated Delivery')
    picking_id = fields.Many2one(
        'stock.picking', string='Delivery', ondelete='set null',
        help='The Odoo delivery this Shopify fulfillment shipped, when one '
             'could be matched.')

    _sql_constraints = [
        ('luumos_shopify_order_fulfillment_uniq', 'unique(order_id, luumos_shopify_external_id)',
         'This Shopify fulfillment is already recorded on the order.'),
    ]

    # ------------------------------------------------------------------ #
    #  The one mapper — import and webhook both come through here         #
    # ------------------------------------------------------------------ #

    @api.model
    def _luumos_shopify_nodes(self, body):
        """Normalise ``Order.fulfillments`` across GraphQL and the webhook.

        ``Order.fulfillments(first: N)`` is a plain LIST in the Admin schema,
        not a connection, so the hydrate yields a list directly; a
        ``{nodes: [...]}`` wrapper is tolerated defensively. Returns ``None``
        when the key is absent at all, which is a thin body rather than Shopify
        saying the order has shipped nothing — the caller leaves the rows alone.
        """
        if 'fulfillments' not in body:
            return None
        nodes = body.get('fulfillments')
        if isinstance(nodes, dict):
            return nodes.get('nodes') or []
        return nodes if isinstance(nodes, list) else []

    @api.model
    def _luumos_shopify_upsert(self, instance, order, node, picking=None):
        """Upsert one row from a Shopify fulfillment, GraphQL- or webhook-shaped.

        Keyed on the fulfillment GID, so a ``fulfillments/update`` carrying
        IN_TRANSIT updates the row that was written FULFILLED rather than adding
        a second. ``picking_id`` is only ever filled, never cleared: the import
        may know the delivery before a webhook does, and a later body that
        happens not to resolve one must not erase a link already proved.

        Returns the row, or an empty recordset for a node with no GID.
        """
        gid = node.get('id') or node.get('admin_graphql_api_id')
        if not gid:
            return self.browse()
        statuses = dict(self._fields['status'].selection)
        display = dict(self._fields['display_status'].selection)
        tracking = self._luumos_shopify_tracking(node)
        vals = {
            'luumos_shopify_instance_id': instance.id,
            'luumos_shopify_name': node.get('name') or False,
            'status': self._luumos_shopify_enum(node.get('status'), statuses),
            'display_status': self._luumos_shopify_enum(
                node.get('displayStatus') or node.get('display_status'), display),
            'luumos_shopify_location_name': (node.get('location') or {}).get('name') or False,
            'tracking_company': tracking.get('company') or False,
            'tracking_number': tracking.get('number') or False,
            'tracking_url': tracking.get('url') or False,
            'luumos_shopify_created_at': luumos_shopify_parse_datetime(
                node.get('createdAt') or node.get('created_at')),
            'luumos_shopify_delivered_at': luumos_shopify_parse_datetime(
                node.get('deliveredAt') or node.get('delivered_at')),
            'luumos_shopify_estimated_delivery_at': luumos_shopify_parse_datetime(
                node.get('estimatedDeliveryAt') or node.get('estimated_delivery_at')),
        }
        if picking:
            vals['picking_id'] = picking.id
        row = self.sudo().search(
            [('order_id', '=', order.id), ('luumos_shopify_external_id', '=', gid)], limit=1)
        if row:
            row.write(vals)
            return row
        return self.sudo().create(
            dict(vals, order_id=order.id, luumos_shopify_external_id=gid))

    @staticmethod
    def _luumos_shopify_tracking(node):
        """``{company, number, url}`` from a GraphQL or webhook fulfillment.

        GraphQL ``trackingInfo`` is a LIST of FulfillmentTrackingInfo; the
        webhook carries scalar ``tracking_company`` / ``tracking_number`` /
        ``tracking_url`` plus their plural forms.
        """
        info = node.get('trackingInfo')
        if isinstance(info, list):
            info = info[0] if info else {}
        if isinstance(info, dict) and info:
            return {'company': info.get('company'), 'number': info.get('number'),
                    'url': info.get('url')}
        number = node.get('tracking_number')
        if not number:
            numbers = node.get('tracking_numbers') or []
            number = numbers[0] if numbers else None
        url = node.get('tracking_url')
        if not url:
            urls = node.get('tracking_urls') or []
            url = urls[0] if urls else None
        return {'company': node.get('tracking_company'), 'number': number, 'url': url}
