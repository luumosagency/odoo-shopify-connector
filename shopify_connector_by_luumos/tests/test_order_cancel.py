# -*- coding: utf-8 -*-
"""Cancel in Shopify — wizard + outbound queue, network-free.

Wizard: the Sync Order Cancels gate refuses BEFORE touching the Odoo order; with
the gate on it cancels the order, reverses the posted invoice into a posted
credit note, posts the chatter trail and enqueues ONE cancel line whose payload
carries the credit note, the Shopify reason enum and the refund/restock flags.

Queue: ``_process_outbound`` runs ``orderCancel`` (``refundMethod`` = original
payment methods), polls the job, re-reads the order, stamps the credit note with
the Shopify refund GID and registers + reconciles the refund payment on the
gateway-mapped journal. An already-cancelled Shopify order skips the mutation; a
job that has not landed yet raises a transient error (retry).

Cancelled on Shopify: the order records it the moment Shopify confirms the
cancellation, and not a moment earlier.
"""
import json

from odoo.exceptions import UserError
from odoo.tests import TransactionCase, tagged

from odoo.addons.shopify_connector_by_luumos.models.queues import luumos_shopify_order_cancel_queue as cancel_queue
from odoo.addons.shopify_connector_by_luumos.services.graphql_client import (
    ShopifyAPIError, ShopifyTransientError,
)

ORDER_GID = 'gid://shopify/Order/5009999999998'
LINE_ITEM_GID = 'gid://shopify/LineItem/7009999999998'
VARIANT_GID = 'gid://shopify/ProductVariant/45009999999998'
REFUND_GID = 'gid://shopify/Refund/4343'
JOB_GID = 'gid://shopify/Job/abc123'
SALE_TXN_GID = 'gid://shopify/OrderTransaction/8101'
SYNC_PARAM = 'shopify_connector_by_luumos.sync_order_cancel'


class _FakeCancelClient:
    """Dispatches on the operation name; ``cancelled`` flips after orderCancel."""

    def __init__(self, amount='50.00', currency='CHF', cancelled=False,
                 job_done=True, lands=True, refund=True, fulfillments=None,
                 fulfillment_cancel_errors=None, refund_total=None,
                 refund_status='SUCCESS', paid=True):
        self.calls = []
        # Right after the cancel the refund can come
        # back with a 0.00 total (refund_total='0.00') or only a PENDING
        # transaction (refund_status='PENDING').
        self.refund_total = refund_total
        self.refund_status = refund_status
        self.paid = paid
        self.amount = amount
        self.currency = currency
        self.cancelled = cancelled
        self.job_done = job_done
        self.lands = lands
        self.refund = refund
        # [(gid, status, [(name, requires_shipping)])]
        self.fulfillments = fulfillments or []
        self.fulfillment_cancel_errors = fulfillment_cancel_errors or []

    def _money(self, amount=None):
        amount = amount or self.amount
        return {'shopMoney': {'amount': amount, 'currencyCode': self.currency},
                'presentmentMoney': {'amount': amount, 'currencyCode': self.currency}}

    def execute(self, query, variables=None, **kwargs):
        self.calls.append((query, variables))
        if 'orderCancel(' in query:
            if self.lands:
                self.cancelled = True
            return {'data': {'orderCancel': {
                'job': {'id': JOB_GID, 'done': self.job_done},
                'orderCancelUserErrors': [],
            }}}
        if 'job(id' in query:
            return {'data': {'job': {'id': JOB_GID, 'done': self.job_done}}}
        if 'fulfillmentCancel(' in query:
            if not self.fulfillment_cancel_errors:
                self.fulfillments = [
                    (gid, 'CANCELLED' if gid == variables['id'] else status, lines)
                    for gid, status, lines in self.fulfillments]
            return {'data': {'fulfillmentCancel': {
                'fulfillment': {'id': variables['id'], 'status': 'CANCELLED'},
                'userErrors': self.fulfillment_cancel_errors,
            }}}
        if 'fulfillments(first' in query:
            return {'data': {'order': {'id': ORDER_GID, 'fulfillments': [{
                'id': gid, 'status': status,
                'fulfillmentLineItems': {'nodes': [{
                    'quantity': 1,
                    'lineItem': {'id': 'gid://shopify/LineItem/%s' % name,
                                 'name': name, 'requiresShipping': ships},
                } for name, ships in lines]},
            } for gid, status, lines in self.fulfillments]}}}
        # ORDER_CANCEL_STATE
        refunds = []
        if self.cancelled and self.refund:
            refunds = [{
                'id': REFUND_GID, 'createdAt': '2026-09-23T10:00:00Z',
                'totalRefundedSet': self._money(self.refund_total),
                'transactions': {'nodes': [{
                    'id': 'gid://shopify/OrderTransaction/8102', 'kind': 'REFUND',
                    'status': self.refund_status, 'gateway': 'shopify_payments',
                    'amountSet': self._money(),
                }]},
            }]
        return {'data': {'order': {
            'id': ORDER_GID, 'name': '#SHPFTEST',
            'cancelledAt': '2026-09-23T10:00:00Z' if self.cancelled else None,
            'cancelReason': 'CUSTOMER' if self.cancelled else None,
            'displayFinancialStatus': 'REFUNDED' if refunds else 'PAID',
            'totalRefundedSet': (self._money(self.refund_total) if refunds
                                 else self._money('0.00')),
            'refunds': refunds,
            'transactions': [{
                'id': SALE_TXN_GID, 'kind': 'SALE', 'status': 'SUCCESS',
                'gateway': 'shopify_payments', 'parentTransaction': None,
                'amountSet': self._money(),
            }] if self.paid else [],
        }}}


