# -*- coding: utf-8 -*-
"""Network-free tests for the connector-native Remove Items / Replace Items
wizards.

Replacement — confirming the wizard adds a zero-price ``luumos_shopify_is_replacement`` line,
procures an outgoing delivery stamped with the instance, tags the order and
enqueues ONE ``luumos.shopify.order.replacement.queue.line`` carrying the payload
contract (sale_line_id / variant GID / quantity) keyed by the order GID.

Removal — confirming the wizard cuts the open move + ordered quantity and posts
a credit note; with Sync Order Removals OFF nothing is enqueued (the credit note
owns the refund), with it ON one ``luumos.shopify.order.removal.queue.line`` carries the
credit note id + LineItem GID + restock False.
"""
import json

from odoo.tests import TransactionCase, tagged

ORDER_GID = 'gid://shopify/Order/5009999999999'
LINE_ITEM_GID = 'gid://shopify/LineItem/7009999999999'
VARIANT_GID = 'gid://shopify/ProductVariant/45009999999999'
SYNC_PARAM = 'shopify_connector_by_luumos.sync_order_removal'


class _WizardCase(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Wizard Test Shop',
            'company_id': cls.env.company.id,
            'luumos_shopify_shop_domain': 'wizard-test.myshopify.com',
            'luumos_shopify_currency_code': 'CHF',
        })
        cls.Mapper = cls.env['luumos.shopify.external.id']
        cls.product = cls.env['product.product'].create({
            'name': 'Wizard Widget', 'default_code': 'WZ-SKU-1', 'type': 'consu',
            'is_storable': True, 'invoice_policy': 'order', 'list_price': 50.0,
        })
        cls.Mapper._luumos_shopify_set(cls.instance, cls.product, 'variant', VARIANT_GID)
        cls.partner = cls.env['res.partner'].create({'name': 'Wizard Customer'})

    def _make_order(self, qty=1.0, confirm=True):
        order = self.env['sale.order'].create({
            'partner_id': self.partner.id,
            'luumos_shopify_instance_id': self.instance.id,
            'luumos_shopify_external_id': ORDER_GID,
        })
        self.Mapper._luumos_shopify_set(self.instance, order, 'order', ORDER_GID)
        sol = self.env['sale.order.line'].create({
            'order_id': order.id,
            'product_id': self.product.id,
            'product_uom_qty': qty,
            'price_unit': 50.0,
            'luumos_shopify_line_id': LINE_ITEM_GID,
        })
        if confirm:
            order.action_confirm()
        return order, sol


