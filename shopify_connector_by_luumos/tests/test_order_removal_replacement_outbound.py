# -*- coding: utf-8 -*-
"""Outbound tests for the order-removal + order-replacement queues.

Network-free: the instance's ``_luumos_shopify_get_client`` is patched to a fake whose
``execute`` records the (query, variables) and returns canned successes.

Removal — ``_process_outbound`` builds the ``RefundInput`` (order GID + refunded
LineItem GID + quantity + restockType) and, when a ``credit_note_id`` is present,
STAMPS the credit note in ``luumos.shopify.external.id`` under ('refund', refund_gid) so
the returning ``refunds/create`` webhook adopts THIS credit note (double-CN guard).

Replacement — ``_process_outbound`` runs begin → addVariant → discount → commit
against the fake keyed by the order GID and writes the committed LineItem GID back
onto the matching ``sale.order.line.luumos_shopify_line_id``.
"""
import json

from odoo.tests import TransactionCase, tagged

from odoo.addons.shopify_connector_by_luumos.services.graphql_client import ShopifyAPIError

ORDER_GID = 'gid://shopify/Order/9001'
LINE_ITEM_GID = 'gid://shopify/LineItem/7001'
VARIANT_GID = 'gid://shopify/ProductVariant/5001'
NEW_LINE_ITEM_GID = 'gid://shopify/LineItem/7999'
REFUND_GID = 'gid://shopify/Refund/4242'
PARENT_TXN_GID = 'gid://shopify/OrderTransaction/8001'
SALE_TXN_GID = 'gid://shopify/OrderTransaction/8002'


class _FakeRefundClient:
    """Records executed (query, variables); answers suggestedRefund + refundCreate.

    ``suggest`` controls whether Shopify proposes a transaction (gateway +
    parentTransaction); ``captured`` whether the order's transaction list holds
    a successful SALE (the fallback parent); both False = an unpaid order.
    """

    def __init__(self, suggest=True, captured=True, gateways=True):
        self.calls = []
        self.suggest = suggest
        self.captured = captured
        # `gateways=False` = Shopify names no payment gateway anywhere, the one
        # case that would omit a required OrderTransactionInput field.
        self.gateways = gateways

    def execute(self, query, variables=None, **kwargs):
        self.calls.append((query, variables))
        if 'suggestedRefund' in query:
            suggested = []
            if self.suggest:
                suggested = [{
                    'gateway': 'shopify_payments' if self.gateways else None,
                    'kind': 'SUGGESTED_REFUND',
                    'amountSet': {'shopMoney': {'amount': '75.00', 'currencyCode': 'CHF'},
                                  'presentmentMoney': {'amount': '75.00', 'currencyCode': 'CHF'}},
                    'parentTransaction': {'id': PARENT_TXN_GID},
                }]
            txns = []
            if self.captured:
                txns = [{
                    'id': SALE_TXN_GID, 'kind': 'SALE', 'status': 'SUCCESS',
                    'gateway': 'manual' if self.gateways else None,
                    'parentTransaction': None,
                    'amountSet': {'shopMoney': {'amount': '150.00', 'currencyCode': 'CHF'},
                                  'presentmentMoney': {'amount': '150.00', 'currencyCode': 'CHF'}},
                }]
            return {'data': {'order': {
                'id': ORDER_GID,
                'suggestedRefund': {
                    'amountSet': {'shopMoney': {'amount': '75.00', 'currencyCode': 'CHF'},
                                  'presentmentMoney': {'amount': '75.00', 'currencyCode': 'CHF'}},
                    'maximumRefundableSet': {'shopMoney': {'amount': '150.00', 'currencyCode': 'CHF'},
                                             'presentmentMoney': {'amount': '150.00', 'currencyCode': 'CHF'}},
                    'suggestedTransactions': suggested,
                },
                'transactions': txns,
            }}}
        return {'data': {'refundCreate': {
            'refund': {'id': REFUND_GID,
                       'totalRefundedSet': {'shopMoney': {'amount': '75.00',
                                                          'currencyCode': 'CHF'}}},
            'userErrors': [],
        }}}