class _CancelCase(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Cancel Test Shop',
            'company_id': cls.env.company.id,
            'luumos_shopify_shop_domain': 'cancel-test.myshopify.com',
            'luumos_shopify_currency_code': cls.env.company.currency_id.name,
        })
        cls.Mapper = cls.env['luumos.shopify.external.id']
        cls.product = cls.env['product.product'].create({
            'name': 'Cancel Widget', 'default_code': 'CX-SKU-1', 'type': 'consu',
            'is_storable': True, 'invoice_policy': 'order', 'list_price': 50.0,
        })
        cls.Mapper._luumos_shopify_set(cls.instance, cls.product, 'variant', VARIANT_GID)
        cls.partner = cls.env['res.partner'].create({'name': 'Cancel Customer'})
        cls.journal = cls.env['account.journal'].create({
            'name': 'Shopify Payments Test', 'type': 'bank', 'code': 'SPTST',
            'company_id': cls.env.company.id,
        })
        cls.env['luumos.shopify.payment.gateway'].create({
            'luumos_shopify_instance_id': cls.instance.id,
            'luumos_shopify_gateway_code': 'shopify_payments',
            'journal_id': cls.journal.id,
        })
        cls.reason = cls.env.ref('shopify_connector_by_luumos.reason_customer_cancelled')

    def _make_order(self, invoice=True):
        order = self.env['sale.order'].create({
            'partner_id': self.partner.id,
            'luumos_shopify_instance_id': self.instance.id,
            'luumos_shopify_external_id': ORDER_GID,
        })
        self.Mapper._luumos_shopify_set(self.instance, order, 'order', ORDER_GID)
        self.env['sale.order.line'].create({
            'order_id': order.id,
            'product_id': self.product.id,
            'product_uom_qty': 1.0,
            'price_unit': 50.0,
            'luumos_shopify_line_id': LINE_ITEM_GID,
        })
        order.action_confirm()
        inv = self.env['account.move']
        if invoice:
            inv = order._create_invoices()
            inv.action_post()
        return order, inv

    def _wizard(self, order, **vals):
        wizard = self.env['luumos.shopify.order.cancel.wizard'].with_context(
            active_id=order.id, active_model='sale.order').create(dict({
                'reason_id': self.reason.id}, **vals))
        return wizard

    def _credit_note(self, invoice):
        return self.env['account.move'].search([
            ('move_type', '=', 'out_refund'), ('reversed_entry_id', '=', invoice.id)])

    def _line(self, order, credit_notes, **payload):
        queue = self.env['luumos.shopify.order.cancel.queue'].create({
            'luumos_shopify_instance_id': self.instance.id, 'trigger_source': 'manual'})
        body = {
            'credit_note_ids': credit_notes.ids, 'reason': 'CUSTOMER',
            'reason_name': 'Customer cancelled', 'refund': True, 'restock': True,
            'notify_customer': False, 'staff_note': '',
            'amount': sum(credit_notes.mapped('amount_total')),
            'currency': order.currency_id.name,
        }
        body.update(payload)
        return self.env['luumos.shopify.order.cancel.queue.line'].create({
            'luumos_shopify_queue_id': queue.id,
            'luumos_shopify_instance_id': self.instance.id,
            'entity_type': 'order_cancel',
            'direction': 'outbound',
            'res_model': 'sale.order',
            'res_id': order.id,
            'external_id': ORDER_GID,
            'payload': json.dumps(body),
        })

    def _cancelled_order(self):
        """A PAID order cancelled in Odoo the way the wizard does it, with its
        posted credit note left open (the invoice's receivable is already
        reconciled with the Shopify payment, so the reversal cannot settle
        against it — the real-world shape)."""
        order, invoice = self._make_order()
        self.env['account.payment.register'].with_context(
            active_model='account.move', active_ids=invoice.ids,
        ).create({'journal_id': self.journal.id}).action_create_payments()
        invoice.invalidate_recordset(['payment_state'])
        self.assertIn(invoice.payment_state, ('paid', 'in_payment'))
        order._luumos_shopify_cancel_to_credit_note(reason='test')
        credit_note = self._credit_note(invoice)
        self.assertEqual(credit_note.payment_state, 'not_paid')
        return order, credit_note

    def _run(self, line, **fake_kwargs):
        fake = _FakeCancelClient(**fake_kwargs)
        self.patch(type(self.instance), '_luumos_shopify_get_client', lambda inst: fake)
        self.patch(cancel_queue, 'JOB_POLL_SLEEP_SECONDS', 0)
        result = line._process_outbound()
        return result, fake

    @staticmethod
    def _calls(fake, marker):
        return [v for q, v in fake.calls if marker in q]


