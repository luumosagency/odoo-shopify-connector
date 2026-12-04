# -*- coding: utf-8 -*-
"""What actually FIRES the outbound return queue.

The four mutations live in the queue handler; this is the wiring that reaches
them, and the
wiring is where the money bugs live:

* **The gate.** ``returnCreate`` is not idempotent — every successful call mints
  another Shopify return and asks the customer to send the same goods back
  again. So the automatic triggers are per-instance and ship OFF, and an
  instance that hands returns to Shopify some other way must see nothing at
  all from here.
* **Validating a transfer must never fail because of Shopify.** The goods are
  physically back; refusing the transfer over an unreachable shop would leave
  the warehouse unable to book them in.
* **Which transfer is a return.** Incoming is not enough — an ordinary supplier
  receipt is incoming too, and sending one to Shopify would ask a customer to
  return goods they never had.
* **Which lines go.** A return has two shapes and only one of them
  links the negative line through ``move.sale_line_id``; service lines are
  Shopify-prorated and would fail the whole create batch.

The manual buttons stay ungated on purpose, the same way the webhook buttons
are while ``luumos_shopify_auto_subscribe_webhooks`` gates the automatic subscribe: the
switch governs what happens by itself, not what an operator may ask for.
"""
import json

from odoo import fields
from odoo.exceptions import UserError
from odoo.tests import tagged

from odoo.addons.shopify_connector_by_luumos.tests.test_return_sync_outbound import (
    LI_A, RETURN_A, RLI_A, _ReturnSyncCase,
)


