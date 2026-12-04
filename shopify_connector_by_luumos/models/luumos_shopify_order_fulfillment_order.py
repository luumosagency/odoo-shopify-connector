# -*- coding: utf-8 -*-
"""luumos.shopify.order.fulfillment.order — the work Shopify intends to be done.

A ``Fulfillment`` is a shipment, and a shipment that has not happened does not
exist: an order nobody has picked yet has no fulfillment, no GID and nothing to
mirror. Which is the moment the official Shopify status is worth most.

Shopify's unit of *work* is the ``FulfillmentOrder``. It is created
automatically when the order is placed, one per location the goods are expected
to leave from, and it carries a GID from that first second plus the status the
merchant sees: OPEN, SCHEDULED, ON_HOLD, IN_PROGRESS, CLOSED, INCOMPLETE,
CANCELLED. The connector has always read it — it is what splits an order into
one picking per warehouse, and the picking stores its GID in
``luumos_shopify_fulfillment_order_id`` — it was simply never shown.

So this is the spine of the Deliveries list: one row per Shopify operation, from
checkout to close, next to the Odoo transfer doing the work. The shipments that
come out of it live in :mod:`luumos_shopify_order_fulfillment` and carry the tracking.
"""
from odoo import api, fields, models

from ..services.shopify_datetime import luumos_shopify_parse_datetime

# Shopify's FulfillmentOrderStatus (Admin GraphQL 2026-04), lowercased.
LUUMOS_SHOPIFY_FULFILLMENT_ORDER_STATUSES = [
    ('open', 'Open'),
    ('scheduled', 'Scheduled'),
    ('on_hold', 'On Hold'),
    ('in_progress', 'In Progress'),
    ('incomplete', 'Incomplete'),
    ('closed', 'Closed'),
    ('cancelled', 'Cancelled'),
]

# Shopify's FulfillmentOrderRequestStatus, lowercased. Only meaningful once the
# order is assigned to a fulfillment service — UNSUBMITTED for everything else.
LUUMOS_SHOPIFY_FULFILLMENT_REQUEST_STATUSES = [
    ('unsubmitted', 'Unsubmitted'),
    ('submitted', 'Submitted'),
    ('accepted', 'Accepted'),
    ('rejected', 'Rejected'),
    ('cancellation_requested', 'Cancellation Requested'),
    ('cancellation_accepted', 'Cancellation Accepted'),
    ('cancellation_rejected', 'Cancellation Rejected'),
    ('closed', 'Closed'),
]