@tagged('post_install', '-at_install')
class TestLuumosShopifyOrderCancelWizard(_CancelCase):

    def test_reasons_offered_for_cancel(self):
        offered = self.env['luumos.shopify.order.reason'].search([('for_cancel', '=', True)])
        codes = set(offered.mapped('code'))
        self.assertTrue({'customercancelled', 'outofstock', 'other', 'fraud'} <= codes, codes)
        self.assertEqual(self.env.ref('shopify_connector_by_luumos.reason_cancel_fraud').luumos_shopify_cancel_reason, 'FRAUD')
        self.assertEqual(self.reason.luumos_shopify_cancel_reason, 'CUSTOMER')
        # Cancel-only reasons never show up in the removal / replacement pickers.
        self.assertFalse(self.env['luumos.shopify.order.reason'].search(
            [('code', '=', 'fraud'), ('applies_to', 'in', ('removal', 'replacement', 'both'))]))

    def test_gate_off_refuses_before_cancelling(self):
        order, invoice = self._make_order()
        self.env['ir.config_parameter'].sudo().set_param(SYNC_PARAM, '0')
        with self.assertRaises(UserError):
            self._wizard(order).action_confirm_cancel()
        self.assertEqual(order.state, 'sale')
        self.assertFalse(self._credit_note(invoice))
        self.assertFalse(self.env['luumos.shopify.order.cancel.queue.line'].search(
            [('luumos_shopify_instance_id', '=', self.instance.id)]))

    def test_gate_on_cancels_reverses_and_enqueues(self):
        order, invoice = self._make_order()
        self.env['ir.config_parameter'].sudo().set_param(SYNC_PARAM, '1')

        action = self._wizard(order, staff_note='customer called').action_confirm_cancel()

        self.assertEqual(order.state, 'cancel')
        self.assertEqual(order.luumos_shopify_financial_status, 'Cancelled')
        credit_note = self._credit_note(invoice)
        self.assertEqual(len(credit_note), 1)
        self.assertEqual(credit_note.state, 'posted')
        self.assertEqual(credit_note.amount_total, invoice.amount_total)
        line = self.env['luumos.shopify.order.cancel.queue.line'].search(
            [('luumos_shopify_instance_id', '=', self.instance.id)])
        self.assertEqual(len(line), 1)
        self.assertEqual(action, {'type': 'ir.actions.act_window_close'},
                         'the user stays on the order')
        self.assertEqual(line.direction, 'outbound')
        self.assertEqual((line.res_model, line.res_id), ('sale.order', order.id))
        self.assertEqual(line.external_id, ORDER_GID)
        self.assertEqual(line.luumos_shopify_queue_id.trigger_source, 'manual')
        payload = json.loads(line.payload)
        self.assertEqual(payload['credit_note_ids'], [credit_note.id])
        self.assertEqual(payload['reason'], 'CUSTOMER')
        self.assertTrue(payload['refund'])
        self.assertTrue(payload['restock'])
        self.assertFalse(payload['notify_customer'])
        self.assertEqual(payload['staff_note'], 'customer called')
        self.assertEqual(payload['amount'], credit_note.amount_total)
        # Chatter trail on the order.
        bodies = ' '.join(order.message_ids.mapped('body'))
        self.assertIn('Cancelled in Odoo by', bodies)
        self.assertIn(credit_note.display_name, bodies)
        self.assertIn('Shopify cancellation queued', bodies)
        # A second run on the same order is refused (already cancelled).
        with self.assertRaises(UserError):
            self._wizard(order).action_confirm_cancel()

    def test_the_cancel_wakes_its_drain_cron(self):
        """Shopify is told within seconds, not at the next tick."""
        cron = self.env.ref('shopify_connector_by_luumos.ir_cron_luumos_shopify_drain_order_cancel')
        cron.active = True
        Trigger = self.env['ir.cron.trigger']
        before = Trigger.search_count([('cron_id', '=', cron.id)])
        order, _invoice = self._make_order()
        self.env['ir.config_parameter'].sudo().set_param(SYNC_PARAM, '1')
        self._wizard(order).action_confirm_cancel()
        self.env.cr.precommit.run()
        self.assertEqual(Trigger.search_count([('cron_id', '=', cron.id)]), before + 1)

    def test_removal_and_replacement_have_a_drain_cron(self):
        for model in ('luumos.shopify.order.removal.queue.line',
                      'luumos.shopify.order.replacement.queue.line',
                      'luumos.shopify.order.cancel.queue.line'):
            with self.subTest(model):
                cron = self.env.ref(self.env[model]._luumos_shopify_drain_cron)
                self.assertEqual(cron.model_id.model, model)

    def test_done_delivery_refuses(self):
        order, _invoice = self._make_order()
        self.env['ir.config_parameter'].sudo().set_param(SYNC_PARAM, '1')
        picking = order.picking_ids
        picking.action_assign()
        for move in picking.move_ids:
            move.quantity = move.product_uom_qty
            move.picked = True
        picking.with_context(skip_backorder=True, skip_sms=True).button_validate()
        self.assertEqual(picking.state, 'done')
        with self.assertRaises(UserError):
            self._wizard(order).action_confirm_cancel()
        self.assertEqual(order.state, 'sale')