@tagged('post_install', '-at_install')
class TestLuumosShopifyReturnTriggers(_ReturnSyncCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # The shop is LIVE here. Every other class in this suite leaves it
        # `pending_install`, which is why none of them sees these triggers at
        # all: `_luumos_shopify_resolve_instance` only answers for an active instance.
        cls.instance.state = 'active'
        cls.customers = cls.env.ref('stock.stock_location_customers')
        cls.suppliers = cls.env.ref('stock.stock_location_suppliers')
        cls.type_in = cls.env.ref('stock.picking_type_in')
        cls.type_out = cls.env.ref('stock.picking_type_out')
        cls.stock = cls.type_in.default_location_dest_id

    # -- fixtures ------------------------------------------------------- #

    def _picking(self, order=None, moves=(), source=None, picking_type=None):
        """A transfer with the moves asked for, linked to ``order``.

        ``moves`` is ``[(product, qty, sale_line or None), ...]``. The link to
        the order goes through the procurement group, which is what
        ``stock.picking.sale_id`` is computed from.
        """
        source = source or self.customers
        picking_type = picking_type or self.type_in
        dest = (self.customers if picking_type == self.type_out
                else self.stock)
        picking = self.env['stock.picking'].create({
            'picking_type_id': picking_type.id,
            'location_id': source.id,
            'location_dest_id': dest.id,
            'partner_id': self.partner.id,
            'move_ids': [(0, 0, {
                'name': product.display_name,
                'product_id': product.id,
                'product_uom_qty': qty,
                'product_uom': product.uom_id.id,
                'location_id': source.id,
                'location_dest_id': dest.id,
                'sale_line_id': sol.id if sol else False,
            }) for product, qty, sol in moves],
        })
        if order:
            group = order.procurement_group_id or self.env['procurement.group'].create(
                {'name': order.name, 'sale_id': order.id})
            picking.move_ids.group_id = group
            picking.group_id = group
        return picking

    def _validate(self, picking):
        picking.action_confirm()
        for move in picking.move_ids:
            move.quantity = move.product_uom_qty
        picking.move_ids.picked = True
        return picking.button_validate()

    def _returnable(self, price=130.0, product=None, credit=True):
        """An order with one sold line and, unless asked otherwise, the
        negative line for it.

        ``credit=False`` is the unfinished return: goods booked back in with
        nothing crediting the customer. It is built without the line rather
        than by deleting one, because a confirmed order refuses to give a line
        up at all.
        """
        product = product or self.shoe
        order, _invoice = self._order(lines=[{
            'product_id': product.id, 'product_uom_qty': 1,
            'price_unit': price}])
        sold = order.order_line[0]
        sold.luumos_shopify_line_id = LI_A
        if not credit:
            return order, sold, self.env['sale.order.line']
        credit = self.env['sale.order.line'].with_context(
            skip_procurement=True).create({
                'order_id': order.id, 'product_id': product.id,
                'product_uom_qty': -1, 'price_unit': price,
                'luumos_shopify_return_origin_line_id': sold.id,
            })
        credit.price_unit = price
        return order, sold, credit

    def _queued(self, res_id=None):
        domain = [('entity_type', '=', 'return'), ('direction', '=', 'outbound')]
        if res_id is not None:
            domain += [('res_model', '=', 'stock.picking'), ('res_id', '=', res_id)]
        return self.Line.search(domain)

    # ------------------------------------------------------------------ #
    #  Which transfer is a return                                         #
    # ------------------------------------------------------------------ #

    def test_is_return_true_for_customer_incoming(self):
        order, _sold, credit = self._returnable()
        picking = self._picking(order, [(self.shoe, 1, credit)])
        self.assertTrue(picking._luumos_shopify_is_return())

    def test_is_return_false_for_supplier_receipt(self):
        """The guard that stops a purchase receipt reaching Shopify."""
        picking = self._picking(moves=[(self.shoe, 1, None)],
                                source=self.suppliers)
        self.assertFalse(picking._luumos_shopify_is_return())

    def test_is_return_false_for_delivery(self):
        order, sold, _credit = self._returnable()
        picking = self._picking(order, [(self.shoe, 1, sold)],
                                source=self.stock, picking_type=self.type_out)
        self.assertFalse(picking._luumos_shopify_is_return())

    def test_is_return_reads_the_moves_not_only_the_header(self):
        """A transfer whose HEADER source is stock but whose MOVE comes from
        the customer is still a return.

        Writing the header location propagates down to the moves, so this is
        the other way round: the move is what is set, and the header is left
        pointing at stock the way a hand-built return transfer can.
        """
        order, _sold, credit = self._returnable()
        picking = self._picking(order, [(self.shoe, 1, credit)],
                                source=self.stock)
        picking.move_ids.write({'location_id': self.customers.id})
        self.assertEqual(picking.location_id, self.stock)
        self.assertTrue(picking._luumos_shopify_is_return())

    def test_is_return_false_for_an_internal_receipt(self):
        """Incoming is not enough on its own: a receipt out of another internal
        location has no customer behind it."""
        picking = self._picking(moves=[(self.shoe, 1, None)], source=self.stock)
        self.assertFalse(picking._luumos_shopify_is_return())

    # ------------------------------------------------------------------ #
    #  Which sale lines the transfer stands for                           #
    # ------------------------------------------------------------------ #

    def test_sale_lines_negative_spawned_shape(self):
        """``move.sale_line_id`` IS the negative line — read it straight."""
        order, _sold, credit = self._returnable()
        picking = self._picking(order, [(self.shoe, 1, credit)])
        self.assertEqual(picking._luumos_shopify_return_sale_lines(), credit)

    def test_sale_lines_negative_spawn_wins_over_product_matching(self):
        """When the move names its negative line, that line is the answer.

        Two returns of the same product on one order is the case that tells the
        two shapes apart: matching by product would claim BOTH negative lines
        for a transfer that carries one of them, and Shopify would be told twice
        as many goods came back as did.
        """
        order, _sold, credit = self._returnable()
        second = self.env['sale.order.line'].with_context(
            skip_procurement=True).create({
                'order_id': order.id, 'product_id': self.shoe.id,
                'product_uom_qty': -1, 'price_unit': 130.0})
        picking = self._picking(order, [(self.shoe, 1, credit)])
        found = picking._luumos_shopify_return_sale_lines()
        self.assertEqual(found, credit)
        self.assertNotIn(second, found)

    def test_sale_lines_return_button_shape(self):
        """The moves carry the POSITIVE line; the negative one is matched by
        product against the order."""
        order, sold, credit = self._returnable()
        picking = self._picking(order, [(self.shoe, 1, sold)])
        self.assertEqual(picking._luumos_shopify_return_sale_lines(), credit)

    def test_sale_lines_matches_only_this_transfer_s_products(self):
        order, sold, credit = self._returnable()
        other = self.env['sale.order.line'].with_context(
            skip_procurement=True).create({
                'order_id': order.id, 'product_id': self.smove.id,
                'product_uom_qty': -1, 'price_unit': 120.0})
        picking = self._picking(order, [(self.shoe, 1, sold)])
        found = picking._luumos_shopify_return_sale_lines()
        self.assertEqual(found, credit)
        self.assertNotIn(other, found)

    def test_sale_lines_skips_a_line_already_on_shopify(self):
        """Its goods are claimed by a Shopify return already; a second create
        would take them back twice."""
        order, sold, credit = self._returnable()
        credit.write({'luumos_shopify_return_id': RETURN_A, 'luumos_shopify_return_line_id': RLI_A})
        picking = self._picking(order, [(self.shoe, 1, sold)])
        self.assertFalse(picking._luumos_shopify_return_sale_lines())

    def test_sale_lines_leaves_the_discount_line_out(self):
        """Shopify prorates a discount into the refund and the create
        payload refuses any line with no FulfillmentLineItem, so sending one
        would fail the WHOLE batch."""
        order, sold, credit = self._returnable()
        rebate = self.env['sale.order.line'].with_context(
            skip_procurement=True).create({
                'order_id': order.id, 'product_id': self.discount.id,
                'product_uom_qty': -1, 'price_unit': -5.0})
        picking = self._picking(order, [(self.shoe, 1, sold),
                                        (self.discount, 1, None)])
        found = picking._luumos_shopify_return_sale_lines()
        self.assertEqual(found, credit)
        self.assertNotIn(rebate, found)

    def test_sale_lines_empty_without_an_order(self):
        picking = self._picking(moves=[(self.shoe, 1, None)])
        self.assertFalse(picking._luumos_shopify_return_sale_lines())

    # ------------------------------------------------------------------ #
    #  Create or exchange                                                 #
    # ------------------------------------------------------------------ #

    def test_kind_is_create_without_a_replacement(self):
        order, _sold, credit = self._returnable()
        picking = self._picking(order, [(self.shoe, 1, credit)])
        self.assertEqual(picking._luumos_shopify_return_kind(), 'create')

    def test_kind_is_exchange_when_a_replacement_is_tagged(self):
        """The tag is the ONLY link between the goods coming back and the goods
        going out, so it is also the only thing that picks the mutation."""
        order, _sold, credit = self._returnable()
        picking = self._picking(order, [(self.shoe, 1, credit)])
        self.env['sale.order.line'].with_context(skip_procurement=True).create({
            'order_id': order.id, 'product_id': self.smove.id,
            'product_uom_qty': 1, 'price_unit': 130.0,
            'luumos_shopify_exchange_return_picking_id': picking.id,
        })
        self.assertEqual(picking._luumos_shopify_return_kind(), 'exchange')

    def test_kind_ignores_a_replacement_tagged_to_another_transfer(self):
        order, _sold, credit = self._returnable()
        picking = self._picking(order, [(self.shoe, 1, credit)])
        other = self._picking(order, [(self.smove, 1, None)])
        self.env['sale.order.line'].with_context(skip_procurement=True).create({
            'order_id': order.id, 'product_id': self.smove.id,
            'product_uom_qty': 1, 'price_unit': 130.0,
            'luumos_shopify_exchange_return_picking_id': other.id,
        })
        self.assertEqual(picking._luumos_shopify_return_kind(), 'create')

    # ------------------------------------------------------------------ #
    #  The gate on validation                                             #
    # ------------------------------------------------------------------ #

    def test_validate_queues_nothing_while_the_gate_is_off(self):
        """The default. An instance with the switch off must see NOTHING from
        here — a second return flow firing as well would mint two Shopify
        returns."""
        self.instance.luumos_shopify_return_sync_outbound = False
        order, _sold, credit = self._returnable()
        picking = self._picking(order, [(self.shoe, 1, credit)])
        self._validate(picking)
        self.assertEqual(picking.state, 'done')
        self.assertFalse(self._queued(picking.id))

    def test_validate_queues_the_return_once_the_gate_is_on(self):
        self.instance.luumos_shopify_return_sync_outbound = True
        order, _sold, credit = self._returnable()
        picking = self._picking(order, [(self.shoe, 1, credit)])
        self._validate(picking)
        lines = self._queued(picking.id)
        self.assertEqual(len(lines), 1)
        payload = json.loads(lines.payload)
        self.assertEqual(payload['type'], 'create')
        self.assertEqual(payload['sale_line_ids'], [credit.id])
        self.assertEqual(payload['picking_id'], picking.id)
        self.assertEqual(lines.luumos_shopify_queue_id.trigger_source, 'hook')

    def test_validate_queues_an_exchange_when_one_is_tagged(self):
        self.instance.luumos_shopify_return_sync_outbound = True
        order, _sold, credit = self._returnable()
        picking = self._picking(order, [(self.shoe, 1, credit)])
        self.env['sale.order.line'].with_context(skip_procurement=True).create({
            'order_id': order.id, 'product_id': self.smove.id,
            'product_uom_qty': 1, 'price_unit': 130.0,
            'luumos_shopify_exchange_return_picking_id': picking.id,
        })
        self._validate(picking)
        lines = self._queued(picking.id)
        self.assertEqual(len(lines), 1)
        self.assertEqual(json.loads(lines.payload)['type'], 'exchange')

    def test_validate_leaves_a_supplier_receipt_alone(self):
        self.instance.luumos_shopify_return_sync_outbound = True
        order, _sold, credit = self._returnable()
        picking = self._picking(order, [(self.shoe, 1, credit)],
                                source=self.suppliers)
        self._validate(picking)
        self.assertFalse(self._queued(picking.id))

    def test_validate_leaves_a_transfer_that_came_from_shopify_alone(self):
        """It already HAS a Shopify return — creating another would take the
        same goods back twice."""
        self.instance.luumos_shopify_return_sync_outbound = True
        order, _sold, credit = self._returnable()
        picking = self._picking(order, [(self.shoe, 1, credit)])
        picking.luumos_shopify_return_id = RETURN_A
        self._validate(picking)
        self.assertFalse(self._queued(picking.id))

    def test_validate_never_fails_because_of_shopify(self):
        """The goods are physically back. Refusing the transfer over an
        unreachable shop would leave the warehouse unable to book them in."""
        self.instance.luumos_shopify_return_sync_outbound = True
        order, _sold, credit = self._returnable()
        picking = self._picking(order, [(self.shoe, 1, credit)])

        def _boom(self, instance, trigger_source='manual'):
            raise ValueError('Shopify is down')

        self.patch(type(picking), '_luumos_shopify_queue_return', _boom)
        self._validate(picking)
        self.assertEqual(picking.state, 'done')
        self.assertFalse(self._queued(picking.id))

    def test_validate_is_silent_for_an_instance_that_is_not_live(self):
        self.instance.write({'luumos_shopify_return_sync_outbound': True,
                             'state': 'paused'})
        order, _sold, credit = self._returnable()
        picking = self._picking(order, [(self.shoe, 1, credit)])
        self._validate(picking)
        self.assertFalse(self._queued(picking.id))

    # ------------------------------------------------------------------ #
    #  The transfer buttons                                               #
    # ------------------------------------------------------------------ #

    def test_create_button_works_while_the_gate_is_off(self):
        """The switch governs the AUTOMATIC trigger, not what an operator may
        ask for — same split as the webhook buttons."""
        self.instance.luumos_shopify_return_sync_outbound = False
        order, _sold, credit = self._returnable()
        picking = self._picking(order, [(self.shoe, 1, credit)])
        self._validate(picking)
        self.assertFalse(self._queued(picking.id))
        action = picking.action_luumos_shopify_create_return()
        self.assertEqual(action['params']['type'], 'success')
        lines = self._queued(picking.id)
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines.luumos_shopify_queue_id.trigger_source, 'manual')

    def test_create_button_refuses_a_transfer_that_is_not_validated(self):
        order, _sold, credit = self._returnable()
        picking = self._picking(order, [(self.shoe, 1, credit)])
        with self.assertRaises(UserError):
            picking.action_luumos_shopify_create_return()

    def test_create_button_refuses_a_transfer_that_already_has_a_return(self):
        order, _sold, credit = self._returnable()
        picking = self._picking(order, [(self.shoe, 1, credit)])
        self._validate(picking)
        picking.luumos_shopify_return_id = RETURN_A
        with self.assertRaises(UserError):
            picking.action_luumos_shopify_create_return()

    def test_create_button_refuses_a_transfer_with_no_instance(self):
        picking = self._picking(moves=[(self.shoe, 1, None)])
        self._validate(picking)
        with self.assertRaises(UserError):
            picking.action_luumos_shopify_create_return()

    def test_create_button_reports_a_missing_negative_line(self):
        """A return transfer on its own credits nobody. Say so instead of
        queueing an empty batch — and do not raise, the transfer is fine."""
        order, sold, _credit = self._returnable(credit=False)
        picking = self._picking(order, [(self.shoe, 1, sold)])
        self._validate(picking)
        action = picking.action_luumos_shopify_create_return()
        self.assertEqual(action['params']['type'], 'warning')
        self.assertTrue(action['params']['sticky'])
        # Named, so the operator knows WHICH transfer has nothing behind it.
        self.assertIn(picking.display_name, action['params']['message'])
        self.assertFalse(self._queued(picking.id))

    def test_cancel_button_queues_the_cancel(self):
        order, _sold, credit = self._returnable()
        picking = self._picking(order, [(self.shoe, 1, credit)])
        picking.luumos_shopify_return_id = RETURN_A
        action = picking.action_luumos_shopify_cancel_return()
        self.assertEqual(action['params']['type'], 'success')
        lines = self._queued(picking.id)
        self.assertEqual(len(lines), 1)
        self.assertEqual(json.loads(lines.payload)['type'], 'cancel')
        self.assertEqual(lines.external_id, RETURN_A)

    def test_cancel_button_refuses_without_a_return(self):
        order, _sold, credit = self._returnable()
        picking = self._picking(order, [(self.shoe, 1, credit)])
        with self.assertRaises(UserError):
            picking.action_luumos_shopify_cancel_return()

    # ------------------------------------------------------------------ #
    #  The credit note                                                    #
    # ------------------------------------------------------------------ #

    def _draft_credit_note(self, order):
        """``_credit_note`` without the posting — what the hook must ignore."""
        negatives = order.order_line.filtered(lambda l: l.product_uom_qty < 0)
        return self.env['account.move'].create({
            'move_type': 'out_refund',
            'partner_id': self.partner.id,
            'invoice_date': fields.Date.today(),
            'invoice_line_ids': [(0, 0, {
                'product_id': sol.product_id.id,
                'name': sol.name or sol.product_id.display_name,
                'quantity': abs(sol.product_uom_qty),
                'price_unit': sol.price_unit,
                'tax_ids': [(6, 0, [])],
                'sale_line_ids': [(6, 0, [sol.id])],
            }) for sol in negatives],
        })

    def _closeable(self):
        order, _invoice = self._order()
        self._credit_line(order, self.shoe, 130.0, RETURN_A, RLI_A)
        return order

    def test_closeable_lines_skip_an_unstamped_line(self):
        order, _invoice = self._order()
        self.env['sale.order.line'].with_context(skip_procurement=True).create({
            'order_id': order.id, 'product_id': self.shoe.id,
            'product_uom_qty': -1, 'price_unit': 130.0})
        note = self._credit_note(order)
        self.assertFalse(note._luumos_shopify_closeable_return_lines())

    def test_closeable_lines_skip_a_return_already_closed(self):
        order = self._closeable()
        order.order_line.filtered(
            lambda s: s.luumos_shopify_return_line_id).luumos_shopify_return_status = 'CLOSED'
        note = self._credit_note(order)
        self.assertFalse(note._luumos_shopify_closeable_return_lines())

    def test_close_button_queues_the_close(self):
        self.instance.luumos_shopify_return_sync_outbound = False
        order = self._closeable()
        note = self._credit_note(order)
        self.assertFalse(self.Line.search([('res_model', '=', 'account.move'),
                                           ('res_id', '=', note.id)]))
        action = note.action_luumos_shopify_close_return()
        self.assertEqual(action['params']['type'], 'success')
        lines = self.Line.search([('res_model', '=', 'account.move'),
                                  ('res_id', '=', note.id)])
        self.assertEqual(len(lines), 1)
        self.assertEqual(json.loads(lines.payload)['type'], 'close')

    def test_close_button_refuses_a_draft_note(self):
        order = self._closeable()
        note = self._credit_note(order)
        note.button_draft()
        with self.assertRaises(UserError):
            note.action_luumos_shopify_close_return()

    def test_close_button_refuses_a_note_with_no_open_return(self):
        order, _invoice = self._order()
        self.env['sale.order.line'].with_context(skip_procurement=True).create({
            'order_id': order.id, 'product_id': self.shoe.id,
            'product_uom_qty': -1, 'price_unit': 130.0})
        note = self._credit_note(order)
        with self.assertRaises(UserError):
            note.action_luumos_shopify_close_return()

    def test_posting_queues_the_close_once_the_gate_is_on(self):
        self.instance.luumos_shopify_return_sync_outbound = True
        order = self._closeable()
        note = self._credit_note(order)
        lines = self.Line.search([('res_model', '=', 'account.move'),
                                  ('res_id', '=', note.id)])
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines.luumos_shopify_queue_id.trigger_source, 'hook')

    # ------------------------------------------------------------------ #
    #  Waking the drain cron                                      #
    # ------------------------------------------------------------------ #

    def _drain_triggers(self):
        cron = self.env.ref('shopify_connector_by_luumos.ir_cron_luumos_shopify_drain_return')
        cron.active = True
        return cron, self.env['ir.cron.trigger'].search_count([
            ('cron_id', '=', cron.id)])

    def _assert_drain_woken(self, before, cron):
        self.env.cr.precommit.run()
        self.assertEqual(
            self.env['ir.cron.trigger'].search_count([('cron_id', '=', cron.id)]),
            before + 1, 'the return must go out now, not at the next cron tick')

    def test_a_validated_return_wakes_the_drain_cron(self):
        self.instance.luumos_shopify_return_sync_outbound = True
        cron, before = self._drain_triggers()
        order, _sold, credit = self._returnable()
        picking = self._picking(order, [(self.shoe, 1, credit)])
        self._validate(picking)
        self.assertEqual(len(self._queued(picking.id)), 1)
        self._assert_drain_woken(before, cron)

    def test_a_posted_credit_note_wakes_the_drain_cron(self):
        self.instance.luumos_shopify_return_sync_outbound = True
        cron, before = self._drain_triggers()
        note = self._credit_note(self._closeable())
        self.assertTrue(self.Line.search([('res_model', '=', 'account.move'),
                                          ('res_id', '=', note.id)]))
        self._assert_drain_woken(before, cron)

    def test_the_cancel_button_wakes_the_drain_cron(self):
        cron, before = self._drain_triggers()
        order, _sold, credit = self._returnable()
        picking = self._picking(order, [(self.shoe, 1, credit)])
        picking.luumos_shopify_return_id = RETURN_A
        picking.action_luumos_shopify_cancel_return()
        self._assert_drain_woken(before, cron)

    def test_posting_an_exchange_credit_note_queues_no_close(self):
        """An exchange owes goods, not money."""
        self.instance.luumos_shopify_return_sync_outbound = True
        self.patch(type(self.env['account.move']),
                   '_luumos_shopify_is_exchange_credit_note', lambda move: True)
        order = self._closeable()
        note = self._credit_note(order)
        self.assertFalse(self.Line.search([('res_model', '=', 'account.move'),
                                           ('res_id', '=', note.id)]))

    def test_posting_is_silent_while_the_gate_is_off(self):
        self.instance.luumos_shopify_return_sync_outbound = False
        order = self._closeable()
        note = self._credit_note(order)
        self.assertFalse(self.Line.search([('res_model', '=', 'account.move'),
                                           ('res_id', '=', note.id)]))

    def test_maybe_enqueue_close_ignores_an_unposted_note(self):
        """The posted check lives on the hook itself, not only on ``action_post``.

        A draft credit note is a decision not taken yet: Shopify must not be
        told the customer was refunded while Odoo can still change its mind —
        and closing a return is not reversible from here.
        """
        self.instance.luumos_shopify_return_sync_outbound = True
        order = self._closeable()
        note = self._draft_credit_note(order)
        self.assertEqual(note.state, 'draft')
        self.assertTrue(note._luumos_shopify_closeable_return_lines())
        note._luumos_shopify_maybe_enqueue_close()
        self.assertFalse(self.Line.search([('res_model', '=', 'account.move'),
                                           ('res_id', '=', note.id)]))

    def test_posting_a_customer_invoice_queues_nothing(self):
        """`_order` posts an ordinary invoice. It is not a refund and must not
        reach the return queue however the gate is set."""
        self.instance.luumos_shopify_return_sync_outbound = True
        _order, invoice = self._order()
        self.assertEqual(invoice.move_type, 'out_invoice')
        self.assertFalse(self.Line.search([('res_model', '=', 'account.move'),
                                           ('res_id', '=', invoice.id)]))

    def test_posting_never_fails_because_of_shopify(self):
        self.instance.luumos_shopify_return_sync_outbound = True
        order = self._closeable()
        Queue = type(self.Line)

        def _boom(self, instance, credit_note, **kwargs):
            raise ValueError('Shopify is down')

        self.patch(Queue, '_luumos_shopify_enqueue_close', _boom)
        note = self._credit_note(order)
        self.assertEqual(note.state, 'posted')

    def test_the_automatic_close_emails_the_customer_by_default(self):
        self.instance.luumos_shopify_return_sync_outbound = True
        self.assertTrue(self.instance.luumos_shopify_refund_notify_customer)
        note = self._credit_note(self._closeable())
        line = self.Line.search([('res_model', '=', 'account.move'),
                                 ('res_id', '=', note.id)])
        self.assertIs(json.loads(line.payload)['notify_customer'], True)

    def test_the_automatic_close_stays_silent_when_switched_off(self):
        self.instance.write({'luumos_shopify_return_sync_outbound': True,
                             'luumos_shopify_refund_notify_customer': False})
        note = self._credit_note(self._closeable())
        line = self.Line.search([('res_model', '=', 'account.move'),
                                 ('res_id', '=', note.id)])
        self.assertIs(json.loads(line.payload)['notify_customer'], False)
