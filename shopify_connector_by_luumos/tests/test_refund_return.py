# -*- coding: utf-8 -*-
"""Unit tests for the refund + return inbound handlers and cancel→credit note.

``_luumos_shopify_hydrate`` is monkeypatched to return inline fixture dicts, so these run
with NO network / no live client. They assert the business rules:

Refund:
* a Shopify refund reverses the order's posted invoice into a posted credit note,
* the credit note is mapped via external.id ('refund') so replays are idempotent,
* a refund whose order has no posted invoice RAISES (retryable — self-heals),
* the multi-gateway split total is summed (reconciliation logs, never crashes).

Return:
* a Shopify return builds one incoming picking into the mapped return location,
* one stock.move per return line, product resolved via the pre-mapped variant,
* the return is mapped via external.id ('return') so replays are idempotent,
* a missing return-location mapping RAISES (retryable).

Cancel:
* ``sale.order._luumos_shopify_cancel_to_credit_note`` cancels the order and reverses its
  posted invoice into a posted credit note.

Every queue line create first creates its queue HEADER (luumos_shopify_queue_id required).
"""
import json

from odoo.tests import TransactionCase, tagged


ORDER_GID = 'gid://shopify/Order/5001234567890'
CUSTOMER_GID = 'gid://shopify/Customer/7001234567890'
VARIANT_GID = 'gid://shopify/ProductVariant/45001234567890'
LINE_ITEM_GID = 'gid://shopify/LineItem/11112222333'
REFUND_GID = 'gid://shopify/Refund/6001234567890'
RETURN_GID = 'gid://shopify/Return/8001234567890'
FULFILL_LINE_GID = 'gid://shopify/FulfillmentLineItem/22223333444'


def _refund_fixture():
    """Inline dict mirroring the REFUND_HYDRATE `refund` shape."""
    return {
        'id': REFUND_GID,
        'legacyResourceId': '6001234567890',
        'note': 'Customer returned one beanie',
        'createdAt': '2026-07-01T10:00:00Z',
        'order': {'id': ORDER_GID, 'legacyResourceId': '5001234567890', 'name': '#1042'},
        'totalRefundedSet': {'shopMoney': {'amount': '27.66', 'currencyCode': 'CHF'}},
        'transactions': {'nodes': [
            {'id': 'gid://shopify/OrderTransaction/1', 'gateway': 'shopify_payments',
             'kind': 'REFUND', 'status': 'SUCCESS',
             'amountSet': {'shopMoney': {'amount': '27.66', 'currencyCode': 'CHF'}}},
        ]},
        'refundLineItems': {'nodes': [
            {'quantity': 1, 'restockType': 'RETURN', 'restocked': True,
             'location': {'id': 'gid://shopify/Location/1', 'name': 'Main'},
             'priceSet': {'shopMoney': {'amount': '27.66', 'currencyCode': 'CHF'}},
             'subtotalSet': {'shopMoney': {'amount': '27.66', 'currencyCode': 'CHF'}},
             'totalTaxSet': {'shopMoney': {'amount': '0.00', 'currencyCode': 'CHF'}},
             'lineItem': {'id': LINE_ITEM_GID, 'name': 'Merino Wool Beanie',
                          'sku': 'BEANIE-CHR',
                          'variant': {'id': VARIANT_GID, 'sku': 'BEANIE-CHR', 'barcode': None}}},
        ]},
        'refundShippingLines': {'nodes': []},
    }


def _return_fixture():
    """Inline dict mirroring the RETURN_HYDRATE `return` shape."""
    return {
        'id': RETURN_GID,
        'name': '#1042-R1',
        'status': 'OPEN',
        'order': {'id': ORDER_GID, 'legacyResourceId': '5001234567890', 'name': '#1042'},
        'returnLineItems': {'nodes': [
            {'id': 'gid://shopify/ReturnLineItem/1', 'quantity': 1,
             'returnReason': 'SIZE_TOO_SMALL', 'returnReasonNote': '',
             'fulfillmentLineItem': {
                 'id': FULFILL_LINE_GID,
                 'lineItem': {'id': LINE_ITEM_GID, 'name': 'Merino Wool Beanie',
                              'sku': 'BEANIE-CHR',
                              'variant': {'id': VARIANT_GID, 'sku': 'BEANIE-CHR', 'barcode': None}}}},
        ]},
        'reverseFulfillmentOrders': {'nodes': []},
    }