class _FakeEditClient:
    """Fakes the order-edit sequence, dispatching on the operation in the query."""

    def __init__(self):
        self.calls = []

    def execute(self, query, variables=None, **kwargs):
        self.calls.append((query, variables))
        if 'orderEditBegin' in query:
            return {'data': {'orderEditBegin': {
                'calculatedOrder': {'id': 'gid://shopify/CalculatedOrder/1'},
                'userErrors': [],
            }}}
        if 'orderEditAddVariant' in query:
            return {'data': {'orderEditAddVariant': {
                'calculatedLineItem': {'id': 'gid://shopify/CalculatedLineItem/1'},
                'calculatedOrder': {'id': 'gid://shopify/CalculatedOrder/1'},
                'userErrors': [],
            }}}
        if 'orderEditAddLineItemDiscount' in query:
            return {'data': {'orderEditAddLineItemDiscount': {
                'calculatedLineItem': {'id': 'gid://shopify/CalculatedLineItem/1'},
                'userErrors': [],
            }}}
        if 'orderEditCommit' in query:
            return {'data': {'orderEditCommit': {
                'order': {'id': ORDER_GID},
                'userErrors': [],
            }}}
        # ORDER_LINE_ITEMS re-read.
        return {'data': {'order': {
            'id': ORDER_GID,
            'lineItems': {'nodes': [{
                'id': NEW_LINE_ITEM_GID, 'quantity': 1, 'sku': 'REPL',
                'variant': {'id': VARIANT_GID},
            }]},
        }}}


