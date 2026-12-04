# -*- coding: utf-8 -*-
"""Unit tests for the fulfillment outbound handler + split.

No network: the instance's ``_luumos_shopify_get_client`` is patched to a fake client
whose ``execute`` dispatches on the query string (fulfillment-orders fetch vs
``fulfillmentCreateV2`` vs ``fulfillmentOrderSplit``) and returns canned Admin
GraphQL responses. We assert the business rules:

* a validated picking produces one ``fulfillmentCreateV2`` whose
  ``lineItemsByFulfillmentOrder`` targets the matched FulfillmentOrderLineItem,
* tracking (number/url/company) is built from the picking's carrier,
* the fulfillment GID is written to the picking + ``luumos.shopify.external.id``,
* a partial picking only fulfils the shipped quantity (capped at remaining),
* a picking with no Shopify order mapping is a clean no-op (never raises),
* userErrors dead-letter the line,
* ``action_split_transfer`` mirrors the split via ``fulfillmentOrderSplit`` and
  rewrites the backorder's fulfillment-order GID,
* the backorder path: two pickings on one order build two disjoint
  fulfillments, each scoped to its own subset (the split falls out per-picking),
* ``action_luumos_shopify_merge_fulfillment_orders`` folds two un-shipped deliveries'
  fulfillment orders into one via ``fulfillmentOrderMerge`` and repoints them,
* merge is refused (``UserError``, no call) once any delivery is already
  fulfilled — a Fulfillment is immutable and cannot be merged on Shopify,
* a shipment Shopify already has is adopted, never created twice: by
  tracking number, or as a fully fulfilled order's one unclaimed fulfillment;
  one another delivery carries is skipped, and a replacement never guesses.
"""
from odoo.tests import TransactionCase, tagged

from odoo.exceptions import UserError

from odoo.addons.shopify_connector_by_luumos.services.graphql_ops.fulfillment import (
    FULFILLMENT_CREATE,
    FULFILLMENT_ORDERS_QUERY,
    FULFILLMENT_ORDER_MERGE,
    FULFILLMENT_ORDER_SPLIT,
)
from .sale_link import sale_line_for

ORDER_GID = 'gid://shopify/Order/5009999999999'
VARIANT_GID = 'gid://shopify/ProductVariant/45009999999999'
VARIANT_GID_2 = 'gid://shopify/ProductVariant/45009999999998'
FO_GID = 'gid://shopify/FulfillmentOrder/6009999999999'
FOLI_GID = 'gid://shopify/FulfillmentOrderLineItem/7009999999999'
FOLI_GID_2 = 'gid://shopify/FulfillmentOrderLineItem/7009999999998'
FULFILLMENT_GID = 'gid://shopify/Fulfillment/8009999999999'
FULFILLMENT_GID_2 = 'gid://shopify/Fulfillment/8009999999998'
REMAINING_FO_GID = 'gid://shopify/FulfillmentOrder/6009999999900'
MERGED_FO_GID = 'gid://shopify/FulfillmentOrder/6009999999911'


class _FakeClient:
    """Records executed (query, variables) and returns canned responses."""

    def __init__(self, fo_response, create_response=None, split_response=None,
                 merge_response=None):
        self._fo_response = fo_response
        self._create_response = create_response or {}
        self._split_response = split_response or {}
        self._merge_response = merge_response or {}
        self.calls = []

    def execute(self, query, variables=None, **kwargs):
        self.calls.append((query, variables))
        if 'fulfillmentOrderSplit' in query:
            return self._split_response
        if 'fulfillmentOrderMerge' in query:
            return self._merge_response
        if 'fulfillmentCreateV2' in query:
            return self._create_response
        # default: the order → fulfillmentOrders fetch
        return self._fo_response


SHOPIFY_GID = 'gid://shopify/Fulfillment/8000000000824'


def _with_fulfillments(response, *fulfillments):
    response['data']['order']['fulfillments'] = list(fulfillments)
    return response


