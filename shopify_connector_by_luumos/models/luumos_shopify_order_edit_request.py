# -*- coding: utf-8 -*-
"""Customer cancel requests from Shopify.

No cancellation happens in Shopify any more: everything starts in Odoo. A
customer who asks to cancel an order, or to remove items from it, in their
Shopify customer account creates a *requested order edit*. It changes nothing
on the order. This model stores it and a cron decides:

* every remaining item requested → the order is cancelled (Cancel in Shopify
  flow: warehouse first, credit note, ``orderCancel`` with refund; Shopify emails
  the customer);
* some items → those items are removed (Remove Items flow: the warehouse
  delivery cancelled and re-sent with what is left, credit note, Shopify refund);
* the warehouse is already picking, or the items have shipped → nothing changes, CC
  gets a To-Do to route the customer to the return process. The request stays
  open in Shopify;
* warehouse not reachable → retried by the next run; CC gets a To-Do after
  ``MAX_ATTEMPTS`` runs.

Once Odoo has done it, the request is marked resolved in Shopify.

Gated by **Process Cancel Requests** (off by default). It only runs while Sync
Order Cancels and Sync Order Removals are both on: otherwise Odoo would change
the order and Shopify would never hear of it.
"""
import logging
import threading

from markupsafe import Markup

from odoo import api, fields, models, _
from odoo.exceptions import UserError

from ..services.shopify_datetime import luumos_shopify_parse_datetime
from ..services.graphql_ops.requested_order_edit import (
    ORDERS_WITH_EDIT_REQUESTS,
    REQUESTED_ORDER_EDIT_MIN_VERSION,
    REQUESTED_ORDER_EDIT_RESOLVE,
)
from ..wizard.luumos_shopify_order_cancel_wizard import CANCEL_SYNC_PARAM
from ..wizard.luumos_shopify_order_removal_wizard import OPEN_MOVE_STATES, REMOVAL_SYNC_PARAM

_logger = logging.getLogger(__name__)

PROCESS_PARAM = 'shopify_connector_by_luumos.process_cancel_requests'
MAX_ATTEMPTS = 3
FETCH_PAGE_SIZE = 50
FETCH_MAX_PAGES = 10
PROCESS_BATCH = 50


def _param_on(env, key):
    return env['ir.config_parameter'].sudo().get_param(key) in ('1', 'True', 'true')


