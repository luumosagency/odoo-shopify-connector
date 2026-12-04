# -*- coding: utf-8 -*-
"""The return-leg ids the connector needs before it can drive returnProcess /
returnClose.

Shopify's outbound return operations address a return LINE, not the return
header: ``returnProcess`` takes ``returnLineItems: [{id, quantity}]`` where each
``id`` is a ``gid://shopify/ReturnLineItem/<n>``. The inbound return handler
already fetched those ids (``RETURN_HYDRATE`` selects
``returnLineItems.nodes.id``), read them to pick the product, and dropped them —
so a close had nothing to send.

These tests pin the capture and the reader:

* the inbound handler stamps the ReturnLineItem GID, the origin LineItem GID and
  the sale line on every return move;
* two return lines of the SAME product claim two DIFFERENT sale lines (Shopify
  splits one sold line into several ReturnLineItems when the reasons differ);
* an unmatched line degrades to a blank id, never to another line's id;
* ``sale.order.line._luumos_shopify_return_line_gid()`` prefers the move stamp and
  falls back to a bare numeric id column, normalised to a GID, so an order
  imported before the stamp existed closes without a data migration;
* a CANCELLED return move is invisible to both readers.
"""
from odoo.tests import tagged

from .test_refund_return import (
    LINE_ITEM_GID,
    RETURN_GID,
    TestLuumosShopifyRefundReturn,
    _return_fixture,
)

RETURN_LINE_GID = 'gid://shopify/ReturnLineItem/1'