@tagged('post_install', '-at_install')
class TestLuumosShopifyRefundReturn(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.company = cls.env.company
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Refund Return Test Shop',
            'company_id': cls.company.id,
            'luumos_shopify_shop_domain': 'refund-return-test.myshopify.com',
            'luumos_shopify_currency_code': 'CHF',
        })
        cls.Mapper = cls.env['luumos.shopify.external.id']

        # --- Partner + mapped variant product ---
        cls.partner = cls.env['res.partner'].create({
            'name': 'Lena Meier', 'email': 'lena.meier@example.ch', 'customer_rank': 1,
        })
        cls.Mapper._luumos_shopify_set(cls.instance, cls.partner, 'customer', CUSTOMER_GID)
        cls.product = cls.env['product.product'].create({
            'name': 'Merino Wool Beanie - Charcoal',
            'default_code': 'BEANIE-CHR',
            'type': 'consu',
            'list_price': 27.66,
        })
        cls.Mapper._luumos_shopify_set(cls.instance, cls.product, 'variant', VARIANT_GID)

        # --- A return location mapping ---
        warehouse = cls.env['stock.warehouse'].search(
            [('company_id', '=', cls.company.id)], limit=1)
        cls.warehouse = warehouse
        cls.return_location = cls.env['stock.location'].create({
            'name': 'Shopify Returns',
            'usage': 'internal',
            'location_id': warehouse.lot_stock_id.location_id.id,
        })
        cls.location_mapping = cls.env['luumos.shopify.location.mapping'].create({
            'luumos_shopify_instance_id': cls.instance.id,
            'luumos_shopify_location_id': 'gid://shopify/Location/1',
            'luumos_shopify_location_name': 'Returns Desk',
            'warehouse_id': warehouse.id,
            'return_location_id': cls.return_location.id,
            'is_return_receipt': True,
        })

        # --- Queue headers (luumos_shopify_queue_id is required=True) ---
        cls.refund_queue = cls.env['luumos.shopify.refund.queue'].create({
            'luumos_shopify_instance_id': cls.instance.id,
        })
        cls.return_queue = cls.env['luumos.shopify.return.queue'].create({
            'luumos_shopify_instance_id': cls.instance.id,
        })

    # ------------------------------------------------------------------ #
    #  Order + posted invoice helper                                      #
    # ------------------------------------------------------------------ #

    def _order_with_posted_invoice(self):
        """Create a Shopify-linked sale order, deliver-agnostic, with a posted invoice."""
        order = self.env['sale.order'].create({
            'partner_id': self.partner.id,
            'luumos_shopify_instance_id': self.instance.id,
            'luumos_shopify_external_id': ORDER_GID,
            'order_line': [(0, 0, {
                'product_id': self.product.id,
                'name': 'Merino Wool Beanie',
                'product_uom_qty': 1,
                'price_unit': 27.66,
            })],
        })
        self.Mapper._luumos_shopify_set(self.instance, order, 'order', ORDER_GID)
        order.action_confirm()
        # Force full invoiceable qty then create + post the invoice.
        for line in order.order_line:
            line.qty_delivered = line.product_uom_qty
        invoice = order._create_invoices()
        invoice.action_post()
        return order, invoice

    def _make_refund_line(self, fixture=None, external_id=REFUND_GID):
        line = self.env['luumos.shopify.refund.queue.line'].create({
            'luumos_shopify_queue_id': self.refund_queue.id,
            'luumos_shopify_instance_id': self.instance.id,
            'entity_type': 'refund',
            'direction': 'inbound',
            'external_id': external_id,
            'payload': json.dumps({'body': {}}),
        })
        data = json.loads(json.dumps(fixture if fixture is not None else _refund_fixture()))
        self.patch(type(line), '_luumos_shopify_hydrate', lambda self, _d=data: _d)
        return line

    def _make_return_line(self, fixture=None, external_id=RETURN_GID):
        line = self.env['luumos.shopify.return.queue.line'].create({
            'luumos_shopify_queue_id': self.return_queue.id,
            'luumos_shopify_instance_id': self.instance.id,
            'entity_type': 'return',
            'direction': 'inbound',
            'external_id': external_id,
            'payload': json.dumps({'body': {}}),
        })
        data = json.loads(json.dumps(fixture if fixture is not None else _return_fixture()))
        self.patch(type(line), '_luumos_shopify_hydrate', lambda self, _d=data: _d)
        return line

    # ------------------------------------------------------------------ #
    #  Numeric order_id resolution                      #
    # ------------------------------------------------------------------ #

    def test_refund_resolves_order_by_numeric_id(self):
        """A refund webhook is REST-shaped: the parent order arrives as a NUMERIC
        order_id, not a GID. The handler must still resolve the GID-mapped order
        — this was dead-lettering every refund as "order not imported"."""
        order, _invoice = self._order_with_posted_invoice()
        line = self._make_refund_line()
        numeric_body = {'id': 'gid://shopify/Refund/9', 'order': {},
                        'order_id': '5001234567890'}  # numeric form of ORDER_GID
        self.assertEqual(
            line._luumos_shopify_resolve_refund_order(self.instance, numeric_body), order,
            'a numeric order_id must resolve to the GID-mapped order')

    def test_return_resolves_order_by_numeric_id(self):
        """Same for a return webhook's numeric order_id."""
        order, _invoice = self._order_with_posted_invoice()
        line = self._make_return_line()
        numeric_body = {'id': 'gid://shopify/Return/9', 'order': {},
                        'order_id': '5001234567890'}
        self.assertEqual(
            line._luumos_shopify_resolve_return_order(self.instance, numeric_body), order,
            'a numeric order_id must resolve to the GID-mapped order')

    # ------------------------------------------------------------------ #
    #  Refund → credit note                                               #
    # ------------------------------------------------------------------ #

    def test_refund_adopts_existing_odoo_credit_note(self):
        """A refund ADOPTS an already-posted, un-mapped Odoo credit note whose
        total matches the refunded amount, instead of building a duplicate — the
        connector-side guard for the sale_order_removal / human-staff-refund
        coordination."""
        order, invoice = self._order_with_posted_invoice()
        # An Odoo-issued CN already exists (reverse the invoice + post).
        cn = invoice._reverse_moves([{'ref': 'Odoo removal CN', 'date': invoice.date}])
        cn.action_post()
        self.assertEqual(cn.move_type, 'out_refund')

        line = self._make_refund_line()
        body = {'id': 'gid://shopify/Refund/adopt1', 'order': {},
                'order_id': '5001234567890',
                'totalRefundedSet': {'shopMoney': {'amount': str(cn.amount_total)}}}
        self.assertEqual(
            line._luumos_shopify_adopt_existing_credit_note(self.instance, order, body), cn,
            'the matching un-mapped credit note must be adopted')

        # Once tied to a refund it is no longer adoptable (no cross-grab).
        self.Mapper._luumos_shopify_set(self.instance, cn, 'refund', 'gid://shopify/Refund/adopt1')
        self.assertFalse(
            line._luumos_shopify_adopt_existing_credit_note(self.instance, order, body),
            'a CN already mapped to a refund must not be adopted again')

    def test_refund_builds_credit_note(self):
        """A Shopify refund reverses the posted invoice into a posted credit note."""
        self._order_with_posted_invoice()
        line = self._make_refund_line()

        result = line._process_inbound()
        self.assertIn('actual_cost', result)

        credit_note = self.Mapper._luumos_shopify_resolve(self.instance, 'refund', REFUND_GID)
        self.assertTrue(credit_note, 'refund external.id mapping must be written')
        self.assertEqual(credit_note._name, 'account.move')
        self.assertEqual(credit_note.move_type, 'out_refund')
        self.assertEqual(credit_note.state, 'posted')

    def test_refund_is_idempotent(self):
        """Re-running the same refund line does not spawn a second credit note."""
        self._order_with_posted_invoice()
        line = self._make_refund_line()
        line._process_inbound()
        first = self.Mapper._luumos_shopify_resolve(self.instance, 'refund', REFUND_GID)

        line._process_inbound()  # replay → dedup, no second move
        again = self.Mapper._luumos_shopify_resolve(self.instance, 'refund', REFUND_GID)
        self.assertEqual(first, again)

        # Exactly one credit note exists for this order's invoice reversal.
        order = self.Mapper._luumos_shopify_resolve(self.instance, 'order', ORDER_GID)
        credit_notes = order.invoice_ids.filtered(lambda m: m.move_type == 'out_refund')
        self.assertEqual(len(credit_notes), 1, 'replay must not spawn a second credit note')

    def test_a_refund_line_links_to_its_credit_note(self):
        """The finished line points at the credit note it built.

        ``_luumos_shopify_process`` — not ``_process_inbound`` — is what stamps the link,
        so the test drives the dispatcher the drain uses.
        """
        self._order_with_posted_invoice()
        line = self._make_refund_line()
        line._luumos_shopify_process()

        credit_note = self.Mapper._luumos_shopify_resolve(self.instance, 'refund', REFUND_GID)
        self.assertEqual(line.res_model, 'account.move')
        self.assertEqual(line.res_id, credit_note.id)

    def test_refund_without_posted_invoice_raises(self):
        """A refund on an order with no posted invoice raises (retryable)."""
        order = self.env['sale.order'].create({
            'partner_id': self.partner.id,
            'luumos_shopify_instance_id': self.instance.id,
            'luumos_shopify_external_id': ORDER_GID,
            'order_line': [(0, 0, {
                'product_id': self.product.id, 'name': 'Beanie',
                'product_uom_qty': 1, 'price_unit': 27.66,
            })],
        })
        self.Mapper._luumos_shopify_set(self.instance, order, 'order', ORDER_GID)
        line = self._make_refund_line()
        with self.assertRaises(ValueError):
            line._process_inbound()
        self.assertFalse(self.Mapper._luumos_shopify_resolve(self.instance, 'refund', REFUND_GID))

    def test_refund_unknown_order_raises(self):
        """A refund referencing an unimported order raises (retryable)."""
        line = self._make_refund_line()  # no order created/mapped
        with self.assertRaises(ValueError):
            line._process_inbound()

    # ------------------------------------------------------------------ #
    #  Return → picking                                                   #
    # ------------------------------------------------------------------ #

    def test_return_builds_picking(self):
        """A Shopify return builds one incoming picking into the return location."""
        order, _inv = self._order_with_posted_invoice()
        line = self._make_return_line()

        result = line._process_inbound()
        self.assertIn('actual_cost', result)

        picking = self.Mapper._luumos_shopify_resolve(self.instance, 'return', RETURN_GID)
        self.assertTrue(picking, 'return external.id mapping must be written')
        self.assertEqual(picking._name, 'stock.picking')
        self.assertEqual(picking.picking_type_code, 'incoming')
        self.assertEqual(picking.location_dest_id, self.return_location)
        moves = picking.move_ids
        self.assertEqual(len(moves), 1, 'one move per return line item')
        self.assertEqual(moves.product_id, self.product)
        self.assertEqual(moves.product_uom_qty, 1)

    def test_a_return_line_links_to_its_picking(self):
        """The finished line points at the return picking it built."""
        self._order_with_posted_invoice()
        line = self._make_return_line()
        line._luumos_shopify_process()

        picking = self.Mapper._luumos_shopify_resolve(self.instance, 'return', RETURN_GID)
        self.assertEqual(line.res_model, 'stock.picking')
        self.assertEqual(line.res_id, picking.id)

    def test_return_is_idempotent(self):
        """Re-running the same return line does not spawn a second picking."""
        self._order_with_posted_invoice()
        line = self._make_return_line()
        line._process_inbound()
        first = self.Mapper._luumos_shopify_resolve(self.instance, 'return', RETURN_GID)
        line._process_inbound()
        again = self.Mapper._luumos_shopify_resolve(self.instance, 'return', RETURN_GID)
        self.assertEqual(first, again)

    def test_return_without_location_mapping_raises(self):
        """A return with no configured return location raises (retryable)."""
        self.location_mapping.write({'return_location_id': False, 'is_return_receipt': False})
        self._order_with_posted_invoice()
        line = self._make_return_line()
        with self.assertRaises(ValueError):
            line._process_inbound()
        self.assertFalse(self.Mapper._luumos_shopify_resolve(self.instance, 'return', RETURN_GID))

    def test_return_unresolved_variant_raises(self):
        """A return line whose variant isn't imported raises (no placeholder)."""
        fixture = _return_fixture()
        node = fixture['returnLineItems']['nodes'][0]
        node['fulfillmentLineItem']['lineItem']['variant'] = {
            'id': 'gid://shopify/ProductVariant/99999999999999',
            'sku': 'UNKNOWN-SKU', 'barcode': None}
        node['fulfillmentLineItem']['lineItem']['sku'] = 'UNKNOWN-SKU'
        self._order_with_posted_invoice()
        line = self._make_return_line(fixture=fixture)
        with self.assertRaises(ValueError):
            line._process_inbound()

    # ------------------------------------------------------------------ #
    #  Return webhook wiring                                     #
    # ------------------------------------------------------------------ #

    def test_return_topics_are_managed_and_routed(self):
        """The return webhook topics are subscribed AND routed to the return queue.

        Shopify has NO 'returns/create' topic — an admin-created / approved
        return fires 'returns/approve' (Return.status OPEN) and later changes fire
        'returns/update'. Both must be (a) in the managed-topics set the connector
        subscribes on Shopify and (b) routed by the controller to the return queue
        line with the sync_return toggle. The enum form must be a valid Shopify
        WebhookSubscriptionTopic (RETURNS_APPROVE / RETURNS_UPDATE).
        """
        from odoo.addons.shopify_connector_by_luumos.models.luumos_shopify_webhook_subscription import (
            SHOPIFY_MANAGED_TOPICS, _topic_to_enum,
        )
        from odoo.addons.shopify_connector_by_luumos.controllers.webhook import TOPIC_ROUTES

        for topic, enum in (('returns/request', 'RETURNS_REQUEST'),
                            ('returns/approve', 'RETURNS_APPROVE'),
                            ('returns/update', 'RETURNS_UPDATE')):
            self.assertIn(topic, SHOPIFY_MANAGED_TOPICS,
                          '%s must be subscribed on Shopify' % topic)
            self.assertEqual(_topic_to_enum(topic), enum)
            self.assertIn(topic, TOPIC_ROUTES, '%s must be routed by the controller' % topic)
            model, direction, sync_param = TOPIC_ROUTES[topic]
            self.assertEqual(model, 'luumos.shopify.return.queue.line')
            self.assertEqual(direction, 'inbound')
            self.assertEqual(sync_param, 'shopify_connector_by_luumos.sync_return')

        # There is deliberately no 'returns/create' topic (it does not exist on
        # Shopify) — guard against a future reintroduction of the wrong name.
        self.assertNotIn('returns/create', SHOPIFY_MANAGED_TOPICS)
        self.assertNotIn('returns/create', TOPIC_ROUTES)

    def test_return_webhook_enqueue_processes_once(self):
        """A returns webhook enqueues a return line that builds exactly one picking.

        Mirrors the controller path: env['luumos.shopify.return.queue.line']._luumos_shopify_enqueue
        with the webhook's X-Shopify-Webhook-Id as source_event_id. Processing the
        line builds ONE inbound picking; a redelivery of the SAME webhook id dedups
        to the done line and never builds a second picking.
        """
        self._order_with_posted_invoice()

        def _enqueue(webhook_id):
            return self.env['luumos.shopify.return.queue.line'].sudo()._luumos_shopify_enqueue(
                self.instance, direction='inbound', external_id=RETURN_GID,
                payload={'topic': 'returns/approve', 'webhook_id': webhook_id,
                         'body': _return_fixture()},
                source_event_id=webhook_id, trigger_source='webhook',
            )

        line = _enqueue('WH-RET-1')
        self.assertEqual(line.entity_type, 'return')
        # Patch hydrate on this concrete line so processing runs network-free.
        data = json.loads(json.dumps(_return_fixture()))
        self.patch(type(line), '_luumos_shopify_hydrate', lambda self, _d=data: _d)
        line._process_inbound()

        picking = self.Mapper._luumos_shopify_resolve(self.instance, 'return', RETURN_GID)
        self.assertTrue(picking)
        self.assertEqual(picking._name, 'stock.picking')
        pickings = self.env['stock.picking'].search([('luumos_shopify_return_id', '=', RETURN_GID)])
        self.assertEqual(len(pickings), 1, 'exactly one return picking for the return')

        # Redelivery of the SAME webhook id dedups to the done line (no reprocess).
        line.write({'state': 'done'})
        again = _enqueue('WH-RET-1')
        self.assertEqual(again.id, line.id, 'same webhook id must dedup to the done line')
        pickings_after = self.env['stock.picking'].search([('luumos_shopify_return_id', '=', RETURN_GID)])
        self.assertEqual(len(pickings_after), 1, 'redelivery must not build a second picking')

    # ------------------------------------------------------------------ #
    #  Cancel → credit note                                               #
    # ------------------------------------------------------------------ #

    def test_cancel_reverses_posted_invoice(self):
        """_luumos_shopify_cancel_to_credit_note cancels the order + reverses its invoice."""
        order, invoice = self._order_with_posted_invoice()

        applied = order._luumos_shopify_cancel_to_credit_note()

        self.assertTrue(applied)
        self.assertEqual(order.state, 'cancel')
        credit_notes = order.invoice_ids.filtered(lambda m: m.move_type == 'out_refund')
        self.assertTrue(credit_notes, 'a credit note reverses the posted invoice')
        self.assertTrue(all(cn.state == 'posted' for cn in credit_notes))


