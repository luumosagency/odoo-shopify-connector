# -*- coding: utf-8 -*-
"""The negative sale lines a Shopify return is credited from.

A return picking on its own is an unfinished return: the goods are back in
stock but nothing credits the customer. The standing rule is
*negative line → credit note → Shopify refund* — and the outbound close payload
is built by walking *credit note line → sale_line_ids → ReturnLineItem GID*, so
the negative line is also the record that has to carry that GID.

The guards under test:

* **Per-line units** — returnable units are counted PER LINE, not as a boolean "already
  returned". A customer who buys two and returns them one at a time must get
  both credited; a boolean would drop the second silently.
* **Adjacent service lines** — a per-item service line (above all `shopifydiscountproduct`) is
  identified by ADJACENCY and credited with the product it belongs to, scaled to
  the returned quantity. Shopify's own order-level charges (`shopify*`) are not.
* **One creator** — two creators must never both mint credit lines. Replay is
  idempotent on the ReturnLineItem GID, and the whole step is gated per instance.

The origin line is a real FK here, NOT a copy of the positive line's Shopify
LineItem GID — such a copy makes two rows claim the same LineItem id, which the
line-id backfill then has to skip.
"""
from odoo.tests import tagged

from .test_refund_return import RETURN_GID, TestLuumosShopifyRefundReturn, _return_fixture

RETURN_LINE_GID = 'gid://shopify/ReturnLineItem/1'