class LuumosShopifyOrderFulfillmentOrder(models.Model):
    _name = 'luumos.shopify.order.fulfillment.order'
    _inherit = ['luumos.shopify.order.mirror.mixin']
    _description = 'Shopify Fulfillment Order'
    _order = 'luumos_shopify_created_at desc, id desc'

    luumos_shopify_external_id = fields.Char(
        string='Shopify Fulfillment Order',
        help='The Shopify fulfillment-order GID — the identity this row is '
             'keyed on, and the same one the Odoo transfer carries.')
    status = fields.Selection(
        LUUMOS_SHOPIFY_FULFILLMENT_ORDER_STATUSES, string='Status', index=True,
        help='What Shopify has this operation doing: open and ready, deferred '
             'to a date, on hold, under way, closed, incomplete or cancelled.')
    request_status = fields.Selection(
        LUUMOS_SHOPIFY_FULFILLMENT_REQUEST_STATUSES, string='Request',
        help='Where the fulfillment request stands with the service the order '
             'is assigned to. Unsubmitted for anything we ship ourselves.')
    luumos_shopify_location_name = fields.Char(
        string='Assigned To',
        help='The Shopify location this part of the order is expected to '
             'leave from.')
    luumos_shopify_delivery_method = fields.Char(
        string='Method',
        help='How Shopify expects it to travel: shipping, local delivery, '
             'pickup and the like.')
    luumos_shopify_created_at = fields.Datetime(string='Created on Shopify')
    luumos_shopify_fulfill_at = fields.Datetime(
        string='Fulfill From',
        help='Set when the operation is deferred — Shopify will not release it '
             'before this moment.')
    luumos_shopify_fulfill_by = fields.Datetime(
        string='Fulfill By',
        help='The deadline Shopify attaches to the operation, when it has one.')
    picking_id = fields.Many2one(
        'stock.picking', string='Transfer', ondelete='set null',
        help='The Odoo transfer built for this Shopify operation.')

    _sql_constraints = [
        ('luumos_shopify_order_fulfillment_order_uniq',
         'unique(order_id, luumos_shopify_external_id)',
         'This Shopify fulfillment order is already recorded on the order.'),
    ]

    # ------------------------------------------------------------------ #
    #  The one mapper — import and webhook both come through here         #
    # ------------------------------------------------------------------ #

    @api.model
    def _luumos_shopify_nodes(self, body):
        """Normalise ``Order.fulfillmentOrders`` from the order hydrate.

        It IS a connection, so the hydrate yields ``{nodes: [...]}``; a plain
        list is tolerated defensively. Returns ``None`` when the key is absent,
        which is a thin body rather than Shopify saying the order has none —
        and an order always has at least one.
        """
        if 'fulfillmentOrders' not in body:
            return None
        nodes = body.get('fulfillmentOrders')
        if isinstance(nodes, dict):
            return nodes.get('nodes') or []
        return nodes if isinstance(nodes, list) else []

    @api.model
    def _luumos_shopify_upsert(self, instance, order, node, picking=None):
        """Upsert one row from a Shopify fulfillment order.

        Keyed on the GID, which is the whole point: an operation that opens,
        goes on hold, then closes is one row that changes, never three.

        ``picking_id`` is only ever filled, never cleared — a later payload that
        cannot resolve the transfer must not undo the link an earlier one made.

        Returns the row, or an empty recordset for a node with no GID.
        """
        gid = node.get('id') or node.get('admin_graphql_api_id')
        if not gid:
            return self.browse()
        statuses = dict(self._fields['status'].selection)
        requests = dict(self._fields['request_status'].selection)
        vals = {
            'luumos_shopify_instance_id': instance.id,
            'status': self._luumos_shopify_enum(node.get('status'), statuses),
            'request_status': self._luumos_shopify_enum(
                node.get('requestStatus') or node.get('request_status'),
                requests),
            'luumos_shopify_location_name': self._luumos_shopify_location_name(node),
            'luumos_shopify_delivery_method': self._luumos_shopify_delivery_method(node),
            'luumos_shopify_created_at': self._luumos_shopify_moment(node, 'createdAt', 'created_at'),
            'luumos_shopify_fulfill_at': self._luumos_shopify_moment(node, 'fulfillAt', 'fulfill_at'),
            'luumos_shopify_fulfill_by': self._luumos_shopify_moment(node, 'fulfillBy', 'fulfill_by'),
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

    # ------------------------------------------------------------------ #
    #  Payload shapes                                                      #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _luumos_shopify_moment(node, *keys):
        """First of ``keys`` that parses as a moment, else False."""
        for key in keys:
            value = node.get(key)
            if value:
                moment = luumos_shopify_parse_datetime(value)
                if moment:
                    return moment
        return False

    @staticmethod
    def _luumos_shopify_location_name(node):
        """Where Shopify expects the goods to leave from.

        ``assignedLocation`` carries its own ``name`` — the address as it stood
        when the order was placed — and a ``location`` link to the live record.
        The live name is the one worth showing; the frozen one is the fallback
        for a location that has since been deleted.
        """
        assigned = node.get('assignedLocation') or node.get('assigned_location') or {}
        if not isinstance(assigned, dict):
            return False
        location = assigned.get('location') or {}
        if isinstance(location, dict) and location.get('name'):
            return location['name']
        return assigned.get('name') or False

    @staticmethod
    def _luumos_shopify_delivery_method(node):
        """``deliveryMethod.methodType`` as Shopify spells it, title-cased."""
        method = node.get('deliveryMethod') or node.get('delivery_method') or {}
        if not isinstance(method, dict):
            return False
        kind = method.get('methodType') or method.get('method_type')
        if not kind:
            return False
        return str(kind).replace('_', ' ').title()
