# -*- coding: utf-8 -*-
"""Unit tests for the payment posting / auto-workflow.

No network: the workflow is driven directly on a locally built ``sale.order``,
plus one end-to-end pass through the order queue whose ``_luumos_shopify_hydrate`` is
patched to the recorded fixture. Asserted behaviour:

* ``paid`` + ``auto_create_invoice`` + a gateway journal → invoice POSTED and the
  payment REGISTERED (invoice reaches a settled ``payment_state``);
* ``partially_paid`` → invoice posted, NO payment registered (manual decision);
* ``pending`` → order confirmed only, no invoice, no payment;
* no gateway mapping → order untouched, no crash;
* re-running the workflow is idempotent — no second invoice, no second payment;
* an accounting failure never propagates out of the workflow.
"""
import json
import os

from psycopg2 import errors as pg_errors

from odoo.tests import TransactionCase, tagged

FIXTURE_DIR = os.path.join(os.path.dirname(__file__), 'fixtures')

ORDER_GID = 'gid://shopify/Order/5001234567890'
CUSTOMER_GID = 'gid://shopify/Customer/7001234567890'
VARIANT_GID_1 = 'gid://shopify/ProductVariant/45001234567890'
VARIANT_GID_2 = 'gid://shopify/ProductVariant/45001234567891'
GATEWAY_CODE = 'shopify_payments'


def _load_order():
    """Load the recorded order fixture, returning the inner `order` dict."""
    with open(os.path.join(FIXTURE_DIR, 'order_with_line_items.json'), encoding='utf-8') as fh:
        return json.load(fh)['data']['order']


