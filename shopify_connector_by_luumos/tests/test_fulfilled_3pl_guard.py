# -*- coding: utf-8 -*-
"""An already-fulfilled Shopify order must not be sent to the warehouse.

A warehouse bridge sends open deliveries to the warehouse. A Shopify order
imported ALREADY FULFILLED has shipped outside it, so its delivery must never
be sent.

``_luumos_shopify_flag_fulfilled_pickings`` stamps ``luumos_shopify_fulfillment_id`` on the order's
open outgoing delivery in the OUTER import transaction — before the (savepoint,
may-fail) validation — and a warehouse bridge skips pickings carrying that
id. Stamping in the outer transaction is what makes the guard survive a
validation hiccup that leaves the picking open. Offline: builds a confirmed
order and calls the flag helper directly.
"""
from odoo.tests import TransactionCase, tagged

FULFILLMENT_GID = 'gid://shopify/Fulfillment/9900112233'


@tagged('post_install', '-at_install')
class TestFulfilled3plGuard(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.company = cls.env.company
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Fulfilled Warehouse Guard Test Shop',
            'company_id': cls.company.id,
            'luumos_shopify_shop_domain': 'fulfilled-warehouse-guard.myshopify.com',
            'luumos_shopify_currency_code': 'CHF',
        })
        order_queue = cls.env['luumos.shopify.order.queue'].create({
            'luumos_shopify_instance_id': cls.instance.id,
        })
        # The import helpers live on the queue LINE, not the header.
        cls.queue = cls.env['luumos.shopify.order.queue.line'].create({
            'luumos_shopify_queue_id': order_queue.id,
            'luumos_shopify_instance_id': cls.instance.id,
            'entity_type': 'order',
            'direction': 'inbound',
            'external_id': 'gid://shopify/Order/9900000001',
        })
        cls.partner = cls.env['res.partner'].create({'name': 'Fulfilled Buyer'})
        cls.product = cls.env['product.product'].create({
            'name': 'Storable Widget',
            'type': 'consu',
            'invoice_policy': 'order',
        })

    def _confirmed_order(self):
        """A confirmed SO whose delivery is linked via the procurement group."""
        order = self.env['sale.order'].create({
            'partner_id': self.partner.id,
            'luumos_shopify_instance_id': self.instance.id,
            'order_line': [(0, 0, {
                'product_id': self.product.id,
                'product_uom_qty': 1,
            })],
        })
        order.action_confirm()
        return order

    def _delivery(self, order):
        return order.picking_ids.filtered(
            lambda p: p.picking_type_code == 'outgoing')

    def test_flag_stamps_fulfillment_id_on_delivery(self):
        """A FULFILLED import flags the delivery so the warehouse bridge skips it."""
        order = self._confirmed_order()
        picking = self._delivery(order)
        self.assertTrue(picking, 'confirm must create an outgoing delivery')
        self.assertFalse(picking.luumos_shopify_fulfillment_id)

        body = {'displayFulfillmentStatus': 'FULFILLED',
                'fulfillments': [{'id': FULFILLMENT_GID, 'status': 'success'}]}
        self.queue._luumos_shopify_flag_fulfilled_pickings(self.instance, order, body)

        self.assertEqual(
            picking.luumos_shopify_fulfillment_id, FULFILLMENT_GID,
            'delivery must be stamped fulfilled-on-Shopify so the warehouse skips it')
        # And it is discoverable by the external-id map (returns/tracking + echo).
        mapped = self.env['luumos.shopify.external.id']._luumos_shopify_resolve(
            self.instance, 'fulfillment', FULFILLMENT_GID)
        self.assertEqual(mapped, picking)

    def test_flag_survives_before_validation(self):
        """The stamp lands even though the picking is still open (not validated),
        which is exactly what protects the failed-validation edge."""
        order = self._confirmed_order()
        picking = self._delivery(order)
        self.assertNotIn(picking.state, ('done', 'cancel'),
                         'picking is still open at flag time')

        self.queue._luumos_shopify_flag_fulfilled_pickings(
            self.instance, order,
            {'fulfillments': [{'id': FULFILLMENT_GID, 'status': 'success'}]})

        self.assertEqual(picking.luumos_shopify_fulfillment_id, FULFILLMENT_GID)
        self.assertNotIn(picking.state, ('done', 'cancel'),
                         'flagging must not itself validate the delivery')

    def test_no_fulfillment_node_leaves_picking_free_for_the_warehouse(self):
        """No fulfillment id → picking left unstamped, still goes to the warehouse."""
        order = self._confirmed_order()
        picking = self._delivery(order)

        self.queue._luumos_shopify_flag_fulfilled_pickings(
            self.instance, order, {'fulfillments': []})

        self.assertFalse(picking.luumos_shopify_fulfillment_id)

    def test_cancelled_fulfillment_is_ignored(self):
        """A cancelled fulfillment is not a real ship — do not flag the delivery."""
        order = self._confirmed_order()
        picking = self._delivery(order)

        self.queue._luumos_shopify_flag_fulfilled_pickings(
            self.instance, order,
            {'fulfillments': [{'id': FULFILLMENT_GID, 'status': 'cancelled'}]})

        self.assertFalse(picking.luumos_shopify_fulfillment_id)