@tagged('post_install', '-at_install')
class TestLuumosShopifyReturnCreditLines(TestLuumosShopifyRefundReturn):

    def _order(self, lines):
        order = self.env['sale.order'].create({
            'partner_id': self.partner.id,
            'luumos_shopify_instance_id': self.instance.id,
            'luumos_shopify_external_id': 'gid://shopify/Order/5001234567890',
            'order_line': [(0, 0, vals) for vals in lines],
        })
        self.Mapper._luumos_shopify_set(self.instance, order, 'order',
                               'gid://shopify/Order/5001234567890')
        order.action_confirm()
        return order

    def _beanie(self, qty=1, price=27.66):
        return {'product_id': self.product.id, 'name': 'Merino Wool Beanie',
                'product_uom_qty': qty, 'price_unit': price}

    def _negatives(self, order):
        return order.order_line.filtered(lambda l: l.product_uom_qty < 0)

    # ------------------------------------------------------------------ #
    #  The credit line itself                                             #
    # ------------------------------------------------------------------ #

    def test_a_return_mints_the_negative_line(self):
        order = self._order([self._beanie()])
        self._make_return_line()._process_inbound()

        neg = self._negatives(order)
        self.assertEqual(len(neg), 1, 'a return picking alone is an unfinished return')
        self.assertEqual(neg.product_id, self.product)
        self.assertEqual(neg.product_uom_qty, -1)
        self.assertEqual(neg.price_unit, 27.66, 'credited at what was charged')

    def test_the_negative_line_carries_the_return_ids(self):
        order = self._order([self._beanie()])
        self._make_return_line()._process_inbound()

        neg = self._negatives(order)
        self.assertEqual(neg.luumos_shopify_return_line_id, RETURN_LINE_GID)
        self.assertEqual(neg.luumos_shopify_return_id, RETURN_GID)
        self.assertEqual(neg.luumos_shopify_return_reason, 'SIZE_TOO_SMALL')

    def test_the_origin_is_a_foreign_key_not_a_copied_gid(self):
        """Copying the positive line's LineItem GID onto the negative line
        would make two rows claim the same id."""
        order = self._order([self._beanie()])
        order.order_line[0].luumos_shopify_line_id = 'gid://shopify/LineItem/11112222333'
        self._make_return_line()._process_inbound()

        neg = self._negatives(order)
        self.assertEqual(neg.luumos_shopify_return_origin_line_id, order.order_line[0])
        self.assertFalse(neg.luumos_shopify_line_id,
                         'the negative line must not claim the positive line\'s GID')

    def test_the_credit_line_is_what_the_close_payload_reads(self):
        order = self._order([self._beanie()])
        self._make_return_line()._process_inbound()

        neg = self._negatives(order)
        self.assertEqual(neg._luumos_shopify_return_line_gid(), RETURN_LINE_GID)
        self.assertEqual(neg._luumos_shopify_return_gid(), RETURN_GID)

    def test_the_credit_line_spawns_no_second_picking(self):
        """A negative line on a confirmed order must not launch a stock rule.

        An extra transfer would have to be stamped and cancelled by hand on
        every return.
        """
        order = self._order([self._beanie()])
        before = self.env['stock.picking'].search_count([('sale_id', '=', order.id)])
        self._make_return_line()._process_inbound()
        after = self.env['stock.picking'].search([('sale_id', '=', order.id)])

        self.assertEqual(
            len(after), before + 1,
            'exactly one new transfer — the return receipt, nothing procured')
        self.assertEqual(after.filtered(lambda p: p.luumos_shopify_return_id == RETURN_GID)
                         .picking_type_id.code, 'incoming')

    # ------------------------------------------------------------------ #
    #  Per-line returnable units                                          #
    # ------------------------------------------------------------------ #

    def test_returning_the_second_unit_is_still_credited(self):
        """Buy two, return one, return the other. A boolean 'already returned'
        would drop the second silently."""
        order = self._order([self._beanie(qty=2)])
        self._make_return_line()._process_inbound()
        self.assertEqual(len(self._negatives(order)), 1)

        second = _return_fixture()
        second['id'] = 'gid://shopify/Return/8001234567891'
        second['returnLineItems']['nodes'][0]['id'] = 'gid://shopify/ReturnLineItem/2'
        self._make_return_line(
            fixture=second, external_id=second['id'])._process_inbound()

        negs = self._negatives(order)
        self.assertEqual(len(negs), 2, 'the second unit is returnable too')
        self.assertEqual(sum(negs.mapped('product_uom_qty')), -2)

    def test_more_is_never_credited_than_was_bought(self):
        order = self._order([self._beanie(qty=1)])
        fixture = _return_fixture()
        fixture['returnLineItems']['nodes'][0]['quantity'] = 5
        self._make_return_line(fixture=fixture)._process_inbound()

        negs = self._negatives(order)
        self.assertEqual(sum(negs.mapped('product_uom_qty')), -1,
                         'a return of 5 against a line of 1 credits 1')

    def test_only_the_returned_product_is_credited(self):
        """A product the customer kept is never credited, and a return whose
        product is not on the order credits nothing — but the goods are still
        received either way."""
        other = self.env['product.product'].create({
            'name': 'Something Else', 'default_code': 'OTHER-1', 'type': 'consu'})
        order = self._order([
            {'product_id': other.id, 'name': 'Something Else',
             'product_uom_qty': 1, 'price_unit': 10.0},
            self._beanie(),
        ])
        self._make_return_line()._process_inbound()

        negs = self._negatives(order)
        self.assertEqual(len(negs), 1, 'exactly the returned product is credited')
        self.assertEqual(negs.product_id, self.product)
        self.assertTrue(
            self.env['stock.picking'].search([('luumos_shopify_return_id', '=', RETURN_GID)]),
            'the goods are received either way')

    def test_a_product_that_was_never_bought_is_not_credited(self):
        other = self.env['product.product'].create({
            'name': 'Something Else', 'default_code': 'OTHER-2', 'type': 'consu'})
        order = self._order([{'product_id': other.id, 'name': 'Something Else',
                              'product_uom_qty': 1, 'price_unit': 10.0}])
        self._make_return_line()._process_inbound()

        self.assertFalse(self._negatives(order))
        self.assertTrue(
            self.env['stock.picking'].search([('luumos_shopify_return_id', '=', RETURN_GID)]),
            'the goods are still received — only the credit line is skipped')

    # ------------------------------------------------------------------ #
    #  Adjacent service lines                                             #
    # ------------------------------------------------------------------ #

    def test_the_discount_line_is_credited_with_the_product(self):
        discount = self.env['product.product'].create({
            'name': 'Discount', 'default_code': 'shopifydiscountproduct',
            'type': 'service'})
        order = self._order([
            self._beanie(qty=2),
            {'product_id': discount.id, 'name': 'Discount',
             'product_uom_qty': 1, 'price_unit': -10.0},
        ])
        self._make_return_line()._process_inbound()

        negs = self._negatives(order)
        self.assertEqual(len(negs), 2, 'product credit + its discount credit')
        svc = negs.filtered(lambda l: l.product_id == discount)
        self.assertEqual(
            svc.price_unit, -5.0,
            'the discount is scaled to the returned quantity (1 of 2)')

    def test_the_discount_behind_a_replacement_line_still_belongs_to_the_item(self):
        """Product, free [Replacement], discount -> the discount is the
        paid item's; the replacement owns none."""
        discount = self.env['product.product'].create({
            'name': 'Discount', 'default_code': 'shopifydiscountproduct',
            'type': 'service'})
        order = self._order([
            self._beanie(),
            dict(self._beanie(), price_unit=0.0, luumos_shopify_is_replacement=True),
            {'product_id': discount.id, 'name': 'Discount',
             'product_uom_qty': 1, 'price_unit': -20.0},
        ])
        lines = list(order.order_line)
        paid, repl, disc = lines
        self.assertTrue(repl.luumos_shopify_is_replacement)
        self.assertEqual(order._luumos_shopify_adjacent_service_lines(lines, paid), [disc])
        self.assertEqual(order._luumos_shopify_adjacent_service_lines(lines, repl), [])

    def test_an_order_level_shopify_charge_is_not_credited(self):
        """Shipping is charged once for the order, not per item."""
        shipping = self.env['product.product'].create({
            'name': 'Shipping', 'default_code': 'shopifyshipping', 'type': 'service'})
        order = self._order([
            self._beanie(),
            {'product_id': shipping.id, 'name': 'Shipping',
             'product_uom_qty': 1, 'price_unit': 7.0},
        ])
        self._make_return_line()._process_inbound()

        negs = self._negatives(order)
        self.assertEqual(len(negs), 1)
        self.assertEqual(negs.product_id, self.product)

    # ------------------------------------------------------------------ #
    #  Never two creators                                                 #
    # ------------------------------------------------------------------ #

    def test_replaying_the_return_credits_once(self):
        order = self._order([self._beanie(qty=2)])
        line = self._make_return_line()
        line._process_inbound()
        # A replay that gets past the external.id dedup (fresh queue line, same
        # return) must still not double-credit.
        self._make_return_line()._process_inbound()

        self.assertEqual(len(self._negatives(order)), 1)

    def test_a_credit_line_another_module_already_made_is_respected(self):
        """A returns-app bridge may mint its own negative lines. If it ran first,
        this handler must not mint a second set."""
        order = self._order([self._beanie(qty=2)])
        self.env['sale.order.line'].create({
            'order_id': order.id,
            'product_id': self.product.id,
            'name': 'Merino Wool Beanie',
            'product_uom_qty': -1,
            'price_unit': 27.66,
            'luumos_shopify_return_line_id': RETURN_LINE_GID,
        })
        self._make_return_line()._process_inbound()

        self.assertEqual(len(self._negatives(order)), 1)

    def test_the_gate_switches_the_credit_lines_off(self):
        self.instance.luumos_shopify_return_creates_credit_lines = False
        order = self._order([self._beanie()])
        self._make_return_line()._process_inbound()

        self.assertFalse(self._negatives(order))
        self.assertTrue(
            self.env['stock.picking'].search([('luumos_shopify_return_id', '=', RETURN_GID)]),
            'the return picking is created either way')

    def test_the_gate_ships_on(self):
        fresh = self.env['luumos.shopify.instance'].create({
            'name': 'Gate Default Shop',
            'company_id': self.company.id,
            'luumos_shopify_shop_domain': 'gate-default.myshopify.com',
            'luumos_shopify_currency_code': 'CHF',
        })
        self.assertTrue(fresh.luumos_shopify_return_creates_credit_lines)