@tagged('post_install', '-at_install')
class TestLuumosShopifyOrderReplacementWizard(_WizardCase):

    def test_default_get_prefills_order_products_at_zero(self):
        order, _sol = self._make_order()
        wizard = self.env['luumos.shopify.order.replacement.wizard'].with_context(
            active_id=order.id, active_model='sale.order').create({})
        self.assertEqual(wizard.sale_order_id, order)
        self.assertEqual(wizard.line_ids.mapped('product_id'), self.product)
        self.assertEqual(wizard.line_ids.quantity, 0.0)
        self.assertEqual(wizard.reason_id.code, 'humanerror')

    def test_confirm_adds_free_line_delivery_and_queue_line(self):
        order, _sol = self._make_order()
        reason = self.env.ref('shopify_connector_by_luumos.reason_defectproduct')
        wizard = self.env['luumos.shopify.order.replacement.wizard'].with_context(
            active_id=order.id, active_model='sale.order').create({
                'reason_id': reason.id,
                'line_ids': [(0, 0, {'product_id': self.product.id, 'quantity': 2.0})],
            })
        wizard.action_confirm_replacement()

        new_sol = order.order_line.filtered('luumos_shopify_is_replacement')
        self.assertEqual(len(new_sol), 1)
        self.assertEqual(new_sol.price_unit, 0.0)
        self.assertEqual(new_sol.product_uom_qty, 2.0)
        # The original line's taxes are copied onto the replacement line.
        self.assertEqual(new_sol.tax_ids, order.order_line[0].tax_ids)

        pickings = new_sol.move_ids.picking_id
        self.assertTrue(pickings)
        self.assertEqual(pickings.mapped('luumos_shopify_instance_id'), self.instance)
        self.assertIn('replacement', order.tag_ids.mapped('name'))

        line = self.env['luumos.shopify.order.replacement.queue.line'].search(
            [('luumos_shopify_instance_id', '=', self.instance.id)])
        self.assertEqual(len(line), 1)
        self.assertEqual(line.direction, 'outbound')
        self.assertEqual((line.res_model, line.res_id), ('sale.order', order.id))
        self.assertEqual(line.external_id, ORDER_GID)
        payload = json.loads(line.payload)
        self.assertEqual(payload['note'], 'Replacement (defectproduct)')
        self.assertEqual(payload['lines'], [{
            'sale_line_id': new_sol.id, 'variant_gid': VARIANT_GID, 'quantity': 2,
        }])

    def _replace(self, order, qty=1.0):
        wizard = self.env['luumos.shopify.order.replacement.wizard'].with_context(
            active_id=order.id, active_model='sale.order').create({
                'line_ids': [(0, 0, {'product_id': self.product.id, 'quantity': qty})],
            })
        wizard.action_confirm_replacement()
        return order.order_line.filtered('luumos_shopify_is_replacement')

    def test_confirm_posts_a_paid_zero_invoice_for_the_replacement_only(self):
        order, sol = self._make_order()
        new_sol = self._replace(order)

        invoice = new_sol.invoice_lines.move_id
        self.assertEqual(len(invoice), 1)
        self.assertEqual(invoice.move_type, 'out_invoice')
        self.assertEqual(invoice.state, 'posted')
        self.assertEqual(invoice.amount_total, 0.0)
        self.assertEqual(invoice.payment_state, 'paid')
        self.assertEqual(new_sol.invoice_status, 'invoiced')
        # The order's other open line is not billed by the replacement.
        self.assertEqual(invoice.invoice_line_ids.sale_line_ids, new_sol)
        self.assertFalse(sol.invoice_lines)
        self.assertEqual(sol.invoice_status, 'to invoice')
        self.assertIn(invoice.name, order.message_ids[0].body)

    def test_a_failed_zero_invoice_never_blocks_the_replacement(self):
        order, _sol = self._make_order()

        def _boom(_self):
            raise ValueError('no sale journal')
        self.patch(type(self.env['sale.order']), '_prepare_invoice', _boom)
        new_sol = self._replace(order)

        self.assertTrue(new_sol.move_ids.picking_id)
        self.assertFalse(new_sol.invoice_lines)
        self.assertEqual(new_sol.invoice_status, 'to invoice')
        self.assertIn('Create Invoice', order.message_ids[0].body)
        self.assertEqual(len(self.env['luumos.shopify.order.replacement.queue.line'].search(
            [('luumos_shopify_instance_id', '=', self.instance.id)])), 1)

    def test_confirm_refuses_unconfirmed_order_and_empty_lines(self):
        order, _sol = self._make_order(confirm=False)
        Wizard = self.env['luumos.shopify.order.replacement.wizard'].with_context(
            active_id=order.id, active_model='sale.order')
        wizard = Wizard.create({'line_ids': [(0, 0, {'product_id': self.product.id, 'quantity': 1})]})
        with self.assertRaises(Exception):
            wizard.action_confirm_replacement()
        order.action_confirm()
        wizard = Wizard.create({})  # all pre-filled rows at qty 0
        with self.assertRaises(Exception):
            wizard.action_confirm_replacement()