@tagged('post_install', '-at_install')
class TestLuumosShopifyReturnLineIds(TestLuumosShopifyRefundReturn):

    # ------------------------------------------------------------------ #
    #  Inbound capture                                                    #
    # ------------------------------------------------------------------ #

    def test_return_move_carries_the_return_line_item_gid(self):
        """The id returnProcess/returnClose address lands on the move."""
        order, _invoice = self._order_with_posted_invoice()
        order.order_line[0].luumos_shopify_line_id = LINE_ITEM_GID
        self._make_return_line()._process_inbound()

        picking = self.env['stock.picking'].search([('luumos_shopify_return_id', '=', RETURN_GID)])
        self.assertEqual(len(picking), 1)
        move = picking.move_ids
        self.assertEqual(len(move), 1)
        self.assertEqual(
            move.luumos_shopify_return_line_id, RETURN_LINE_GID,
            'the ReturnLineItem GID must survive the import — without it the '
            'outbound close has no line to address')

    def test_return_move_carries_the_origin_line_item_gid(self):
        order, _invoice = self._order_with_posted_invoice()
        order.order_line[0].luumos_shopify_line_id = LINE_ITEM_GID
        self._make_return_line()._process_inbound()

        move = self.env['stock.picking'].search(
            [('luumos_shopify_return_id', '=', RETURN_GID)]).move_ids
        self.assertEqual(move.luumos_shopify_line_id, LINE_ITEM_GID)

    def test_return_move_links_back_to_the_sale_line_by_gid(self):
        order, _invoice = self._order_with_posted_invoice()
        sol = order.order_line[0]
        sol.luumos_shopify_line_id = LINE_ITEM_GID
        self._make_return_line()._process_inbound()

        move = self.env['stock.picking'].search(
            [('luumos_shopify_return_id', '=', RETURN_GID)]).move_ids
        self.assertEqual(move.luumos_shopify_return_sale_line_id, sol)
        # Odoo 19 links the return to its order through the move's sale line.
        self.assertEqual(move.sale_line_id, sol)
        self.assertEqual(move.picking_id.sale_id, order)
        self.assertFalse(
            move.to_refund,
            'never to_refund: that would feed qty_delivered and re-open '
            'invoicing on an older order')

    def test_return_move_falls_back_to_the_product_when_no_line_gid(self):
        """Orders imported before line GIDs were captured still resolve."""
        order, _invoice = self._order_with_posted_invoice()
        self.assertFalse(order.order_line[0].luumos_shopify_line_id)
        self._make_return_line()._process_inbound()

        move = self.env['stock.picking'].search(
            [('luumos_shopify_return_id', '=', RETURN_GID)]).move_ids
        self.assertEqual(move.luumos_shopify_return_sale_line_id, order.order_line[0])

    def test_two_return_lines_of_one_product_claim_two_sale_lines(self):
        """Shopify splits a sold line into several ReturnLineItems when the
        reasons differ. Both must not collapse onto the same sale line."""
        order = self.env['sale.order'].create({
            'partner_id': self.partner.id,
            'luumos_shopify_instance_id': self.instance.id,
            'luumos_shopify_external_id': 'gid://shopify/Order/5001234567890',
            'order_line': [
                (0, 0, {'product_id': self.product.id, 'name': 'Beanie A',
                        'product_uom_qty': 1, 'price_unit': 27.66}),
                (0, 0, {'product_id': self.product.id, 'name': 'Beanie B',
                        'product_uom_qty': 1, 'price_unit': 27.66}),
            ],
        })
        self.Mapper._luumos_shopify_set(self.instance, order, 'order',
                               'gid://shopify/Order/5001234567890')
        order.action_confirm()

        fixture = _return_fixture()
        second = dict(fixture['returnLineItems']['nodes'][0])
        second['id'] = 'gid://shopify/ReturnLineItem/2'
        fixture['returnLineItems']['nodes'] = [
            fixture['returnLineItems']['nodes'][0], second]
        self._make_return_line(fixture=fixture)._process_inbound()

        moves = self.env['stock.picking'].search(
            [('luumos_shopify_return_id', '=', RETURN_GID)]).move_ids
        self.assertEqual(len(moves), 2)
        self.assertEqual(
            len(set(moves.mapped('luumos_shopify_return_sale_line_id').ids)), 2,
            'each return line must claim its own sale line')

    def test_an_unmatched_return_line_leaves_the_link_blank(self):
        """A wrong id is worse than a blank one: no sale line for this product
        means no link, not the first line that happens to be there."""
        other = self.env['product.product'].create({
            'name': 'Something Else', 'default_code': 'OTHER-1', 'type': 'consu'})
        order = self.env['sale.order'].create({
            'partner_id': self.partner.id,
            'luumos_shopify_instance_id': self.instance.id,
            'luumos_shopify_external_id': 'gid://shopify/Order/5001234567890',
            'order_line': [(0, 0, {'product_id': other.id, 'name': 'Something Else',
                                   'product_uom_qty': 1, 'price_unit': 10.0})],
        })
        self.Mapper._luumos_shopify_set(self.instance, order, 'order',
                               'gid://shopify/Order/5001234567890')
        order.action_confirm()
        self._make_return_line()._process_inbound()

        move = self.env['stock.picking'].search(
            [('luumos_shopify_return_id', '=', RETURN_GID)]).move_ids
        self.assertFalse(move.luumos_shopify_return_sale_line_id)
        self.assertEqual(move.luumos_shopify_return_line_id, RETURN_LINE_GID,
                         'the GID is still captured — only the join is missing')

    # ------------------------------------------------------------------ #
    #  The reader the outbound leg will call                              #
    # ------------------------------------------------------------------ #

    def test_sale_line_reads_back_its_return_line_gid(self):
        order, _invoice = self._order_with_posted_invoice()
        sol = order.order_line[0]
        sol.luumos_shopify_line_id = LINE_ITEM_GID
        self._make_return_line()._process_inbound()
        self.assertEqual(sol._luumos_shopify_return_line_gid(), RETURN_LINE_GID)

    def test_sale_line_reads_back_its_return_gid(self):
        order, _invoice = self._order_with_posted_invoice()
        sol = order.order_line[0]
        sol.luumos_shopify_line_id = LINE_ITEM_GID
        self._make_return_line()._process_inbound()
        self.assertEqual(sol._luumos_shopify_return_gid(), RETURN_GID)

    def test_a_line_that_was_never_returned_reads_back_nothing(self):
        order, _invoice = self._order_with_posted_invoice()
        self.assertEqual(order.order_line[0]._luumos_shopify_return_line_gid(), '')
        self.assertEqual(order.order_line[0]._luumos_shopify_return_gid(), '')

    def test_a_cancelled_return_move_is_not_read_back(self):
        """A cancelled return is not a return: sending its line to returnProcess
        would process goods that were never taken back."""
        order, _invoice = self._order_with_posted_invoice()
        sol = order.order_line[0]
        sol.luumos_shopify_line_id = LINE_ITEM_GID
        self._make_return_line()._process_inbound()
        picking = self.env['stock.picking'].search([('luumos_shopify_return_id', '=', RETURN_GID)])
        picking.action_cancel()
        self.assertEqual(sol._luumos_shopify_return_line_gid(), '')
        self.assertEqual(sol._luumos_shopify_return_gid(), '')

    # ------------------------------------------------------------------ #
    #  Bare numeric id normalisation                                      #
    # ------------------------------------------------------------------ #

    def test_a_bare_numeric_legacy_id_is_normalised_to_a_gid(self):
        """ReturnLineItem / Return ids stored as bare numbers are lifted into
        the GID space the GraphQL mutations speak, so such an order closes with
        no data migration."""
        SOL = self.env['sale.order.line']
        self.assertEqual(
            SOL._luumos_shopify_as_return_gid('12345', SOL._LUUMOS_SHOPIFY_RETURN_LINE_GID_PREFIX),
            'gid://shopify/ReturnLineItem/12345')
        self.assertEqual(
            SOL._luumos_shopify_as_return_gid(67890, SOL._LUUMOS_SHOPIFY_RETURN_GID_PREFIX),
            'gid://shopify/Return/67890')

    def test_an_id_that_is_already_a_gid_is_left_alone(self):
        SOL = self.env['sale.order.line']
        self.assertEqual(
            SOL._luumos_shopify_as_return_gid(RETURN_LINE_GID, SOL._LUUMOS_SHOPIFY_RETURN_LINE_GID_PREFIX),
            RETURN_LINE_GID)

    def test_an_empty_legacy_id_stays_empty(self):
        SOL = self.env['sale.order.line']
        for empty in (False, None, '', '   '):
            self.assertEqual(
                SOL._luumos_shopify_as_return_gid(empty, SOL._LUUMOS_SHOPIFY_RETURN_LINE_GID_PREFIX), '')
