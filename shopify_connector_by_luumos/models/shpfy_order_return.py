# -*- coding: utf-8 -*-
"""shpfy.order.return — Shopify's own account of what came back.

A Shopify return has a life of its own: REQUESTED by the customer, OPEN once
approved, CLOSED when it is finished, or DECLINED / CANCELED. Odoo mirrors the
return as an incoming picking and then stops listening — the return queue short-
circuits on an already-mapped return, so every later ``returns/update`` was
dropped and a return that moved from REQUESTED to CLOSED looked unchanged in
Odoo.

One row per Shopify return, keyed on its GID, refreshed by the import and by
every returns webhook. Read-only by contract: Odoo pushes returns through the
return-sync queue, and this model only records what Shopify reports back.
"""
from odoo import api, fields, models

# Shopify's ReturnStatus (Admin GraphQL 2026-04), lowercased. Note CANCELED with
# one L — Shopify spells it that way here and CANCELLED on a fulfillment.
SHPFY_RETURN_STATUSES = [
    ('requested', 'Requested'),
    ('open', 'Open'),
    ('closed', 'Closed'),
    ('declined', 'Declined'),
    ('canceled', 'Canceled'),
]


class ShpfyOrderReturn(models.Model):
    _name = 'shpfy.order.return'
    _inherit = ['shpfy.order.mirror.mixin']
    _description = 'Shopify Order Return'
    _order = 'id desc'

    shpfy_external_id = fields.Char(
        string='Shopify Return',
        help='The Shopify return GID — the identity this row is keyed on.')
    shpfy_name = fields.Char(
        string='Reference',
        help="Shopify's own name for the return (#1001-R1 and the like).")
    status = fields.Selection(
        SHPFY_RETURN_STATUSES, string='Status', index=True,
        help='Where Shopify has the return: requested by the customer, open, '
             'closed, declined or cancelled.')
    shpfy_total_quantity = fields.Integer(
        string='Items',
        help='How many units Shopify expects back under this return.')
    picking_id = fields.Many2one(
        'stock.picking', string='Return', ondelete='set null',
        help='The Odoo incoming transfer built for this Shopify return.')

    _sql_constraints = [
        ('shpfy_order_return_uniq', 'unique(order_id, shpfy_external_id)',
         'This Shopify return is already recorded on the order.'),
    ]

    # ------------------------------------------------------------------ #
    #  The one mapper — import and webhook both come through here         #
    # ------------------------------------------------------------------ #

    @api.model
    def _shpfy_nodes(self, body):
        """Normalise ``Order.returns`` from the order hydrate.

        ``Order.returns`` IS a connection, so the hydrate yields
        ``{nodes: [...]}``; a plain list is tolerated defensively. Returns
        ``None`` when the key is absent, which is a thin body rather than
        Shopify saying the order has no returns.
        """
        if 'returns' not in body:
            return None
        nodes = body.get('returns')
        if isinstance(nodes, dict):
            return nodes.get('nodes') or []
        return nodes if isinstance(nodes, list) else []

    @api.model
    def _shpfy_upsert(self, instance, order, node, picking=None):
        """Upsert one row from a Shopify return, hydrate- or webhook-shaped.

        Keyed on the return GID, which is the whole point: the status is what
        moves. A return the customer REQUESTED and the merchant later CLOSED is
        one row that changes, never two.

        ``picking_id`` is only ever filled, never cleared — the return queue
        short-circuits once a return is mapped, and the webhook that follows
        must not undo the link it made.

        Returns the row, or an empty recordset for a node with no GID.
        """
        gid = node.get('id') or node.get('admin_graphql_api_id')
        if not gid:
            return self.browse()
        statuses = dict(self._fields['status'].selection)
        vals = {
            'shpfy_instance_id': instance.id,
            'shpfy_name': node.get('name') or False,
            'status': self._shpfy_enum(node.get('status'), statuses),
        }
        quantity = node.get('totalQuantity')
        if quantity is None:
            quantity = node.get('total_quantity')
        if quantity is not None:
            try:
                vals['shpfy_total_quantity'] = int(quantity)
            except (TypeError, ValueError):
                pass
        if picking:
            vals['picking_id'] = picking.id
        row = self.sudo().search(
            [('order_id', '=', order.id), ('shpfy_external_id', '=', gid)], limit=1)
        if row:
            row.write(vals)
            return row
        return self.sudo().create(
            dict(vals, order_id=order.id, shpfy_external_id=gid))