@tagged('post_install', '-at_install')
class TestLuumosShopifyDocumentTabs(TestLuumosShopifyRefundReturn):
    """The Shopify link is VISIBLE on the documents that carry one.

    Two tabs, one rule each:
    * a credit note built for a Shopify refund mirrors the external-id mapping
      onto the move (`luumos_shopify_refund_id`), so staff see which refund it settles;
    * every transfer of a Shopify order carries its instance from the moment it
      is created — NOT only once Shopify has fulfilled it, which is what used to
      keep the tab hidden through the whole pick-and-pack window.
    """

    def test_credit_note_shows_the_refund_it_settles(self):
        order, _invoice = self._order_with_posted_invoice()
        self._make_refund_line()._process_inbound()
        credit_note = self.Mapper._luumos_shopify_resolve(self.instance, 'refund', REFUND_GID)
        self.assertEqual(credit_note.luumos_shopify_refund_id, REFUND_GID)
        self.assertEqual(credit_note.luumos_shopify_instance_id, self.instance)
        self.assertEqual(credit_note.luumos_shopify_order_id, order)
        self.assertTrue(credit_note.luumos_shopify_initial_sync_date)
        self.assertTrue(credit_note.luumos_shopify_last_sync_date)

    def test_the_invoice_itself_carries_no_shopify_link(self):
        """Shopify has no invoice object — the tab must stay off ordinary moves."""
        _order, invoice = self._order_with_posted_invoice()
        self._make_refund_line()._process_inbound()
        self.assertFalse(invoice.luumos_shopify_refund_id)
        self.assertFalse(invoice.luumos_shopify_instance_id)

    def test_replaying_the_refund_keeps_one_stamp(self):
        self._order_with_posted_invoice()
        self._make_refund_line()._process_inbound()
        credit_note = self.Mapper._luumos_shopify_resolve(self.instance, 'refund', REFUND_GID)
        first_seen = credit_note.luumos_shopify_initial_sync_date
        self._make_refund_line()._process_inbound()
        credit_note.invalidate_recordset()
        self.assertEqual(credit_note.luumos_shopify_refund_id, REFUND_GID)
        self.assertEqual(credit_note.luumos_shopify_initial_sync_date, first_seen,
                         'the first-seen stamp never moves on a replay')

    # --- pre-fulfillment picking stamp ---------------------------------- #

    def _storable_order(self, shopify=True):
        product = self.env['product.product'].create({
            'name': 'Merino Wool Scarf', 'is_storable': True, 'list_price': 40.0,
        })
        vals = {
            'partner_id': self.partner.id,
            'order_line': [(0, 0, {'product_id': product.id, 'product_uom_qty': 2,
                                   'price_unit': 40.0})],
        }
        if shopify:
            vals['luumos_shopify_instance_id'] = self.instance.id
            vals['luumos_shopify_external_id'] = 'gid://shopify/Order/9900000000001'
        order = self.env['sale.order'].create(vals)
        order.action_confirm()
        return order

    def test_delivery_is_linked_before_shopify_fulfills_it(self):
        order = self._storable_order()
        picking = order.picking_ids
        self.assertTrue(picking, 'confirming a storable order creates a delivery')
        self.assertEqual(picking.luumos_shopify_instance_id, self.instance)
        self.assertFalse(picking.luumos_shopify_fulfillment_id,
                         'nothing is fulfilled on Shopify yet — only the link exists')

    def test_a_non_shopify_delivery_stays_unstamped(self):
        order = self._storable_order(shopify=False)
        self.assertFalse(order.picking_ids.luumos_shopify_instance_id)

    def test_a_backorder_inherits_the_link(self):
        order = self._storable_order()
        picking = order.picking_ids
        picking.move_ids.write({'quantity': 1, 'picked': True})
        picking._action_done()
        backorder = order.picking_ids - picking
        self.assertTrue(backorder, 'a partial validation leaves a backorder')
        self.assertEqual(backorder.luumos_shopify_instance_id, self.instance)

    def test_an_existing_instance_is_never_overwritten(self):
        other = self.env['luumos.shopify.instance'].create({
            'name': 'Second Shop', 'company_id': self.company.id,
            'luumos_shopify_shop_domain': 'second-shop.myshopify.com',
            'luumos_shopify_currency_code': 'CHF',
        })
        order = self._storable_order()
        picking = order.picking_ids
        picking.luumos_shopify_instance_id = other
        picking._luumos_shopify_link_to_order_instance()
        self.assertEqual(picking.luumos_shopify_instance_id, other)
