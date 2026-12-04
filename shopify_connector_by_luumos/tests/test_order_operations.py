# -*- coding: utf-8 -*-
"""Unit tests for Shopify's deliveries and returns on the order.

The payments list answered "has that refund gone through?". These
mirrors answer the same question of the operations, which nothing in Odoo could
until now: ``stock.picking.luumos_shopify_last_status`` is OUR sync result, not
Shopify's, so a parcel in transit and a return still only requested both looked
like silence.

What the tests pin:

* one row per Shopify fulfillment ORDER — the work it created at checkout,
  which is there before anything ships and is what makes the list useful on an
  unfulfilled order,
* one row per Shopify fulfillment and per Shopify return, with Shopify's own
  status — and, for a shipment, the display status a human reads,
* a re-import UPDATES the row Shopify changed rather than adding a second,
* a body with no ``fulfillments`` / ``returns`` key leaves the rows alone,
* the Odoo delivery / return picking is linked, and a link once proved is never
  cleared,
* an enum Shopify adds later lands blank instead of failing the import,
* the webhooks keep both lists fresh — including a ``returns/update`` on a
  return that is already mapped, which the return queue short-circuits and
  which was therefore dropped entirely before this.
"""
import json
import os

from odoo.tests import TransactionCase, tagged

FIXTURE_DIR = os.path.join(os.path.dirname(__file__), 'fixtures')

ORDER_GID = 'gid://shopify/Order/5001234567890'
CUSTOMER_GID = 'gid://shopify/Customer/7001234567890'
VARIANT_GID_1 = 'gid://shopify/ProductVariant/45001234567890'
VARIANT_GID_2 = 'gid://shopify/ProductVariant/45001234567891'

FULFILLMENT_GID = 'gid://shopify/Fulfillment/8001234567890'
FULFILLMENT_GID_2 = 'gid://shopify/Fulfillment/8001234567891'
RETURN_GID = 'gid://shopify/Return/9001234567890'
FO_GID = 'gid://shopify/FulfillmentOrder/9501234567890'
FO_GID_2 = 'gid://shopify/FulfillmentOrder/9501234567891'


def _load_order():
    with open(os.path.join(FIXTURE_DIR, 'order_with_line_items.json'), encoding='utf-8') as fh:
        return json.load(fh)['data']['order']


def _fulfillments(display_status='IN_TRANSIT', status='SUCCESS'):
    """``Order.fulfillments`` as the hydrate returns it: a plain list."""
    return [{
        'id': FULFILLMENT_GID,
        'name': '#1001.1',
        'status': status,
        'displayStatus': display_status,
        'createdAt': '2026-10-11T09:14:02Z',
        'deliveredAt': None,
        'estimatedDeliveryAt': '2026-10-15T09:00:00Z',
        'location': {'id': 'gid://shopify/Location/1', 'name': 'Warehouse 3PL'},
        'trackingInfo': [{'company': 'DHL', 'number': 'JJD0099',
                          'url': 'https://track/JJD0099'}],
    }]


def _fulfillment_orders(status='OPEN', request_status='UNSUBMITTED',
                        location='Example Store AG'):
    """``Order.fulfillmentOrders`` as the hydrate returns it: a connection."""
    return {'nodes': [{
        'id': FO_GID,
        'status': status,
        'requestStatus': request_status,
        'createdAt': '2026-10-11T08:02:00Z',
        'fulfillAt': None,
        'fulfillBy': None,
        'deliveryMethod': {'methodType': 'SHIPPING'},
        'assignedLocation': {'name': 'Zurich HQ',
                             'location': {'id': 'gid://shopify/Location/1',
                                          'name': location}},
    }]}


def _returns(status='REQUESTED', quantity=2):
    """``Order.returns`` as the hydrate returns it: a connection."""
    return {'nodes': [{
        'id': RETURN_GID,
        'name': '#1001-R1',
        'status': status,
        'totalQuantity': quantity,
    }]}