@tagged('post_install', '-at_install')
class TestLuumosShopifyOrderRemovalWizard(_WizardCase):

    def _invoice(self, order):
        invoice = order._create_invoices()
        invoice.action_post()
        return invoice

    def _wizard(self, order, sol, qty, reason=None):
        wizard = self.env['luumos.shopify.order.removal.wizard'].with_context(
            active_id=order.id, active_model='sale.order').create({})
        wline = wizard.line_ids.filtered(lambda l: l.sale_order_line_id == sol)
        self.assertTrue(wline, 'the undelivered line must be offered for removal')
        wline.write({
            'qty_to_remove': qty,
            'reason_id': (reason or self.env.ref('shopify_connector_by_luumos.reason_other')).id,
        })
        return wizard

    def test_removal_cuts_move_and_qty_posts_credit_note_gate_off(self):
        order, sol = self._make_order(qty=2.0)
        invoice = self._invoice(order)
        self.env['ir.config_parameter'].sudo().set_param(SYNC_PARAM, '0')

        def _boom(_self):
            raise AssertionError('gate OFF must never build a Shopify client')
        self.patch(type(self.instance), '_luumos_shopify_get_client', _boom)

        self._wizard(order, sol, 1.0).action_confirm_removal()

        self.assertEqual(sol.product_uom_qty, 1.0)
        move = sol.move_ids.filtered(lambda m: m.state != 'cancel')
        self.assertEqual(sum(move.mapped('product_uom_qty')), 1.0)
        credit_note = self.env['account.move'].search([
            ('move_type', '=', 'out_refund'), ('reversed_entry_id', '=', invoice.id)])
        self.assertEqual(len(credit_note), 1)
        self.assertEqual(credit_note.state, 'posted')
        self.assertEqual(credit_note.invoice_line_ids.quantity, 1.0)
        self.assertEqual(credit_note.payment_state, 'not_paid')  # left open
        self.assertFalse(self.env['luumos.shopify.order.removal.queue.line'].search(
            [('luumos_shopify_instance_id', '=', self.instance.id)]))
        # Every step is on the order chatter: removal, credit note, refund gate.
        bodies = ' '.join(order.message_ids.mapped('body'))
        self.assertIn('Items removed from the order', bodies)
        self.assertIn('Credit note posted for item removal', bodies)
        self.assertIn('no Shopify refund was queued', bodies)

    def test_removal_gate_on_enqueues_refund_with_credit_note(self):
        order, sol = self._make_order(qty=2.0)
        invoice = self._invoice(order)
        self.env['ir.config_parameter'].sudo().set_param(SYNC_PARAM, '1')

        self._wizard(order, sol, 2.0).action_confirm_removal()

        self.assertEqual(sol.product_uom_qty, 0.0)
        self.assertTrue(all(m.state == 'cancel' for m in sol.move_ids))
        credit_note = self.env['account.move'].search([
            ('move_type', '=', 'out_refund'), ('reversed_entry_id', '=', invoice.id)])
        line = self.env['luumos.shopify.order.removal.queue.line'].search(
            [('luumos_shopify_instance_id', '=', self.instance.id)])
        self.assertEqual(len(line), 1)
        self.assertEqual(line.direction, 'outbound')
        self.assertEqual((line.res_model, line.res_id), ('sale.order', order.id))
        self.assertEqual(line.external_id, ORDER_GID)
        payload = json.loads(line.payload)
        self.assertEqual(payload['credit_note_id'], credit_note.id)
        # Money leg inputs: Odoo's credit note total drives the Shopify refund.
        self.assertEqual(payload['amount'], credit_note.amount_total)
        self.assertEqual(payload['currency'], credit_note.currency_id.name)
        self.assertGreater(payload['amount'], 0)
        self.assertEqual(payload['note'], 'Other')
        self.assertEqual(payload['refund_line_items'], [{
            'line_item_gid': LINE_ITEM_GID, 'quantity': 2, 'restock': False,
        }])

    def test_removal_keeps_the_price_the_customer_was_charged(self):
        """A zeroed line must keep its real price, not fall back to the list price.

        `price_unit` is a stored compute (readonly=False) that depends on
        `product_uom_qty`, so writing the quantity re-prices the line off the
        pricelist. A CHF 75.00 Shopify line came back as the product's CHF 1.00
        Odoo list price, rewriting what the customer had actually been charged.
        """
        order, sol = self._make_order(qty=2.0)
        # Charged 75.00, while the product's own list price is 50.00 — exactly
        # the gap the recompute used to close.
        sol.write({'price_unit': 75.0, 'technical_price_unit': 75.0})
        self.assertNotEqual(sol.price_unit, self.product.list_price)
        self._invoice(order)
        self.env['ir.config_parameter'].sudo().set_param(SYNC_PARAM, '0')

        self._wizard(order, sol, 2.0).action_confirm_removal()

        self.assertEqual(sol.product_uom_qty, 0.0)
        self.assertEqual(sol.price_unit, 75.0,
                         'the removed line still records what was charged')

    def test_delivered_line_is_not_offered(self):
        order, sol = self._make_order(qty=1.0)
        picking = sol.move_ids.picking_id
        picking.action_assign()
        for move in picking.move_ids:
            move.quantity = move.product_uom_qty
            move.picked = True
        picking.button_validate()
        self.assertEqual(sol.qty_delivered, 1.0)
        wizard = self.env['luumos.shopify.order.removal.wizard'].with_context(
            active_id=order.id, active_model='sale.order').create({})
        self.assertFalse(wizard.line_ids)
