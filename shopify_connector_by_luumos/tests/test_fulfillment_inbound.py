# -*- coding: utf-8 -*-
"""Unit tests for the fulfillment INBOUND reconciliation handler.

`fulfillments/create|update` webhooks route to
``luumos.shopify.fulfillment.queue.line._process_inbound``. When a fulfillment happens on
the SHOPIFY side (a 3PL, or a merchant fulfilling in the admin) Odoo must reflect
it: mark the matching outgoing picking shipped (validate it) + write tracking. An
inbound webhook that is the ECHO of a fulfillment Odoo itself created must NOT be
re-processed (no double-validate).

Network-free: the inbound line carries the fulfillment in its payload ``body``, so
``_luumos_shopify_hydrate()`` returns it without any GraphQL call. Test 1 additionally
patches ``instance._luumos_shopify_get_client`` to raise, proving no network is touched.

Coverage:
* Shopify-originated fulfillment → picking validated (done) + tracking written +
  external.id('fulfillment') mapping recorded;
* echo of an Odoo-created fulfillment → tracking-only, picking NOT re-validated;
* no order mapping → clean no-op ({'actual_cost': 0}, nothing touched);
* fulfillments/update on a linked picking → tracking-only update.
"""
import json

from odoo.tests import TransactionCase, tagged
from .sale_link import sale_line_for

ORDER_GID = 'gid://shopify/Order/5011111111111'
VARIANT_GID = 'gid://shopify/ProductVariant/45011111111111'
FULFILLMENT_GID = 'gid://shopify/Fulfillment/8011111111111'
FULFILLMENT_GID_2 = 'gid://shopify/Fulfillment/8011111111112'


def _fulfillment_body(gid=FULFILLMENT_GID, order_gid=ORDER_GID,
                      number='TN-IN-1', url='https://track/TN-IN-1',
                      status='SUCCESS', qty=2):
    """A GraphQL-shaped fulfillment body (what _luumos_shopify_hydrate returns)."""
    return {
        'id': gid,
        'admin_graphql_api_id': gid,
        'status': status,
        'name': '#9100.1',
        'order': {'id': order_gid, 'name': '#9100'},
        'trackingInfo': [{'number': number, 'url': url, 'company': 'DHL'}],
        'fulfillmentLineItems': {'nodes': [{
            'id': 'gid://shopify/FulfillmentLineItem/1',
            'quantity': qty,
            'lineItem': {'id': 'gid://shopify/LineItem/1', 'sku': 'FI-SKU-1',
                         'name': 'Inbound Widget', 'quantity': qty,
                         'variant': {'id': VARIANT_GID}},
        }]},
    }


class _BoomClient:
    """A GraphQL client that fails loudly — proves the inbound path is offline."""

    def execute(self, query, variables=None, **kwargs):  # noqa: D401
        raise AssertionError('inbound reconciliation must not hit the network')