@tagged('post_install', '-at_install')
class TestLuumosShopifyOrderRemovalOutbound(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Removal Test Shop',
            'company_id': cls.env.company.id,
            'luumos_shopify_shop_domain': 'removal-test.myshopify.com',
        })
        cls.partner = cls.env['res.partner'].create({'name': 'Removal Customer'})
        cls.order = cls.env['sale.order'].create({'partner_id': cls.partner.id})
        cls.credit_note = cls.env['account.move'].create({
            'move_type': 'out_refund',
            'partner_id': cls.partner.id,
        })
        cls.queue = cls.env['luumos.shopify.order.removal.queue'].create({
            'luumos_shopify_instance_id': cls.instance.id,
        })

    def _make_line(self, payload):
        return self.env['luumos.shopify.order.removal.queue.line'].create({
            'luumos_shopify_queue_id': self.queue.id,
            'luumos_shopify_instance_id': self.instance.id,
            'entity_type': 'order_removal',
            'direction': 'outbound',
            'res_model': 'sale.order',
            'res_id': self.order.id,
            'external_id': ORDER_GID,
            'payload': json.dumps(payload),
        })

    def _run(self, line, **fake_kwargs):
        fake = _FakeRefundClient(**fake_kwargs)
        self.patch(type(self.instance), '_luumos_shopify_get_client', lambda inst: fake)
        result = line._process_outbound()
        return result, fake

    @staticmethod
    def _refund_call(fake):
        return next(v for q, v in fake.calls if 'refundCreate' in q)

    def _order_notes(self):
        return self.order.message_ids.filtered(lambda m: m.message_type == 'comment')

    def test_builds_refund_input_with_line_item_gid(self):
        line = self._make_line({
            'credit_note_id': self.credit_note.id,
            'note': 'Removed a tote',
            'refund_line_items': [
                {'line_item_gid': LINE_ITEM_GID, 'quantity': 2, 'restock': True},
            ],
        })
        result, fake = self._run(line)
        # The test credit note is empty (amount 0) → items only, no lookup.
        self.assertEqual(len(fake.calls), 1)
        variables = self._refund_call(fake)
        refund_input = variables['input']
        self.assertEqual(refund_input['orderId'], ORDER_GID)
        self.assertEqual(refund_input['note'], 'Removed a tote')
        items = refund_input['refundLineItems']
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]['lineItemId'], LINE_ITEM_GID)
        self.assertEqual(items[0]['quantity'], 2)
        # restock True → RETURN.
        self.assertEqual(items[0]['restockType'], 'RETURN')
        self.assertEqual(result['actual_cost'], 10)
        self.assertIn(REFUND_GID, result['summary'])

    def test_no_restock_maps_to_no_restock(self):
        line = self._make_line({
            'refund_line_items': [
                {'line_item_gid': LINE_ITEM_GID, 'quantity': 1, 'restock': False},
            ],
        })
        _result, fake = self._run(line)
        variables = self._refund_call(fake)
        self.assertEqual(
            variables['input']['refundLineItems'][0]['restockType'], 'NO_RESTOCK')

    # --- money leg (without it the refund is 0.00) ------------------------

    def test_money_leg_uses_payload_amount_and_suggested_parent(self):
        line = self._make_line({
            'credit_note_id': self.credit_note.id,
            'amount': 75.0, 'currency': 'CHF',
            'refund_line_items': [
                {'line_item_gid': LINE_ITEM_GID, 'quantity': 1, 'restock': False},
            ],
        })
        result, fake = self._run(line)
        refund_input = self._refund_call(fake)['input']
        # The currency lives on the RefundInput and NOWHERE else:
        # OrderTransactionInput defines no `currency` field, and sending one
        # inside the transaction makes Shopify reject the whole mutation.
        self.assertEqual(refund_input['currency'], 'CHF')
        self.assertEqual(refund_input['transactions'], [{
            'orderId': ORDER_GID,
            'parentId': PARENT_TXN_GID,
            'amount': '75.00',
            'kind': 'REFUND',
            'gateway': 'shopify_payments',
        }])
        self.assertIn('75.00 CHF refunded', result['summary'])
        self.assertIn(self.credit_note.display_name, result['summary'])

    def test_money_leg_falls_back_to_captured_sale_when_nothing_suggested(self):
        line = self._make_line({
            'amount': 20.0, 'currency': 'CHF',
            'refund_line_items': [
                {'line_item_gid': LINE_ITEM_GID, 'quantity': 1, 'restock': False},
            ],
        })
        _result, fake = self._run(line, suggest=False, captured=True)
        leg = self._refund_call(fake)['input']['transactions'][0]
        self.assertEqual(leg['parentId'], SALE_TXN_GID)
        self.assertEqual(leg['gateway'], 'manual')
        self.assertEqual(leg['amount'], '20.00')

    def test_a_money_leg_without_a_gateway_is_refused_not_sent(self):
        """`gateway` is String! on OrderTransactionInput.

        Omitting it fails the whole mutation exactly the way a stray `currency`
        inside the transaction did — an INVALID_VARIABLE dead-letter
        that names a GraphQL type rather than the order. Refuse locally, and
        say which order and what was missing.
        """
        line = self._make_line({
            'amount': 75.0, 'currency': 'CHF',
            'refund_line_items': [
                {'line_item_gid': LINE_ITEM_GID, 'quantity': 1, 'restock': False},
            ],
        })
        with self.assertRaises(ShopifyAPIError) as caught:
            self._run(line, gateways=False)
        self.assertIn('no payment gateway', str(caught.exception))
        self.assertIn(ORDER_GID, str(caught.exception))

    def test_money_leg_uses_shopify_suggestion_when_payload_has_no_amount(self):
        line = self._make_line({
            'refund_line_items': [
                {'line_item_gid': LINE_ITEM_GID, 'quantity': 1, 'restock': False},
            ],
        })
        _result, fake = self._run(line)
        refund_input = self._refund_call(fake)['input']
        self.assertEqual(refund_input['transactions'][0]['amount'], '75.00')
        self.assertNotIn('currency', refund_input['transactions'][0])
        self.assertEqual(refund_input['currency'], 'CHF')

    def test_zero_amount_sends_items_only(self):
        # The test credit note has no lines → amount_total 0: nothing invoiced.
        line = self._make_line({
            'credit_note_id': self.credit_note.id,
            'refund_line_items': [
                {'line_item_gid': LINE_ITEM_GID, 'quantity': 1, 'restock': False},
            ],
        })
        result, fake = self._run(line)
        self.assertEqual(len(fake.calls), 1)  # no suggestedRefund lookup needed
        self.assertNotIn('transactions', self._refund_call(fake)['input'])
        self.assertIn('no money was refunded', result['summary'])

    def test_unpaid_order_sends_items_only_and_says_so(self):
        line = self._make_line({
            'amount': 75.0, 'currency': 'CHF',
            'refund_line_items': [
                {'line_item_gid': LINE_ITEM_GID, 'quantity': 1, 'restock': False},
            ],
        })
        result, fake = self._run(line, suggest=False, captured=False)
        self.assertNotIn('transactions', self._refund_call(fake)['input'])
        self.assertIn('no captured payment', result['summary'])

    # --- chatter: every queue outcome lands on the sale order ---------------

    def test_done_posts_outcome_on_order_chatter(self):
        line = self._make_line({
            'amount': 75.0, 'currency': 'CHF',
            'refund_line_items': [
                {'line_item_gid': LINE_ITEM_GID, 'quantity': 1, 'restock': False},
            ],
        })
        before = self._order_notes()
        result, _fake = self._run(line)
        line._luumos_shopify_mark_done(result)
        new_notes = self._order_notes() - before
        self.assertEqual(len(new_notes), 1)
        self.assertIn('Shopify sync done', new_notes.body)
        self.assertIn(REFUND_GID, new_notes.body)
        self.assertIn('75.00 CHF refunded', new_notes.body)

    def test_failure_posts_outcome_on_order_chatter(self):
        line = self._make_line({
            'refund_line_items': [
                {'line_item_gid': LINE_ITEM_GID, 'quantity': 1, 'restock': False},
            ],
        })
        before = self._order_notes()
        line._luumos_shopify_mark_retry('refundCreate userErrors: boom', retryable=True)
        retry_notes = self._order_notes() - before
        self.assertEqual(len(retry_notes), 1)
        self.assertIn('will retry', retry_notes.body)
        self.assertIn('boom', retry_notes.body)
        line._luumos_shopify_mark_retry('refundCreate userErrors: boom', retryable=False)
        dead_notes = self._order_notes() - before - retry_notes
        self.assertEqual(len(dead_notes), 1)
        self.assertIn('FAILED', dead_notes.body)
        self.assertEqual(line.state, 'dead_letter')

    def test_stamps_credit_note_for_double_cn_guard(self):
        line = self._make_line({
            'credit_note_id': self.credit_note.id,
            'refund_line_items': [
                {'line_item_gid': LINE_ITEM_GID, 'quantity': 1, 'restock': True},
            ],
        })
        self._run(line)
        # The returning refunds/create webhook must resolve ('refund', gid) → CN.
        resolved = self.env['luumos.shopify.external.id'].sudo()._luumos_shopify_resolve(
            self.instance, 'refund', REFUND_GID)
        self.assertEqual(resolved, self.credit_note)

    def test_no_credit_note_id_skips_stamp(self):
        line = self._make_line({
            'refund_line_items': [
                {'line_item_gid': LINE_ITEM_GID, 'quantity': 1, 'restock': True},
            ],
        })
        self._run(line)
        resolved = self.env['luumos.shopify.external.id'].sudo()._luumos_shopify_resolve(
            self.instance, 'refund', REFUND_GID)
        self.assertFalse(resolved)