def _fulfillment(gid=SHOPIFY_GID, tracking=None, status='SUCCESS'):
    return {'id': gid, 'status': status,
            'trackingInfo': [{'number': tracking}] if tracking else []}


def _fo_response(remaining=2, total=2, extra_line=False):
    nodes_line_items = [{
        'id': FOLI_GID,
        'remainingQuantity': remaining,
        'totalQuantity': total,
        'lineItem': {'id': 'gid://shopify/LineItem/1', 'sku': 'FF-SKU-1',
                     'variant': {'id': VARIANT_GID}},
    }]
    if extra_line:
        nodes_line_items.append({
            'id': FOLI_GID_2,
            'remainingQuantity': 3,
            'totalQuantity': 3,
            'lineItem': {'id': 'gid://shopify/LineItem/2', 'sku': 'FF-SKU-2',
                         'variant': {'id': VARIANT_GID_2}},
        })
    return {'data': {'order': {'id': ORDER_GID, 'name': '#9001',
        'fulfillmentOrders': {'nodes': [{
            'id': FO_GID, 'status': 'OPEN', 'requestStatus': 'UNSUBMITTED',
            'assignedLocation': {'location': {'id': 'gid://shopify/Location/1', 'name': 'Main'}},
            'lineItems': {'nodes': nodes_line_items},
        }]}}},
        'extensions': {'cost': {'actualQueryCost': 5}}}


def _create_response(user_errors=None, fid=FULFILLMENT_GID):
    return {'data': {'fulfillmentCreateV2': {
        'fulfillment': {'id': fid, 'status': 'SUCCESS',
                        'trackingInfo': [{'number': 'TN123', 'url': 'https://track/TN123',
                                          'company': 'DHL'}]},
        'userErrors': user_errors or [],
    }}, 'extensions': {'cost': {'actualQueryCost': 10}}}


def _fo_response_two_fos():
    """Two open fulfillment orders on one order — the pre-merge shape.

    FO_GID owes 2 of product (FF-SKU-1); REMAINING_FO_GID owes 3 of product2
    (FF-SKU-2). Mirrors two sibling deliveries each mapped to its own FO.
    """
    return {'data': {'order': {'id': ORDER_GID, 'name': '#9001',
        'fulfillmentOrders': {'nodes': [
            {'id': FO_GID, 'status': 'OPEN', 'requestStatus': 'UNSUBMITTED',
             'assignedLocation': {'location': {'id': 'gid://shopify/Location/1', 'name': 'Main'}},
             'lineItems': {'nodes': [{
                 'id': FOLI_GID, 'remainingQuantity': 2, 'totalQuantity': 2,
                 'lineItem': {'id': 'gid://shopify/LineItem/1', 'sku': 'FF-SKU-1',
                              'variant': {'id': VARIANT_GID}}}]}},
            {'id': REMAINING_FO_GID, 'status': 'OPEN', 'requestStatus': 'UNSUBMITTED',
             'assignedLocation': {'location': {'id': 'gid://shopify/Location/1', 'name': 'Main'}},
             'lineItems': {'nodes': [{
                 'id': FOLI_GID_2, 'remainingQuantity': 3, 'totalQuantity': 3,
                 'lineItem': {'id': 'gid://shopify/LineItem/2', 'sku': 'FF-SKU-2',
                              'variant': {'id': VARIANT_GID_2}}}]}},
        ]}}},
        'extensions': {'cost': {'actualQueryCost': 5}}}