class LuumosShopifyOrderEditRequest(models.Model):
    _name = 'luumos.shopify.order.edit.request'
    _description = 'Shopify Customer Cancel Request'
    _order = 'requested_at desc, id desc'
    _rec_name = 'shopify_gid'

    luumos_shopify_instance_id = fields.Many2one(
        'luumos.shopify.instance', string='Instance', required=True, ondelete='cascade', index=True)
    shopify_gid = fields.Char(string='Shopify Request GID', required=True, index=True, readonly=True)
    shopify_order_gid = fields.Char(string='Shopify Order GID', required=True, index=True, readonly=True)
    shopify_order_name = fields.Char(string='Shopify Order', readonly=True)
    sale_order_id = fields.Many2one(
        'sale.order', string='Order', index=True, ondelete='set null', readonly=True)
    requested_at = fields.Datetime(string='Requested At', readonly=True)
    line_ids = fields.One2many(
        'luumos.shopify.order.edit.request.line', 'request_id', string='Requested Items', readonly=True)
    kind = fields.Selection(
        [('cancel', 'Cancel order'), ('remove', 'Remove items')],
        string='Outcome', readonly=True,
        help='Cancel order: the customer asked for every remaining item. '
             'Remove items: only some of them.')
    state = fields.Selection(
        [('pending', 'Pending'),
         ('resolving', 'Done in Odoo, resolve in Shopify'),
         ('done', 'Done'),
         ('too_late', 'Too late'),
         ('failed', 'Needs a hand')],
        default='pending', required=True, index=True, readonly=True)
    attempts = fields.Integer(readonly=True)
    last_error = fields.Text(string='Last Error', readonly=True)
    result = fields.Text(readonly=True)

    _sql_constraints = [
        ('luumos_shopify_order_edit_request_uniq', 'unique(luumos_shopify_instance_id, shopify_gid)',
         'This Shopify request is already stored.'),
    ]

    # ------------------------------------------------------------------ #
    #  Cron                                                              #
    # ------------------------------------------------------------------ #
    @api.model
    def _luumos_shopify_cron_process_requests(self):
        if not _param_on(self.env, PROCESS_PARAM):
            return
        if not (_param_on(self.env, CANCEL_SYNC_PARAM)
                and _param_on(self.env, REMOVAL_SYNC_PARAM)):
            _logger.warning(
                'shopify_connector_by_luumos: Process Cancel Requests is on, but Sync Order '
                'Cancels or Sync Order Removals is off; cancel requests not processed.')
            return
        for instance in self.env['luumos.shopify.instance'].search([('state', '=', 'active')]):
            try:
                self._luumos_shopify_fetch_requests(instance)
            except UserError as exc:
                _logger.warning('shopify_connector_by_luumos: cancel requests not fetched for %s: %s',
                                instance.name, exc)
        self._luumos_shopify_commit()
        requests = self.search([('state', 'in', ('pending', 'resolving'))],
                               order='requested_at, id', limit=PROCESS_BATCH)
        for request in requests:
            request._luumos_shopify_process()
            self._luumos_shopify_commit()

    def _luumos_shopify_commit(self):
        """Keep each request's outcome: the warehouse has already been told. Skipped
        under the test runner, whose cursor forbids commits."""
        if not getattr(threading.current_thread(), 'testing', False):
            self.env.cr.commit()

    # ------------------------------------------------------------------ #
    #  Intake                                                            #
    # ------------------------------------------------------------------ #
    @api.model
    def _luumos_shopify_fetch_requests(self, instance):
        """Store every open request Shopify has that Odoo does not know yet."""
        client = instance._luumos_shopify_get_client(api_version=REQUESTED_ORDER_EDIT_MIN_VERSION)
        created = self.browse()
        after = None
        for _page in range(FETCH_MAX_PAGES):
            response = client.execute(ORDERS_WITH_EDIT_REQUESTS,
                                      {'first': FETCH_PAGE_SIZE, 'after': after})
            orders = ((response or {}).get('data') or {}).get('orders') or {}
            for order_node in orders.get('nodes') or []:
                for node in (order_node.get('requestedOrderEdits') or {}).get('nodes') or []:
                    if node.get('status') == 'REQUESTED':
                        created |= self._luumos_shopify_store_request(instance, order_node, node)
            page_info = orders.get('pageInfo') or {}
            if not page_info.get('hasNextPage'):
                break
            after = page_info.get('endCursor')
        return created

    @api.model
    def _luumos_shopify_store_request(self, instance, order_node, node):
        if self.search_count([('luumos_shopify_instance_id', '=', instance.id),
                              ('shopify_gid', '=', node['id'])]):
            return self.browse()
        removals = ((node.get('lineItems') or {}).get('removals') or {}).get('nodes') or []
        order = self.env['sale.order'].search([
            ('luumos_shopify_instance_id', '=', instance.id),
            ('luumos_shopify_external_id', '=', order_node['id']),
        ], limit=1)
        return self.create({
            'luumos_shopify_instance_id': instance.id,
            'shopify_gid': node['id'],
            'shopify_order_gid': order_node['id'],
            'shopify_order_name': order_node.get('name'),
            'sale_order_id': order.id,
            'requested_at': luumos_shopify_parse_datetime(node.get('requestedAt')),
            'line_ids': [(0, 0, {
                'shopify_line_gid': (removal.get('lineItem') or {}).get('id'),
                'quantity': removal.get('quantity') or 0,
            }) for removal in removals],
        })

    # ------------------------------------------------------------------ #
    #  Processing                                                        #
    # ------------------------------------------------------------------ #
    def action_luumos_shopify_process(self):
        for request in self.filtered(lambda r: r.state in ('pending', 'resolving', 'failed')):
            if request.state == 'failed':
                request.state = 'pending'
            request._luumos_shopify_process()
        return True

    def action_luumos_shopify_mark_done(self):
        """CC handled the request by hand (in Odoo and in Shopify)."""
        self.write({'state': 'done', 'result': _('Marked done by %s.') % self.env.user.name})
        return True

    def _luumos_shopify_process(self):
        self.ensure_one()
        if self.state not in ('pending', 'resolving'):
            return False
        if self.state == 'resolving':
            return self._luumos_shopify_resolve_in_shopify()
        order = self.sale_order_id or self.env['sale.order'].search([
            ('luumos_shopify_instance_id', '=', self.luumos_shopify_instance_id.id),
            ('luumos_shopify_external_id', '=', self.shopify_order_gid),
        ], limit=1)
        if not order:
            return self._luumos_shopify_retry(_('The order is not in Odoo yet.'))
        self.sale_order_id = order
        if order.state == 'cancel':
            return self._luumos_shopify_applied(_('The order was already cancelled in Odoo.'))

        missing = self.line_ids.filtered(lambda l: not l._luumos_shopify_sale_line(order))
        if missing:
            return self._luumos_shopify_fail(_(
                'An item of the request is not on the Odoo order (Shopify line %s). '
                'Handle the request by hand.') % ', '.join(missing.mapped('shopify_line_gid')))
        qtys = {}
        for line in self.line_ids:
            sol = line._luumos_shopify_sale_line(order)
            qtys[sol] = qtys.get(sol, 0.0) + line.quantity
        shipped = [sol for sol, qty in qtys.items()
                   if qty > sol.product_uom_qty - sol.qty_delivered]
        if shipped:
            return self._luumos_shopify_too_late(order, _(
                'Part of the requested items is already shipped (%s).')
                % ', '.join(sol.product_id.display_name for sol in shipped))

        kind = 'cancel' if self._luumos_shopify_requests_everything(order, qtys) else 'remove'
        self.kind = kind
        if kind == 'cancel':
            pickings = order.picking_ids.filtered(lambda p: p.state not in ('done', 'cancel'))
        else:
            pickings = self.env['sale.order.line'].concat(*qtys).move_ids.filtered(
                lambda m: m.state in OPEN_MOVE_STATES
                and m.location_dest_id.usage == 'customer').picking_id
        at_3pl = order._luumos_shopify_3pl_pickings(pickings)
        blocked = at_3pl._luumos_shopify_3pl_cancel_blockers() if at_3pl else {}
        if any(result == 'too_late' for result in blocked.values()):
            return self._luumos_shopify_too_late(order, order._luumos_shopify_3pl_blocked_message(blocked))
        if blocked:
            return self._luumos_shopify_retry(order._luumos_shopify_3pl_blocked_message(blocked), order=order)

        try:
            with self.env.cr.savepoint():
                if kind == 'cancel':
                    applied = self._luumos_shopify_cancel_order(order)
                else:
                    applied = self._luumos_shopify_remove_items(order, qtys)
        except UserError as exc:
            return self._luumos_shopify_retry(str(exc), order=order)
        except Exception as exc:  # noqa: BLE001 — one request must not stop the run
            _logger.exception('shopify_connector_by_luumos: cancel request %s failed', self.shopify_gid)
            return self._luumos_shopify_retry(str(exc), order=order)
        if not applied:
            # The warehouse changed status between the check and the cancel: the wizard
            # kept the order open and already told CC.
            self.write({'state': 'too_late', 'result': _(
                'The warehouse started picking while Odoo cancelled; the order stays open.')})
            return False
        return self._luumos_shopify_applied(
            _('Order cancelled on the customer request.') if kind == 'cancel'
            else _('Items removed on the customer request.'))

    def _luumos_shopify_requests_everything(self, order, qtys):
        """True when the request covers every item still to ship and nothing
        has shipped: that is a cancellation, not a removal."""
        if order.picking_ids.filtered(lambda p: p.state == 'done'):
            return False
        for sol in order.order_line:
            if sol.display_type or sol.product_id.type == 'service':
                continue
            open_qty = sol.product_uom_qty - sol.qty_delivered
            if open_qty > 0 and qtys.get(sol, 0.0) < open_qty:
                return False
        return True

    def _luumos_shopify_cancel_order(self, order):
        wizard = self.env['luumos.shopify.order.cancel.wizard'].with_context(
            active_id=order.id, active_model='sale.order').create({
                'reason_id': self.env.ref('shopify_connector_by_luumos.reason_customer_cancelled').id,
                'refund': True,
                'restock': True,
                'notify_customer': True,
                'staff_note': _('Customer cancel request %s') % self.shopify_gid,
            })
        wizard.action_confirm_cancel()
        return order.state == 'cancel'

    def _luumos_shopify_remove_items(self, order, qtys):
        wizard = self.env['luumos.shopify.order.removal.wizard'].with_context(
            active_id=order.id, active_model='sale.order').create({})
        reason = self.env.ref('shopify_connector_by_luumos.reason_customer_cancelled')
        for sol, qty in qtys.items():
            wline = wizard.line_ids.filtered(lambda l: l.sale_order_line_id == sol)
            if not wline:
                raise UserError(_('%s cannot be removed in Odoo (no open delivery).')
                                % sol.product_id.display_name)
            wline.write({'qty_to_remove': qty, 'reason_id': reason.id})
        wizard.action_confirm_removal()
        return True

    # ------------------------------------------------------------------ #
    #  Outcomes                                                          #
    # ------------------------------------------------------------------ #
    def _luumos_shopify_applied(self, message):
        self.write({'state': 'resolving', 'attempts': 0, 'last_error': False, 'result': message})
        self.sale_order_id.message_post(
            body=Markup('<p>%s</p>') % _(
                'Customer request from Shopify (%(gid)s): %(message)s It is marked '
                'resolved in Shopify.') % {'gid': self.shopify_gid, 'message': message},
            message_type='comment', subtype_xmlid='mail.mt_note')
        return self._luumos_shopify_resolve_in_shopify()

    def _luumos_shopify_resolve_in_shopify(self):
        client = self.luumos_shopify_instance_id._luumos_shopify_get_client(
            api_version=REQUESTED_ORDER_EDIT_MIN_VERSION)
        try:
            response = client.execute(REQUESTED_ORDER_EDIT_RESOLVE, {'id': self.shopify_gid})
            data = ((response or {}).get('data') or {}).get('requestedOrderEditResolve') or {}
            errors = data.get('userErrors') or []
        except UserError as exc:
            errors = [{'message': str(exc)}]
        if not errors:
            self.write({'state': 'done', 'last_error': False})
            return True
        message = '; '.join(e.get('message') or '' for e in errors)
        self.write({'attempts': self.attempts + 1, 'last_error': message})
        if self.attempts >= MAX_ATTEMPTS and self.sale_order_id:
            self.sale_order_id._luumos_shopify_cc_todo(
                _('Cancel request done in Odoo: resolve it in Shopify'),
                _('Odoo handled the customer request %(gid)s, but Shopify did not '
                  'accept it as resolved: %(error)s') % {'gid': self.shopify_gid,
                                                        'error': message})
        return False

    def _luumos_shopify_too_late(self, order, detail):
        self.write({'state': 'too_late', 'result': detail})
        order._luumos_shopify_cc_todo(
            _('Cancel request too late: use the return process'),
            _('The customer asked in Shopify to cancel or remove items (%(gid)s), but '
              'it is too late: %(detail)s Nothing was changed. The request is still '
              'open in Shopify.') % {'gid': self.shopify_gid, 'detail': detail})
        return False

    def _luumos_shopify_retry(self, message, order=None):
        self.write({'attempts': self.attempts + 1, 'last_error': message})
        if order and self.attempts >= MAX_ATTEMPTS:
            order._luumos_shopify_cc_todo(
                _('Cancel request not processed yet: Odoo keeps trying'),
                _('The customer asked in Shopify to cancel or remove items (%(gid)s). '
                  'Odoo tried %(n)s times and keeps trying: %(error)s')
                % {'gid': self.shopify_gid, 'n': self.attempts, 'error': message})
        return False

    def _luumos_shopify_fail(self, message):
        self.write({'state': 'failed', 'last_error': message})
        if self.sale_order_id:
            self.sale_order_id._luumos_shopify_cc_todo(
                _('Cancel request needs a hand'),
                _('Customer request %(gid)s from Shopify: %(error)s')
                % {'gid': self.shopify_gid, 'error': message})
        return False


class LuumosShopifyOrderEditRequestLine(models.Model):
    _name = 'luumos.shopify.order.edit.request.line'
    _description = 'Shopify Customer Cancel Request Item'

    request_id = fields.Many2one(
        'luumos.shopify.order.edit.request', required=True, ondelete='cascade', index=True)
    shopify_line_gid = fields.Char(string='Shopify Line Item GID', readonly=True)
    quantity = fields.Float(digits='Product Unit of Measure', readonly=True)
    sale_order_line_id = fields.Many2one(
        'sale.order.line', string='Order Line', compute='_compute_sale_order_line_id')

    @api.depends('shopify_line_gid', 'request_id.sale_order_id')
    def _compute_sale_order_line_id(self):
        for line in self:
            line.sale_order_line_id = line._luumos_shopify_sale_line(line.request_id.sale_order_id)

    def _luumos_shopify_sale_line(self, order):
        self.ensure_one()
        if not order or not self.shopify_line_gid:
            return self.env['sale.order.line']
        return order.order_line.filtered(lambda l: l.luumos_shopify_line_id == self.shopify_line_gid)[:1]