@tagged('post_install', '-at_install')
class TestLuumosShopifyOrderReplacementOutbound(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Replacement Test Shop',
            'company_id': cls.env.company.id,
            'luumos_shopify_shop_domain': 'replacement-test.myshopify.com',
        })
        cls.partner = cls.env['res.partner'].create({'name': 'Replacement Customer'})
        cls.product = cls.env['product.product'].create({
            'name': 'Replacement Widget', 'type': 'consu',
        })
        cls.order = cls.env['sale.order'].create({'partner_id': cls.partner.id})
        cls.sale_line = cls.env['sale.order.line'].create({
            'order_id': cls.order.id,
            'product_id': cls.product.id,
            'product_uom_qty': 1.0,
        })
        cls.queue = cls.env['luumos.shopify.order.replacement.queue'].create({
            'luumos_shopify_instance_id': cls.instance.id,
        })

    def _make_line(self):
        return self.env['luumos.shopify.order.replacement.queue.line'].create({
            'luumos_shopify_queue_id': self.queue.id,
            'luumos_shopify_instance_id': self.instance.id,
            'entity_type': 'order_replacement',
            'direction': 'outbound',
            'res_model': 'sale.order',
            'res_id': self.order.id,
            'external_id': ORDER_GID,
            'payload': json.dumps({
                'note': 'Free replacement',
                'lines': [{
                    'sale_line_id': self.sale_line.id,
                    'variant_gid': VARIANT_GID,
                    'quantity': 1,
                }],
            }),
        })

    def test_runs_edit_sequence_and_writes_back(self):
        line = self._make_line()
        fake = _FakeEditClient()
        self.patch(type(self.instance), '_luumos_shopify_get_client', lambda inst: fake)
        result = line._process_outbound()

        # begin → addVariant → addDiscount → commit → line-items re-read (5 calls).
        ops = [q for q, _v in fake.calls]
        self.assertTrue(any('orderEditBegin' in q for q in ops))
        self.assertTrue(any('orderEditAddVariant' in q for q in ops))
        self.assertTrue(any('orderEditAddLineItemDiscount' in q for q in ops))
        self.assertTrue(any('orderEditCommit' in q for q in ops))
        self.assertEqual(len(fake.calls), 5)

        # allowDuplicates variant add carried the ProductVariant GID + quantity.
        add = next(v for q, v in fake.calls if 'orderEditAddVariant' in q)
        self.assertEqual(add['variantId'], VARIANT_GID)
        self.assertEqual(add['quantity'], 1)

        # 100% discount on the added (calculated) line so the customer pays 0.
        disc = next(v for q, v in fake.calls if 'orderEditAddLineItemDiscount' in q)
        self.assertEqual(disc['discount']['percentValue'], 100.0)

        # commit did not notify the customer.
        commit = next(v for q, v in fake.calls if 'orderEditCommit' in q)
        self.assertFalse(commit['notifyCustomer'])

        # The committed LineItem GID was written back onto the sale line.
        self.assertEqual(self.sale_line.luumos_shopify_line_id, NEW_LINE_ITEM_GID)
        self.assertTrue(line.luumos_shopify_order_edit_committed)
        self.assertEqual(result['actual_cost'], 10)

    def test_retry_after_commit_skips_edit_and_only_writes_back(self):
        line = self._make_line()
        # Simulate a line that already committed on Shopify but failed write-back:
        # marker set, sale line still unmapped.
        line.luumos_shopify_order_edit_committed = True
        self.sale_line.luumos_shopify_line_id = False
        fake = _FakeEditClient()
        self.patch(type(self.instance), '_luumos_shopify_get_client', lambda inst: fake)
        line._process_outbound()

        # No edit mutations re-run — only the ORDER_LINE_ITEMS re-read.
        ops = [q for q, _v in fake.calls]
        self.assertFalse(any('orderEditBegin' in q for q in ops))
        self.assertFalse(any('orderEditCommit' in q for q in ops))
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(self.sale_line.luumos_shopify_line_id, NEW_LINE_ITEM_GID)

    def test_already_mapped_line_is_idempotent_noop(self):
        line = self._make_line()
        self.sale_line.luumos_shopify_line_id = 'gid://shopify/LineItem/already'
        line.luumos_shopify_order_edit_committed = True
        fake = _FakeEditClient()
        self.patch(type(self.instance), '_luumos_shopify_get_client', lambda inst: fake)
        line._process_outbound()
        # Already-mapped sale line → no re-read needed, nothing overwritten.
        self.assertEqual(len(fake.calls), 0)
        self.assertEqual(self.sale_line.luumos_shopify_line_id, 'gid://shopify/LineItem/already')