@tagged('post_install', '-at_install')
class TestLuumosShopifyFulfillmentInbound(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.company = cls.env.company
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Inbound Fulfillment Shop',
            'company_id': cls.company.id,
            'luumos_shopify_shop_domain': 'inbound-fulfillment.myshopify.com',
            'luumos_shopify_currency_code': 'CHF',
        })
        cls.env['ir.config_parameter'].sudo().set_param(
            'shopify_connector_by_luumos.sync_fulfillment', '1')

        cls.queue = cls.env['luumos.shopify.fulfillment.queue'].create({
            'luumos_shopify_instance_id': cls.instance.id,
        })
        cls.Mapper = cls.env['luumos.shopify.external.id']

        cls.product = cls.env['product.product'].create({
            'name': 'Inbound Widget',
            'default_code': 'FI-SKU-1',
            'type': 'consu',
        })
        cls.Mapper._luumos_shopify_set(cls.instance, cls.product, 'variant', VARIANT_GID)

        cls.carrier_product = cls.env['product.product'].create({
            'name': 'DHL Delivery (in)', 'type': 'service',
        })
        cls.carrier = cls.env['delivery.carrier'].create({
            'name': 'DHL Odoo (in)',
            'delivery_type': 'fixed',
            'product_id': cls.carrier_product.id,
            'luumos_shopify_carrier_name': 'DHL',
        })
        cls.partner = cls.env['res.partner'].create({'name': 'Inbound Customer'})

    # -- helpers -------------------------------------------------------- #

    def _make_order(self, mapped=True):
        order = self.env['sale.order'].create({
            'partner_id': self.partner.id,
            'luumos_shopify_instance_id': self.instance.id,
        })
        if mapped:
            order.luumos_shopify_external_id = ORDER_GID
            self.Mapper._luumos_shopify_set(self.instance, order, 'order', ORDER_GID)
        return order

    def _make_picking(self, order, qty=2, done=False):
        """Create an outgoing picking for the order. Confirmed but NOT validated
        unless done=True (so the inbound handler can drive it to done)."""
        picking_type = self.env.ref('stock.picking_type_out')
        picking = self.env['stock.picking'].create({
            'partner_id': self.partner.id,
            'picking_type_id': picking_type.id,
            'location_id': self.env.ref('stock.stock_location_stock').id,
            'location_dest_id': self.env.ref('stock.stock_location_customers').id,
            'sale_id': order.id,
            'carrier_id': self.carrier.id,
        })
        move = self.env['stock.move'].create({
            'product_id': self.product.id,
            'product_uom_qty': qty,
            'product_uom': self.product.uom_id.id,
            'picking_id': picking.id,
            'location_id': picking.location_id.id,
            'location_dest_id': picking.location_dest_id.id,
            # Odoo 19 links a transfer to its order through its moves.
            'sale_line_id': sale_line_for(order, self.product).id,
        })
        picking.action_confirm()
        if done:
            move.quantity = qty
            move.picked = True
            picking.with_context(skip_backorder=True, skip_sms=True).button_validate()
        return picking, move

    def _make_inbound_line(self, body):
        return self.env['luumos.shopify.fulfillment.queue.line'].create({
            'luumos_shopify_queue_id': self.queue.id,
            'luumos_shopify_instance_id': self.instance.id,
            'entity_type': 'fulfillment',
            'direction': 'inbound',
            'external_id': body.get('id'),
            'payload': json.dumps({'body': body}),
        })

    # -- tests ---------------------------------------------------------- #

    def test_shopify_originated_validates_and_writes_tracking(self):
        order = self._make_order()
        picking, _move = self._make_picking(order, qty=2, done=False)
        self.assertNotEqual(picking.state, 'done')
        line = self._make_inbound_line(_fulfillment_body())
        # Prove no network: any GraphQL call would raise.
        self.patch(type(self.instance), '_luumos_shopify_get_client', lambda _s: _BoomClient())

        result = line._process_inbound()

        self.assertIn('actual_cost', result)
        self.assertEqual(picking.state, 'done', 'picking driven to done (shipped)')
        self.assertEqual(picking.carrier_tracking_ref, 'TN-IN-1')
        self.assertEqual(picking.carrier_tracking_url, 'https://track/TN-IN-1')
        self.assertEqual(picking.luumos_shopify_fulfillment_id, FULFILLMENT_GID)
        self.assertEqual(picking.luumos_shopify_last_status, 'success')
        # external.id('fulfillment') mapping recorded.
        self.assertEqual(
            self.Mapper._luumos_shopify_resolve(self.instance, 'fulfillment', FULFILLMENT_GID),
            picking)

    def test_echo_of_odoo_fulfillment_not_revalidated(self):
        """An inbound echo of a fulfillment Odoo already created must not drive a
        picking to done again — tracking is refreshed, state is left untouched."""
        order = self._make_order()
        # Picking already carries the fulfillment stamp + mapping but is NOT done
        # (stands in for "Odoo created the fulfillment, delivery still open").
        picking, _move = self._make_picking(order, qty=2, done=False)
        picking.write({
            'luumos_shopify_instance_id': self.instance.id,
            'luumos_shopify_fulfillment_id': FULFILLMENT_GID,
        })
        self.Mapper._luumos_shopify_set(self.instance, picking, 'fulfillment', FULFILLMENT_GID)
        state_before = picking.state

        # Echo with a CHANGED tracking number.
        body = _fulfillment_body(number='TN-ECHO', url='https://track/TN-ECHO')
        line = self._make_inbound_line(body)
        result = line._process_inbound()

        self.assertIn('actual_cost', result)
        self.assertEqual(picking.state, state_before,
                         'echo did NOT re-validate the picking')
        self.assertNotEqual(picking.state, 'done')
        # Tracking refreshed on the already-linked picking.
        self.assertEqual(picking.carrier_tracking_ref, 'TN-ECHO')
        # No second picking was driven to done for the same order.
        done_pickings = self.env['stock.picking'].search([
            ('sale_id', '=', order.id), ('state', '=', 'done')])
        self.assertFalse(done_pickings)

    def test_no_order_mapping_is_noop(self):
        """A fulfillment whose order isn't on Odoo completes cleanly (no raise,
        nothing touched)."""
        order = self._make_order(mapped=False)
        picking, _move = self._make_picking(order, qty=2, done=False)
        # Body references an order GID that maps to no Odoo order.
        line = self._make_inbound_line(_fulfillment_body(order_gid=ORDER_GID))
        self.patch(type(self.instance), '_luumos_shopify_get_client', lambda _s: _BoomClient())

        result = line._process_inbound()

        self.assertEqual(result['actual_cost'], 0)
        self.assertNotEqual(picking.state, 'done', 'picking untouched')
        self.assertFalse(picking.luumos_shopify_fulfillment_id)
        self.assertFalse(
            self.Mapper._luumos_shopify_resolve(self.instance, 'fulfillment', FULFILLMENT_GID))

    def test_tracking_only_update_on_linked_picking(self):
        """fulfillments/update on an already-linked (done) picking → tracking-only."""
        order = self._make_order()
        picking, _move = self._make_picking(order, qty=2, done=True)
        picking.write({
            'luumos_shopify_instance_id': self.instance.id,
            'luumos_shopify_fulfillment_id': FULFILLMENT_GID,
            'carrier_tracking_ref': 'TN-OLD',
        })
        self.Mapper._luumos_shopify_set(self.instance, picking, 'fulfillment', FULFILLMENT_GID)
        self.assertEqual(picking.state, 'done')

        body = _fulfillment_body(number='TN-UPD', url='https://track/TN-UPD')
        line = self._make_inbound_line(body)
        result = line._process_inbound()

        self.assertIn('actual_cost', result)
        self.assertEqual(picking.state, 'done', 'still done, not re-processed')
        self.assertEqual(picking.carrier_tracking_ref, 'TN-UPD',
                         'tracking updated in place')
        self.assertEqual(picking.carrier_tracking_url, 'https://track/TN-UPD')