def _merge_response(user_errors=None):
    return {'data': {'fulfillmentOrderMerge': {
        'fulfillmentOrderMerges': [{
            'fulfillmentOrder': {'id': MERGED_FO_GID, 'status': 'OPEN',
                'lineItems': {'nodes': [
                    {'id': FOLI_GID, 'totalQuantity': 2, 'remainingQuantity': 2,
                     'lineItem': {'id': 'gid://shopify/LineItem/1', 'sku': 'FF-SKU-1',
                                  'variant': {'id': VARIANT_GID}}},
                    {'id': FOLI_GID_2, 'totalQuantity': 3, 'remainingQuantity': 3,
                     'lineItem': {'id': 'gid://shopify/LineItem/2', 'sku': 'FF-SKU-2',
                                  'variant': {'id': VARIANT_GID_2}}},
                ]}}}],
        'userErrors': user_errors or [],
    }}, 'extensions': {'cost': {'actualQueryCost': 8}}}


def _split_response():
    return {'data': {'fulfillmentOrderSplit': {
        'fulfillmentOrderSplits': [{
            'fulfillmentOrder': {'id': FO_GID,
                'lineItems': {'nodes': [{'id': FOLI_GID, 'totalQuantity': 1}]}},
            'remainingFulfillmentOrder': {'id': REMAINING_FO_GID,
                'lineItems': {'nodes': [{'id': FOLI_GID_2, 'totalQuantity': 1}]}},
        }],
        'userErrors': [],
    }}, 'extensions': {'cost': {'actualQueryCost': 8}}}