@tagged('post_install', '-at_install')
class TestLuumosShopifyRemovalRefundPayment(TestLuumosShopifyOrderRemovalOutbound):
    """A money refund must settle the credit note it was raised for.

    The removal flow stamped the credit note with its Shopify refund GID but
    never registered the payment, so a note the customer had ALREADY been
    refunded for stayed open at its full amount and parked a phantom receivable
    The order-cancel flow had always done this; both now share
    ``luumos.shopify.payment.match.mixin._luumos_shopify_register_refund_payment``.
    """

    def _posted_credit_note(self, amount=75.0):
        product = self.env['product.product'].create({
            'name': 'Removal Refund Widget', 'type': 'consu', 'lst_price': amount,
        })
        credit_note = self.env['account.move'].create({
            'move_type': 'out_refund',
            'partner_id': self.partner.id,
            'invoice_line_ids': [(0, 0, {
                'product_id': product.id,
                'quantity': 1,
                'price_unit': amount,
                'tax_ids': [(5, 0, 0)],
            })],
        })
        credit_note.action_post()
        return credit_note

    def test_a_money_refund_settles_the_credit_note(self):
        credit_note = self._posted_credit_note()
        self.assertEqual(credit_note.payment_state, 'not_paid')
        line = self._make_line({
            'credit_note_id': credit_note.id,
            'amount': 75.0,
            'currency': 'CHF',
            'refund_line_items': [
                {'line_item_gid': LINE_ITEM_GID, 'quantity': 1, 'restock': True},
            ],
        })

        self._run(line)

        credit_note.invalidate_recordset(['amount_residual', 'payment_state'])
        self.assertEqual(credit_note.amount_residual, 0.0,
                         'the credit note no longer sits open on the books')
        self.assertIn(credit_note.payment_state, ('paid', 'in_payment'))

    def test_an_items_only_removal_leaves_the_credit_note_open(self):
        """No money left Shopify, so there is nothing to settle."""
        credit_note = self._posted_credit_note()
        line = self._make_line({
            'credit_note_id': credit_note.id,
            'amount': 0.0,
            'refund_line_items': [
                {'line_item_gid': LINE_ITEM_GID, 'quantity': 1, 'restock': False},
            ],
        })

        self._run(line)

        credit_note.invalidate_recordset(['amount_residual', 'payment_state'])
        self.assertEqual(credit_note.payment_state, 'not_paid')

    def test_replaying_the_removal_never_pays_twice(self):
        credit_note = self._posted_credit_note()
        payload = {
            'credit_note_id': credit_note.id,
            'amount': 75.0,
            'currency': 'CHF',
            'refund_line_items': [
                {'line_item_gid': LINE_ITEM_GID, 'quantity': 1, 'restock': True},
            ],
        }
        self._run(self._make_line(payload))
        self._run(self._make_line(payload))

        payments = self.env['account.payment'].search([
            ('partner_id', '=', self.partner.id),
            ('payment_type', '=', 'outbound'),
        ])
        self.assertEqual(len(payments), 1, 'the second run found nothing left to pay')
        self.assertEqual(payments.amount, 75.0)