@tagged('post_install', '-at_install')
class TestLuumosShopifyPaymentWorkflow(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.company = cls.env.company
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Payment Workflow Test Shop',
            'company_id': cls.company.id,
            'luumos_shopify_shop_domain': 'payment-workflow-test.myshopify.com',
            'luumos_shopify_currency_code': 'CHF',
        })
        # Queue lines require a header (luumos_shopify_queue_id is required=True).
        cls.queue = cls.env['luumos.shopify.order.queue'].create({
            'luumos_shopify_instance_id': cls.instance.id,
        })
        cls.Mapper = cls.env['luumos.shopify.external.id']

        cls.partner = cls.env['res.partner'].create({
            'name': 'Lena Meier',
            'email': 'lena.meier@example.ch',
            'customer_rank': 1,
        })
        cls.Mapper._luumos_shopify_set(cls.instance, cls.partner, 'customer', CUSTOMER_GID)

        # Invoice-policy "order" so `_create_invoices()` works without a delivery.
        cls.product = cls.env['product.product'].create({
            'name': 'Merino Wool Beanie - Charcoal',
            'default_code': 'BEANIE-CHR',
            'type': 'consu',
            'invoice_policy': 'order',
            'list_price': 27.66,
            'taxes_id': [(6, 0, [])],
        })
        cls.product2 = cls.env['product.product'].create({
            'name': 'Merino Wool Beanie - Oatmeal',
            'default_code': 'BEANIE-OAT',
            'type': 'consu',
            'invoice_policy': 'order',
            'list_price': 27.66,
            'taxes_id': [(6, 0, [])],
        })
        cls.Mapper._luumos_shopify_set(cls.instance, cls.product, 'variant', VARIANT_GID_1)
        cls.Mapper._luumos_shopify_set(cls.instance, cls.product2, 'variant', VARIANT_GID_2)

        cls.journal = cls.env['account.journal'].search([
            ('type', '=', 'bank'), ('company_id', '=', cls.company.id),
        ], limit=1)
        cls.method_line = cls.journal.inbound_payment_method_line_ids[:1]

    def setUp(self):
        super().setUp()
        if not self.journal:
            self.skipTest('No bank journal on this company — accounting not configured.')

    # ------------------------------------------------------------------ #
    #  Helpers                                                            #
    # ------------------------------------------------------------------ #

    def _make_gateway(self, **overrides):
        vals = {
            'luumos_shopify_instance_id': self.instance.id,
            'luumos_shopify_gateway_code': GATEWAY_CODE,
            'auto_create_invoice': True,
            'auto_validate_picking': False,
            'journal_id': self.journal.id,
            'payment_method_line_id': self.method_line.id if self.method_line else False,
        }
        vals.update(overrides)
        existing = self.env['luumos.shopify.payment.gateway'].search([
            ('luumos_shopify_instance_id', '=', self.instance.id),
            ('luumos_shopify_gateway_code', '=', vals['luumos_shopify_gateway_code']),
        ])
        existing.unlink()
        return self.env['luumos.shopify.payment.gateway'].create(vals)

    def _make_order(self):
        return self.env['sale.order'].create({
            'partner_id': self.partner.id,
            'company_id': self.company.id,
            'luumos_shopify_instance_id': self.instance.id,
            'luumos_shopify_external_id': ORDER_GID,
            'order_line': [(0, 0, {
                'product_id': self.product.id,
                'product_uom_qty': 2,
                'price_unit': 27.66,
                'tax_ids': [(6, 0, [])],
            })],
        })

    def _make_queue_line(self, external_id=ORDER_GID, fixture=None):
        """Inbound order line whose hydrate is patched to the fixture dict."""
        line = self.env['luumos.shopify.order.queue.line'].create({
            'luumos_shopify_queue_id': self.queue.id,
            'luumos_shopify_instance_id': self.instance.id,
            'entity_type': 'order',
            'direction': 'inbound',
            'external_id': external_id,
            'payload': json.dumps({'body': {}}),
        })
        data = json.loads(json.dumps(fixture if fixture is not None else _load_order()))
        self.patch(type(line), '_luumos_shopify_hydrate', lambda self, _d=data: _d)
        return line

    @staticmethod
    def _customer_invoices(order):
        return order.invoice_ids.filtered(lambda m: m.move_type == 'out_invoice')

    # ------------------------------------------------------------------ #
    #  paid → invoice posted + payment registered                         #
    # ------------------------------------------------------------------ #

    def test_paid_creates_posted_invoice_and_payment(self):
        gateway = self._make_gateway()
        order = self._make_order()

        summary = order._luumos_shopify_apply_payment_workflow(gateway, 'PAID')

        self.assertEqual(summary['status'], 'paid')
        self.assertEqual(summary['errors'], [], 'workflow reported errors: %s' % summary['errors'])
        self.assertEqual(order.state, 'sale', 'order should be confirmed')
        invoices = self._customer_invoices(order)
        self.assertEqual(len(invoices), 1, 'exactly one customer invoice expected')
        self.assertEqual(invoices.state, 'posted')
        self.assertEqual(summary['invoices_posted'], 1)
        self.assertEqual(summary['payments_registered'], 1)
        self.assertIn(invoices.payment_state, ('paid', 'in_payment'))
        self.assertFalse(invoices.amount_residual, 'invoice should be fully paid')

    def test_paid_payment_stores_shopify_order_reference(self):
        """The registered payment's memo is the Shopify order ref."""
        gateway = self._make_gateway()
        order = self._make_order()
        order.luumos_shopify_order_number = '#1042'

        summary = order._luumos_shopify_apply_payment_workflow(gateway, 'PAID')

        self.assertEqual(summary['payments_registered'], 1)
        invoice = self._customer_invoices(order)
        payment = invoice.matched_payment_ids[:1]
        self.assertTrue(payment, 'a reconciled payment should exist')
        self.assertEqual(
            payment.memo, '#1042',
            'payment memo should carry the Shopify order reference')

    def test_paid_with_mismatched_method_line_still_registers_payment(self):
        """A gateway payment method line on a *different* journal must not block
        payment — it is dropped and the wizard uses the journal's default line."""
        other_journal = self.env['account.journal'].search([
            ('type', 'in', ('bank', 'cash')),
            ('company_id', '=', self.company.id),
            ('id', '!=', self.journal.id),
        ], limit=1)
        other_line = (other_journal.inbound_payment_method_line_ids[:1]
                      if other_journal else False)
        if not other_line:
            self.skipTest('No second journal payment method line to mismatch against.')

        gateway = self._make_gateway(payment_method_line_id=other_line.id)
        order = self._make_order()

        summary = order._luumos_shopify_apply_payment_workflow(gateway, 'PAID')

        self.assertEqual(
            summary['errors'], [],
            'a mismatched method line must not raise: %s' % summary['errors'])
        self.assertEqual(
            summary['payments_registered'], 1,
            'payment must still register using the journal default line')
        self.assertIn('payment-method-line-journal-mismatch', summary['skipped'])

    def test_paid_lowercase_webhook_status_behaves_identically(self):
        """Webhook lowercase must fold onto the same branch as the GraphQL enum."""
        gateway = self._make_gateway()
        order = self._make_order()

        summary = order._luumos_shopify_apply_payment_workflow(gateway, 'paid')

        self.assertEqual(summary['status'], 'paid')
        self.assertEqual(summary['payments_registered'], 1)

    # ------------------------------------------------------------------ #
    #  partially_paid → invoice, NO payment                               #
    # ------------------------------------------------------------------ #

    def test_partially_paid_invoices_but_does_not_pay(self):
        gateway = self._make_gateway()
        order = self._make_order()

        summary = order._luumos_shopify_apply_payment_workflow(gateway, 'PARTIALLY_PAID')

        invoices = self._customer_invoices(order)
        self.assertEqual(len(invoices), 1)
        self.assertEqual(invoices.state, 'posted')
        self.assertEqual(summary['payments_registered'], 0)
        self.assertNotEqual(invoices.payment_state, 'paid')
        self.assertIn('partially_paid-manual-payment-required', summary['skipped'])

    # ------------------------------------------------------------------ #
    #  pending / authorized → confirm only                                #
    # ------------------------------------------------------------------ #

    def test_pending_confirms_only(self):
        gateway = self._make_gateway()
        order = self._make_order()

        summary = order._luumos_shopify_apply_payment_workflow(gateway, 'PENDING')

        self.assertEqual(order.state, 'sale')
        self.assertTrue(summary['confirmed'])
        self.assertFalse(self._customer_invoices(order))
        self.assertEqual(summary['invoices_posted'], 0)
        self.assertEqual(summary['payments_registered'], 0)

    def test_authorized_confirms_only(self):
        gateway = self._make_gateway()
        order = self._make_order()

        order._luumos_shopify_apply_payment_workflow(gateway, 'AUTHORIZED')

        self.assertEqual(order.state, 'sale')
        self.assertFalse(self._customer_invoices(order))

    # ------------------------------------------------------------------ #
    #  No gateway mapping → untouched, no crash                           #
    # ------------------------------------------------------------------ #

    def test_no_gateway_mapping_leaves_order_untouched(self):
        order = self._make_order()
        empty_gateway = self.env['luumos.shopify.payment.gateway'].browse()

        summary = order._luumos_shopify_apply_payment_workflow(empty_gateway, 'PAID')

        self.assertEqual(order.state, 'draft', 'order must not be confirmed')
        self.assertFalse(self._customer_invoices(order))
        self.assertIn('no-gateway-mapping', summary['skipped'])
        self.assertEqual(summary['errors'], [])

    # ------------------------------------------------------------------ #
    #  Free order — 100% discount                                #
    # ------------------------------------------------------------------ #

    def _make_free_order(self):
        """An order a 100%-off code zeroes out — Shopify charges nothing."""
        return self.env['sale.order'].create({
            'partner_id': self.partner.id,
            'company_id': self.company.id,
            'luumos_shopify_instance_id': self.instance.id,
            'luumos_shopify_external_id': ORDER_GID,
            'order_line': [(0, 0, {
                'product_id': self.product.id,
                'product_uom_qty': 1,
                'price_unit': 27.66,
                'discount': 100.0,
                'tax_ids': [(6, 0, [])],
            })],
        })

    def test_a_fully_discounted_order_is_invoiced_without_a_gateway(self):
        """Shopify reports NO gateway on an order it never charged.

        The order used to confirm and stop there, with no mapping to add that
        would ever have fixed it.
        """
        order = self._make_free_order()
        self.assertFalse(order.amount_total, 'the discount must zero the order')
        empty_gateway = self.env['luumos.shopify.payment.gateway'].browse()

        summary = order._luumos_shopify_apply_payment_workflow(empty_gateway, 'PAID')

        self.assertEqual(summary['errors'], [],
                         'workflow reported errors: %s' % summary['errors'])
        self.assertIn('free-order-no-gateway', summary['skipped'])
        self.assertNotIn('no-gateway-mapping', summary['skipped'])
        invoices = self._customer_invoices(order)
        self.assertEqual(len(invoices), 1, 'the free order must still be invoiced')
        self.assertEqual(invoices.state, 'posted')
        self.assertEqual(summary['invoices_posted'], 1)
        # Nothing to pay: a zero invoice is settled on posting, so the payment
        # step has no residual to chase and needs no journal.
        self.assertEqual(summary['payments_registered'], 0)
        self.assertFalse(invoices.amount_residual)

    def test_a_free_order_is_not_invoiced_twice(self):
        """The update path replays the workflow — it must stay idempotent."""
        order = self._make_free_order()
        empty_gateway = self.env['luumos.shopify.payment.gateway'].browse()

        order._luumos_shopify_apply_payment_workflow(empty_gateway, 'PAID')
        second = order._luumos_shopify_apply_payment_workflow(empty_gateway, 'PAID')

        self.assertEqual(len(self._customer_invoices(order)), 1)
        self.assertEqual(second['invoices_posted'], 0)

    def test_a_zero_total_order_that_is_not_paid_is_not_invoiced(self):
        """`paid` is half the test — an unpaid zero order is still held back."""
        order = self._make_free_order()
        empty_gateway = self.env['luumos.shopify.payment.gateway'].browse()

        summary = order._luumos_shopify_apply_payment_workflow(empty_gateway, 'PENDING')

        self.assertFalse(self._customer_invoices(order))
        self.assertIn('no-gateway-mapping', summary['skipped'])

    def test_a_paid_order_with_a_total_still_needs_a_gateway(self):
        """The free-order path must not swallow a genuinely unmapped gateway."""
        order = self._make_order()
        self.assertTrue(order.amount_total)
        empty_gateway = self.env['luumos.shopify.payment.gateway'].browse()

        summary = order._luumos_shopify_apply_payment_workflow(empty_gateway, 'PAID')

        self.assertFalse(self._customer_invoices(order))
        self.assertIn('no-gateway-mapping', summary['skipped'])
        self.assertNotIn('free-order-no-gateway', summary['skipped'])

    def test_a_mapping_that_says_no_still_means_no_for_a_free_order(self):
        """A shop that turned auto-invoicing off keeps it off, free or not."""
        gateway = self._make_gateway(auto_create_invoice=False)
        order = self._make_free_order()

        summary = order._luumos_shopify_apply_payment_workflow(gateway, 'PAID')

        self.assertFalse(self._customer_invoices(order))
        self.assertIn('auto_create_invoice-off', summary['skipped'])

    # ------------------------------------------------------------------ #
    #  Idempotency                                                        #
    # ------------------------------------------------------------------ #

    def test_rerun_does_not_double_invoice_or_double_pay(self):
        gateway = self._make_gateway()
        order = self._make_order()

        order._luumos_shopify_apply_payment_workflow(gateway, 'PAID')
        invoices_after_first = self._customer_invoices(order)
        payments_after_first = invoices_after_first.matched_payment_ids

        second = order._luumos_shopify_apply_payment_workflow(gateway, 'PAID')

        invoices_after_second = self._customer_invoices(order)
        self.assertEqual(len(invoices_after_second), 1, 'must not double-invoice')
        self.assertEqual(invoices_after_first, invoices_after_second)
        self.assertEqual(second['invoices_posted'], 0)
        self.assertEqual(second['payments_registered'], 0, 'must not double-pay')
        self.assertIn('invoice-already-exists', second['skipped'])
        self.assertIn('nothing-to-pay', second['skipped'])
        self.assertEqual(
            invoices_after_second.matched_payment_ids, payments_after_first,
            'no additional payment should have been matched')

    # ------------------------------------------------------------------ #
    #  A credit note on an invoiced line must not trigger a second invoice #
    # ------------------------------------------------------------------ #

    def _credit_whole_quantity(self, order, price_unit):
        """A posted credit note on the order line: full quantity, own price."""
        line = order.order_line
        note = self.env['account.move'].create({
            'move_type': 'out_refund',
            'partner_id': order.partner_id.id,
            'invoice_line_ids': [(0, 0, {
                'product_id': line.product_id.id,
                'quantity': line.product_uom_qty,
                'price_unit': price_unit,
                'tax_ids': [(6, 0, [])],
                'sale_line_ids': [(6, 0, line.ids)],
            })],
        })
        note.action_post()
        return note

    def _shopify_money(self, order, kind, amount, gid):
        return self.env['luumos.shopify.order.transaction'].create({
            'order_id': order.id,
            'luumos_shopify_instance_id': self.instance.id,
            'luumos_shopify_external_id': gid,
            'kind': kind,
            'status': 'success',
            'amount': amount,
            'currency_id': order.currency_id.id,
        })

    def test_a_price_reduction_credit_note_does_not_invoice_the_order_again(self):
        gateway = self._make_gateway()
        order = self._make_order()
        order._luumos_shopify_apply_payment_workflow(gateway, 'PAID')
        self._shopify_money(order, 'sale', 55.32, 'gid://shopify/OrderTransaction/1')
        self._credit_whole_quantity(order, 5.0)
        self.assertEqual(order.invoice_status, 'to invoice')

        second = order._luumos_shopify_apply_payment_workflow(gateway, 'PAID')

        self.assertEqual(len(self._customer_invoices(order)), 1)
        self.assertEqual(second['invoices_posted'], 0)
        self.assertEqual(second['payments_registered'], 0)
        self.assertIn('reinvoice-after-credit-note', second['skipped'])

    def test_without_shopify_transactions_the_credited_order_is_still_held(self):
        gateway = self._make_gateway()
        order = self._make_order()
        order._luumos_shopify_apply_payment_workflow(gateway, 'PAID')
        self._credit_whole_quantity(order, 5.0)

        second = order._luumos_shopify_apply_payment_workflow(gateway, 'PAID')

        self.assertEqual(len(self._customer_invoices(order)), 1)
        self.assertIn('reinvoice-after-credit-note', second['skipped'])

    def test_a_line_shopify_charged_again_is_invoiced_again(self):
        gateway = self._make_gateway()
        order = self._make_order()
        order._luumos_shopify_apply_payment_workflow(gateway, 'PAID')
        self._credit_whole_quantity(order, 27.66)
        self._shopify_money(order, 'sale', 55.32, 'gid://shopify/OrderTransaction/1')
        self._shopify_money(order, 'refund', 55.32, 'gid://shopify/OrderTransaction/2')
        self._shopify_money(order, 'sale', 55.32, 'gid://shopify/OrderTransaction/3')

        second = order._luumos_shopify_apply_payment_workflow(gateway, 'PAID')

        self.assertEqual(len(self._customer_invoices(order)), 2)
        self.assertNotIn('reinvoice-after-credit-note', second['skipped'])

    def test_a_raised_quantity_is_still_invoiced(self):
        gateway = self._make_gateway()
        order = self._make_order()
        order._luumos_shopify_apply_payment_workflow(gateway, 'PAID')
        order.order_line.with_context(luumos_shopify_bypass_lock=True).product_uom_qty = 3

        second = order._luumos_shopify_apply_payment_workflow(gateway, 'PAID')

        self.assertEqual(len(self._customer_invoices(order)), 2)
        self.assertNotIn('reinvoice-after-credit-note', second['skipped'])

    # ------------------------------------------------------------------ #
    #  Failure isolation                                                  #
    # ------------------------------------------------------------------ #

    def test_accounting_failure_is_swallowed(self):
        """An exploding invoice step must not propagate — the order survives."""
        gateway = self._make_gateway()
        order = self._make_order()

        def _boom(self):
            raise ValueError('simulated accounting failure')

        self.patch(type(order), '_create_invoices', _boom)
        summary = order._luumos_shopify_apply_payment_workflow(gateway, 'PAID')

        self.assertTrue(summary['errors'], 'the failure should be recorded')
        self.assertTrue(order.exists())
        self.assertEqual(order.state, 'sale', 'confirm still happened')
        self.assertFalse(self._customer_invoices(order))

    def test_confirm_serialization_failure_propagates(self):
        """A PG concurrency error on confirm re-raises so the queue line retries.

        Regression: an order stayed a silent draft because the confirm hit a
        serialization failure, the step swallowed it, and nothing ever retried.
        """
        gateway = self._make_gateway()
        order = self._make_order()

        def _busy(self):
            raise pg_errors.SerializationFailure(
                'could not serialize access due to concurrent update')

        self.patch(type(order), 'action_confirm', _busy)
        with self.assertRaises(pg_errors.SerializationFailure):
            order._luumos_shopify_apply_payment_workflow(gateway, 'PAID')
        self.assertEqual(order.state, 'draft')

    def test_invoice_deadlock_propagates(self):
        """The same holds for a later step, not just the confirm."""
        gateway = self._make_gateway()
        order = self._make_order()

        def _deadlock(self):
            raise pg_errors.DeadlockDetected('deadlock detected')

        self.patch(type(order), '_create_invoices', _deadlock)
        with self.assertRaises(pg_errors.DeadlockDetected):
            order._luumos_shopify_apply_payment_workflow(gateway, 'PAID')

    def test_queue_import_serialization_failure_propagates(self):
        """Through the queue: the error leaves _process_inbound, so the drain retries."""
        self._make_gateway()
        line = self._make_queue_line()

        def _busy(self):
            raise pg_errors.SerializationFailure(
                'could not serialize access due to concurrent update')

        self.patch(type(self.env['sale.order']), 'action_confirm', _busy)
        with self.assertRaises(pg_errors.SerializationFailure):
            line._process_inbound()

    # ------------------------------------------------------------------ #
    #  End-to-end through the order queue                                 #
    # ------------------------------------------------------------------ #

    def test_queue_import_runs_the_workflow(self):
        """The fixture order (PAID / shopify_payments) is invoiced + paid on import."""
        self._make_gateway()
        line = self._make_queue_line()

        line._process_inbound()

        order = self.env['sale.order'].search([
            ('luumos_shopify_instance_id', '=', self.instance.id),
            ('luumos_shopify_external_id', '=', ORDER_GID),
        ], limit=1)
        self.assertTrue(order, 'order should have been imported')
        self.assertEqual(order.state, 'sale')
        invoices = self._customer_invoices(order)
        self.assertEqual(len(invoices), 1)
        self.assertEqual(invoices.state, 'posted')
        self.assertIn(invoices.payment_state, ('paid', 'in_payment'))

    def test_queue_import_without_mapping_still_imports(self):
        """No gateway mapping → the order still imports, just without workflow."""
        self.env['luumos.shopify.payment.gateway'].search([
            ('luumos_shopify_instance_id', '=', self.instance.id),
        ]).unlink()
        line = self._make_queue_line()

        line._process_inbound()

        order = self.env['sale.order'].search([
            ('luumos_shopify_instance_id', '=', self.instance.id),
            ('luumos_shopify_external_id', '=', ORDER_GID),
        ], limit=1)
        self.assertTrue(order, 'order should have been imported')
        self.assertEqual(order.state, 'draft')
        self.assertFalse(self._customer_invoices(order))

    # ------------------------------------------------------------------ #
    #  Shopify payment detail stamping                                   #
    # ------------------------------------------------------------------ #

    def test_payment_detail_stamped_onto_registered_payment(self):
        """A SALE/SUCCESS transaction's detail lands on the registered payment.

        The primary money-in transaction's id / gateway /
        authorizationCode / receipt charge id / parentTransaction id / order name
        are stamped onto the ``account.payment`` the workflow registered.
        """
        self._make_gateway()
        body = _load_order()
        body['transactions'] = [{
            'id': 'gid://shopify/OrderTransaction/6001234567890',
            'gateway': 'shopify_payments',
            'kind': 'SALE',
            'status': 'SUCCESS',
            'authorizationCode': 'AUTH-XYZ-42',
            'parentTransaction': {'id': 'gid://shopify/OrderTransaction/6001234500000'},
            'receiptJson': json.dumps({'id': 'ch_3PabcCharge123', 'object': 'charge'}),
            'amountSet': {'shopMoney': {'amount': '64.30', 'currencyCode': 'CHF'}},
        }]
        line = self._make_queue_line(fixture=body)

        line._process_inbound()

        order = self.env['sale.order'].search([
            ('luumos_shopify_instance_id', '=', self.instance.id),
            ('luumos_shopify_external_id', '=', ORDER_GID),
        ], limit=1)
        self.assertTrue(order, 'order should have been imported')
        payment = order.invoice_ids.matched_payment_ids.filtered(
            lambda p: p.payment_type == 'inbound')[:1]
        self.assertTrue(payment, 'an inbound payment should have been registered')
        self.assertEqual(
            payment.luumos_shopify_payment_id, 'gid://shopify/OrderTransaction/6001234567890')
        self.assertEqual(payment.luumos_shopify_gateway, 'shopify_payments')
        self.assertEqual(payment.luumos_shopify_authorization_key, 'AUTH-XYZ-42')
        self.assertEqual(payment.luumos_shopify_gateway_payment_id, 'ch_3PabcCharge123')
        self.assertEqual(
            payment.luumos_shopify_initial_payment_id,
            'gid://shopify/OrderTransaction/6001234500000')
        self.assertEqual(payment.luumos_shopify_order_number, '#1042')
        self.assertEqual(payment.luumos_shopify_order_id, order)
        self.assertEqual(payment.luumos_shopify_instance_id, self.instance)

    def _register_full_payment(self, invoice):
        """Register + reconcile a single full payment on a posted invoice."""
        wizard = self.env['account.payment.register'].with_context(
            active_model='account.move', active_ids=invoice.ids,
        ).create({'journal_id': self.journal.id})
        wizard.action_create_payments()

    @staticmethod
    def _money_in(txn_id, amount, code):
        return {
            'id': txn_id, 'gateway': 'shopify_payments', 'kind': 'SALE',
            'status': 'SUCCESS',
            'amountSet': {'presentmentMoney': {'amount': amount, 'currencyCode': code}},
        }

    def test_multi_payment_stamps_each_payment_with_its_own_transaction(self):
        """Deposit + later balance: each payment gets its OWN transaction.

        The shape: an order is paid, a new product is added in Odoo and the
        balance is paid later in Shopify. The balance payment must carry the
        balance transaction's id, not inherit the deposit transaction's (the old
        bug stamped the first money-in transaction onto every unstamped payment).
        """
        self._make_gateway()
        order = self._make_order()  # one line: 2 x 27.66 = 55.32
        order.action_confirm()
        inv1 = order._create_invoices()
        inv1.action_post()
        self._register_full_payment(inv1)  # deposit payment = 55.32

        # A new product is added later and invoiced/paid on its own.
        order.write({'order_line': [(0, 0, {
            'product_id': self.product2.id, 'product_uom_qty': 1,
            'price_unit': 10.00, 'tax_ids': [(6, 0, [])],
        })]})
        inv2 = order._create_invoices()
        inv2.action_post()
        self._register_full_payment(inv2)  # balance payment = 10.00

        code = order.currency_id.name
        body = {'name': '#1042', 'transactions': [
            self._money_in('gid://shopify/OrderTransaction/DEPOSIT', '55.32', code),
            self._money_in('gid://shopify/OrderTransaction/BALANCE', '10.00', code),
        ]}
        line = self._make_queue_line()
        line._luumos_shopify_apply_payment_details(self.instance, order, body)

        pay1 = inv1.matched_payment_ids.filtered(lambda p: p.payment_type == 'inbound')[:1]
        pay2 = inv2.matched_payment_ids.filtered(lambda p: p.payment_type == 'inbound')[:1]
        self.assertEqual(pay1.luumos_shopify_payment_id, 'gid://shopify/OrderTransaction/DEPOSIT')
        self.assertEqual(pay2.luumos_shopify_payment_id, 'gid://shopify/OrderTransaction/BALANCE',
                         'the balance payment must not inherit the deposit transaction id')

    def test_balance_payment_skips_already_claimed_transaction(self):
        """Re-import after the balance is paid: the deposit txn is not re-used.

        The deposit payment is already stamped from an earlier pass; the second
        pass (both transactions now present) must stamp the still-unstamped balance
        payment with the BALANCE transaction, never the already-claimed deposit one.
        """
        self._make_gateway()
        order = self._make_order()
        order.action_confirm()
        inv1 = order._create_invoices()
        inv1.action_post()
        self._register_full_payment(inv1)
        order.write({'order_line': [(0, 0, {
            'product_id': self.product2.id, 'product_uom_qty': 1,
            'price_unit': 10.00, 'tax_ids': [(6, 0, [])],
        })]})
        inv2 = order._create_invoices()
        inv2.action_post()
        self._register_full_payment(inv2)

        # Simulate the first pass having already stamped the deposit payment.
        pay1 = inv1.matched_payment_ids.filtered(lambda p: p.payment_type == 'inbound')[:1]
        pay1.luumos_shopify_payment_id = 'gid://shopify/OrderTransaction/DEPOSIT'

        code = order.currency_id.name
        body = {'name': '#1042', 'transactions': [
            self._money_in('gid://shopify/OrderTransaction/DEPOSIT', '55.32', code),
            self._money_in('gid://shopify/OrderTransaction/BALANCE', '10.00', code),
        ]}
        line = self._make_queue_line()
        line._luumos_shopify_apply_payment_details(self.instance, order, body)

        pay2 = inv2.matched_payment_ids.filtered(lambda p: p.payment_type == 'inbound')[:1]
        self.assertEqual(pay2.luumos_shopify_payment_id, 'gid://shopify/OrderTransaction/BALANCE')
        self.assertEqual(pay1.luumos_shopify_payment_id, 'gid://shopify/OrderTransaction/DEPOSIT',
                         'the already-stamped deposit payment is left untouched')

    # ------------------------------------------------------------------ #
    #  Split tender (gift card + a second gateway)                        #
    # ------------------------------------------------------------------ #

    def _second_bank_journal(self):
        """A distinct bank journal for the gift-card tender leg."""
        return self.env['account.journal'].create({
            'name': 'Gift Cards (Test)',
            'type': 'bank',
            'code': 'GCT',
            'company_id': self.company.id,
        })

    def test_split_tender_registers_one_payment_per_gateway(self):
        """Gift card + a second gateway → two payments on two journals.

        A common split tender: a gift card is drawn down first, then a real
        gateway (TWINT / PayPal / Stripe / invoice) covers the remainder. Each
        tender must post to its OWN journal and reconcile the invoice.
        """
        primary = self._make_gateway()  # shopify_payments → self.journal
        gc_journal = self._second_bank_journal()
        self.env['luumos.shopify.payment.gateway'].create({
            'luumos_shopify_instance_id': self.instance.id,
            'luumos_shopify_gateway_code': 'gift_card',
            'auto_create_invoice': True,
            'journal_id': gc_journal.id,
        })
        order = self._make_order()  # total 55.32, no tax
        transactions = [
            {'id': 'gid://shopify/OrderTransaction/700001', 'gateway': 'gift_card',
             'kind': 'SALE', 'status': 'SUCCESS',
             'amountSet': {'shopMoney': {'amount': '20.00', 'currencyCode': 'CHF'},
                           'presentmentMoney': {'amount': '20.00', 'currencyCode': 'CHF'}}},
            {'id': 'gid://shopify/OrderTransaction/700002', 'gateway': 'shopify_payments',
             'kind': 'SALE', 'status': 'SUCCESS',
             'amountSet': {'shopMoney': {'amount': '35.32', 'currencyCode': 'CHF'},
                           'presentmentMoney': {'amount': '35.32', 'currencyCode': 'CHF'}}},
        ]

        summary = order._luumos_shopify_apply_payment_workflow(
            primary, 'PAID', transactions=transactions)

        self.assertEqual(summary['errors'], [], 'errors: %s' % summary['errors'])
        self.assertEqual(summary['payments_registered'], 2)
        self.assertEqual(summary.get('split_tender'), 2)
        invoice = self._customer_invoices(order)
        self.assertEqual(invoice.state, 'posted')
        self.assertFalse(invoice.amount_residual, 'invoice must be fully paid')
        payments = invoice.matched_payment_ids.filtered(
            lambda p: p.payment_type == 'inbound')
        self.assertEqual(len(payments), 2, 'one payment per tender')
        by_gw = {p.luumos_shopify_gateway: p for p in payments}
        self.assertEqual(set(by_gw), {'gift_card', 'shopify_payments'})
        self.assertEqual(by_gw['gift_card'].journal_id, gc_journal,
                         'gift-card tender must post to the gift-card journal')
        self.assertAlmostEqual(by_gw['gift_card'].amount, 20.00, places=2)
        self.assertEqual(by_gw['shopify_payments'].journal_id, self.journal)
        self.assertAlmostEqual(by_gw['shopify_payments'].amount, 35.32, places=2)
        self.assertEqual(by_gw['gift_card'].luumos_shopify_payment_id,
                         'gid://shopify/OrderTransaction/700001')

    def test_split_tender_unmapped_gateway_falls_back_to_single_payment(self):
        """An unmapped tender gateway → ONE full payment (never partly paid).

        All-or-nothing: rather than place only the mapped tender and leave the
        invoice short, we roll the split back, register a single full payment (the
        pre-split behaviour) and record which mapping is missing so the operator
        can add it and enable the split next time.
        """
        primary = self._make_gateway()  # shopify_payments mapped; gift_card is NOT
        order = self._make_order()  # total 55.32
        transactions = [
            {'id': 'gid://shopify/OrderTransaction/700011', 'gateway': 'gift_card',
             'kind': 'SALE', 'status': 'SUCCESS',
             'amountSet': {'presentmentMoney': {'amount': '20.00', 'currencyCode': 'CHF'}}},
            {'id': 'gid://shopify/OrderTransaction/700012', 'gateway': 'shopify_payments',
             'kind': 'SALE', 'status': 'SUCCESS',
             'amountSet': {'presentmentMoney': {'amount': '35.32', 'currencyCode': 'CHF'}}},
        ]

        summary = order._luumos_shopify_apply_payment_workflow(
            primary, 'PAID', transactions=transactions)

        self.assertEqual(summary['payments_registered'], 1, 'single fallback payment')
        self.assertNotIn('split_tender', summary)
        self.assertTrue(
            any(s.startswith('split-tender-unmapped-gateway')
                for s in summary['skipped']),
            'the missing gift_card mapping should be recorded: %s' % summary['skipped'])
        invoice = self._customer_invoices(order)
        self.assertFalse(invoice.amount_residual, 'invoice still fully paid via fallback')
        payments = invoice.matched_payment_ids.filtered(
            lambda p: p.payment_type == 'inbound')
        self.assertEqual(len(payments), 1)
        self.assertAlmostEqual(payments.amount, 55.32, places=2)