@tagged('post_install', '-at_install')
class TestLuumosShopifyOrderCancelOutbound(_CancelCase):

    def test_cancels_stamps_and_settles_credit_note(self):
        order, credit_note = self._cancelled_order()
        line = self._line(order, credit_note)
        result, fake = self._run(line, amount='%.2f' % credit_note.amount_total,
                                 currency=credit_note.currency_id.name)

        cancels = self._calls(fake, 'orderCancel(')
        self.assertEqual(len(cancels), 1)
        variables = cancels[0]
        self.assertEqual(variables['orderId'], ORDER_GID)
        self.assertEqual(variables['reason'], 'CUSTOMER')
        self.assertTrue(variables['restock'])
        self.assertEqual(variables['refundMethod'], {'originalPaymentMethodsRefund': True})
        self.assertTrue(self._calls(fake, 'job(id'))
        # Double-CN guard: the credit note now resolves from the Shopify refund GID.
        self.assertEqual(
            self.Mapper._luumos_shopify_resolve(self.instance, 'refund', REFUND_GID), credit_note)
        # Refund payment registered on the gateway-mapped journal and reconciled.
        credit_note.invalidate_recordset(['payment_state', 'amount_residual'])
        self.assertIn(credit_note.payment_state, ('paid', 'in_payment'))
        payment = self.env['account.payment'].search([
            ('journal_id', '=', self.journal.id), ('partner_id', '=', self.partner.id),
            ('payment_type', '=', 'outbound')])
        self.assertEqual(len(payment), 1)
        self.assertAlmostEqual(payment.amount, credit_note.amount_total, places=2)
        self.assertIn(REFUND_GID, result['summary'])
        self.assertIn('registered and reconciled', result['summary'])
        self.assertEqual(result['actual_cost'], 10)

    def test_already_cancelled_skips_mutation_but_settles(self):
        order, credit_note = self._cancelled_order()
        line = self._line(order, credit_note)
        result, fake = self._run(line, cancelled=True,
                                 amount='%.2f' % credit_note.amount_total,
                                 currency=credit_note.currency_id.name)
        self.assertFalse(self._calls(fake, 'orderCancel('))
        self.assertIn('already cancelled', result['summary'])
        credit_note.invalidate_recordset(['payment_state'])
        self.assertIn(credit_note.payment_state, ('paid', 'in_payment'))

    def test_job_not_landed_is_transient(self):
        order, credit_note = self._cancelled_order()
        line = self._line(order, credit_note)
        with self.assertRaises(ShopifyTransientError):
            self._run(line, job_done=False, lands=False)
        credit_note.invalidate_recordset(['payment_state'])
        self.assertEqual(credit_note.payment_state, 'not_paid')
        self.assertFalse(self.Mapper._luumos_shopify_resolve(self.instance, 'refund', REFUND_GID))

    def test_no_refund_requested_leaves_credit_note_open(self):
        order, credit_note = self._cancelled_order()
        line = self._line(order, credit_note, refund=False)
        result, fake = self._run(line, refund=False)
        variables = self._calls(fake, 'orderCancel(')[0]
        self.assertIsNone(variables['refundMethod'])
        credit_note.invalidate_recordset(['payment_state'])
        self.assertEqual(credit_note.payment_state, 'not_paid')
        self.assertIn('no Shopify refund requested', result['summary'])

    def test_retry_never_double_pays(self):
        order, credit_note = self._cancelled_order()
        line = self._line(order, credit_note)
        kwargs = dict(amount='%.2f' % credit_note.amount_total,
                      currency=credit_note.currency_id.name)
        self._run(line, **kwargs)
        self._run(line, cancelled=True, **kwargs)
        payments = self.env['account.payment'].search([
            ('journal_id', '=', self.journal.id), ('partner_id', '=', self.partner.id),
            ('payment_type', '=', 'outbound')])
        self.assertEqual(len(payments), 1)

    # -- refund read right after the cancel -- #

    def _money_kwargs(self, credit_note, **extra):
        return dict(amount='%.2f' % credit_note.amount_total,
                    currency=credit_note.currency_id.name, **extra)

    def _outbound_payments(self):
        return self.env['account.payment'].search([
            ('journal_id', '=', self.journal.id), ('partner_id', '=', self.partner.id),
            ('payment_type', '=', 'outbound')])

    def test_a_zero_refund_total_settles_from_its_transactions(self):
        """The refund came back with totalRefundedSet 0.00 while its REFUND
        transaction had already succeeded: the transaction gives the amount."""
        order, credit_note = self._cancelled_order()
        line = self._line(order, credit_note)
        result, _fake = self._run(line, **self._money_kwargs(
            credit_note, refund_total='0.00'))

        self.assertEqual(
            self.Mapper._luumos_shopify_resolve(self.instance, 'refund', REFUND_GID), credit_note)
        credit_note.invalidate_recordset(['payment_state'])
        self.assertIn(credit_note.payment_state, ('paid', 'in_payment'))
        payment = self._outbound_payments()
        self.assertEqual(len(payment), 1)
        self.assertAlmostEqual(payment.amount, credit_note.amount_total, places=2)
        self.assertIn('registered and reconciled', result['summary'])

    def test_a_refund_not_visible_yet_is_retried(self):
        """Paid order, refund requested, cancelledAt set but no refund on the
        order yet: retry instead of booking "no money refund"."""
        order, credit_note = self._cancelled_order()
        line = self._line(order, credit_note)
        with self.assertRaisesRegex(ShopifyTransientError, 'refund is not visible'):
            self._run(line, **self._money_kwargs(credit_note, refund=False))
        credit_note.invalidate_recordset(['payment_state'])
        self.assertEqual(credit_note.payment_state, 'not_paid')
        self.assertFalse(self._outbound_payments())

    def test_the_retry_settles_once_the_refund_shows(self):
        order, credit_note = self._cancelled_order()
        line = self._line(order, credit_note)
        with self.assertRaises(ShopifyTransientError):
            self._run(line, **self._money_kwargs(credit_note, refund=False))
        line.attempt = 1
        result, fake = self._run(line, **self._money_kwargs(credit_note, cancelled=True))
        self.assertFalse(self._calls(fake, 'orderCancel('), 'never cancelled twice')
        credit_note.invalidate_recordset(['payment_state'])
        self.assertIn(credit_note.payment_state, ('paid', 'in_payment'))
        self.assertEqual(len(self._outbound_payments()), 1)

    def test_the_wait_for_a_refund_is_bounded(self):
        """Cancelled without a refund in the Shopify admin: after the bounded
        wait the credit note is left open with a note, no endless retry."""
        order, credit_note = self._cancelled_order()
        line = self._line(order, credit_note)
        line.attempt = cancel_queue.REFUND_WAIT_ATTEMPTS
        result, _fake = self._run(line, **self._money_kwargs(
            credit_note, cancelled=True, refund=False))
        credit_note.invalidate_recordset(['payment_state'])
        self.assertEqual(credit_note.payment_state, 'not_paid')
        self.assertFalse(self._outbound_payments())
        self.assertTrue(result['summary'])

    def test_a_pending_refund_is_not_booked(self):
        """PENDING is not money moved: no payment, a note, and no retry loop."""
        order, credit_note = self._cancelled_order()
        line = self._line(order, credit_note)
        result, _fake = self._run(line, **self._money_kwargs(
            credit_note, refund_total='0.00', refund_status='PENDING'))
        credit_note.invalidate_recordset(['payment_state'])
        self.assertEqual(credit_note.payment_state, 'not_paid')
        self.assertFalse(self._outbound_payments())
        self.assertFalse(self.Mapper._luumos_shopify_resolve(self.instance, 'refund', REFUND_GID))
        self.assertIn('still pending', result['summary'])

    def test_an_unpaid_order_is_not_retried(self):
        """No SALE / CAPTURE ever succeeded: there is no refund to wait for."""
        order, credit_note = self._cancelled_order()
        line = self._line(order, credit_note)
        result, _fake = self._run(line, **self._money_kwargs(
            credit_note, refund=False, paid=False))
        self.assertEqual(line.attempt, 0)
        credit_note.invalidate_recordset(['payment_state'])
        self.assertEqual(credit_note.payment_state, 'not_paid')
        self.assertTrue(result['summary'])

    # -- outstanding fulfillments ------------------------------ #

    INSURANCE = ('Versandversicherung - Premium Basket', False)
    SHOE = ('Magnet Core Tanzschuhe', True)

    def test_an_insurance_only_fulfillment_is_cancelled_first(self):
        """Insureful marks the Versandversicherung fulfilled at checkout; nothing
        shipped, so its fulfillment is cancelled and then the whole order."""
        order, credit_note = self._cancelled_order()
        line = self._line(order, credit_note)
        result, fake = self._run(
            line, amount='%.2f' % credit_note.amount_total,
            currency=credit_note.currency_id.name,
            fulfillments=[('gid://shopify/Fulfillment/1', 'SUCCESS', [self.INSURANCE])])
        cancels = self._calls(fake, 'fulfillmentCancel(')
        self.assertEqual(cancels, [{'id': 'gid://shopify/Fulfillment/1'}])
        operations = [q for q, _v in fake.calls]
        self.assertLess(
            next(i for i, q in enumerate(operations) if 'fulfillmentCancel(' in q),
            next(i for i, q in enumerate(operations) if 'orderCancel(' in q),
            'the fulfillment is cancelled before the order')
        self.assertEqual(len(self._calls(fake, 'orderCancel(')), 1)
        self.assertIn('Versandversicherung', result['summary'])
        credit_note.invalidate_recordset(['payment_state'])
        self.assertIn(credit_note.payment_state, ('paid', 'in_payment'))

    def test_shipped_goods_refuse_the_cancel(self):
        order, credit_note = self._cancelled_order()
        line = self._line(order, credit_note)
        with self.assertRaisesRegex(ShopifyAPIError, 'Magnet Core'):
            self._run(line, fulfillments=[
                ('gid://shopify/Fulfillment/2', 'SUCCESS', [self.INSURANCE, self.SHOE])])
        # Nothing was changed on Shopify.
        fake = self.instance._luumos_shopify_get_client()
        self.assertFalse(self._calls(fake, 'fulfillmentCancel('))
        self.assertFalse(self._calls(fake, 'orderCancel('))

    def test_cancelled_fulfillments_are_ignored(self):
        order, credit_note = self._cancelled_order()
        line = self._line(order, credit_note)
        _result, fake = self._run(
            line, amount='%.2f' % credit_note.amount_total,
            currency=credit_note.currency_id.name,
            fulfillments=[('gid://shopify/Fulfillment/3', 'CANCELLED', [self.SHOE])])
        self.assertFalse(self._calls(fake, 'fulfillmentCancel('))
        self.assertEqual(len(self._calls(fake, 'orderCancel(')), 1)

    def test_a_refused_fulfillment_cancel_stops_before_the_order_cancel(self):
        order, credit_note = self._cancelled_order()
        line = self._line(order, credit_note)
        with self.assertRaisesRegex(ShopifyAPIError, 'fulfillmentCancel'):
            self._run(line, fulfillments=[
                ('gid://shopify/Fulfillment/4', 'SUCCESS', [self.INSURANCE])],
                fulfillment_cancel_errors=[{'field': ['id'], 'message': 'nope'}])
        fake = self.instance._luumos_shopify_get_client()
        self.assertFalse(self._calls(fake, 'orderCancel('))

    def test_already_cancelled_order_reads_no_fulfillments(self):
        order, credit_note = self._cancelled_order()
        line = self._line(order, credit_note)
        _result, fake = self._run(
            line, cancelled=True, amount='%.2f' % credit_note.amount_total,
            currency=credit_note.currency_id.name,
            fulfillments=[('gid://shopify/Fulfillment/5', 'SUCCESS', [self.INSURANCE])])
        self.assertFalse(self._calls(fake, 'fulfillmentCancel('))


@tagged('post_install', '-at_install')
class TestLuumosShopifyCancelledInShopifyStatus(_CancelCase):
    """The order records "cancelled on Shopify" only once Shopify confirms it."""

    def test_mark_sets_the_financial_status(self):
        order, _inv = self._make_order(invoice=False)
        order._luumos_shopify_mark_cancelled_in_shopify()
        self.assertEqual(order.luumos_shopify_financial_status, 'Cancelled')

    def test_inbound_cancellation_is_recorded_on_an_already_cancelled_order(self):
        order, _inv = self._make_order(invoice=False)
        order._luumos_shopify_cancel_to_credit_note(reason='cancelled in Odoo first')
        self.assertEqual(order.state, 'cancel')
        applied = self.env['luumos.shopify.order.queue.line']._luumos_shopify_maybe_cancel(
            order, {'cancelledAt': '2026-09-27T10:00:00Z'})
        self.assertFalse(applied, 'nothing to mirror, the order is already cancelled')
        self.assertEqual(order.luumos_shopify_financial_status, 'Cancelled')