INSURANCE_FULFILLMENT_GID = 'gid://shopify/Fulfillment/9900445566'
GOODS_LINE_GID = 'gid://shopify/LineItem/7700112233'
INSURANCE_LINE_GID = 'gid://shopify/LineItem/7700998877'


@tagged('post_install', '-at_install')
class TestInsuranceFulfillmentLeaves3pl(TestFulfilled3plGuard):
    """Shopify can fulfil a shipping-insurance line seconds after checkout.
    That fulfillment covers no goods, so it must not mark the goods delivery as
    fulfilled-on-Shopify (the warehouse would never ship it), and on an order split over
    two deliveries it must not be linked twice (the import dead-lettered)."""

    def _goods_order(self):
        order = self._confirmed_order()
        order.order_line.luumos_shopify_line_id = GOODS_LINE_GID
        return order

    @staticmethod
    def _fulfillment(gid, line_gid):
        return {'id': gid, 'status': 'success',
                'fulfillmentLineItems': [{'quantity': 1, 'lineItem': {'id': line_gid}}]}

    def test_insurance_only_fulfillment_leaves_delivery_for_the_warehouse(self):
        order = self._goods_order()
        picking = self._delivery(order)
        body = {'displayFulfillmentStatus': 'PARTIALLY_FULFILLED',
                'fulfillments': [self._fulfillment(
                    INSURANCE_FULFILLMENT_GID, INSURANCE_LINE_GID)]}

        self.queue._luumos_shopify_flag_fulfilled_pickings(self.instance, order, body)

        self.assertFalse(picking.luumos_shopify_fulfillment_id,
                         'an insurance-only fulfillment must not block the warehouse')

    def test_goods_fulfillment_wins_over_earlier_insurance_one(self):
        order = self._goods_order()
        picking = self._delivery(order)
        body = {'displayFulfillmentStatus': 'FULFILLED', 'fulfillments': [
            self._fulfillment(INSURANCE_FULFILLMENT_GID, INSURANCE_LINE_GID),
            self._fulfillment(FULFILLMENT_GID, GOODS_LINE_GID),
        ]}

        self.queue._luumos_shopify_flag_fulfilled_pickings(self.instance, order, body)

        self.assertEqual(picking.luumos_shopify_fulfillment_id, FULFILLMENT_GID)

    def test_webhook_numeric_line_id_matches(self):
        order = self._goods_order()
        picking = self._delivery(order)
        body = {'fulfillments': [{'id': FULFILLMENT_GID, 'status': 'success',
                                  'line_items': [{'id': 7700112233, 'quantity': 1}]}]}

        self.queue._luumos_shopify_flag_fulfilled_pickings(self.instance, order, body)

        self.assertEqual(picking.luumos_shopify_fulfillment_id, FULFILLMENT_GID)

    def test_one_fulfillment_is_linked_to_one_delivery_only(self):
        """Two open deliveries and a fulfillment without line items: the first
        delivery takes it, the second stays free, and nothing raises."""
        order = self._goods_order()
        first = self._delivery(order)
        second = first.copy()
        self.assertEqual(len(self._delivery(order)), 2)

        self.queue._luumos_shopify_flag_fulfilled_pickings(
            self.instance, order,
            {'fulfillments': [{'id': FULFILLMENT_GID, 'status': 'success'}]})

        stamped = self._delivery(order).filtered('luumos_shopify_fulfillment_id')
        self.assertEqual(len(stamped), 1)
        self.assertIn(second, self._delivery(order))