@tagged('post_install', '-at_install')
class TestLuumosShopifyOrderOperations(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.company = cls.env.company
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Order Operations Test Shop',
            'company_id': cls.company.id,
            'luumos_shopify_shop_domain': 'order-ops-test.myshopify.com',
            'luumos_shopify_currency_code': 'CHF',
        })
        cls.queue = cls.env['luumos.shopify.order.queue'].create({
            'luumos_shopify_instance_id': cls.instance.id,
        })
        cls.fulfillment_queue = cls.env['luumos.shopify.fulfillment.queue'].create({
            'luumos_shopify_instance_id': cls.instance.id,
        })
        cls.return_queue = cls.env['luumos.shopify.return.queue'].create({
            'luumos_shopify_instance_id': cls.instance.id,
        })
        cls.Mapper = cls.env['luumos.shopify.external.id']
        cls.Ful = cls.env['luumos.shopify.order.fulfillment']
        cls.Ret = cls.env['luumos.shopify.order.return']
        cls.Op = cls.env['luumos.shopify.order.fulfillment.order']

        cls.partner = cls.env['res.partner'].create({
            'name': 'Operations Customer',
            'email': 'ops.customer@example.ch',
            'customer_rank': 1,
        })
        cls.Mapper._luumos_shopify_set(cls.instance, cls.partner, 'customer', CUSTOMER_GID)

        cls.tax = cls.env['account.tax'].create({
            'name': 'CH VAT 8.1% (ops test)',
            'amount': 8.1,
            'amount_type': 'percent',
            'type_tax_use': 'sale',
            'price_include_override': 'tax_excluded',
            'company_id': cls.company.id,
        })
        cls.product1 = cls.env['product.product'].create({
            'name': 'Ops Beanie - Charcoal',
            'default_code': 'OPS-BEANIE-CHR',
            'type': 'consu',
            'invoice_policy': 'order',
            'list_price': 27.66,
            'taxes_id': [(6, 0, cls.tax.ids)],
        })
        cls.product2 = cls.env['product.product'].create({
            'name': 'Ops Beanie - Oatmeal',
            'default_code': 'OPS-BEANIE-OAT',
            'type': 'consu',
            'invoice_policy': 'order',
            'list_price': 27.66,
            'taxes_id': [(6, 0, cls.tax.ids)],
        })
        cls.Mapper._luumos_shopify_set(cls.instance, cls.product1, 'variant', VARIANT_GID_1)
        cls.Mapper._luumos_shopify_set(cls.instance, cls.product2, 'variant', VARIANT_GID_2)

    # ---- helpers -------------------------------------------------------- #

    def _make_line(self, fulfillments=None, returns=None,
                   fulfillment_orders=None):
        data = json.loads(json.dumps(_load_order()))
        if fulfillments is not None:
            data['fulfillments'] = fulfillments
        if returns is not None:
            data['returns'] = returns
        if fulfillment_orders is not None:
            data['fulfillmentOrders'] = fulfillment_orders
        line = self.env['luumos.shopify.order.queue.line'].create({
            'luumos_shopify_queue_id': self.queue.id,
            'luumos_shopify_instance_id': self.instance.id,
            'entity_type': 'order',
            'direction': 'inbound',
            'external_id': ORDER_GID,
            'payload': json.dumps({'body': {}}),
        })
        self.patch(type(line), '_luumos_shopify_hydrate', lambda self, _d=data: _d)
        return line

    def _import(self, **kwargs):
        self._make_line(**kwargs)._process_inbound()
        return self.Mapper._luumos_shopify_resolve(self.instance, 'order', ORDER_GID)

    def _deliveries(self, order):
        return self.Ful.search([('order_id', '=', order.id)])

    def _returns_of(self, order):
        return self.Ret.search([('order_id', '=', order.id)])

    def _operations(self, order):
        return self.Op.search([('order_id', '=', order.id)])

    def _make_return_picking(self, order):
        """A mapped return picking, as the return queue leaves one behind."""
        picking_type = self.env.ref('stock.picking_type_in')
        picking = self.env['stock.picking'].sudo().create({
            'partner_id': self.partner.id,
            'picking_type_id': picking_type.id,
            'location_id': self.env.ref('stock.stock_location_customers').id,
            'location_dest_id': self.env.ref('stock.stock_location_stock').id,
            'sale_id': order.id,
            'luumos_shopify_instance_id': self.instance.id,
            'luumos_shopify_return_id': RETURN_GID,
        })
        self.Mapper._luumos_shopify_set(self.instance, picking, 'return', RETURN_GID)
        return picking

    def _make_return_line(self, body):
        return self.env['luumos.shopify.return.queue.line'].create({
            'luumos_shopify_queue_id': self.return_queue.id,
            'luumos_shopify_instance_id': self.instance.id,
            'entity_type': 'return',
            'direction': 'inbound',
            'external_id': body.get('id'),
            'payload': json.dumps({'body': body}),
        })

    # ------------------------------------------------------------------ #
    #  Deliveries — Shopify's fulfillment ORDERS                #
    # ------------------------------------------------------------------ #

    def test_an_unfulfilled_order_still_shows_its_delivery(self):
        """The point of the whole task: nothing has shipped, and it still shows.

        A ``Fulfillment`` does not exist until the order is fulfilled, so an
        order sitting unfulfilled had an empty Deliveries block — exactly when
        Shopify's own status is most worth reading. The fulfillment ORDER is
        there from checkout.
        """
        order = self._import(fulfillment_orders=_fulfillment_orders())
        self.assertFalse(self._deliveries(order),
                         'nothing has shipped, so there is no fulfillment')
        rows = self._operations(order)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows.luumos_shopify_external_id, FO_GID)
        self.assertEqual(rows.status, 'open')
        self.assertEqual(rows.request_status, 'unsubmitted')
        self.assertEqual(rows.luumos_shopify_location_name, 'Example Store AG')
        self.assertEqual(rows.luumos_shopify_delivery_method, 'Shipping')

    def test_the_live_location_name_wins_over_the_frozen_one(self):
        """``assignedLocation.name`` is the address as it was; the link is now."""
        order = self._import(
            fulfillment_orders=_fulfillment_orders(location='Warehouse 3PL'))
        self.assertEqual(self._operations(order).luumos_shopify_location_name,
                         'Warehouse 3PL')

    def test_an_operation_that_moves_updates_its_own_row(self):
        """OPEN then CLOSED is one row that changes, never two."""
        order = self._import(fulfillment_orders=_fulfillment_orders())
        self.assertEqual(self._operations(order).status, 'open')

        order = self._import(
            fulfillment_orders=_fulfillment_orders(status='CLOSED',
                                                   request_status='ACCEPTED'))
        rows = self._operations(order)
        self.assertEqual(len(rows), 1, 'keyed on the GID, so it is the same row')
        self.assertEqual(rows.status, 'closed')
        self.assertEqual(rows.request_status, 'accepted')

    def test_an_order_split_across_locations_gets_a_row_each(self):
        """Two warehouses, two fulfillment orders, two lines in the list."""
        payload = _fulfillment_orders()
        second = dict(payload['nodes'][0], id=FO_GID_2)
        second['assignedLocation'] = {
            'name': 'Wiesbaden', 'location': {'id': 'gid://shopify/Location/2',
                                              'name': 'Warehouse 3PL'}}
        payload = {'nodes': [payload['nodes'][0], second]}
        order = self._import(fulfillment_orders=payload)
        rows = self._operations(order)
        self.assertEqual(len(rows), 2)
        self.assertEqual(sorted(rows.mapped('luumos_shopify_location_name')),
                         ['Example Store AG', 'Warehouse 3PL'])

    def test_a_body_without_fulfillment_orders_leaves_them_alone(self):
        """A thin webhook is not Shopify saying the order has no operations."""
        order = self._import(fulfillment_orders=_fulfillment_orders())
        self.assertEqual(len(self._operations(order)), 1)

        order = self._import()
        self.assertEqual(len(self._operations(order)), 1,
                         'the key was absent, so nothing was touched')

    def test_an_unknown_operation_status_does_not_break_the_import(self):
        """A status Shopify adds later lands blank rather than dead-lettering."""
        order = self._import(
            fulfillment_orders=_fulfillment_orders(status='TELEPORTED'))
        rows = self._operations(order)
        self.assertEqual(len(rows), 1)
        self.assertFalse(rows.status)
        self.assertEqual(rows.luumos_shopify_external_id, FO_GID)

    def test_the_operation_row_links_the_odoo_transfer(self):
        """The picking already carries the fulfillment-order GID — use it."""
        order = self._import(fulfillment_orders=_fulfillment_orders())
        picking = order.picking_ids.filtered(lambda p: p.state != 'cancel')[:1]
        self.assertTrue(picking, 'the imported order has a transfer to link')
        picking.sudo().write({'luumos_shopify_fulfillment_order_id': FO_GID})

        order = self._import(fulfillment_orders=_fulfillment_orders())
        self.assertEqual(self._operations(order).picking_id, picking)

    def test_an_operation_link_once_proved_is_never_cleared(self):
        """A later payload that cannot resolve the transfer must not undo it."""
        order = self._import(fulfillment_orders=_fulfillment_orders())
        picking = order.picking_ids.filtered(lambda p: p.state != 'cancel')[:1]
        picking.sudo().write({'luumos_shopify_fulfillment_order_id': FO_GID})
        order = self._import(fulfillment_orders=_fulfillment_orders())
        self.assertEqual(self._operations(order).picking_id, picking)

        picking.sudo().write({'luumos_shopify_fulfillment_order_id': False})
        order = self._import(fulfillment_orders=_fulfillment_orders(status='CLOSED'))
        rows = self._operations(order)
        self.assertEqual(rows.status, 'closed', 'the status still moves')
        self.assertEqual(rows.picking_id, picking,
                         'the link it proved earlier survives')

    # ------------------------------------------------------------------ #
    #  Shipments                                                         #
    # ------------------------------------------------------------------ #

    def test_each_shopify_fulfillment_becomes_a_row(self):
        """Shopify's own shipment lands on the order."""
        order = self._import(fulfillments=_fulfillments())
        rows = self._deliveries(order)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows.luumos_shopify_external_id, FULFILLMENT_GID)
        self.assertEqual(rows.luumos_shopify_name, '#1001.1')
        self.assertEqual(rows.status, 'success')
        self.assertEqual(rows.luumos_shopify_location_name, 'Warehouse 3PL')

    def test_the_delivery_status_is_what_shopify_displays(self):
        """IN_TRANSIT is the line a human reads; SUCCESS alone says nothing."""
        order = self._import(fulfillments=_fulfillments(display_status='IN_TRANSIT'))
        row = self._deliveries(order)
        self.assertEqual(row.display_status, 'in_transit')
        self.assertEqual(row.status, 'success',
                         'the fulfillment itself is fine — the parcel is simply not there yet')

    def test_the_tracking_comes_along(self):
        """Carrier, number and link, from the GraphQL trackingInfo LIST."""
        order = self._import(fulfillments=_fulfillments())
        row = self._deliveries(order)
        self.assertEqual(row.tracking_company, 'DHL')
        self.assertEqual(row.tracking_number, 'JJD0099')
        self.assertEqual(row.tracking_url, 'https://track/JJD0099')

    def test_a_parcel_that_arrives_updates_its_own_row(self):
        """IN_TRANSIT → DELIVERED is one row changing, never a second one."""
        order = self._import(fulfillments=_fulfillments(display_status='IN_TRANSIT'))
        self.assertEqual(self._deliveries(order).display_status, 'in_transit')

        delivered = _fulfillments(display_status='DELIVERED')
        delivered[0]['deliveredAt'] = '2026-10-14T11:03:00Z'
        order = self._import(fulfillments=delivered)

        rows = self._deliveries(order)
        self.assertEqual(len(rows), 1, 'the row is updated, not duplicated')
        self.assertEqual(rows.display_status, 'delivered')
        self.assertTrue(rows.luumos_shopify_delivered_at)

    def test_a_body_without_fulfillments_leaves_the_deliveries_alone(self):
        """A thin webhook is not Shopify saying the order never shipped."""
        order = self._import(fulfillments=_fulfillments())
        self.assertEqual(len(self._deliveries(order)), 1)

        order = self._import()
        self.assertEqual(len(self._deliveries(order)), 1,
                         'a body without the key changes nothing')

    def test_an_unknown_delivery_status_does_not_break_the_import(self):
        """A display status Shopify adds later shows blank, it does not raise."""
        order = self._import(fulfillments=_fulfillments(display_status='TELEPORTED'))
        row = self._deliveries(order)
        self.assertEqual(len(row), 1)
        self.assertFalse(row.display_status)
        self.assertEqual(row.status, 'success', 'the rest of the row is intact')

    def test_the_delivery_row_links_the_odoo_picking(self):
        """Stamped on a picking, the GID resolves to it — that is the click-through."""
        order = self._import(fulfillments=_fulfillments())
        picking = order.picking_ids.filtered(lambda p: p.state != 'cancel')[:1]
        self.assertTrue(picking, 'the imported order has a delivery to link')
        picking.sudo().write({'luumos_shopify_fulfillment_id': FULFILLMENT_GID})

        order = self._import(fulfillments=_fulfillments())
        self.assertEqual(self._deliveries(order).picking_id, picking)

    # ------------------------------------------------------------------ #
    #  Returns                                                           #
    # ------------------------------------------------------------------ #

    def test_each_shopify_return_becomes_a_row(self):
        """The return and the stage it is at."""
        order = self._import(returns=_returns())
        rows = self._returns_of(order)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows.luumos_shopify_external_id, RETURN_GID)
        self.assertEqual(rows.luumos_shopify_name, '#1001-R1')
        self.assertEqual(rows.status, 'requested')
        self.assertEqual(rows.luumos_shopify_total_quantity, 2)

    def test_a_closed_return_updates_its_own_row(self):
        """REQUESTED → CLOSED is the whole point of keeping the row."""
        order = self._import(returns=_returns(status='REQUESTED'))
        self.assertEqual(self._returns_of(order).status, 'requested')

        order = self._import(returns=_returns(status='CLOSED'))
        rows = self._returns_of(order)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows.status, 'closed')

    def test_a_body_without_returns_leaves_the_returns_alone(self):
        """Same rule as the deliveries: a missing key is not an empty list."""
        order = self._import(returns=_returns())
        self.assertEqual(len(self._returns_of(order)), 1)

        order = self._import()
        self.assertEqual(len(self._returns_of(order)), 1)

    def test_an_order_with_no_operations_gets_no_rows(self):
        """An order that never shipped and never came back shows neither block."""
        order = self._import(fulfillments=[], returns={'nodes': []})
        self.assertFalse(self._deliveries(order))
        self.assertFalse(self._returns_of(order))

    # ------------------------------------------------------------------ #
    #  Kept fresh by the webhooks, not only by an import                 #
    # ------------------------------------------------------------------ #

    def test_a_fulfillment_webhook_records_its_own_row(self):
        """fulfillments/create on an order with no prior mirror still lands."""
        order = self._import()
        self.assertFalse(self._deliveries(order))

        body = {
            'id': FULFILLMENT_GID_2,
            'admin_graphql_api_id': FULFILLMENT_GID_2,
            'status': 'SUCCESS',
            'displayStatus': 'LABEL_PRINTED',
            'name': '#1001.2',
            'order': {'id': ORDER_GID, 'name': order.name},
            'trackingInfo': [{'company': 'DHL', 'number': 'JJD0100',
                              'url': 'https://track/JJD0100'}],
            'fulfillmentLineItems': {'nodes': []},
        }
        line = self.env['luumos.shopify.fulfillment.queue.line'].create({
            'luumos_shopify_queue_id': self.fulfillment_queue.id,
            'luumos_shopify_instance_id': self.instance.id,
            'entity_type': 'fulfillment',
            'direction': 'inbound',
            'external_id': FULFILLMENT_GID_2,
            'payload': json.dumps({'body': body}),
        })
        line._process_inbound()

        rows = self._deliveries(order)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows.display_status, 'label_printed')
        self.assertEqual(rows.tracking_number, 'JJD0100')

    def test_a_webhook_never_clears_a_delivery_link_already_proved(self):
        """The import knew the picking; a later thin webhook must not undo it."""
        order = self._import()
        picking = order.picking_ids.filtered(lambda p: p.state != 'cancel')[:1]
        row = self.Ful._luumos_shopify_upsert(
            self.instance, order, _fulfillments()[0], picking=picking)
        self.assertEqual(row.picking_id, picking)

        self.Ful._luumos_shopify_upsert(self.instance, order, {
            'id': FULFILLMENT_GID, 'status': 'SUCCESS', 'displayStatus': 'DELIVERED',
        })
        self.assertEqual(row.picking_id, picking, 'the proved link survives')
        self.assertEqual(row.display_status, 'delivered')

    def test_a_returns_update_on_a_mapped_return_still_moves_the_status(self):
        """The gap this closes: the return queue short-circuits on a mapped return.

        It resolves the return, sees it already has a picking and returns — so
        every ``returns/update`` after the first was dropped and a return going
        REQUESTED → CLOSED looked unchanged in Odoo. The mirror is written
        before that early return.
        """
        order = self._import()
        picking = self._make_return_picking(order)
        self.Ret._luumos_shopify_upsert(self.instance, order, {
            'id': RETURN_GID, 'name': '#1001-R1', 'status': 'REQUESTED',
            'totalQuantity': 2,
        }, picking=picking)
        self.assertEqual(self._returns_of(order).status, 'requested')

        self._make_return_line({
            'id': RETURN_GID,
            'admin_graphql_api_id': RETURN_GID,
            'name': '#1001-R1',
            'status': 'CLOSED',
            'totalQuantity': 2,
            'order': {'id': ORDER_GID, 'name': order.name},
        })._process_inbound()

        rows = self._returns_of(order)
        self.assertEqual(len(rows), 1, 'still one return, not two')
        self.assertEqual(rows.status, 'closed')
        self.assertEqual(rows.picking_id, picking, 'the Odoo return stays linked')

    def test_the_mirrors_are_read_only_for_everyone_but_a_manager(self):
        """A record of someone else's truth: nobody edits it in passing."""
        for model in ('luumos.shopify.order.fulfillment.order',
                      'luumos.shopify.order.fulfillment', 'luumos.shopify.order.return'):
            access = self.env['ir.model.access'].search([
                ('model_id.model', '=', model),
                ('group_id', '=', self.env.ref('base.group_user').id),
            ])
            self.assertTrue(access, 'internal users can read %s' % model)
            self.assertTrue(access.perm_read)
            self.assertFalse(access.perm_write, '%s is not theirs to edit' % model)
            self.assertFalse(access.perm_create)
            self.assertFalse(access.perm_unlink)