@tagged('post_install', '-at_install')
class TestLuumosShopifyFulfillment(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.company = cls.env.company
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Fulfillment Test Shop',
            'company_id': cls.company.id,
            'luumos_shopify_shop_domain': 'fulfillment-test.myshopify.com',
            'luumos_shopify_currency_code': 'CHF',
        })
        # Enable the fulfillment sync flag so the enqueue hook would fire.
        cls.env['ir.config_parameter'].sudo().set_param(
            'shopify_connector_by_luumos.sync_fulfillment', '1')

        cls.queue = cls.env['luumos.shopify.fulfillment.queue'].create({
            'luumos_shopify_instance_id': cls.instance.id,
        })
        cls.Mapper = cls.env['luumos.shopify.external.id']

        # Product + mapped variant.
        cls.product = cls.env['product.product'].create({
            'name': 'Fulfil Test Widget',
            'default_code': 'FF-SKU-1',
            'type': 'consu',
        })
        cls.Mapper._luumos_shopify_set(cls.instance, cls.product, 'variant', VARIANT_GID)
        cls.product2 = cls.env['product.product'].create({
            'name': 'Fulfil Test Widget 2',
            'default_code': 'FF-SKU-2',
            'type': 'consu',
        })
        cls.Mapper._luumos_shopify_set(cls.instance, cls.product2, 'variant', VARIANT_GID_2)

        # Carrier with a Shopify override name + tracking template.
        cls.carrier_product = cls.env['product.product'].create({
            'name': 'DHL Delivery', 'type': 'service',
        })
        cls.carrier = cls.env['delivery.carrier'].create({
            'name': 'DHL Odoo',
            'delivery_type': 'fixed',
            'product_id': cls.carrier_product.id,
            'luumos_shopify_carrier_name': 'DHL',
        })

        cls.partner = cls.env['res.partner'].create({'name': 'Fulfil Customer'})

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

    def _make_picking(self, order, qty=2, done=True, with_tracking=True, product=None):
        product = product or self.product
        picking_type = self.env.ref('stock.picking_type_out')
        picking = self.env['stock.picking'].create({
            'partner_id': self.partner.id,
            'picking_type_id': picking_type.id,
            'location_id': self.env.ref('stock.stock_location_stock').id,
            'location_dest_id': self.env.ref('stock.stock_location_customers').id,
            'sale_id': order.id,
            'carrier_id': self.carrier.id if with_tracking else False,
            'carrier_tracking_ref': 'TN123' if with_tracking else False,
        })
        move = self.env['stock.move'].create({
            'product_id': product.id,
            'product_uom_qty': qty,
            'product_uom': product.uom_id.id,
            'picking_id': picking.id,
            'location_id': picking.location_id.id,
            'location_dest_id': picking.location_dest_id.id,
            # Odoo 19 links a transfer to its order through its moves.
            'sale_line_id': sale_line_for(order, product).id,
        })
        if done:
            picking.action_confirm()
            move.quantity = qty
            move.picked = True
            # Force state to done without the backorder wizard.
            picking.with_context(skip_backorder=True, skip_sms=True).button_validate()
        return picking, move

    def _make_line(self, picking):
        return self.env['luumos.shopify.fulfillment.queue.line'].create({
            'luumos_shopify_queue_id': self.queue.id,
            'luumos_shopify_instance_id': self.instance.id,
            'entity_type': 'fulfillment',
            'direction': 'outbound',
            'res_model': 'stock.picking',
            'res_id': picking.id,
        })

    def _patch_client(self, client):
        self.patch(type(self.instance), '_luumos_shopify_get_client', lambda _self: client)

    # -- tests ---------------------------------------------------------- #

    def test_outbound_creates_fulfillment_with_tracking(self):
        order = self._make_order()
        picking, _move = self._make_picking(order, qty=2)
        line = self._make_line(picking)
        client = _FakeClient(_fo_response(), _create_response())
        self._patch_client(client)

        result = line._process_outbound()

        self.assertIn('actual_cost', result)
        # Fulfillment GID written back to picking + mapping.
        self.assertEqual(picking.luumos_shopify_fulfillment_id, FULFILLMENT_GID)
        self.assertEqual(picking.luumos_shopify_fulfillment_order_id, FO_GID)
        self.assertEqual(
            self.Mapper._luumos_shopify_resolve(self.instance, 'fulfillment', FULFILLMENT_GID),
            picking)

        # Inspect the create call variables.
        create_calls = [v for q, v in client.calls if q == FULFILLMENT_CREATE]
        self.assertEqual(len(create_calls), 1, 'exactly one fulfillmentCreateV2')
        fulfillment = create_calls[0]['fulfillment']
        groups = fulfillment['lineItemsByFulfillmentOrder']
        self.assertEqual(groups[0]['fulfillmentOrderId'], FO_GID)
        self.assertEqual(groups[0]['fulfillmentOrderLineItems'],
                         [{'id': FOLI_GID, 'quantity': 2}])
        # No carrier_tracking_url on the picking and no template on the carrier,
        # so trackingInfo carries number + company only.
        self.assertEqual(fulfillment['trackingInfo'],
                         {'number': 'TN123', 'company': 'DHL'})

    def test_the_customer_gets_the_shipping_email_by_default(self):
        """Fulfillments notify the customer by default (notifyCustomer=True)."""
        self.assertTrue(self.instance.luumos_shopify_notify_customer)
        order = self._make_order()
        picking, _move = self._make_picking(order, qty=2)
        line = self._make_line(picking)
        client = _FakeClient(_fo_response(), _create_response())
        self._patch_client(client)

        line._process_outbound()

        fulfillment = [v for q, v in client.calls if q == FULFILLMENT_CREATE][0]['fulfillment']
        self.assertIs(fulfillment['notifyCustomer'], True)

    def test_the_shipping_email_can_be_switched_off(self):
        self.instance.luumos_shopify_notify_customer = False
        order = self._make_order()
        picking, _move = self._make_picking(order, qty=2)
        line = self._make_line(picking)
        client = _FakeClient(_fo_response(), _create_response())
        self._patch_client(client)

        line._process_outbound()

        fulfillment = [v for q, v in client.calls if q == FULFILLMENT_CREATE][0]['fulfillment']
        self.assertIs(fulfillment['notifyCustomer'], False)

    def test_partial_picking_caps_at_remaining(self):
        """Ship qty 5 but FO only owes 2 → fulfil 2."""
        order = self._make_order()
        picking, _move = self._make_picking(order, qty=5)
        line = self._make_line(picking)
        client = _FakeClient(_fo_response(remaining=2, total=2), _create_response())
        self._patch_client(client)

        line._process_outbound()

        fulfillment = [v for q, v in client.calls if q == FULFILLMENT_CREATE][0]['fulfillment']
        items = fulfillment['lineItemsByFulfillmentOrder'][0]['fulfillmentOrderLineItems']
        self.assertEqual(items, [{'id': FOLI_GID, 'quantity': 2}],
                         'quantity capped at the FO remainingQuantity')

    def test_no_order_mapping_is_noop(self):
        """A picking whose order isn't on Shopify completes cleanly (no raise)."""
        order = self._make_order(mapped=False)
        picking, _move = self._make_picking(order, qty=2)
        line = self._make_line(picking)
        client = _FakeClient(_fo_response(), _create_response())
        self._patch_client(client)

        result = line._process_outbound()

        self.assertEqual(result['actual_cost'], 0)
        self.assertFalse(picking.luumos_shopify_fulfillment_id)
        # No GraphQL call was made at all (order gid resolved to False first).
        self.assertEqual(client.calls, [])

    def test_already_fulfilled_is_skipped(self):
        order = self._make_order()
        picking, _move = self._make_picking(order, qty=2)
        picking.luumos_shopify_fulfillment_id = 'gid://shopify/Fulfillment/existing'
        line = self._make_line(picking)
        client = _FakeClient(_fo_response(), _create_response())
        self._patch_client(client)

        result = line._process_outbound()

        self.assertEqual(result['actual_cost'], 0)
        self.assertEqual(client.calls, [], 'no calls for an already-fulfilled picking')

    def test_user_errors_raise(self):
        order = self._make_order()
        picking, _move = self._make_picking(order, qty=2)
        line = self._make_line(picking)
        client = _FakeClient(
            _fo_response(),
            _create_response(user_errors=[{'field': ['fulfillment'], 'message': 'boom'}]))
        self._patch_client(client)

        with self.assertRaises(Exception):
            line._process_outbound()
        self.assertFalse(picking.luumos_shopify_fulfillment_id)

    def test_no_matching_fo_line_skips(self):
        """A move whose variant isn't among the FO lines → nothing fulfilled."""
        order = self._make_order()
        # Ship product2, but the FO only has product (FF-SKU-1 / VARIANT_GID).
        picking, _move = self._make_picking(order, qty=2, product=self.product2)
        # Remove the variant mapping + SKU so no match is possible.
        self.product2.default_code = False
        self.Mapper.search([
            ('external_id', '=', VARIANT_GID_2)]).unlink()
        line = self._make_line(picking)
        client = _FakeClient(_fo_response(), _create_response())
        self._patch_client(client)

        result = line._process_outbound()

        # FO fetched (cost 5) but no create posted.
        self.assertFalse(picking.luumos_shopify_fulfillment_id)
        self.assertNotIn(FULFILLMENT_CREATE, [q for q, _v in client.calls])

    def test_action_split_transfer_mirrors_shopify(self):
        """Splitting a picking calls fulfillmentOrderSplit + rewrites backorder GID."""
        order = self._make_order()
        # Un-validated picking with FO GID set, demand 3, done 1 → split.
        picking, move = self._make_picking(order, qty=3, done=False)
        picking.luumos_shopify_fulfillment_order_id = FO_GID
        picking.luumos_shopify_instance_id = self.instance.id
        picking.action_confirm()
        move.quantity = 1  # ship 1 of 3 → the rest goes to a backorder
        move.picked = True

        client = _FakeClient(
            _fo_response(remaining=3, total=3),
            split_response=_split_response())
        self._patch_client(client)

        picking.action_split_transfer()

        backorder = picking.backorder_ids
        self.assertTrue(backorder, 'a backorder was created')
        self.assertEqual(backorder.luumos_shopify_fulfillment_order_id, REMAINING_FO_GID,
                         'backorder rewritten to the remaining fulfillment order')
        self.assertEqual(
            self.Mapper._luumos_shopify_resolve(self.instance, 'fulfillment_order', REMAINING_FO_GID),
            backorder)
        # The split mutation was actually called.
        self.assertIn(FULFILLMENT_ORDER_SPLIT, [q for q, _v in client.calls])

    def test_backorder_second_picking_fulfils_remaining(self):
        """Two pickings on one order → two disjoint fulfillments (the split).

        This is the backorder path (the common Odoo split): the first delivery
        ships a subset and creates a fulfillment for exactly that subset; the
        second (backorder) delivery ships the remainder and creates its OWN
        second fulfillment for exactly the remaining quantity — never the whole
        order. Each picking's fulfillmentCreateV2 is scoped to that picking's
        moves, capped at what the FulfillmentOrder still owes.
        """
        order = self._make_order()

        # First delivery ships 2 (of an order of 5). FO still owes 2 here.
        picking1, _m1 = self._make_picking(order, qty=2)
        line1 = self._make_line(picking1)
        client1 = _FakeClient(_fo_response(remaining=2, total=2), _create_response())
        self._patch_client(client1)
        line1._process_outbound()

        create1 = [v for q, v in client1.calls if q == FULFILLMENT_CREATE][0]['fulfillment']
        self.assertEqual(
            create1['lineItemsByFulfillmentOrder'][0]['fulfillmentOrderLineItems'],
            [{'id': FOLI_GID, 'quantity': 2}],
            'first picking fulfils only its own 2 units (a subset, not the order)')
        self.assertEqual(picking1.luumos_shopify_fulfillment_id, FULFILLMENT_GID)

        # Second (backorder) delivery ships the remaining 3. The FO now owes 3.
        picking2, _m2 = self._make_picking(order, qty=3)
        line2 = self._make_line(picking2)
        client2 = _FakeClient(_fo_response(remaining=3, total=3),
                              _create_response(fid=FULFILLMENT_GID_2))
        self._patch_client(client2)
        line2._process_outbound()

        create2 = [v for q, v in client2.calls if q == FULFILLMENT_CREATE][0]['fulfillment']
        self.assertEqual(
            create2['lineItemsByFulfillmentOrder'][0]['fulfillmentOrderLineItems'],
            [{'id': FOLI_GID, 'quantity': 3}],
            'backorder picking fulfils only the remaining 3 units — its own subset')
        # A DISTINCT second fulfillment — the split is represented by two
        # fulfillments, not one fulfillment covering the whole order.
        self.assertEqual(picking2.luumos_shopify_fulfillment_id, FULFILLMENT_GID_2)
        self.assertNotEqual(picking1.luumos_shopify_fulfillment_id, picking2.luumos_shopify_fulfillment_id)

    def test_merge_combines_two_fulfillment_orders(self):
        """Two un-shipped deliveries of one order → one merged fulfillment order.

        The symmetric counterpart of the split: fulfillmentOrderMerge folds the
        two open fulfillment orders into one and every picking is repointed to
        the merged FO GID.
        """
        order = self._make_order()
        picking_a, _ma = self._make_picking(order, qty=2, done=False)
        picking_b, _mb = self._make_picking(order, qty=3, done=False, product=self.product2)
        picking_a.write({'luumos_shopify_instance_id': self.instance.id,
                         'luumos_shopify_fulfillment_order_id': FO_GID})
        picking_b.write({'luumos_shopify_instance_id': self.instance.id,
                         'luumos_shopify_fulfillment_order_id': REMAINING_FO_GID})
        # Pre-existing per-picking FO mappings (as the outbound handler writes) so
        # the merge exercises the stale-row cleanup on the sibling.
        self.Mapper._luumos_shopify_set(self.instance, picking_a, 'fulfillment_order', FO_GID)
        self.Mapper._luumos_shopify_set(self.instance, picking_b, 'fulfillment_order', REMAINING_FO_GID)

        client = _FakeClient(_fo_response_two_fos(), merge_response=_merge_response())
        self._patch_client(client)

        (picking_a | picking_b).action_luumos_shopify_merge_fulfillment_orders()

        # Both deliveries now carry the single merged fulfillment order GID.
        self.assertEqual(picking_a.luumos_shopify_fulfillment_order_id, MERGED_FO_GID)
        self.assertEqual(picking_b.luumos_shopify_fulfillment_order_id, MERGED_FO_GID)
        # The external.id mapping (unique per FO GID) points at the primary
        # picking; the sibling's stale FO row is cleared.
        self.assertEqual(
            self.Mapper._luumos_shopify_resolve(self.instance, 'fulfillment_order', MERGED_FO_GID),
            picking_a)
        self.assertFalse(self.Mapper.search([
            ('res_model', '=', 'stock.picking'), ('res_id', '=', picking_b.id),
            ('external_type', '=', 'fulfillment_order')]))
        # The merge mutation was called with two mergeIntents (one per source FO).
        merge_calls = [v for q, v in client.calls if q == FULFILLMENT_ORDER_MERGE]
        self.assertEqual(len(merge_calls), 1)
        intents = merge_calls[0]['fulfillmentOrderMergeInputs'][0]['mergeIntents']
        self.assertEqual({i['fulfillmentOrderId'] for i in intents},
                         {FO_GID, REMAINING_FO_GID})

    def test_merge_refused_when_already_fulfilled(self):
        """A shipped fulfillment cannot be merged — Shopify has no fulfillmentMerge.

        The immutability guard: if any selected delivery already carries a
        luumos_shopify_fulfillment_id, the merge is refused with a UserError and NO
        GraphQL call is made (never a lossy cancel+recreate).
        """
        order = self._make_order()
        picking_a, _ma = self._make_picking(order, qty=2, done=False)
        picking_b, _mb = self._make_picking(order, qty=3, done=False, product=self.product2)
        picking_a.write({'luumos_shopify_instance_id': self.instance.id,
                         'luumos_shopify_fulfillment_order_id': FO_GID,
                         'luumos_shopify_fulfillment_id': FULFILLMENT_GID})
        picking_b.write({'luumos_shopify_instance_id': self.instance.id,
                         'luumos_shopify_fulfillment_order_id': REMAINING_FO_GID})

        client = _FakeClient(_fo_response_two_fos(), merge_response=_merge_response())
        self._patch_client(client)

        with self.assertRaises(UserError):
            (picking_a | picking_b).action_luumos_shopify_merge_fulfillment_orders()
        self.assertEqual(client.calls, [], 'no merge attempted once a fulfillment exists')

    # -- adopting an existing fulfillment ----------------------- #

    def _run(self, picking, response):
        client = _FakeClient(response, _create_response())
        self._patch_client(client)
        self._make_line(picking)._process_outbound()
        return client

    def _created(self, client):
        return [q for q, _v in client.calls if q == FULFILLMENT_CREATE]

    def test_a_shipment_with_its_tracking_on_shopify_is_adopted(self):
        picking, _move = self._make_picking(self._make_order())
        client = self._run(picking, _with_fulfillments(
            _fo_response(), _fulfillment(tracking=' tn123 ')))

        self.assertFalse(self._created(client), 'nothing is sent to Shopify')
        self.assertEqual(picking.luumos_shopify_fulfillment_id, SHOPIFY_GID)
        self.assertEqual(picking.luumos_shopify_last_status, 'adopted')
        self.assertEqual(
            self.Mapper._luumos_shopify_resolve(self.instance, 'fulfillment', SHOPIFY_GID), picking)

    def test_a_shipment_linked_to_another_delivery_is_skipped(self):
        order = self._make_order()
        other, _m = self._make_picking(order, with_tracking=False)
        other.luumos_shopify_fulfillment_id = SHOPIFY_GID
        picking, _move = self._make_picking(order)
        client = self._run(picking, _with_fulfillments(
            _fo_response(remaining=1), _fulfillment(tracking='TN123')))

        self.assertFalse(self._created(client), 'the open line is not fulfilled twice')
        self.assertFalse(picking.luumos_shopify_fulfillment_id)
        self.assertEqual(picking.luumos_shopify_last_status, 'skipped')
        self.assertIn(other.name, picking.luumos_shopify_last_error)

    def test_a_fully_fulfilled_order_hands_its_one_fulfillment_over(self):
        picking, _move = self._make_picking(self._make_order(), with_tracking=False)
        client = self._run(picking, _with_fulfillments(
            _fo_response(remaining=0), _fulfillment()))

        self.assertFalse(self._created(client))
        self.assertEqual(picking.luumos_shopify_fulfillment_id, SHOPIFY_GID)

    def test_two_unclaimed_fulfillments_are_not_guessed(self):
        picking, _move = self._make_picking(self._make_order(), with_tracking=False)
        self._run(picking, _with_fulfillments(
            _fo_response(remaining=0), _fulfillment(), _fulfillment(FULFILLMENT_GID_2)))

        self.assertFalse(picking.luumos_shopify_fulfillment_id)
        self.assertEqual(picking.luumos_shopify_last_status, 'skipped')

    def test_a_replacement_never_guesses(self):
        picking, _move = self._make_picking(self._make_order(), with_tracking=False)
        self.patch(type(picking), 'luumos_shopify_delivery_kind', 'replacement')
        self._run(picking, _with_fulfillments(_fo_response(remaining=0), _fulfillment()))

        self.assertFalse(picking.luumos_shopify_fulfillment_id)

    def test_open_lines_still_fulfil_next_to_another_shipment(self):
        picking, _move = self._make_picking(self._make_order())
        client = self._run(picking, _with_fulfillments(
            _fo_response(), _fulfillment(tracking='OTHER-TN')))

        self.assertEqual(len(self._created(client)), 1)
        self.assertEqual(picking.luumos_shopify_fulfillment_id, FULFILLMENT_GID)

    # -- Sync Missed Fulfillments: bounded by "Sweep Since" ------ #

    def _swept(self):
        swept = self.env['stock.picking']
        test = self

        def _enqueue(pickings):
            nonlocal swept
            swept |= pickings
        self.patch(type(self.env['stock.picking']), '_luumos_shopify_enqueue_fulfillment', _enqueue)
        self.env['stock.picking']._luumos_shopify_cron_sync_fulfillments()
        return swept.filtered(lambda p: p.sale_id.luumos_shopify_instance_id == test.instance)

    def test_the_sweep_leaves_an_instance_without_a_start_alone(self):
        self.instance.luumos_shopify_auto_sync_fulfillments = True
        picking, _move = self._make_picking(self._make_order(mapped=False))
        self.assertFalse(self._swept(), 'no start date: nothing historic is swept')
        self.assertFalse(picking.luumos_shopify_fulfillment_id)

    def test_the_sweep_only_takes_deliveries_since_its_start(self):
        self.instance.write({'luumos_shopify_auto_sync_fulfillments': True,
                             'luumos_shopify_fulfillment_sweep_since': '2026-11-17 00:00:00'})
        old, _m = self._make_picking(self._make_order(mapped=False))
        old.date_done = '2025-04-11 07:15:43'
        new, _m = self._make_picking(self._make_order(mapped=False))
        new.date_done = '2026-11-18 10:00:00'
        self.assertEqual(self._swept(), new)

    def test_the_sweep_needs_the_instance_flag(self):
        self.instance.write({'luumos_shopify_auto_sync_fulfillments': False,
                             'luumos_shopify_fulfillment_sweep_since': '2026-11-17 00:00:00'})
        new, _m = self._make_picking(self._make_order(mapped=False))
        new.date_done = '2026-11-18 10:00:00'
        self.assertFalse(self._swept())