VARIANT_GID_M = 'gid://shopify/ProductVariant/45011111111112'
LINE_GID_L = 'gid://shopify/LineItem/20000000000874'
LINE_GID_M = 'gid://shopify/LineItem/20000000000875'


@tagged('post_install', '-at_install')
class TestLuumosShopifyInboundPicksTheRightDelivery(TestLuumosShopifyFulfillmentInbound):
    """A split order must not have a fulfillment reflected onto the wrong half.

    Scenario: the order was split into an L delivery and an M backorder. The L
    was validated first, so it dropped out of the candidate set, and the
    returning `fulfillments/create` for the L — whose only line item was the L —
    was reflected onto the M and drove it to done. Goods that were never shipped
    were marked delivered.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.product_m = cls.env['product.product'].create({
            'name': 'Inbound Widget (M)',
            'default_code': 'FI-SKU-M',
            'type': 'consu',
        })
        cls.Mapper._luumos_shopify_set(cls.instance, cls.product_m, 'variant', VARIANT_GID_M)

    def _make_line_picking(self, order, product, line_gid, qty=1):
        """An open outgoing picking whose move carries a stamped Shopify line."""
        sol = self.env['sale.order.line'].create({
            'order_id': order.id,
            'product_id': product.id,
            'product_uom_qty': qty,
            'price_unit': 75.0,
            'luumos_shopify_line_id': line_gid,
        })
        picking, move = self._make_picking(order, qty=qty)
        move.product_id = product
        move.sale_line_id = sol.id
        return picking, move

    def _fulfillment_for(self, line_gid, variant_gid, sku, qty=1):
        body = _fulfillment_body(qty=qty)
        body['fulfillmentLineItems'] = {'nodes': [{
            'id': 'gid://shopify/FulfillmentLineItem/99',
            'quantity': qty,
            'lineItem': {'id': line_gid, 'sku': sku, 'name': 'Helen Jumpsuit',
                         'quantity': qty, 'variant': {'id': variant_gid}},
        }]}
        return body

    def test_the_fulfillment_lands_on_the_delivery_holding_its_line(self):
        order = self._make_order()
        picking_l, _ = self._make_line_picking(order, self.product, LINE_GID_L)
        picking_m, _ = self._make_line_picking(order, self.product_m, LINE_GID_M)

        line = self._make_inbound_line(
            self._fulfillment_for(LINE_GID_M, VARIANT_GID_M, 'FI-SKU-M'))
        line._process_inbound()

        self.assertEqual(picking_m.state, 'done',
                         'the delivery holding the fulfilled line is the one validated')
        self.assertEqual(picking_m.luumos_shopify_fulfillment_id, FULFILLMENT_GID)
        self.assertNotEqual(picking_l.state, 'done',
                            'the other half of the split must not be touched')
        self.assertFalse(picking_l.luumos_shopify_fulfillment_id)

    def test_goods_in_no_open_delivery_are_never_reflected_anywhere(self):
        """The split shape: the L shipped and is done; only the M is open."""
        order = self._make_order()
        picking_m, _ = self._make_line_picking(order, self.product_m, LINE_GID_M)

        line = self._make_inbound_line(
            self._fulfillment_for(LINE_GID_L, VARIANT_GID, 'FI-SKU-1'))
        line._process_inbound()

        self.assertNotEqual(picking_m.state, 'done',
                            'a fulfillment for goods this delivery does not hold '
                            'must never drive it to done')
        self.assertFalse(picking_m.luumos_shopify_fulfillment_id)

    def test_a_body_without_line_items_never_guesses_between_two_deliveries(self):
        order = self._make_order()
        picking_a, _ = self._make_line_picking(order, self.product, LINE_GID_L)
        picking_b, _ = self._make_line_picking(order, self.product_m, LINE_GID_M)

        body = _fulfillment_body()
        body.pop('fulfillmentLineItems')
        self._make_inbound_line(body)._process_inbound()

        self.assertNotEqual(picking_a.state, 'done')
        self.assertNotEqual(picking_b.state, 'done')

    def test_a_single_open_delivery_still_reconciles_from_a_thin_body(self):
        order = self._make_order()
        picking, _ = self._make_line_picking(order, self.product, LINE_GID_L)

        body = _fulfillment_body()
        body.pop('fulfillmentLineItems')
        self._make_inbound_line(body)._process_inbound()

        self.assertEqual(picking.state, 'done',
                         'with one candidate there is nothing to get wrong')

    def test_an_unstamped_line_still_matches_on_its_variant(self):
        """Migrated orders predate the line-id stamp — the variant carries them."""
        order = self._make_order()
        picking_l, _ = self._make_line_picking(order, self.product, False)
        picking_m, _ = self._make_line_picking(order, self.product_m, False)

        line = self._make_inbound_line(
            self._fulfillment_for(LINE_GID_M, VARIANT_GID_M, 'FI-SKU-M'))
        line._process_inbound()

        self.assertEqual(picking_m.state, 'done')
        self.assertNotEqual(picking_l.state, 'done')
