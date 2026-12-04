# -*- coding: utf-8 -*-
"""Customer cancel requests from Shopify.

A customer asks in their Shopify account to cancel an order or remove items
(a *requested order edit*). Odoo stores it, cancels the order or removes the
items through the usual wizards (warehouse first), then marks it resolved in
Shopify. Too late: nothing changes, CC gets a To-Do, the request stays open.

Network-free: the Shopify client is faked; the warehouse cases use the fake
warehouse in ``fake_warehouse``.
"""
import json

from odoo.tests import tagged

from ..services.graphql_ops.requested_order_edit import (
    ORDERS_WITH_EDIT_REQUESTS,
    REQUESTED_ORDER_EDIT_RESOLVE,
)
from .test_3pl_cancel_first import TestLuumosShopify3plCancelFirst
from . import test_webhook_reconcile
from .test_order_cancel import LINE_ITEM_GID, ORDER_GID, _CancelCase
from .test_webhook_reconcile import (
    TestLuumosShopifyWebhookRejectionVisibility,
    _EnvProxy,
)

REQUEST_GID = 'gid://shopify/RequestedOrderEdit/90019352'


class _FakeShop:
    """Answers the open-requests query with ``orders`` and the resolve
    mutation with ``resolve_errors`` (userErrors)."""

    def __init__(self, orders=None, resolve_errors=None):
        self.orders = orders or []
        self.resolve_errors = resolve_errors or []
        self.calls = []

    def execute(self, query, variables=None, **_kw):
        self.calls.append((query, variables))
        if query == ORDERS_WITH_EDIT_REQUESTS:
            return {'data': {'orders': {
                'pageInfo': {'hasNextPage': False, 'endCursor': None},
                'nodes': self.orders}}}
        if query == REQUESTED_ORDER_EDIT_RESOLVE:
            return {'data': {'requestedOrderEditResolve': {
                'requestedOrderEdit': {'id': variables['id'], 'status': 'RESOLVED'},
                'userErrors': self.resolve_errors}}}
        raise AssertionError('unexpected query')

    def resolves(self):
        return [c for c in self.calls if c[0] == REQUESTED_ORDER_EDIT_RESOLVE]


def _order_node(qty, status='REQUESTED', gid=REQUEST_GID, line_gid=LINE_ITEM_GID):
    return {'id': ORDER_GID, 'name': '#TEST1935', 'requestedOrderEdits': {'nodes': [{
        'id': gid, 'status': status, 'requestedAt': '2026-11-24T09:00:00Z',
        'lineItems': {'removals': {'nodes': [
            {'quantity': qty, 'lineItem': {'id': line_gid}}]}},
    }]}}


class _RequestMixin:

    def _shop(self, **kw):
        shop = _FakeShop(**kw)
        self.patch(type(self.instance), '_luumos_shopify_get_client',
                   lambda _inst, api_version=None: shop)
        return shop

    def _request(self, qty, line_gid=LINE_ITEM_GID):
        Request = self.env['luumos.shopify.order.edit.request']
        self._shop(orders=[_order_node(qty, line_gid=line_gid)])
        return Request._luumos_shopify_fetch_requests(self.instance)

    def _set_line_qty(self, order, qty):
        order.order_line.write({'product_uom_qty': qty})


@tagged('post_install', '-at_install')
class TestLuumosShopifyCancelRequests(_RequestMixin, _CancelCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        ICP = cls.env['ir.config_parameter'].sudo()
        ICP.set_param('shopify_connector_by_luumos.sync_order_cancel', '1')
        ICP.set_param('shopify_connector_by_luumos.sync_order_removal', '1')
        cls.instance.state = 'active'

    def test_fetch_stores_open_requests_once(self):
        order, _inv = self._make_order()
        shop = self._shop(orders=[
            _order_node(1.0),
            _order_node(1.0, status='DECLINED', gid=REQUEST_GID + '1'),
        ])
        Request = self.env['luumos.shopify.order.edit.request']
        first = Request._luumos_shopify_fetch_requests(self.instance)
        second = Request._luumos_shopify_fetch_requests(self.instance)
        self.assertEqual(len(first), 1)
        self.assertFalse(second, 'a known request is not stored again')
        self.assertEqual(first.sale_order_id, order)
        self.assertEqual(first.line_ids.sale_order_line_id, order.order_line)
        self.assertEqual(first.line_ids.quantity, 1.0)
        self.assertTrue(first.requested_at)
        self.assertEqual(len(shop.calls), 2)

    def test_everything_requested_cancels_and_resolves(self):
        order, _inv = self._make_order()
        request = self._request(1.0)
        shop = self._shop()
        request._luumos_shopify_process()
        self.assertEqual(order.state, 'cancel')
        self.assertEqual(request.kind, 'cancel')
        self.assertEqual(request.state, 'done')
        self.assertEqual(len(shop.resolves()), 1)
        self.assertTrue(self.env['luumos.shopify.order.cancel.queue.line'].search(
            [('res_id', '=', order.id), ('res_model', '=', 'sale.order')]))

    def test_cancel_tells_shopify_to_email_the_customer(self):
        order, _inv = self._make_order()
        request = self._request(1.0)
        self._shop()
        request._luumos_shopify_process()
        line = self.env['luumos.shopify.order.cancel.queue.line'].search(
            [('res_id', '=', order.id), ('res_model', '=', 'sale.order')])
        self.assertTrue(json.loads(line.payload)['notify_customer'])

    def test_webhook_topic_subscribes_at_2026_10(self):
        from ..models.luumos_shopify_webhook_subscription import SHOPIFY_MANAGED_TOPICS
        self.assertIn('requested_order_edit/created', SHOPIFY_MANAGED_TOPICS)
        versions = []

        class _Client:
            def execute(self, query, variables=None, **_kw):
                return {'data': {'webhookSubscriptionCreate': {
                    'webhookSubscription': {'id': 'gid://shopify/WebhookSubscription/1'},
                    'userErrors': []}}}

        def client(_inst, api_version=None):
            versions.append(api_version)
            return _Client()
        self.patch(type(self.instance), '_luumos_shopify_get_client', client)
        Sub = self.env['luumos.shopify.webhook.subscription']
        new = Sub.create({'luumos_shopify_instance_id': self.instance.id,
                          'topic': 'requested_order_edit/created',
                          'endpoint_url': 'https://x.test/a'})
        old = Sub.create({'luumos_shopify_instance_id': self.instance.id,
                          'topic': 'orders/create',
                          'endpoint_url': 'https://x.test/b'})
        new._luumos_shopify_subscribe()
        old._luumos_shopify_subscribe()
        self.assertEqual(versions, ['2026-10', None])
        self.assertTrue(new.is_active)

    def test_cron_is_watched(self):
        from ..models.luumos_shopify_cron_health import LUUMOS_SHOPIFY_WATCHED_CRON_XMLIDS
        self.assertIn('shopify_connector_by_luumos.ir_cron_luumos_shopify_process_cancel_requests',
                      LUUMOS_SHOPIFY_WATCHED_CRON_XMLIDS)

    def test_some_items_requested_removes_them(self):
        order, _inv = self._make_order(invoice=False)
        self._set_line_qty(order, 2.0)
        request = self._request(1.0)
        shop = self._shop()
        request._luumos_shopify_process()
        self.assertEqual(request.kind, 'remove')
        self.assertEqual(request.state, 'done', request.last_error)
        self.assertEqual(order.state, 'sale')
        self.assertEqual(order.order_line.product_uom_qty, 1.0)
        self.assertEqual(len(shop.resolves()), 1)

    def test_resolve_refused_stays_open_and_tells_cc_after_retries(self):
        order, _inv = self._make_order()
        request = self._request(1.0)
        shop = self._shop(resolve_errors=[{'field': ['id'], 'message': 'Nope'}])
        request._luumos_shopify_process()
        self.assertEqual(order.state, 'cancel')
        self.assertEqual(request.state, 'resolving')
        self.assertEqual(request.attempts, 1)
        request._luumos_shopify_process()
        request._luumos_shopify_process()
        self.assertEqual(len(shop.resolves()), 3)
        self.assertEqual(request.attempts, 3)
        todos = order.activity_ids.filtered(lambda a: 'resolve it in Shopify' in a.summary)
        self.assertEqual(len(todos), 1)
        shop.resolve_errors = []
        request._luumos_shopify_process()
        self.assertEqual(request.state, 'done')

    def test_unknown_line_needs_a_hand(self):
        order, _inv = self._make_order()
        request = self._request(1.0, line_gid='gid://shopify/LineItem/1')
        shop = self._shop()
        request._luumos_shopify_process()
        self.assertEqual(request.state, 'failed')
        self.assertEqual(order.state, 'sale')
        self.assertFalse(shop.resolves())
        self.assertTrue(order.activity_ids.filtered(
            lambda a: a.summary == 'Cancel request needs a hand'))

    def test_order_not_imported_yet_is_retried(self):
        Request = self.env['luumos.shopify.order.edit.request']
        self._shop(orders=[_order_node(1.0)])
        request = Request._luumos_shopify_fetch_requests(self.instance)
        self.assertFalse(request.sale_order_id)
        request._luumos_shopify_process()
        self.assertEqual(request.state, 'pending')
        self.assertEqual(request.attempts, 1)
        order, _inv = self._make_order()
        shop = self._shop()
        request._luumos_shopify_process()
        self.assertEqual(request.sale_order_id, order)
        self.assertEqual(request.state, 'done')
        self.assertEqual(len(shop.resolves()), 1)

    def test_cron_does_nothing_while_off(self):
        self._make_order()
        shop = self._shop(orders=[_order_node(1.0)])
        Request = self.env['luumos.shopify.order.edit.request']
        Request._luumos_shopify_cron_process_requests()
        self.assertFalse(shop.calls)
        ICP = self.env['ir.config_parameter'].sudo()
        ICP.set_param('shopify_connector_by_luumos.process_cancel_requests', '1')
        ICP.set_param('shopify_connector_by_luumos.sync_order_removal', '0')
        Request._luumos_shopify_cron_process_requests()
        self.assertFalse(shop.calls, 'needs Sync Order Removals on too')
        ICP.set_param('shopify_connector_by_luumos.sync_order_removal', '1')
        Request._luumos_shopify_cron_process_requests()
        request = Request.search([('shopify_gid', '=', REQUEST_GID)])
        self.assertEqual(request.state, 'done')


@tagged('post_install', '-at_install')
class TestLuumosShopifyCancelTodoUsers(_CancelCase):
    """Cancel To-Dos For takes several users; each gets the To-Do."""

    PARAM = 'shopify_connector_by_luumos.cancel_activity_user_id'

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        Users = cls.env['res.users']
        cls.cc_a = Users.create({'name': 'CC A T19352', 'login': 'cc_a_t19352@example.com'})
        cls.cc_b = Users.create({'name': 'CC B T19352', 'login': 'cc_b_t19352@example.com'})

    def _set(self, value):
        self.env['ir.config_parameter'].sudo().set_param(self.PARAM, value)

    def test_each_user_gets_the_todo_once(self):
        self._set('%d,%d' % (self.cc_a.id, self.cc_b.id))
        order, _invoice = self._make_order(invoice=False)
        order._luumos_shopify_cc_todo('Cancel request needs a hand', 'detail')
        order._luumos_shopify_cc_todo('Cancel request needs a hand', 'detail')
        todos = order.activity_ids.filtered(
            lambda a: a.summary == 'Cancel request needs a hand')
        self.assertEqual(todos.user_id, self.cc_a | self.cc_b)
        self.assertEqual(len(todos), 2)

    def test_former_single_user_value_still_reads(self):
        self._set(str(self.cc_a.id))
        order, _invoice = self._make_order(invoice=False)
        self.assertEqual(order._luumos_shopify_cancel_activity_users(), self.cc_a)

    def test_archived_user_drops_out_and_empty_falls_back(self):
        self._set('%d,%d' % (self.cc_a.id, self.cc_b.id))
        self.cc_b.active = False
        order, _invoice = self._make_order(invoice=False)
        self.assertEqual(order._luumos_shopify_cancel_activity_users(), self.cc_a)
        self._set('')
        self.assertEqual(order._luumos_shopify_cancel_activity_users(),
                         order.user_id or self.env.user)

    def test_settings_save_and_read_several_users(self):
        settings = self.env['res.config.settings'].create({
            'luumos_shopify_cancel_activity_user_ids': [(6, 0, (self.cc_a | self.cc_b).ids)]})
        settings.set_values()
        self.assertEqual(
            self.env['ir.config_parameter'].sudo().get_param(self.PARAM),
            '%d,%d' % tuple(sorted((self.cc_a | self.cc_b).ids)))
        self.assertEqual(
            self.env['res.config.settings'].create({}).luumos_shopify_cancel_activity_user_ids,
            self.cc_a | self.cc_b)


@tagged('post_install', '-at_install')
class TestLuumosShopifyCancelRequests3pl(_RequestMixin, TestLuumosShopify3plCancelFirst):
    """Same flow with the delivery at a warehouse. Inherits the fake
    warehouse; the inherited warehouse tests are not run twice."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env['ir.config_parameter'].sudo().set_param(
            'shopify_connector_by_luumos.sync_order_removal', '1')
        cls.instance.state = 'active'

    def test_too_late_changes_nothing_and_keeps_request_open(self):
        order, picking = self._synced_order(status='picking')
        request = self._request(1.0)
        shop = self._shop()
        with self.wh.running(self.env):
            request._luumos_shopify_process()
            request._luumos_shopify_process()
        self.assertEqual(request.state, 'too_late')
        self.assertEqual(order.state, 'sale')
        self.assertTrue(self.wh.at_warehouse(picking))
        self.assertFalse(self.wh.cancels())
        self.assertFalse(shop.resolves(), 'the request stays open in Shopify')
        todos = self._todos(order)
        self.assertEqual(len(todos), 1)
        self.assertIn('return process', todos.summary)

    def test_warehouse_down_retries(self):
        order, _picking = self._synced_order(status='down')
        request = self._request(1.0)
        shop = self._shop()
        with self.wh.running(self.env):
            request._luumos_shopify_process()
        self.assertEqual(request.state, 'pending')
        self.assertEqual(request.attempts, 1)
        self.assertEqual(order.state, 'sale')
        self.assertFalse(shop.resolves())

    def test_in_time_cancels_at_the_warehouse_then_resolves(self):
        order, picking = self._synced_order()
        request = self._request(1.0)
        shop = self._shop()
        with self.wh.running(self.env):
            request._luumos_shopify_process()
        self.assertEqual(request.state, 'done', request.last_error)
        self.assertEqual(order.state, 'cancel')
        self.assertEqual(picking.state, 'cancel')
        self.assertEqual(len(self.wh.cancels()), 1)
        self.assertEqual(len(shop.resolves()), 1)


# The class above inherits the warehouse tests; keep them on their own class.
for _name in [n for n in dir(TestLuumosShopify3plCancelFirst) if n.startswith('test_')]:
    if _name not in TestLuumosShopifyCancelRequests3pl.__dict__:
        setattr(TestLuumosShopifyCancelRequests3pl, _name, None)
