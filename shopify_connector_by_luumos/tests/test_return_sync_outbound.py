# -*- coding: utf-8 -*-
"""Finishing a Shopify return from Odoo — refund, close, cancel.

Network-free: a fake GraphQL client dispatches on the operation name.

The guards under test:

* **Close last** — ``returnClose`` is a SEPARATE document, fired only once the
  money is confirmed. In one document GraphQL executes both root fields
  unconditionally, so a refund that failed would still have its return closed
  (CLOSED with zero refunds, or with a 0.00 refund).
* **Never twice** — never refund a credit note twice, and recover the refund
  ``returnProcess`` committed before it rejected its own payload (line red,
  customer already paid).
* **Per-return split** — one credit note can span SEVERAL Shopify returns.
  Sending every line item against the FIRST return makes Shopify reject the
  siblings. Here the split is the implementation.
* **Proration vs defect** — an unstamped discount line is expected (Shopify
  prorates it); an unstamped PRODUCT line is a defect and has to be named as one.
* **Matching the money** — a refund is matched in BOTH money spaces and against
  its REFUND transactions.
"""
import json

from odoo import fields
from odoo.tests import TransactionCase, tagged

from odoo.addons.shopify_connector_by_luumos.services.graphql_client import ShopifyAPIError
from odoo.addons.shopify_connector_by_luumos.models.mixins.luumos_shopify_queue_constants import (
    LUUMOS_SHOPIFY_QUEUE_LINE_MODELS, LUUMOS_SHOPIFY_READY_SYNCS,
)

ORDER_GID = 'gid://shopify/Order/5007777777777'
RETURN_A = 'gid://shopify/Return/9001'
RETURN_B = 'gid://shopify/Return/9002'
RLI_A = 'gid://shopify/ReturnLineItem/8001'
RLI_B = 'gid://shopify/ReturnLineItem/8002'
REFUND_A = 'gid://shopify/Refund/7001'
REFUND_B = 'gid://shopify/Refund/7002'
SALE_TXN = 'gid://shopify/OrderTransaction/6001'
LI_A = 'gid://shopify/LineItem/5001'
LI_B = 'gid://shopify/LineItem/5002'
FLI_A = 'gid://shopify/FulfillmentLineItem/4001'
FLI_B = 'gid://shopify/FulfillmentLineItem/4002'
SYNC_PARAM = 'shopify_connector_by_luumos.sync_return'
# -- split refund --
PAYPAL_TXN = 'gid://shopify/OrderTransaction/6101'
GIFT_TXN = 'gid://shopify/OrderTransaction/6102'
# -- exchange --
VARIANT_SMOVE = 'gid://shopify/ProductVariant/3002'
ELI_A = 'gid://shopify/ExchangeLineItem/2001'
NEW_LI = 'gid://shopify/LineItem/5009'
DISCOUNT_PARAM = 'shopify_connector_by_luumos.exchange_applied_discount'


def _money(amount, currency='CHF', presentment=None, pcur=None):
    return {
        'shopMoney': {'amount': '%.2f' % amount, 'currencyCode': currency},
        'presentmentMoney': {
            'amount': '%.2f' % (amount if presentment is None else presentment),
            'currencyCode': pcur or currency},
    }


def _refund_node(gid, amount, currency='CHF', gateway='shopify_payments',
                 presentment=None, pcur=None, total=None, txn_amount=None):
    """A Shopify Refund as the process mutation / order query returns it.

    ``total`` overrides what ``totalRefundedSet`` reports without touching the
    transactions — the shape of a gateway that has not settled yet.
    """
    return {
        'id': gid,
        'createdAt': '2026-09-29T08:00:00Z',
        'totalRefundedSet': _money(amount if total is None else total, currency,
                                   presentment, pcur),
        'transactions': {'nodes': [{
            'id': 'gid://shopify/OrderTransaction/6002', 'kind': 'REFUND',
            'status': 'SUCCESS', 'gateway': gateway,
            'amountSet': _money(amount if txn_amount is None else txn_amount,
                                currency, presentment, pcur),
        }]},
    }


def _txn(gid, kind, amount, gateway='shopify_payments', parent=None,
         status='SUCCESS', currency='CHF'):
    """An ``OrderTransaction`` as ``Order.transactions`` lists it."""
    return {'id': gid, 'kind': kind, 'status': status, 'gateway': gateway,
            'amountSet': _money(amount, currency),
            'parentTransaction': {'id': parent} if parent else None}


def _created_return(gid, items, status='OPEN', name='#SHPFTEST-R1'):
    """A Return as returnCreate / the open-returns query hands it back.

    ``items`` is ``[(ReturnLineItem GID, FulfillmentLineItem GID, qty), ...]``.
    """
    return {
        'id': gid, 'name': name, 'status': status,
        'order': {'id': ORDER_GID, 'name': '#SHPFTEST'},
        'returnLineItems': {'nodes': [{
            'id': rli, 'quantity': qty,
            'fulfillmentLineItem': {
                'id': fli,
                'lineItem': {'id': LI_B if fli == FLI_B else LI_A}},
        } for rli, fli, qty in items]},
    }


class _FakeReturnClient:
    """Dispatches on the GraphQL operation name."""

    def __init__(self, status='OPEN', process_refunds=None, process_errors=None,
                 close_ok=True, close_errors=None, cancel_status='CANCELED',
                 cancel_errors=None, order_refunds=None, return_missing=False,
                 fulfillment_map=None, create_errors=None, created_return=None,
                 open_returns=None, pricing=None, pricing_currency='CHF',
                 pricing_country='CH', process_exchange_errors=None,
                 exchange_refunds=None, discount_is_per_line=False,
                 new_line_ids=None, state_status=None, exchange_seed=None,
                 state_released=False, received=None, state_exchange=False,
                 transactions=None):
        self.calls = []
        # The order's transactions as the state query reads them.
        # `None` leaves the field out of the response.
        self.transactions = transactions
        self.state_exchange = state_exchange
        # What the order received, as `totalReceivedSet` reports it.
        # `None` leaves the field out of the response.
        self.received = received
        self.status = status
        self.process_refunds = process_refunds
        self.process_errors = process_errors or []
        self.close_ok = close_ok
        self.close_errors = close_errors or []
        self.cancel_status = cancel_status
        self.cancel_errors = cancel_errors or []
        self.order_refunds = order_refunds or []
        self.return_missing = return_missing
        # `None` means "Shopify has the obvious fulfillment for every line";
        # pass {} for an order Shopify never got a fulfillment for.
        self.fulfillment_map = ({LI_A: FLI_A, LI_B: FLI_B}
                                if fulfillment_map is None else fulfillment_map)
        self.create_errors = create_errors or []
        self.created_return = created_return
        self.open_returns = open_returns or []
        # -- exchange --
        self.pricing = {VARIANT_SMOVE: 130.0} if pricing is None else pricing
        self.pricing_currency = pricing_currency
        self.pricing_country = pricing_country
        self.process_exchange_errors = process_exchange_errors or []
        self.exchange_refunds = exchange_refunds
        # Shopify reads `appliedDiscount.amount` as PER UNIT. Flip this to make
        # the fake read it per LINE instead — the ambiguity the exchange post-check
        # exists to catch.
        self.discount_is_per_line = discount_is_per_line
        # `None` means every released exchange item gets an order line id;
        # pass [] for the "no id came back" shape.
        self.new_line_ids = new_line_ids
        self.state_status = state_status or 'OPEN'
        # True = the exchange half of the return was ALREADY released, so the
        # state query reports unprocessedQuantity 0.
        self.state_released = state_released
        # What Shopify already holds against the return, for the lanes that
        # re-read a return they did not create: [(variant GID, qty, discount)].
        self.exchange_created = [
            {'id': '%s%s' % (ELI_A[:-1], index + 1), 'variantId': variant,
             'quantity': quantity, 'discount': discount, 'percentage': None}
            for index, (variant, quantity, discount)
            in enumerate(exchange_seed or [])]

    # -- exchange helpers ---------------------------------------------- #

    def _remember_exchange(self, items):
        """Record what returnCreate was asked to add, the way Shopify would."""
        self.exchange_created = []
        for index, item in enumerate(items):
            discount = ((item.get('appliedDiscount') or {})
                        .get('value') or {}).get('amount') or {}
            self.exchange_created.append({
                'id': '%s%s' % (ELI_A[:-1], index + 1),
                'variantId': item['variantId'],
                'quantity': item['quantity'],
                'discount': float(discount.get('amount') or 0.0),
                'percentage': ((item.get('appliedDiscount') or {})
                               .get('value') or {}).get('percentage'),
            })

    def _exchange_nodes(self, released):
        """``exchangeLineItems`` nodes.

        ``released`` False is the returnCreate shape: ``lineItems`` is
        structurally EMPTY there, because Shopify only mints the order line when
        the item is released during returnProcess.
        """
        nodes = []
        for index, entry in enumerate(self.exchange_created):
            line_items = []
            if released:
                ids = (self.new_line_ids if self.new_line_ids is not None
                       else ['%s%s' % (NEW_LI, index + 1)])
                if index < len(ids):
                    unit = self.pricing.get(entry['variantId'], 0.0)
                    quantity = entry['quantity']
                    if entry.get('percentage'):
                        total = unit * quantity * (1 - entry['percentage'] / 100.0)
                    elif self.discount_is_per_line:
                        total = unit * quantity - entry['discount']
                    else:
                        total = (unit - entry['discount']) * quantity
                    line_items = [{
                        'id': ids[index], 'quantity': quantity,
                        'discountedTotalSet': {'presentmentMoney': {
                            'amount': '%.2f' % total,
                            'currencyCode': self.pricing_currency}},
                    }]
            nodes.append({
                'id': entry['id'], 'variantId': entry['variantId'],
                'quantity': entry['quantity'],
                'processableQuantity': entry['quantity'],
                'processedQuantity': entry['quantity'] if released else 0,
                'unprocessedQuantity': 0 if released else entry['quantity'],
                'lineItems': line_items,
            })
        return nodes

    def execute(self, query, variables=None, **kwargs):
        self.calls.append((query, variables))
        # Checked BEFORE the plain create / process: the exchange operation
        # names carry those as a prefix.
        if 'luumosShopifyReturnCreateExchange' in query:
            items = variables['returnInput']['returnLineItems']
            self._remember_exchange(variables['returnInput']['exchangeLineItems'])
            node = self.created_return
            if node is None:
                node = _created_return(RETURN_A, [
                    (RLI_A, item['fulfillmentLineItemId'], item['quantity'])
                    for item in items])
            if node is not None:
                node = dict(node, exchangeLineItems={
                    'nodes': self._exchange_nodes(released=False)})
            return {'data': {'returnCreate': {
                'return': None if self.create_errors else node,
                'userErrors': self.create_errors,
            }}}
        if 'luumosShopifyReturnProcessExchange' in query:
            refunds = self.exchange_refunds
            if refunds is None:
                # The normal shape: Shopify ALWAYS mints a Refund record on an
                # exchange as the accounting vehicle for the returned goods —
                # 0.00, no transactions, no payout.
                refunds = [{'id': REFUND_B,
                            'totalRefundedSet': {'shopMoney': {
                                'amount': '0.00', 'currencyCode': 'CHF'}},
                            'transactions': {'nodes': []}}]
            return {'data': {'processReturn': {
                'return': {
                    'id': variables['processInput']['returnId'], 'status': 'OPEN',
                    'exchangeLineItems': {'nodes': self._exchange_nodes(released=True)},
                    'refunds': {'edges': [{'node': n} for n in refunds]}},
                'userErrors': self.process_exchange_errors,
            }}}
        if 'luumosShopifyReturnExchangeState' in query:
            node = _created_return(RETURN_A, [(RLI_A, FLI_A, 1)],
                                   status=self.state_status)
            node['exchangeLineItems'] = {
                'nodes': self._exchange_nodes(released=self.state_released)}
            return {'data': {'return': node}}
        if 'luumosShopifyExchangePricing' in query:
            return {'data': {
                'order': {'id': ORDER_GID, 'name': '#SHPFTEST',
                          'currencyCode': 'CHF',
                          'presentmentCurrencyCode': self.pricing_currency,
                          'shippingAddress': {'countryCodeV2': self.pricing_country}},
                'nodes': [{'id': gid, 'contextualPricing': {'price': {
                    'amount': '%.2f' % price,
                    'currencyCode': self.pricing_currency}}}
                    for gid, price in self.pricing.items()],
            }}
        if 'luumosShopifyReturnProcessRefund' in query:
            refunds = self.process_refunds
            if refunds is None and 'financialTransfer' not in variables['processInput']:
                # No money sent — Shopify still books the returned
                # items as a Refund, 0.00 with no transaction.
                refunds = [{'id': REFUND_A,
                            'totalRefundedSet': _money(0.0),
                            'transactions': {'nodes': []}}]
            if refunds is None:
                parts = (variables['processInput']['financialTransfer']
                         ['issueRefund']['orderTransactions'])
                amount = sum(float(p['transactionAmount']['amount']) for p in parts)
                node = _refund_node(REFUND_A, amount)
                if len(parts) > 1:
                    # One REFUND transaction per payment it came from.
                    node['transactions']['nodes'] = [
                        dict(_txn('gid://shopify/OrderTransaction/66%02d' % index,
                                  'REFUND', float(p['transactionAmount']['amount'])),
                             parentTransaction={'id': p['parentId']})
                        for index, p in enumerate(parts)]
                refunds = [node]
            return {'data': {'processReturn': {
                'return': {'id': variables['processInput']['returnId'],
                           'status': 'OPEN',
                           'refunds': {'edges': [{'node': n} for n in refunds]}},
                'userErrors': self.process_errors,
            }}}
        if 'luumosShopifyReturnClose' in query:
            return {'data': {'closeReturn': {
                'return': {'id': variables['returnId'],
                           'status': 'CLOSED' if self.close_ok else 'OPEN'},
                'userErrors': self.close_errors,
            }}}
        if 'luumosShopifyReturnCancel' in query:
            return {'data': {'returnCancel': {
                'return': {'id': variables['returnId'], 'status': self.cancel_status},
                'userErrors': self.cancel_errors,
            }}}
        if 'luumosShopifyReturnSyncState' in query:
            if self.return_missing:
                return {'data': {'return': None}}
            order = {'id': ORDER_GID, 'name': '#SHPFTEST'}
            if self.transactions is not None:
                order['transactions'] = self.transactions
            if self.received is not None:
                order.update({
                    'displayFinancialStatus': 'PENDING' if not self.received else 'PARTIALLY_PAID',
                    'totalReceivedSet': {'shopMoney': {
                        'amount': '%.2f' % self.received, 'currencyCode': 'CHF'}},
                })
            node = {'id': variables['id'], 'name': '#SHPFTEST-R1',
                    'status': self.status, 'order': order}
            if self.state_exchange:
                node['exchangeLineItems'] = {'nodes': [
                    {'id': 'gid://shopify/ExchangeLineItem/1'}]}
            return {'data': {'return': node}}
        if 'luumosShopifyReturnCreate' in query:
            items = variables['returnInput']['returnLineItems']
            node = self.created_return
            if node is None:
                node = _created_return(RETURN_A, [
                    (RLI_A, item['fulfillmentLineItemId'], item['quantity'])
                    for item in items])
            return {'data': {'returnCreate': {
                'return': None if self.create_errors else node,
                'userErrors': self.create_errors,
            }}}
        if 'luumosShopifyOrderFulfillmentLineItems' in query:
            nodes = [{'id': fli, 'quantity': 1, 'lineItem': {'id': li}}
                     for li, fli in self.fulfillment_map.items()]
            return {'data': {'order': {
                'id': ORDER_GID, 'name': '#SHPFTEST',
                'fulfillments': [{'id': 'gid://shopify/Fulfillment/3001',
                                  'status': 'SUCCESS',
                                  'fulfillmentLineItems': {'nodes': nodes}}]}}}
        if 'luumosShopifyOrderOpenReturns' in query:
            return {'data': {'order': {
                'id': ORDER_GID, 'name': '#SHPFTEST',
                'returns': {'nodes': self.open_returns}}}}
        if 'luumosShopifyOrderRefunds' in query:
            return {'data': {'order': {
                'id': ORDER_GID, 'name': '#SHPFTEST', 'refunds': self.order_refunds}}}
        raise AssertionError('unexpected query: %s' % query[:80])


class _ReturnSyncCase(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        # The shop, the order and every refund below are in CHF, the way the
        # live instance runs -- a refund is matched on amount AND currency, so
        # the company has to agree with what the fake client hands back.
        chf = cls.env.ref('base.CHF')
        chf.active = True
        cls.env.company.currency_id = chf
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Return Sync Shop',
            'company_id': cls.env.company.id,
            'luumos_shopify_shop_domain': 'return-sync-test.myshopify.com',
            'luumos_shopify_currency_code': cls.env.company.currency_id.name,
        })
        cls.Mapper = cls.env['luumos.shopify.external.id']
        cls.Line = cls.env['luumos.shopify.return.queue.line']
        cls.partner = cls.env['res.partner'].create({'name': 'Return Customer'})
        cls.shoe = cls.env['product.product'].create({
            'name': 'Fuego Dance Shoe', 'default_code': 'FUEGO-1', 'type': 'consu',
            'is_storable': True, 'invoice_policy': 'order', 'list_price': 130.0,
        })
        cls.smove = cls.env['product.product'].create({
            'name': 'SMOVE Sneaker', 'default_code': 'SMOVE-1', 'type': 'consu',
            'is_storable': True, 'invoice_policy': 'order', 'list_price': 120.0,
        })
        cls.discount = cls.env['product.product'].create({
            'name': 'Shopify Discount', 'default_code': 'shopifydiscountproduct',
            'type': 'service', 'invoice_policy': 'order', 'list_price': 0.0,
        })
        cls.journal = cls.env['account.journal'].create({
            'name': 'Shopify Payments RS', 'type': 'bank', 'code': 'RSTST',
            'company_id': cls.env.company.id,
        })
        cls.env['luumos.shopify.payment.gateway'].create({
            'luumos_shopify_instance_id': cls.instance.id,
            'luumos_shopify_gateway_code': 'shopify_payments',
            'journal_id': cls.journal.id,
        })

    # -- fixtures ------------------------------------------------------- #

    def _order(self, lines=None):
        order = self.env['sale.order'].create({
            'partner_id': self.partner.id,
            'luumos_shopify_instance_id': self.instance.id,
            'luumos_shopify_external_id': ORDER_GID,
        })
        self.Mapper._luumos_shopify_set(self.instance, order, 'order', ORDER_GID)
        for vals in (lines or [{'product_id': self.shoe.id, 'product_uom_qty': 1,
                                'price_unit': 130.0}]):
            self.env['sale.order.line'].create(dict(vals, order_id=order.id))
        order.action_confirm()
        invoice = order._create_invoices()
        invoice.action_post()
        self.env['account.payment.register'].with_context(
            active_model='account.move', active_ids=invoice.ids,
        ).create({'journal_id': self.journal.id}).action_create_payments()
        # The money-in transaction the refund is charged back to.
        payment = invoice.matched_payment_ids[:1]
        payment.write({'luumos_shopify_order_id': order.id, 'luumos_shopify_payment_id': SALE_TXN,
                       'luumos_shopify_instance_id': self.instance.id})
        return order, invoice

    def _credit_line(self, order, product, price, return_gid, rli_gid, qty=1):
        return self.env['sale.order.line'].with_context(skip_procurement=True).create({
            'order_id': order.id,
            'product_id': product.id,
            'product_uom_qty': -qty,
            'price_unit': price,
            'luumos_shopify_return_id': return_gid,
            'luumos_shopify_return_line_id': rli_gid,
        })

    def _credit_note(self, order):
        """The credit note raised from the order's negative lines.

        Built directly rather than through ``_create_invoices`` so the test
        controls the taxes: what is under test is the walk *credit note line →
        sale_line_ids → ReturnLineItem GID* and the money split, not Odoo's
        invoicing policy.
        """
        negatives = order.order_line.filtered(lambda l: l.product_uom_qty < 0)
        note = self.env['account.move'].create({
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
        note.action_post()
        note.luumos_shopify_order_id = order.id
        return note

    def _run(self, line, **fake_kwargs):
        fake = _FakeReturnClient(**fake_kwargs)
        self.patch(type(self.instance), '_luumos_shopify_get_client', lambda inst: fake)
        return line._process_outbound(), fake

    def _run_raises(self, line, **fake_kwargs):
        fake = _FakeReturnClient(**fake_kwargs)
        self.patch(type(self.instance), '_luumos_shopify_get_client', lambda inst: fake)
        with self.assertRaises(ShopifyAPIError) as caught:
            line._process_outbound()
        return caught.exception, fake

    @staticmethod
    def _ops(fake):
        names = []
        for query, _vars in fake.calls:
            # The exchange names carry the plain ones as a PREFIX, so they
            # have to be tested first.
            for marker in ('luumosShopifyReturnCreateExchange', 'luumosShopifyReturnProcessExchange',
                           'luumosShopifyReturnExchangeState', 'luumosShopifyExchangePricing',
                           'luumosShopifyReturnProcessRefund', 'luumosShopifyReturnClose',
                           'luumosShopifyReturnCancel', 'luumosShopifyReturnSyncState',
                           'luumosShopifyOrderRefunds', 'luumosShopifyReturnCreate',
                           'luumosShopifyOrderFulfillmentLineItems',
                           'luumosShopifyOrderOpenReturns'):
                if marker in query:
                    names.append(marker)
                    break
        return names

    def _raw_line(self, payload, res_model='account.move', res_id=None,
                  external_id=RETURN_A):
        queue = self.env['luumos.shopify.return.queue'].create({
            'luumos_shopify_instance_id': self.instance.id, 'trigger_source': 'manual'})
        return self.Line.create({
            'luumos_shopify_queue_id': queue.id,
            'luumos_shopify_instance_id': self.instance.id,
            'entity_type': 'return',
            'direction': 'outbound',
            'res_model': res_model,
            'res_id': res_id,
            'external_id': external_id,
            'payload': json.dumps(payload),
        })

    def _one_return_setup(self):
        order, _invoice = self._order()
        self._credit_line(order, self.shoe, 130.0, RETURN_A, RLI_A)
        note = self._credit_note(order)
        lines, problems = self.Line._luumos_shopify_enqueue_close(self.instance, note)
        return order, note, lines, problems


@tagged('post_install', '-at_install')
class TestLuumosShopifyReturnSyncClose(_ReturnSyncCase):

    # -- the split --------------------------------------------- #

    def test_one_return_queues_one_line_carrying_the_whole_credit_note(self):
        _order, note, lines, problems = self._one_return_setup()
        self.assertEqual(len(lines), 1)
        payload = json.loads(lines.payload)
        self.assertEqual(payload['type'], 'close')
        self.assertEqual(payload['return_gid'], RETURN_A)
        self.assertEqual(payload['return_line_items'], [{'id': RLI_A, 'quantity': 1}])
        self.assertAlmostEqual(payload['amount'], note.amount_total, places=2)
        self.assertEqual(problems, [])

    def test_a_credit_note_spanning_two_returns_is_split_not_refused(self):
        """Sending both returns' items against the first makes Shopify reject
        the siblings."""
        order, _invoice = self._order(lines=[
            {'product_id': self.shoe.id, 'product_uom_qty': 1, 'price_unit': 130.0},
            {'product_id': self.smove.id, 'product_uom_qty': 1, 'price_unit': 120.0},
        ])
        self._credit_line(order, self.shoe, 130.0, RETURN_A, RLI_A)
        self._credit_line(order, self.smove, 120.0, RETURN_B, RLI_B)
        note = self._credit_note(order)

        lines, problems = self.Line._luumos_shopify_enqueue_close(self.instance, note)
        self.assertEqual(len(lines), 2, 'one queue line per Shopify return')
        self.assertEqual(problems, [])
        by_return = {json.loads(l.payload)['return_gid']: json.loads(l.payload)
                     for l in lines}
        self.assertEqual(set(by_return), {RETURN_A, RETURN_B})
        self.assertEqual(by_return[RETURN_A]['return_line_items'],
                         [{'id': RLI_A, 'quantity': 1}])
        self.assertEqual(by_return[RETURN_B]['return_line_items'],
                         [{'id': RLI_B, 'quantity': 1}])

    def test_the_split_amounts_add_up_to_the_credit_note_exactly(self):
        order, _invoice = self._order(lines=[
            {'product_id': self.shoe.id, 'product_uom_qty': 1, 'price_unit': 130.0},
            {'product_id': self.smove.id, 'product_uom_qty': 1, 'price_unit': 120.0},
        ])
        self._credit_line(order, self.shoe, 130.0, RETURN_A, RLI_A)
        self._credit_line(order, self.smove, 120.0, RETURN_B, RLI_B)
        # A discount line that carries no return id — Shopify prorates it, so
        # its money still has to reach one of the returns.
        self.env['sale.order.line'].with_context(skip_procurement=True).create({
            'order_id': order.id, 'product_id': self.discount.id,
            'product_uom_qty': -1, 'price_unit': 25.0,
        })
        note = self._credit_note(order)

        lines, _problems = self.Line._luumos_shopify_enqueue_close(self.instance, note)
        total = sum(json.loads(l.payload)['amount'] for l in lines)
        self.assertAlmostEqual(total, note.amount_total, places=2,
                               msg='the returns must account for the whole note')
        self.assertTrue(all(json.loads(l.payload)['amount'] > 0 for l in lines))

    def test_each_split_line_refunds_only_its_own_share(self):
        order, _invoice = self._order(lines=[
            {'product_id': self.shoe.id, 'product_uom_qty': 1, 'price_unit': 130.0},
            {'product_id': self.smove.id, 'product_uom_qty': 1, 'price_unit': 120.0},
        ])
        self._credit_line(order, self.shoe, 130.0, RETURN_A, RLI_A)
        self._credit_line(order, self.smove, 120.0, RETURN_B, RLI_B)
        note = self._credit_note(order)
        lines, _problems = self.Line._luumos_shopify_enqueue_close(self.instance, note)
        first = lines.filtered(lambda l: json.loads(l.payload)['return_gid'] == RETURN_A)

        _result, fake = self._run(first)
        sent = [v for q, v in fake.calls if 'luumosShopifyReturnProcessRefund' in q][0]
        amount = float(sent['processInput']['financialTransfer']['issueRefund']
                       ['orderTransactions'][0]['transactionAmount']['amount'])
        self.assertAlmostEqual(amount, 130.0, places=2)
        self.assertLess(amount, note.amount_total,
                        'a split line must never refund the whole credit note')

    # -- two documents, close last ------------------------------------- #

    def test_process_and_close_are_separate_calls_in_that_order(self):
        _order, _note, lines, _p = self._one_return_setup()
        _result, fake = self._run(lines)
        ops = self._ops(fake)
        self.assertIn('luumosShopifyReturnProcessRefund', ops)
        self.assertIn('luumosShopifyReturnClose', ops)
        self.assertLess(ops.index('luumosShopifyReturnProcessRefund'),
                        ops.index('luumosShopifyReturnClose'))

    def test_no_matching_refund_means_the_return_is_not_closed(self):
        """Closing a return whose refund never landed leaves the
        customer unpaid against a return Shopify calls finished."""
        _order, _note, lines, _p = self._one_return_setup()
        exc, fake = self._run_raises(lines, process_refunds=[])
        self.assertIn('no refund matching', str(exc))
        self.assertNotIn('luumosShopifyReturnClose', self._ops(fake))

    def test_a_zero_refund_is_not_treated_as_payment(self):
        _order, _note, lines, _p = self._one_return_setup()
        _exc, fake = self._run_raises(
            lines, process_refunds=[_refund_node(REFUND_A, 0.0, txn_amount=0.0)])
        self.assertNotIn('luumosShopifyReturnClose', self._ops(fake))

    # -- the money leg --------------------------------------------------- #

    def test_the_refund_is_stamped_on_the_credit_note(self):
        _order, note, lines, _p = self._one_return_setup()
        self._run(lines)
        self.assertEqual(note.luumos_shopify_refund_id, REFUND_A)
        self.assertIn(REFUND_A, note._luumos_shopify_refund_gids())
        self.assertTrue(self.Mapper._luumos_shopify_resolve(self.instance, 'refund', REFUND_A))

    def test_the_refund_payment_is_registered_so_the_note_is_paid(self):
        """The connector owns the money leg: the returning refunds/create webhook now
        recognises this note and skips it, so nothing else would settle it."""
        _order, note, lines, _p = self._one_return_setup()
        self.assertEqual(note.payment_state, 'not_paid')
        self._run(lines)
        note.invalidate_recordset(['payment_state', 'amount_residual'])
        self.assertIn(note.payment_state, ('paid', 'in_payment'))

    def test_shopify_closed_is_written_back_onto_the_credit_lines(self):
        """Without the write-back, negative lines sit at OPEN forever while
        Shopify has long closed the return."""
        order, _note, lines, _p = self._one_return_setup()
        negative = order.order_line.filtered(lambda l: l.product_uom_qty < 0)
        self.assertFalse(negative.luumos_shopify_return_status)
        self._run(lines)
        self.assertEqual(negative.luumos_shopify_return_status, 'CLOSED')

    def test_nothing_is_sent_without_a_parent_transaction(self):
        order, _invoice = self._order()
        self.env['account.payment'].search(
            [('luumos_shopify_order_id', '=', order.id)]).write({'luumos_shopify_payment_id': False})
        self._credit_line(order, self.shoe, 130.0, RETURN_A, RLI_A)
        note = self._credit_note(order)
        lines, _p = self.Line._luumos_shopify_enqueue_close(self.instance, note)
        exc, fake = self._run_raises(lines)
        self.assertIn('parent transaction', str(exc))
        self.assertNotIn('luumosShopifyReturnProcessRefund', self._ops(fake))

    # -- an unpaid order closes without money ----------------------------- #

    def _unpaid_setup(self):
        """An invoice order nobody has paid: posted invoice, no payment at all."""
        order = self.env['sale.order'].create({
            'partner_id': self.partner.id,
            'luumos_shopify_instance_id': self.instance.id,
            'luumos_shopify_external_id': ORDER_GID,
        })
        self.Mapper._luumos_shopify_set(self.instance, order, 'order', ORDER_GID)
        self.env['sale.order.line'].create({
            'order_id': order.id, 'product_id': self.shoe.id,
            'product_uom_qty': 1, 'price_unit': 130.0, 'tax_id': [(6, 0, [])]})
        order.action_confirm()
        invoice = order._create_invoices()
        invoice.action_post()
        self._credit_line(order, self.shoe, 100.0, RETURN_A, RLI_A)
        note = self._credit_note(order)
        lines, _p = self.Line._luumos_shopify_enqueue_close(self.instance, note)
        return order, invoice, note, lines

    def test_an_unpaid_order_is_processed_without_money_and_closed(self):
        order, invoice, note, lines = self._unpaid_setup()
        _result, fake = self._run(lines, received=0.0)
        ops = self._ops(fake)
        self.assertEqual(ops, ['luumosShopifyReturnSyncState', 'luumosShopifyReturnProcessRefund',
                               'luumosShopifyReturnClose'])
        process = [v for q, v in fake.calls if 'luumosShopifyReturnProcessRefund' in q][0]
        self.assertNotIn('financialTransfer', process['processInput'])
        # Stamped, so the refunds webhook adopts it instead of minting a note.
        self.assertEqual(note.luumos_shopify_refund_id, REFUND_A)
        negative = order.order_line.filtered(lambda l: l.product_uom_qty < 0)
        self.assertEqual(negative.luumos_shopify_return_status, 'CLOSED')

    def test_an_unpaid_close_applies_the_note_to_the_open_invoice(self):
        _order, invoice, note, lines = self._unpaid_setup()
        self.assertEqual(invoice.payment_state, 'not_paid')
        self._run(lines, received=0.0)
        note.invalidate_recordset(['payment_state', 'amount_residual'])
        invoice.invalidate_recordset(['payment_state', 'amount_residual'])
        self.assertEqual(note.payment_state, 'paid')
        self.assertAlmostEqual(invoice.amount_residual,
                               invoice.amount_total - note.amount_total, places=2)

    def test_money_in_shopify_without_a_transaction_in_odoo_still_refuses(self):
        """A partial capture — or a payment Odoo has not imported — keeps the
        refusal: the moneyless close is only for an order that paid nothing."""
        _order, _invoice, note, lines = self._unpaid_setup()
        exc, fake = self._run_raises(lines, received=50.0)
        self.assertIn('parent transaction', str(exc))
        self.assertNotIn('luumosShopifyReturnProcessRefund', self._ops(fake))
        self.assertFalse(note.luumos_shopify_refund_id)

    def test_an_unknown_received_amount_still_refuses(self):
        _order, _invoice, _note, lines = self._unpaid_setup()
        exc, fake = self._run_raises(lines)
        self.assertIn('parent transaction', str(exc))
        self.assertNotIn('luumosShopifyReturnProcessRefund', self._ops(fake))

    def test_an_exchange_on_an_unpaid_order_is_never_processed_without_money(self):
        _order, _invoice, note, lines = self._unpaid_setup()
        exc, fake = self._run_raises(lines, received=0.0, state_exchange=True)
        self.assertIn('is an exchange', str(exc))
        self.assertNotIn('luumosShopifyReturnProcessRefund', self._ops(fake))
        self.assertFalse(note.luumos_shopify_refund_id)

    def test_a_rejected_moneyless_process_does_not_close(self):
        _order, _invoice, note, lines = self._unpaid_setup()
        exc, fake = self._run_raises(
            lines, received=0.0,
            process_errors=[{'field': ['returnLineItems'], 'message': 'nope'}])
        self.assertIn('unpaid order', str(exc))
        self.assertNotIn('luumosShopifyReturnClose', self._ops(fake))
        self.assertFalse(note.luumos_shopify_refund_id)

    def test_a_paid_order_never_takes_the_moneyless_path(self):
        """A parent transaction exists: the money leg runs exactly as before,
        whatever the received amount says."""
        _order, _note, lines, _p = self._one_return_setup()
        _result, fake = self._run(lines, received=0.0)
        process = [v for q, v in fake.calls if 'luumosShopifyReturnProcessRefund' in q][0]
        self.assertIn('financialTransfer', process['processInput'])

    # -- never twice, and recover the orphan ----------------------------- #

    def test_a_paid_exchange_is_never_refunded_from_a_credit_note(self):
        """Both the unpaid and the paid branch refuse an exchange. A paid
        exchange still OPEN on Shopify would otherwise be refunded in full from
        its exchange credit note."""
        _order, _note, lines, _p = self._one_return_setup()
        exc, fake = self._run_raises(lines, state_exchange=True)
        self.assertIn('is an exchange', str(exc))
        ops = self._ops(fake)
        self.assertNotIn('luumosShopifyReturnProcessRefund', ops)
        self.assertNotIn('luumosShopifyReturnClose', ops)

    def test_a_return_shopify_already_closed_is_not_refunded_again(self):
        _order, note, lines, _p = self._one_return_setup()
        _result, fake = self._run(lines, status='CLOSED')
        self.assertNotIn('luumosShopifyReturnProcessRefund', self._ops(fake))
        self.assertFalse(note.luumos_shopify_refund_id)

    def test_a_replay_after_a_successful_close_sends_no_second_refund(self):
        _order, _note, lines, _p = self._one_return_setup()
        self._run(lines)
        # Shopify now reports the return CLOSED, which is what a replay sees.
        _result, fake = self._run(lines, status='CLOSED')
        self.assertNotIn('luumosShopifyReturnProcessRefund', self._ops(fake))

    def test_an_orphan_refund_is_recovered_when_process_reports_an_error(self):
        """returnProcess can commit the refund and THEN reject its own
        payload, and Shopify keeps the refund."""
        _order, note, lines, _p = self._one_return_setup()
        amount = note.amount_total
        _result, fake = self._run(
            lines,
            process_errors=[{'field': ['input', 'returnLineItems', '0', 'id'],
                             'message': 'Return line item was not found.'}],
            process_refunds=[],
            order_refunds=[_refund_node(REFUND_B, amount)])
        self.assertEqual(note.luumos_shopify_refund_id, REFUND_B)
        self.assertIn('luumosShopifyReturnClose', self._ops(fake))

    def test_an_orphan_refund_owned_by_a_sibling_note_is_not_claimed(self):
        order, note, lines, _p = self._one_return_setup()
        # A second credit note on the same order already owns that refund.
        sibling = note.copy()
        sibling.write({'luumos_shopify_refund_id': REFUND_B, 'luumos_shopify_order_id': order.id})
        exc, fake = self._run_raises(
            lines,
            process_errors=[{'message': 'Return line item was not found.'}],
            process_refunds=[],
            order_refunds=[_refund_node(REFUND_B, note.amount_total)])
        self.assertIn('failed', str(exc))
        self.assertFalse(note.luumos_shopify_refund_id)
        self.assertNotIn('luumosShopifyReturnClose', self._ops(fake))

    # -- close failure after the money moved ----------------------------- #

    def test_a_close_failure_after_payment_queues_a_finish_line_and_does_not_raise(self):
        """Raising here would roll the savepoint back, erase the refund stamp
        and let the retry refund a second time."""
        _order, note, lines, _p = self._one_return_setup()
        result, _fake = self._run(
            lines, close_ok=False,
            close_errors=[{'message': 'Return could not be closed.'}])
        self.assertEqual(note.luumos_shopify_refund_id, REFUND_A, 'the stamp must survive')
        self.assertIn('returnClose failed', result['summary'])
        finish = self.Line.search([
            ('luumos_shopify_instance_id', '=', self.instance.id),
            ('payload', 'like', '"finish"')])
        self.assertTrue(finish, 'a Finish line must be queued to close it later')

    # -- proration line vs defect --------------------------------------- #

    def test_a_discount_line_is_reported_as_proration_not_as_a_defect(self):
        order, _invoice = self._order()
        self._credit_line(order, self.shoe, 130.0, RETURN_A, RLI_A)
        self.env['sale.order.line'].with_context(skip_procurement=True).create({
            'order_id': order.id, 'product_id': self.discount.id,
            'product_uom_qty': -1, 'price_unit': 25.0,
        })
        note = self._credit_note(order)
        lines, problems = self.Line._luumos_shopify_enqueue_close(self.instance, note)
        self.assertEqual(len(lines), 1)
        self.assertTrue(any('proration' in p for p in problems), problems)
        self.assertFalse(any('PRODUCT lines' in p for p in problems), problems)

    def test_an_unstamped_product_line_is_named_as_a_defect(self):
        """A product line must never be reported as a discount."""
        order, _invoice = self._order(lines=[
            {'product_id': self.shoe.id, 'product_uom_qty': 1, 'price_unit': 130.0},
            {'product_id': self.smove.id, 'product_uom_qty': 1, 'price_unit': 120.0},
        ])
        self._credit_line(order, self.shoe, 130.0, RETURN_A, RLI_A)
        self.env['sale.order.line'].with_context(skip_procurement=True).create({
            'order_id': order.id, 'product_id': self.smove.id,
            'product_uom_qty': -1, 'price_unit': 120.0,
        })
        note = self._credit_note(order)
        _lines, problems = self.Line._luumos_shopify_enqueue_close(self.instance, note)
        blob = ' '.join(problems)
        self.assertIn('PRODUCT lines', blob)
        self.assertIn('SMOVE Sneaker', blob)
        self.assertIn('never created', blob, 'name the remedy, not just the symptom')

    # -- matching the money --------------------------------------------- #

    def test_a_refund_quoted_in_presentment_currency_still_matches(self):
        """An EUR order on a CHF store writes its note in presentment
        money, so the shop amount never matches it."""
        _order, note, lines, _p = self._one_return_setup()
        refund = _refund_node(note.amount_total, 999.99, currency='CHF',
                              presentment=note.amount_total,
                              pcur=note.currency_id.name)
        refund['id'] = REFUND_A
        refund['totalRefundedSet']['shopMoney'] = {
            'amount': '999.99', 'currencyCode': 'XXX'}
        _result, fake = self._run(lines, process_refunds=[refund])
        self.assertEqual(note.luumos_shopify_refund_id, REFUND_A)
        self.assertIn('luumosShopifyReturnClose', self._ops(fake))

    def test_a_refund_still_reading_zero_matches_on_its_transactions(self):
        """totalRefundedSet reads 0.00 until the gateway settles."""
        _order, note, lines, _p = self._one_return_setup()
        refund = _refund_node(REFUND_A, note.amount_total, total=0.0)
        _result, fake = self._run(lines, process_refunds=[refund])
        self.assertEqual(note.luumos_shopify_refund_id, REFUND_A)
        self.assertIn('luumosShopifyReturnClose', self._ops(fake))


@tagged('post_install', '-at_install')
class TestLuumosShopifyReturnSyncSplitRefund(_ReturnSyncCase):
    """One refund split across the order's payments.

    Policy: every part goes back where it came from, gift card and
    store credit included. Cash first, largest first; a payment that covers
    the note on its own still takes all of it. What a payment can still give
    back is read live from Shopify, minus earlier refunds charged to it.
    """

    @staticmethod
    def _sent(fake):
        process = [v for q, v in fake.calls if 'luumosShopifyReturnProcessRefund' in q][0]
        return [(p['parentId'], float(p['transactionAmount']['amount']))
                for p in process['processInput']['financialTransfer']
                ['issueRefund']['orderTransactions']]

    def test_a_note_above_the_cash_payment_is_split_cash_first_then_gift_card(self):
        _order, note, lines, _p = self._one_return_setup()
        _result, fake = self._run(lines, transactions=[
            _txn(GIFT_TXN, 'SALE', 40.0, gateway='gift_card'),
            _txn(PAYPAL_TXN, 'SALE', 90.0, gateway='paypal'),
        ])
        self.assertEqual(self._sent(fake), [(PAYPAL_TXN, 90.0), (GIFT_TXN, 40.0)])
        self.assertIn('luumosShopifyReturnClose', self._ops(fake))
        self.assertEqual(note.luumos_shopify_refund_id, REFUND_A)

    def test_a_gift_card_only_order_is_refunded_to_the_gift_card(self):
        _order, note, lines, _p = self._one_return_setup()
        _result, fake = self._run(lines, transactions=[
            _txn(GIFT_TXN, 'SALE', 140.0, gateway='gift_card')])
        self.assertEqual(self._sent(fake), [(GIFT_TXN, 130.0)])
        self.assertEqual(note.luumos_shopify_refund_id, REFUND_A)

    def test_one_covering_cash_payment_still_takes_it_all(self):
        _order, _note, lines, _p = self._one_return_setup()
        _result, fake = self._run(lines, transactions=[
            _txn(GIFT_TXN, 'SALE', 40.0, gateway='gift_card'),
            _txn(PAYPAL_TXN, 'SALE', 200.0, gateway='paypal'),
        ])
        self.assertEqual(self._sent(fake), [(PAYPAL_TXN, 130.0)])

    def test_an_earlier_refund_lowers_what_a_payment_can_give_back(self):
        _order, note, lines, _p = self._one_return_setup()
        exc, fake = self._run_raises(lines, transactions=[
            _txn(PAYPAL_TXN, 'SALE', 90.0, gateway='paypal'),
            _txn(GIFT_TXN, 'SALE', 40.0, gateway='gift_card'),
            _txn('gid://shopify/OrderTransaction/6199', 'REFUND', 50.0,
                 gateway='paypal', parent=PAYPAL_TXN),
        ])
        self.assertIn('50.00 short', str(exc))
        self.assertNotIn('luumosShopifyReturnProcessRefund', self._ops(fake))
        self.assertFalse(note.luumos_shopify_refund_id)

    def test_a_failed_earlier_refund_does_not_count(self):
        _order, _note, lines, _p = self._one_return_setup()
        _result, fake = self._run(lines, transactions=[
            _txn(PAYPAL_TXN, 'SALE', 130.0, gateway='paypal'),
            _txn('gid://shopify/OrderTransaction/6199', 'REFUND', 130.0,
                 gateway='paypal', parent=PAYPAL_TXN, status='FAILURE'),
        ])
        self.assertEqual(self._sent(fake), [(PAYPAL_TXN, 130.0)])

    def test_an_explicit_parent_in_the_payload_keeps_the_single_path(self):
        _order, _note, lines, _p = self._one_return_setup()
        payload = json.loads(lines.payload)
        payload['parent_transaction_gid'] = SALE_TXN
        lines.payload = json.dumps(payload)
        _result, fake = self._run(lines, transactions=[
            _txn(GIFT_TXN, 'SALE', 140.0, gateway='gift_card')])
        self.assertEqual(self._sent(fake), [(SALE_TXN, 130.0)])

    def test_a_state_read_without_transactions_keeps_the_single_path(self):
        _order, _note, lines, _p = self._one_return_setup()
        _result, fake = self._run(lines)
        self.assertEqual(self._sent(fake), [(SALE_TXN, 130.0)])

    def test_an_unpaid_order_still_closes_without_money(self):
        order = self.env['sale.order'].create({
            'partner_id': self.partner.id,
            'luumos_shopify_instance_id': self.instance.id,
            'luumos_shopify_external_id': ORDER_GID,
        })
        self.Mapper._luumos_shopify_set(self.instance, order, 'order', ORDER_GID)
        self.env['sale.order.line'].create({
            'order_id': order.id, 'product_id': self.shoe.id,
            'product_uom_qty': 1, 'price_unit': 130.0, 'tax_id': [(6, 0, [])]})
        order.action_confirm()
        order._create_invoices().action_post()
        self._credit_line(order, self.shoe, 100.0, RETURN_A, RLI_A)
        note = self._credit_note(order)
        lines, _p = self.Line._luumos_shopify_enqueue_close(self.instance, note)
        _result, fake = self._run(lines, received=0.0, transactions=[])
        process = [v for q, v in fake.calls if 'luumosShopifyReturnProcessRefund' in q][0]
        self.assertNotIn('financialTransfer', process['processInput'])
        self.assertIn('luumosShopifyReturnClose', self._ops(fake))

    def test_a_split_refund_matches_on_the_sum_of_its_transactions(self):
        """While the gateways settle, totalRefundedSet reads 0.00 and no
        single transaction equals the note; only their sum does."""
        _order, _note, lines, _p = self._one_return_setup()
        node = _refund_node(REFUND_A, 0.0, total=0.0)
        node['transactions']['nodes'] = [
            _txn('gid://shopify/OrderTransaction/6601', 'REFUND', 90.0, gateway='paypal'),
            _txn('gid://shopify/OrderTransaction/6602', 'REFUND', 40.0,
                 gateway='gift_card'),
        ]
        self.assertTrue(lines._luumos_shopify_refund_matches(node, 130.0, 'CHF'))
        self.assertFalse(lines._luumos_shopify_refund_matches(node, 131.0, 'CHF'))


@tagged('post_install', '-at_install')
class TestLuumosShopifyReturnSyncExtraRefunds(_ReturnSyncCase):
    """The second refund of a split close, which the id map cannot hold."""

    def _two_return_note(self):
        order, _invoice = self._order(lines=[
            {'product_id': self.shoe.id, 'product_uom_qty': 1, 'price_unit': 130.0},
            {'product_id': self.smove.id, 'product_uom_qty': 1, 'price_unit': 120.0},
        ])
        self._credit_line(order, self.shoe, 130.0, RETURN_A, RLI_A)
        self._credit_line(order, self.smove, 120.0, RETURN_B, RLI_B)
        note = self._credit_note(order)
        lines, _p = self.Line._luumos_shopify_enqueue_close(self.instance, note)
        return order, note, lines

    def test_the_second_refund_is_recorded_beside_the_first(self):
        _order, note, lines = self._two_return_note()
        for index, line in enumerate(lines):
            fake = _FakeReturnClient(process_refunds=[_refund_node(
                [REFUND_A, REFUND_B][index],
                json.loads(line.payload)['amount'])])
            self.patch(type(self.instance), '_luumos_shopify_get_client', lambda inst, f=fake: f)
            line._process_outbound()
        self.assertEqual(note._luumos_shopify_refund_gids(), {REFUND_A, REFUND_B})
        self.assertTrue(note.luumos_shopify_extra_refund_ids)

    def test_both_refunds_together_settle_the_credit_note(self):
        _order, note, lines = self._two_return_note()
        for index, line in enumerate(lines):
            fake = _FakeReturnClient(process_refunds=[_refund_node(
                [REFUND_A, REFUND_B][index],
                json.loads(line.payload)['amount'])])
            self.patch(type(self.instance), '_luumos_shopify_get_client', lambda inst, f=fake: f)
            line._process_outbound()
        note.invalidate_recordset(['payment_state', 'amount_residual'])
        self.assertIn(note.payment_state, ('paid', 'in_payment'))

    def test_the_refund_webhook_does_not_duplicate_a_note_for_the_extra_refund(self):
        """Without the extra-refund lookup, refunds/create for refund #2 finds
        nothing mapped and mints a SECOND credit note for money already booked."""
        _order, note, lines = self._two_return_note()
        for index, line in enumerate(lines):
            fake = _FakeReturnClient(process_refunds=[_refund_node(
                [REFUND_A, REFUND_B][index],
                json.loads(line.payload)['amount'])])
            self.patch(type(self.instance), '_luumos_shopify_get_client', lambda inst, f=fake: f)
            line._process_outbound()
        before = self.env['account.move'].search_count([('move_type', '=', 'out_refund')])

        refund_line = self.env['luumos.shopify.refund.queue.line'].create({
            'luumos_shopify_queue_id': self.env['luumos.shopify.refund.queue'].create({
                'luumos_shopify_instance_id': self.instance.id}).id,
            'luumos_shopify_instance_id': self.instance.id,
            'entity_type': 'refund',
            'direction': 'inbound',
            'external_id': REFUND_B,
            # The `refunds/create` webhook shape: the entity under `body`.
            'payload': json.dumps({'body': {
                'id': REFUND_B, 'admin_graphql_api_id': REFUND_B}}),
        })
        refund_line._process_inbound()
        after = self.env['account.move'].search_count([('move_type', '=', 'out_refund')])
        self.assertEqual(after, before, 'refund #2 must not mint a second credit note')


@tagged('post_install', '-at_install')
class TestLuumosShopifyReturnSyncCancelAndFinish(_ReturnSyncCase):

    def test_cancel_sends_return_cancel_and_accepts_only_canceled(self):
        line = self._raw_line({'type': 'cancel', 'return_gid': RETURN_A},
                              res_model='sale.order', res_id=None)
        result, fake = self._run(line)
        self.assertIn('luumosShopifyReturnCancel', self._ops(fake))
        self.assertIn('Cancelled Shopify return', result['summary'])

    def test_cancel_refuses_a_status_other_than_canceled(self):
        line = self._raw_line({'type': 'cancel', 'return_gid': RETURN_A})
        exc, fake = self._run_raises(line, cancel_status='OPEN')
        self.assertIn('expected CANCELED', str(exc))

    def test_cancel_refuses_a_closed_return(self):
        """A CLOSED return has been refunded — 'cancel' is not what is wanted."""
        line = self._raw_line({'type': 'cancel', 'return_gid': RETURN_A})
        exc, fake = self._run_raises(line, status='CLOSED')
        self.assertIn('CLOSED', str(exc))
        self.assertNotIn('luumosShopifyReturnCancel', self._ops(fake))

    def test_cancel_is_idempotent_on_an_already_cancelled_return(self):
        line = self._raw_line({'type': 'cancel', 'return_gid': RETURN_A})
        result, fake = self._run(line, status='CANCELED')
        self.assertNotIn('luumosShopifyReturnCancel', self._ops(fake))
        self.assertIn('already cancelled', result['summary'])

    def test_finish_closes_the_return_without_touching_money(self):
        line = self._raw_line({'type': 'finish', 'return_gid': RETURN_A,
                               'reason': 'timeout'})
        result, fake = self._run(line)
        ops = self._ops(fake)
        self.assertIn('luumosShopifyReturnClose', ops)
        self.assertNotIn('luumosShopifyReturnProcessRefund', ops)
        self.assertIn('Closed Shopify return', result['summary'])

    def test_finish_retries_when_the_close_still_fails(self):
        line = self._raw_line({'type': 'finish', 'return_gid': RETURN_A})
        exc, _fake = self._run_raises(line, close_ok=False,
                                      close_errors=[{'message': 'nope'}])
        self.assertIn('returnClose', str(exc))

    def test_an_unknown_payload_type_refuses_loudly(self):
        line = self._raw_line({'type': 'teleport', 'return_gid': RETURN_A})
        with self.assertRaises(ValueError):
            line._process_outbound()

    def test_a_missing_return_is_a_hard_error(self):
        line = self._raw_line({'type': 'cancel', 'return_gid': RETURN_A})
        exc, _fake = self._run_raises(line, return_missing=True)
        self.assertIn('not found', str(exc))


@tagged('post_install', '-at_install')
class TestLuumosShopifyReturnSyncCreate(_ReturnSyncCase):
    """Odoo raised the return; Shopify has to be told.

    ``returnCreate`` is the one mutation here that cannot be replayed: every
    successful call mints ANOTHER Shopify return against the same goods. So the
    tests below are mostly about what must NOT happen twice.
    """

    # -- fixtures ------------------------------------------------------- #

    def _sold(self, lines=None):
        """A confirmed, invoiced order whose lines carry their LineItem GIDs."""
        order, invoice = self._order(lines=lines)
        for sol, line_gid in zip(order.order_line, (LI_A, LI_B)):
            sol.luumos_shopify_line_id = line_gid
        return order, invoice

    def _returned(self, order, product=None, price=130.0, qty=1, origin=None,
                  reason='SIZE_TOO_SMALL', note=None):
        """The NEGATIVE line standing for goods coming back, unstamped."""
        origin = origin or order.order_line.filtered(
            lambda s: s.product_id == (product or self.shoe) and s.product_uom_qty > 0)[:1]
        return self.env['sale.order.line'].with_context(skip_procurement=True).create({
            'order_id': order.id,
            'product_id': (product or self.shoe).id,
            'product_uom_qty': -qty,
            'price_unit': price,
            'luumos_shopify_return_origin_line_id': origin.id,
            'luumos_shopify_return_reason': reason,
            'luumos_shopify_return_note': note or False,
        })

    def _return_picking(self, order, sale_lines):
        picking_type = self.env['stock.warehouse'].search(
            [('company_id', '=', self.env.company.id)], limit=1).in_type_id
        picking = self.env['stock.picking'].create({
            'picking_type_id': picking_type.id,
            'partner_id': self.partner.id,
            'location_id': self.env.ref('stock.stock_location_customers').id,
            'location_dest_id': picking_type.default_location_dest_id.id,
            'origin': order.name,
        })
        for sol in sale_lines:
            self.env['stock.move'].create({
                'picking_id': picking.id,
                'name': sol.product_id.display_name,
                'product_id': sol.product_id.id,
                'product_uom_qty': abs(sol.product_uom_qty),
                'product_uom': sol.product_id.uom_id.id,
                'location_id': picking.location_id.id,
                'location_dest_id': picking.location_dest_id.id,
            })
        return picking

    def _create_setup(self, with_picking=True, **kwargs):
        order, _invoice = self._sold()
        negative = self._returned(order, **kwargs)
        picking = self._return_picking(order, negative) if with_picking else None
        line, problems = self.Line._luumos_shopify_enqueue_create(
            self.instance, negative, picking=picking)
        return order, negative, picking, line, problems

    # -- the payload ---------------------------------------------------- #

    def test_create_reads_the_fulfillment_line_item_then_sends_the_return(self):
        """The FulfillmentLineItem id is a different id space from
        anything Odoo stores, so it is read from Shopify, not guessed."""
        _order, _neg, _picking, line, problems = self._create_setup()
        self.assertEqual(problems, [])
        _result, fake = self._run(line)
        self.assertEqual(self._ops(fake),
                         ['luumosShopifyOrderFulfillmentLineItems', 'luumosShopifyReturnCreate'])
        sent = fake.calls[-1][1]['returnInput']
        self.assertEqual(sent['orderId'], ORDER_GID)
        self.assertEqual(sent['returnLineItems'], [{
            'fulfillmentLineItemId': FLI_A, 'quantity': 1,
            'returnReason': 'SIZE_TOO_SMALL', 'returnReasonNote': '',
        }])

    def test_an_unknown_return_reason_is_sent_as_unknown(self):
        """The field is a plain Char written by several flows; an enum member
        Shopify does not know is rejected before the mutation even runs."""
        _order, _neg, _picking, line, _p = self._create_setup(reason='Heel too high')
        _result, fake = self._run(line)
        self.assertEqual(
            fake.calls[-1][1]['returnInput']['returnLineItems'][0]['returnReason'],
            'UNKNOWN')

    def test_an_empty_note_is_sent_as_a_string_never_as_false(self):
        """Shopify types returnReasonNote as String, and the raw False
        of an empty field was rejected — 'Could not coerce value false to
        String' — on every return with a free-text reason."""
        _order, negative, _picking, line, _p = self._create_setup()
        self.assertFalse(negative.luumos_shopify_return_note)
        _result, fake = self._run(line)
        sent = fake.calls[-1][1]['returnInput']['returnLineItems'][0]
        self.assertIs(type(sent['returnReasonNote']), str)
        self.assertEqual(sent['returnReasonNote'], '')

    def test_a_note_rides_along_with_the_reason(self):
        _order, _neg, _picking, line, _p = self._create_setup(note='Heel too high')
        _result, fake = self._run(line)
        self.assertEqual(
            fake.calls[-1][1]['returnInput']['returnLineItems'][0]['returnReasonNote'],
            'Heel too high')

    def test_no_shipping_fee_is_not_sent_at_all(self):
        _order, _neg, _picking, line, _p = self._create_setup()
        _result, fake = self._run(line)
        self.assertNotIn('returnShippingFee', fake.calls[-1][1]['returnInput'])

    def test_a_shipping_fee_is_sent_when_there_is_one(self):
        order, _invoice = self._sold()
        negative = self._returned(order)
        line, _problems = self.Line._luumos_shopify_enqueue_create(
            self.instance, negative, return_shipping_fee=9.9)
        _result, fake = self._run(line)
        self.assertEqual(
            fake.calls[-1][1]['returnInput']['returnShippingFee']['amount'],
            {'amount': 9.9, 'currencyCode': order.currency_id.name})

    # -- the stamps: what stops Shopify's own echo duplicating everything - #

    def test_the_new_return_ids_land_on_the_credit_lines(self):
        _order, negative, _picking, line, _p = self._create_setup()
        self._run(line)
        self.assertEqual(negative.luumos_shopify_return_id, RETURN_A)
        self.assertEqual(negative.luumos_shopify_return_line_id, RLI_A)
        self.assertEqual(negative.luumos_shopify_return_status, 'OPEN')

    def test_the_picking_is_mapped_so_the_returns_webhook_cannot_duplicate_it(self):
        """The inbound return queue dedups ONLY on this map. Without it the
        returns/create webhook Shopify sends back mints a SECOND return
        transfer for the return we just asked it to make."""
        _order, _negative, picking, line, _p = self._create_setup()
        self._run(line)
        self.assertEqual(picking.luumos_shopify_return_id, RETURN_A)
        self.assertEqual(
            self.Mapper._luumos_shopify_resolve(self.instance, 'return', RETURN_A), picking)

    def test_the_receiving_move_gets_the_return_line_id(self):
        _order, negative, picking, line, _p = self._create_setup()
        self._run(line)
        move = picking.move_ids[:1]
        self.assertEqual(move.luumos_shopify_return_line_id, RLI_A)
        self.assertEqual(move.luumos_shopify_return_sale_line_id,
                         negative.luumos_shopify_return_origin_line_id)

    def test_a_stamping_failure_reports_trouble_instead_of_raising(self):
        """Raising would roll the savepoint back — including the only record
        that the Shopify return exists — and the retry would create a second
        one against the same goods."""
        _order, _negative, _picking, line, _p = self._create_setup()

        def _boom(*args, **kwargs):
            raise ValueError('stamping blew up')

        self.patch(type(self.Line), '_luumos_shopify_stamp_created_return', _boom)
        result, _fake = self._run(line)
        self.assertIn('stamping the ids onto Odoo failed', result['summary'])

    # -- a credit note posted before the return existed ---------------- #

    def _active(self):
        # The fixture shop is pending_install; the posting hook resolves only
        # an active one, as on a live shop.
        self.instance.state = 'active'

    def _close_lines_of(self, note):
        return self.Line.search([
            ('res_model', '=', 'account.move'), ('res_id', '=', note.id)])

    def test_a_note_posted_before_the_return_existed_is_closed_once_it_does(self):
        """Posting found no ReturnLineItem GID and queued nothing; the
        customer was never refunded. The create stamps the GIDs and queues
        the close itself."""
        self._active()
        self.instance.luumos_shopify_return_sync_outbound = True
        order, _negative, _picking, line, _p = self._create_setup()
        note = self._credit_note(order)
        self.assertFalse(self._close_lines_of(note))
        self._run(line)
        close = self._close_lines_of(note)
        self.assertEqual(len(close), 1)
        self.assertEqual(json.loads(close.payload)['type'], 'close')

    def test_the_late_close_respects_the_instance_switch(self):
        self._active()
        order, _negative, _picking, line, _p = self._create_setup()
        note = self._credit_note(order)
        self._run(line)
        self.assertFalse(self._close_lines_of(note))

    def test_a_fresh_note_shows_the_close_button_once_the_return_exists(self):
        """luumos_shopify_instance_id is stamped only when the refund is recorded, so
        keying the button on it hid it on exactly the notes that need it."""
        self._active()
        order, _negative, _picking, line, _p = self._create_setup()
        note = self._credit_note(order)
        self.assertFalse(note.luumos_shopify_instance_id)
        self.assertFalse(note.luumos_shopify_can_close_return)
        self._run(line)
        note.invalidate_recordset(['luumos_shopify_can_close_return'])
        self.assertTrue(note.luumos_shopify_can_close_return)

    # -- never twice ---------------------------------------------------- #

    def test_a_line_already_returned_on_shopify_is_never_sent_again(self):
        _order, negative, _picking, line, _p = self._create_setup()
        negative.write({'luumos_shopify_return_id': RETURN_B, 'luumos_shopify_return_line_id': RLI_B})
        _result, fake = self._run(line)
        self.assertNotIn('luumosShopifyReturnCreate', self._ops(fake))

    def test_a_half_stamped_batch_refuses_rather_than_splitting_the_return(self):
        """The race the enqueue-time filter cannot catch: the batch was clean
        when it was queued, and by the time it drains something else (the
        return import, a returns app) has returned part of it on Shopify. Sending
        the rest splits one Odoo return across two Shopify returns; sending all
        of it returns the stamped half twice."""
        order, _invoice = self._sold(lines=[
            {'product_id': self.shoe.id, 'product_uom_qty': 1, 'price_unit': 130.0},
            {'product_id': self.smove.id, 'product_uom_qty': 1, 'price_unit': 120.0},
        ])
        first = self._returned(order)
        second = self._returned(order, product=self.smove, price=120.0)
        line, _problems = self.Line._luumos_shopify_enqueue_create(
            self.instance, first | second)
        second.write({'luumos_shopify_return_id': RETURN_B, 'luumos_shopify_return_line_id': RLI_B})
        exc, fake = self._run_raises(line)
        self.assertIn('already returned on Shopify', str(exc))
        self.assertNotIn('luumosShopifyReturnCreate', self._ops(fake))

    def test_enqueue_skips_a_line_shopify_already_returned_and_says_so(self):
        order, _invoice = self._sold()
        negative = self._returned(order)
        negative.write({'luumos_shopify_return_id': RETURN_B, 'luumos_shopify_return_line_id': RLI_B})
        line, problems = self.Line._luumos_shopify_enqueue_create(self.instance, negative)
        self.assertFalse(line)
        self.assertTrue(any('Already returned' in p for p in problems), problems)

    def test_a_second_press_of_the_same_batch_dedups(self):
        order, _invoice = self._sold()
        negative = self._returned(order)
        first, _p = self.Line._luumos_shopify_enqueue_create(self.instance, negative)
        again, _p = self.Line._luumos_shopify_enqueue_create(self.instance, negative)
        self.assertEqual(first, again)

    def test_a_different_batch_on_the_same_order_gets_its_own_line(self):
        """Two returns on one order with no picking would otherwise collide on
        the auto-derived key (instance, entity, order GID, sale.order#id) and
        the second would be silently swallowed."""
        order, _invoice = self._sold(lines=[
            {'product_id': self.shoe.id, 'product_uom_qty': 1, 'price_unit': 130.0},
            {'product_id': self.smove.id, 'product_uom_qty': 1, 'price_unit': 120.0},
        ])
        first, _p = self.Line._luumos_shopify_enqueue_create(self.instance, self._returned(order))
        second, _p = self.Line._luumos_shopify_enqueue_create(
            self.instance, self._returned(order, product=self.smove, price=120.0))
        self.assertTrue(first and second)
        self.assertNotEqual(first, second)

    # -- name the actual obstacle ---------------------------------------- #

    def test_a_line_not_linked_to_what_it_was_sold_on_names_that(self):
        order, _invoice = self._sold()
        negative = self._returned(order)
        negative.luumos_shopify_return_origin_line_id.luumos_shopify_line_id = False
        line, _p = self.Line._luumos_shopify_enqueue_create(self.instance, negative)
        exc, fake = self._run_raises(line)
        self.assertIn('not linked back to the line it was sold on', str(exc))
        self.assertNotIn('luumosShopifyReturnCreate', self._ops(fake))

    def test_an_order_shopify_never_fulfilled_names_that_instead(self):
        """One vague message for both would hide the one that matters —
        Shopify has no fulfillment at all."""
        _order, _neg, _picking, line, _p = self._create_setup()
        exc, fake = self._run_raises(line, fulfillment_map={})
        self.assertIn('no fulfillment line item', str(exc))
        self.assertNotIn('luumosShopifyReturnCreate', self._ops(fake))

    # -- the return a returns app already made --------------------------- #

    def test_an_invalid_quantity_error_adopts_the_return_shopify_already_has(self):
        """A returns app's own Shopify integration creates the return at RMA
        approval and races this queue. Failing would leave Odoo
        holding a return Shopify knows nothing about, and no retry could ever
        succeed."""
        _order, negative, picking, line, _p = self._create_setup()
        result, fake = self._run(
            line,
            create_errors=[{'field': ['returnLineItems'],
                            'message': 'Invalid quantity for return line item.'}],
            open_returns=[_created_return(RETURN_B, [(RLI_B, FLI_A, 1)])])
        self.assertIn('luumosShopifyOrderOpenReturns', self._ops(fake))
        self.assertEqual(negative.luumos_shopify_return_id, RETURN_B)
        self.assertEqual(negative.luumos_shopify_return_line_id, RLI_B)
        self.assertEqual(picking.luumos_shopify_return_id, RETURN_B)
        self.assertIn('adopted its ids', result['summary'])

    def test_adoption_needs_every_line_matched_or_the_line_fails(self):
        """A partial adoption leaves half the goods claimed by a return and
        half by nothing — worse than the failure it avoids."""
        order, _invoice = self._sold(lines=[
            {'product_id': self.shoe.id, 'product_uom_qty': 1, 'price_unit': 130.0},
            {'product_id': self.smove.id, 'product_uom_qty': 1, 'price_unit': 120.0},
        ])
        first = self._returned(order)
        second = self._returned(order, product=self.smove, price=120.0)
        line, _p = self.Line._luumos_shopify_enqueue_create(self.instance, first | second)
        exc, _fake = self._run_raises(
            line,
            create_errors=[{'message': 'Invalid quantity for return line item.'}],
            open_returns=[_created_return(RETURN_B, [(RLI_B, FLI_A, 1)])])
        self.assertIn('failed and Shopify created no return', str(exc))
        self.assertFalse(first.luumos_shopify_return_line_id)
        self.assertFalse(second.luumos_shopify_return_line_id)

    def test_a_closed_return_is_never_adopted(self):
        _order, negative, _picking, line, _p = self._create_setup()
        exc, _fake = self._run_raises(
            line,
            create_errors=[{'message': 'Invalid quantity for return line item.'}],
            open_returns=[_created_return(RETURN_B, [(RLI_B, FLI_A, 1)],
                                          status='CLOSED')])
        self.assertIn('failed and Shopify created no return', str(exc))
        self.assertFalse(negative.luumos_shopify_return_id)

    def test_any_other_user_error_fails_without_adopting(self):
        _order, negative, _picking, line, _p = self._create_setup()
        exc, fake = self._run_raises(
            line, create_errors=[{'message': 'Return line item was not found.'}])
        self.assertNotIn('luumosShopifyOrderOpenReturns', self._ops(fake))
        self.assertIn('Return line item was not found', str(exc))
        self.assertFalse(negative.luumos_shopify_return_id)


    # -- returns carrying a bare numeric ``shopify_line_id`` copy --------- #

    def _require_legacy_column(self):
        if 'shopify_line_id' not in self.env['sale.order.line']._fields:
            self.skipTest('no shopify_line_id column on sale.order.line to read.')

    def _migrated(self, order, legacy_id, product=None, qty=1, price=130.0):
        """A negative line carrying only an optional ``shopify_line_id``.

        No FK to the line it was sold on: the positive line's Shopify LineItem
        id is COPIED onto the negative line instead.
        """
        return self.env['sale.order.line'].with_context(skip_procurement=True).create({
            'order_id': order.id,
            'product_id': (product or self.shoe).id,
            'product_uom_qty': -qty,
            'price_unit': price,
            'shopify_line_id': legacy_id,
            'luumos_shopify_return_reason': 'SIZE_TOO_SMALL',
        })

    def test_a_migrated_return_line_finds_its_origin_through_the_legacy_copy(self):
        """The link IS there, as a copied bare id, and the create must not
        refuse it with "there is nothing to return against"."""
        self._require_legacy_column()
        order, _invoice = self._sold()
        negative = self._migrated(order, LI_A.rsplit('/', 1)[-1])
        self.assertFalse(negative.luumos_shopify_return_origin_line_id)
        line, problems = self.Line._luumos_shopify_enqueue_create(self.instance, negative)
        self.assertEqual(problems, [])
        _result, fake = self._run(line)
        self.assertEqual(fake.calls[-1][1]['returnInput']['returnLineItems'], [{
            'fulfillmentLineItemId': FLI_A, 'quantity': 1,
            'returnReason': 'SIZE_TOO_SMALL', 'returnReasonNote': '',
        }])

    def test_a_migrated_line_is_stamped_like_any_other_once_it_is_returned(self):
        """Resolving the origin is worth nothing if the ids do not land: the
        close payload is built by walking back through these stamps."""
        self._require_legacy_column()
        order, _invoice = self._sold()
        negative = self._migrated(order, LI_A.rsplit('/', 1)[-1])
        picking = self._return_picking(order, negative)
        line, _p = self.Line._luumos_shopify_enqueue_create(
            self.instance, negative, picking=picking)
        self._run(line)
        self.assertEqual(negative.luumos_shopify_return_id, RETURN_A)
        self.assertEqual(negative.luumos_shopify_return_line_id, RLI_A)
        move = picking.move_ids[:1]
        self.assertEqual(move.luumos_shopify_return_line_id, RLI_A)
        self.assertEqual(move.luumos_shopify_return_sale_line_id, order.order_line[:1])

    def test_a_migrated_line_also_matches_on_ept_s_own_column(self):
        """The positive line need not have been through the GID backfill
        for the PAIRING to be readable — only for the payload."""
        self._require_legacy_column()
        order, _invoice = self._sold()
        order.order_line[:1].write({'luumos_shopify_line_id': False, 'shopify_line_id': '5001'})
        negative = self._migrated(order, '5001')
        self.assertEqual(negative._luumos_shopify_return_origin(), order.order_line[:1])

    def test_a_legacy_id_on_a_different_product_is_not_an_origin(self):
        """The same column can hold OTHER id spaces — ShippingLine ids on
        delivery lines, duty ids on "Duties for …" lines. The product has to
        agree before a match means anything."""
        self._require_legacy_column()
        order, _invoice = self._sold(lines=[
            {'product_id': self.shoe.id, 'product_uom_qty': 1, 'price_unit': 130.0},
            {'product_id': self.smove.id, 'product_uom_qty': 1, 'price_unit': 120.0},
        ])
        negative = self._migrated(order, LI_B.rsplit('/', 1)[-1])
        self.assertFalse(negative._luumos_shopify_return_origin())

    def test_two_candidates_resolve_to_nothing_rather_than_the_wrong_one(self):
        """A wrong id is worse than a blank one: where the copy really is
        ambiguous the complaint stands instead of a guess."""
        self._require_legacy_column()
        order, _invoice = self._sold(lines=[
            {'product_id': self.shoe.id, 'product_uom_qty': 1, 'price_unit': 130.0},
            {'product_id': self.shoe.id, 'product_uom_qty': 1, 'price_unit': 130.0},
        ])
        order.order_line.write({'shopify_line_id': '5001'})
        negative = self._migrated(order, '5001')
        self.assertFalse(negative._luumos_shopify_return_origin())
        line, _p = self.Line._luumos_shopify_enqueue_create(self.instance, negative)
        exc, fake = self._run_raises(line)
        self.assertIn('not linked back to the line it was sold on', str(exc))
        self.assertNotIn('luumosShopifyReturnCreate', self._ops(fake))

    def test_the_native_link_is_never_overruled_by_a_legacy_copy(self):
        self._require_legacy_column()
        order, _invoice = self._sold(lines=[
            {'product_id': self.shoe.id, 'product_uom_qty': 1, 'price_unit': 130.0},
            {'product_id': self.smove.id, 'product_uom_qty': 1, 'price_unit': 120.0},
        ])
        negative = self._returned(order)
        negative.shopify_line_id = LI_B.rsplit('/', 1)[-1]
        self.assertEqual(negative._luumos_shopify_return_origin(), order.order_line[:1])

    def test_a_positive_line_never_resolves_an_origin_of_its_own(self):
        """The id sits on BOTH rows; only the sign tells them apart."""
        self._require_legacy_column()
        order, _invoice = self._sold()
        order.order_line[:1].shopify_line_id = '5001'
        self.assertFalse(order.order_line[:1]._luumos_shopify_return_origin())

    def test_a_migrated_line_can_also_adopt_the_return_shopify_already_has(self):
        """The return already exists on Shopify, so the
        close path needs the adoption walk to recognise these lines too."""
        self._require_legacy_column()
        order, _invoice = self._sold()
        negative = self._migrated(order, LI_A.rsplit('/', 1)[-1])
        picking = self._return_picking(order, negative)
        line, _p = self.Line._luumos_shopify_enqueue_create(
            self.instance, negative, picking=picking)
        result, _fake = self._run(
            line,
            create_errors=[{'message': 'Invalid quantity for return line item.'}],
            open_returns=[_created_return(RETURN_B, [(RLI_B, FLI_A, 1)])])
        self.assertEqual(negative.luumos_shopify_return_line_id, RLI_B)
        self.assertIn('adopted its ids', result['summary'])


@tagged('post_install', '-at_install')
class TestLuumosShopifyReturnSyncExchange(_ReturnSyncCase):
    """Goods for goods, and no money moves.

    An exchange is a ``create`` that also carries ``exchangeLineItems`` and then
    processes ITSELF with no refund and closes. Two things can go wrong in ways
    that cost real money, so most of what follows is about those:

    * a refund transaction on a swap the shopper owes nothing on, and
    * the ``appliedDiscount`` that makes the swap even on a DISCOUNTED order —
      wrong, and the shopper is billed a discount they were already granted.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Mapper._luumos_shopify_set(cls.instance, cls.smove, 'variant', VARIANT_SMOVE)
        # The replacement is priced BY MARKET and the market follows the
        # delivery country, so an exchange cannot be built without one.
        cls.partner.country_id = cls.env.ref('base.ch')
        # The ORDER currency is what Shopify's presentment currency is checked
        # against and what the discount is sent in. The demo pricelist is in
        # USD whatever the company does, which the currency guard rightly
        # refuses — the live instance sells CHF out of a CHF company.
        cls.env['product.pricelist'].sudo().search([]).write(
            {'currency_id': cls.env.company.currency_id.id})

    # -- fixtures ------------------------------------------------------- #

    def _line(self, vals):
        """A sale line at exactly the price asked for.

        Writing ``product_uom_qty`` or creating with a product re-prices the
        line off the pricelist; the second write pins it back. These fixtures
        are about money, so every figure has to be the one the test meant.
        """
        line = self.env['sale.order.line'].with_context(
            skip_procurement=True).create(vals)
        if 'price_unit' in vals:
            line.price_unit = vals['price_unit']
        return line

    def _sold(self, lines=None):
        order, invoice = self._order(lines=lines)
        for sol, line_gid in zip(order.order_line, (LI_A, LI_B)):
            sol.luumos_shopify_line_id = line_gid
        return order, invoice

    def _returned(self, order, product=None, price=130.0, qty=1):
        origin = order.order_line.filtered(
            lambda s: s.product_id == (product or self.shoe) and s.product_uom_qty > 0)[:1]
        return self._line({
            'order_id': order.id,
            'product_id': (product or self.shoe).id,
            'product_uom_qty': -qty,
            'price_unit': price,
            'luumos_shopify_return_origin_line_id': origin.id,
            'luumos_shopify_return_reason': 'SIZE_TOO_SMALL',
        })

    def _return_picking(self, order, sale_lines):
        picking_type = self.env['stock.warehouse'].search(
            [('company_id', '=', self.env.company.id)], limit=1).in_type_id
        picking = self.env['stock.picking'].create({
            'picking_type_id': picking_type.id,
            'partner_id': self.partner.id,
            'location_id': self.env.ref('stock.stock_location_customers').id,
            'location_dest_id': picking_type.default_location_dest_id.id,
            'origin': order.name,
        })
        for sol in sale_lines:
            self.env['stock.move'].create({
                'picking_id': picking.id,
                'name': sol.product_id.display_name,
                'product_id': sol.product_id.id,
                'product_uom_qty': abs(sol.product_uom_qty),
                'product_uom': sol.product_id.uom_id.id,
                'location_id': picking.location_id.id,
                'location_dest_id': picking.location_dest_id.id,
            })
        return picking

    def _replacement(self, order, picking, price=130.0, discount=0.0,
                     tag_discount=True, adjacent=True):
        """The goods going OUT: the product at list, and its discount line.

        The Odoo pricelist is the price master — ``price_unit`` IS the list
        price and the discount line beside it IS ``list - paid``, what the
        shopper is owed back so the swap stays even.
        """
        early = None
        if discount and not adjacent:
            # The repair case: the discount line was added by hand AFTER
            # the replacement existed, so it landed away from it.
            early = self._line({
                'order_id': order.id, 'product_id': self.discount.id,
                'product_uom_qty': 1, 'price_unit': -discount,
                'luumos_shopify_exchange_return_picking_id': picking.id if tag_discount else False,
            })
        product_line = self._line({
            'order_id': order.id, 'product_id': self.smove.id,
            'product_uom_qty': 1, 'price_unit': price,
            'luumos_shopify_exchange_return_picking_id': picking.id,
        })
        if discount and adjacent:
            self._line({
                'order_id': order.id, 'product_id': self.discount.id,
                'product_uom_qty': 1, 'price_unit': -discount,
                'luumos_shopify_exchange_return_picking_id': picking.id if tag_discount else False,
            })
        return product_line, early

    def _exchange_setup(self, price=130.0, discount=0.0, **kwargs):
        order, _invoice = self._sold()
        negative = self._returned(order)
        picking = self._return_picking(order, negative)
        replacement, _early = self._replacement(
            order, picking, price=price, discount=discount, **kwargs)
        line, problems = self.Line._luumos_shopify_enqueue_exchange(
            self.instance, negative, picking=picking)
        return order, negative, picking, replacement, line, problems

    def _finish_lines(self, kind):
        return self.Line.search([
            ('luumos_shopify_instance_id', '=', self.instance.id),
            ('payload', 'like', '"%s"' % kind)])

    # -- what goes out -------------------------------------------------- #

    def test_the_return_and_the_replacement_go_out_in_one_create(self):
        _o, _n, _p, _r, line, problems = self._exchange_setup()
        self.assertEqual(problems, [])
        _result, fake = self._run(line)
        self.assertEqual(self._ops(fake)[:3], [
            'luumosShopifyOrderFulfillmentLineItems', 'luumosShopifyExchangePricing',
            'luumosShopifyReturnCreateExchange'])
        sent = [call for call in fake.calls
                if 'luumosShopifyReturnCreateExchange' in call[0]][0][1]['returnInput']
        self.assertEqual(sent['returnLineItems'][0]['fulfillmentLineItemId'], FLI_A)
        self.assertEqual(sent['exchangeLineItems'],
                         [{'variantId': VARIANT_SMOVE, 'quantity': 1}])

    def test_an_even_swap_carries_no_applied_discount_at_all(self):
        """List 57.00, paid 57.00. Shopify offsets the swap by itself
        and anything extra would be money the shopper is not owed."""
        _o, _n, _p, _r, line, _problems = self._exchange_setup()
        _result, fake = self._run(line)
        sent = [c for c in fake.calls if 'luumosShopifyReturnCreateExchange' in c[0]][0][1]
        self.assertNotIn('appliedDiscount',
                         sent['returnInput']['exchangeLineItems'][0])

    def test_a_discounted_original_gets_the_discount_that_makes_it_even(self):
        """The common line-discount case: the replacement lists at
        130.00 but the shopper paid 118.60, so 11.40 has to come off or they
        are billed a discount they were already granted."""
        _o, _n, _p, _r, line, _problems = self._exchange_setup(discount=11.4)
        _result, fake = self._run(line)
        sent = [c for c in fake.calls if 'luumosShopifyReturnCreateExchange' in c[0]][0][1]
        applied = sent['returnInput']['exchangeLineItems'][0]['appliedDiscount']
        # A fixed 2dp STRING: no float repr (11.399999999999999) may reach
        # Shopify.
        self.assertEqual(applied['value']['amount'],
                         {'amount': '11.40', 'currencyCode': 'CHF'})

    def test_a_discount_line_that_adjacency_missed_is_still_applied(self):
        """The TAG already says the line belongs to this exchange, and with one
        replacement there is nothing left to disambiguate. Without this the
        shopper is billed the full list price."""
        _o, _n, _p, _r, line, _problems = self._exchange_setup(
            discount=5.0, adjacent=False)
        result, fake = self._run(line)
        sent = [c for c in fake.calls if 'luumosShopifyReturnCreateExchange' in c[0]][0][1]
        self.assertEqual(
            sent['returnInput']['exchangeLineItems'][0]['appliedDiscount'][
                'value']['amount']['amount'], '5.00')
        self.assertIn('not adjacent', result['summary'])

    def test_an_untagged_discount_line_is_not_read(self):
        _o, _n, _p, _r, line, _problems = self._exchange_setup(
            discount=5.0, tag_discount=False)
        _result, fake = self._run(line)
        sent = [c for c in fake.calls if 'luumosShopifyReturnCreateExchange' in c[0]][0][1]
        self.assertNotIn('appliedDiscount',
                         sent['returnInput']['exchangeLineItems'][0])

    def test_a_cheaper_replacement_never_sends_a_negative_discount(self):
        """Paid 135.00, the variant is 130.00 today. Shopify shows
        a residual credit, which is DISPLAY ONLY — returnProcess carries no
        financialTransfer, so no refund can be issued. A negative discount is
        not a thing Shopify accepts, and asking for one would be asking for a
        payout on a swap."""
        _o, _n, _p, _r, line, _problems = self._exchange_setup(discount=-5.0)
        result, fake = self._run(line)
        sent = [c for c in fake.calls if 'luumosShopifyReturnCreateExchange' in c[0]][0][1]
        self.assertNotIn('appliedDiscount',
                         sent['returnInput']['exchangeLineItems'][0])
        self.assertIn('residual credit', result['summary'])

    # -- the discount mode ---------------------------------------------- #

    def test_none_mode_sends_no_discount_and_asks_shopify_no_price(self):
        self.env['ir.config_parameter'].sudo().set_param(DISCOUNT_PARAM, 'none')
        _o, _n, _p, _r, line, _problems = self._exchange_setup(discount=11.4)
        _result, fake = self._run(line)
        self.assertNotIn('luumosShopifyExchangePricing', self._ops(fake))
        sent = [c for c in fake.calls if 'luumosShopifyReturnCreateExchange' in c[0]][0][1]
        self.assertNotIn('appliedDiscount',
                         sent['returnInput']['exchangeLineItems'][0])

    def test_full_mode_sends_a_hundred_percent(self):
        """Kept as a safety valve for a future store. On THIS one it is a money
        bug — a 100% discount makes the exchange item worth 0.00 and Shopify
        refunds the whole return credit to a shopper owed nothing."""
        self.env['ir.config_parameter'].sudo().set_param(DISCOUNT_PARAM, 'full')
        _o, _n, _p, _r, line, _problems = self._exchange_setup()
        _result, fake = self._run(line)
        sent = [c for c in fake.calls if 'luumosShopifyReturnCreateExchange' in c[0]][0][1]
        self.assertEqual(
            sent['returnInput']['exchangeLineItems'][0]['appliedDiscount'][
                'value'], {'percentage': 100.0})

    def test_a_typo_in_the_mode_falls_back_to_computed(self):
        """Guessing which of `none` and `full` was meant would be guessing with
        the shopper's money."""
        self.env['ir.config_parameter'].sudo().set_param(DISCOUNT_PARAM, 'compputed')
        self.assertEqual(self.Line._luumos_shopify_exchange_discount_mode(), 'computed')

    # -- refusing BEFORE anything is sent ------------------------------- #

    def test_an_unmapped_replacement_refuses_and_sends_nothing(self):
        """A return created without its exchange item gives the shopper neither
        the replacement nor a refund, and returnCreate cannot be replayed."""
        order, _invoice = self._sold()
        negative = self._returned(order)
        picking = self._return_picking(order, negative)
        unmapped = self.env['product.product'].create({
            'name': 'Unmapped Shoe', 'type': 'consu', 'is_storable': True,
            'invoice_policy': 'order', 'list_price': 130.0})
        self._line({
            'order_id': order.id, 'product_id': unmapped.id,
            'product_uom_qty': 1, 'price_unit': 130.0,
            'luumos_shopify_exchange_return_picking_id': picking.id})
        line, _p = self.Line._luumos_shopify_enqueue_exchange(
            self.instance, negative, picking=picking)
        exc, fake = self._run_raises(line)
        self.assertIn('no Shopify variant is mapped', str(exc))
        self.assertNotIn('luumosShopifyReturnCreateExchange', self._ops(fake))

    def test_no_replacement_line_at_all_refuses(self):
        order, _invoice = self._sold()
        negative = self._returned(order)
        picking = self._return_picking(order, negative)
        line, _p = self.Line._luumos_shopify_enqueue_exchange(
            self.instance, negative, picking=picking)
        exc, fake = self._run_raises(line)
        self.assertIn('no replacement sale order line', str(exc))
        self.assertNotIn('luumosShopifyReturnCreateExchange', self._ops(fake))

    def test_a_tagged_line_with_nothing_to_ship_is_skipped(self):
        """``quantity`` is ``Int!`` and the goods coming BACK travel as
        returnLineItems. Sending a negative one would be rejected after the
        rest of the payload was already accepted."""
        _o, negative, picking, _r, line, _problems = self._exchange_setup()
        negative.luumos_shopify_exchange_return_picking_id = picking
        _result, fake = self._run(line)
        sent = [c for c in fake.calls if 'luumosShopifyReturnCreateExchange' in c[0]][0][1]
        self.assertEqual(sent['returnInput']['exchangeLineItems'],
                         [{'variantId': VARIANT_SMOVE, 'quantity': 1}])

    def test_shopify_pricing_the_replacement_differently_refuses(self):
        """Odoo is the price master. Applying a discount computed from Odoo's
        list price onto a different Shopify base bills or credits the spread."""
        _o, _n, _p, _r, line, _problems = self._exchange_setup()
        exc, fake = self._run_raises(line, pricing={VARIANT_SMOVE: 125.0})
        self.assertIn('does not list the replacement at Odoo', str(exc))
        self.assertIn('Odoo 130.00 vs Shopify 125.00', str(exc))
        self.assertNotIn('luumosShopifyReturnCreateExchange', self._ops(fake))

    def test_a_presentment_currency_odoo_does_not_price_in_refuses(self):
        """An EUR order on a CHF store. Sending CHF figures as EUR leaves
        the order short and the admin offering a refund on an even swap."""
        _o, _n, _p, _r, line, _problems = self._exchange_setup()
        exc, _fake = self._run_raises(line, pricing_currency='EUR')
        self.assertIn('Odoo prices this order in CHF but Shopify bills it in EUR',
                      str(exc))

    def test_a_delivery_country_mismatch_refuses(self):
        """The contextual price is asked for BY MARKET, and the market follows
        the delivery country — so a disagreement priced the wrong market."""
        _o, _n, _p, _r, line, _problems = self._exchange_setup()
        self.partner.country_id = self.env.ref('base.ch')
        exc, _fake = self._run_raises(line, pricing_country='DE')
        self.assertIn('delivery country differs', str(exc))

    def test_an_address_with_no_country_refuses(self):
        _o, _n, _p, _r, line, _problems = self._exchange_setup()
        self.partner.country_id = False
        exc, fake = self._run_raises(line)
        self.assertIn('carries no country', str(exc))
        self.assertNotIn('luumosShopifyExchangePricing', self._ops(fake))

    def test_the_replay_guard_covers_the_exchange_too(self):
        _o, negative, _p, _r, line, _problems = self._exchange_setup()
        negative.write({'luumos_shopify_return_id': RETURN_B, 'luumos_shopify_return_line_id': RLI_B})
        result, fake = self._run(line)
        self.assertIn('already carries a Shopify return line', result['summary'])
        self.assertNotIn('luumosShopifyReturnCreateExchange', self._ops(fake))

    def test_enqueueing_an_exchange_needs_the_return_transfer(self):
        """There is no other link between the goods coming back and the goods
        going out."""
        order, _invoice = self._sold()
        negative = self._returned(order)
        line, problems = self.Line._luumos_shopify_enqueue_exchange(
            self.instance, negative, picking=None)
        self.assertFalse(line)
        self.assertTrue(any('return transfer' in p for p in problems), problems)

    def test_a_bridge_can_add_its_own_exchange_lines(self):
        """``_luumos_shopify_exchange_replacement_lines`` is an extension point: a
        returns-app bridge adds the lines it tagged its own way."""
        _o, _n, picking, _r, line, _problems = self._exchange_setup()
        Queue = type(self.Line)
        original = Queue._luumos_shopify_exchange_replacement_lines
        seen = []

        def extended(rec, order, pick):
            seen.append(pick)
            return original(rec, order, pick)
        self.patch(Queue, '_luumos_shopify_exchange_replacement_lines', extended)
        result, _fake = self._run(line)
        self.assertTrue(seen)
        self.assertIn('Created Shopify exchange return', result['summary'])

    # -- never adopt on an exchange -------------------------------------- #

    def test_an_exchange_never_adopts_a_return_somebody_else_made(self):
        """The create path adopts on this exact error. A return created by
        someone else carries no exchangeLineItems, so adopting it would mark
        the line done while Shopify holds no replacement at all — the shopper
        would get neither the goods nor the money."""
        _o, negative, _p, _r, line, _problems = self._exchange_setup()
        exc, fake = self._run_raises(
            line,
            create_errors=[{'message': 'Invalid quantity for return line item.'}],
            open_returns=[_created_return(RETURN_B, [(RLI_B, FLI_A, 1)])])
        self.assertNotIn('luumosShopifyOrderOpenReturns', self._ops(fake))
        self.assertIn('failed and Shopify created no return', str(exc))
        self.assertFalse(negative.luumos_shopify_return_id)

    # -- processing: no money, ever -------------------------------------- #

    def test_the_swap_is_processed_with_no_financial_transfer(self):
        """One wrong click here would have sent 135.00 CHF back to a card that
        was never overcharged."""
        _o, _n, _p, _r, line, _problems = self._exchange_setup()
        _result, fake = self._run(line)
        sent = [c for c in fake.calls
                if 'luumosShopifyReturnProcessExchange' in c[0]][0][1]['processInput']
        self.assertNotIn('financialTransfer', sent)
        self.assertEqual(sent['returnLineItems'], [{'id': RLI_A, 'quantity': 1}])

    def test_the_exchange_half_is_processed_too(self):
        """With only returnLineItems Shopify processes the returned goods and
        leaves the replacement unreleased — the order drops to 0.00 against the
        payment and the admin offers a refund of the lot."""
        _o, _n, _p, _r, line, _problems = self._exchange_setup()
        _result, fake = self._run(line)
        sent = [c for c in fake.calls
                if 'luumosShopifyReturnProcessExchange' in c[0]][0][1]['processInput']
        self.assertEqual(sent['exchangeLineItems'],
                         [{'id': ELI_A, 'quantity': 1}])

    def test_the_whole_swap_ends_closed(self):
        _o, negative, picking, _r, line, _problems = self._exchange_setup()
        result, fake = self._run(line)
        self.assertEqual(self._ops(fake)[-1], 'luumosShopifyReturnClose')
        self.assertIn('and closed it', result['summary'])
        self.assertEqual(negative.luumos_shopify_return_id, RETURN_A)
        self.assertEqual(picking.luumos_shopify_return_id, RETURN_A)

    def test_a_refund_that_moved_money_is_an_alarm_and_the_return_stays_open(self):
        _o, _n, _p, _r, line, _problems = self._exchange_setup()
        result, fake = self._run(line, exchange_refunds=[{
            'id': REFUND_B,
            'totalRefundedSet': {'shopMoney': {'amount': '130.00',
                                               'currencyCode': 'CHF'}},
            'transactions': {'nodes': [{'id': SALE_TXN, 'kind': 'REFUND',
                                        'status': 'SUCCESS',
                                        'amountSet': {'shopMoney': {
                                            'amount': '130.00'}}}]}}])
        self.assertIn('moved money on an EXCHANGE', result['summary'])
        self.assertNotIn('luumosShopifyReturnClose', self._ops(fake))
        self.assertFalse(self._finish_lines('exchange_finish'),
                         'a money alarm must never be retried automatically')

    def test_a_zero_refund_with_no_transactions_is_the_normal_shape(self):
        """Shopify ALWAYS mints a Refund record on an exchange. An
        "any refund is an alarm" check would abort before returnClose and stranded
        a half-finished return in the shopper's account."""
        _o, _n, _p, _r, line, _problems = self._exchange_setup()
        result, fake = self._run(line)
        self.assertIn('luumosShopifyReturnClose', self._ops(fake))
        self.assertNotIn('moved money', result['summary'])

    # -- the stamp that keeps the replacement from doubling -------------- #

    def test_the_replacement_gets_its_order_line_id_from_the_process_response(self):
        """The order import dedups on luumos_shopify_line_id. An import that wins the
        race leaves a duplicate sale line, a second stock move, a duplicate
        invoice and a doubled order total. The create response cannot
        carry the id — Shopify mints the order line only on release."""
        _o, _n, _p, replacement, line, _problems = self._exchange_setup()
        _result, fake = self._run(line)
        self.assertEqual(replacement.luumos_shopify_line_id, NEW_LI + '1')
        self.assertFalse(
            [node for node in fake._exchange_nodes(released=False)
             if node['lineItems']],
            'the create response structurally carries no order line id, so the '
            'stamp above can only have come from the process response')

    def test_a_missing_order_line_id_is_reported_but_never_fails_the_swap(self):
        """The return and the replacement already exist and returnCreate cannot
        be replayed, so the only useful thing left is to say so loudly."""
        _o, _n, _p, replacement, line, _problems = self._exchange_setup()
        result, fake = self._run(line, new_line_ids=[])
        self.assertFalse(replacement.luumos_shopify_line_id)
        self.assertIn('no new order line id came back', result['summary'])
        self.assertIn('luumosShopifyReturnClose', self._ops(fake))

    def test_a_per_line_reading_of_the_discount_leaves_the_return_open(self):
        """The admin labels appliedDiscount "per unit", the API documents only
        "fixed amount", and quantity-1 tests cannot tell them apart. So the
        arithmetic is checked against the line Shopify actually created."""
        order, _invoice = self._sold()
        negative = self._returned(order, qty=2)
        picking = self._return_picking(order, negative)
        self._line({
            'order_id': order.id, 'product_id': self.smove.id,
            'product_uom_qty': 2, 'price_unit': 130.0,
            'luumos_shopify_exchange_return_picking_id': picking.id})
        self._line({
            'order_id': order.id, 'product_id': self.discount.id,
            'product_uom_qty': 1, 'price_unit': -20.0,
            'luumos_shopify_exchange_return_picking_id': picking.id})
        line, _p = self.Line._luumos_shopify_enqueue_exchange(
            self.instance, negative, picking=picking)
        result, fake = self._run(line, discount_is_per_line=True)
        self.assertIn('Exchange discount arithmetic is off', result['summary'])
        self.assertIn('PER-LINE reading', result['summary'])
        self.assertNotIn('luumosShopifyReturnClose', self._ops(fake))

    # -- the retry lane -------------------------------------------------- #

    def test_a_process_failure_queues_the_finish_lane_and_never_raises(self):
        """A retry that re-ran returnCreate would mint a second return and ship
        a second free replacement, so such a line could only be marked
        failed_permanent to wait for a human."""
        _o, negative, _p, replacement, line, _problems = self._exchange_setup()
        result, fake = self._run(
            line, process_exchange_errors=[{'message': 'Return is not processable.'}])
        self.assertIn('returnProcess rejected the exchange', result['summary'])
        self.assertNotIn('luumosShopifyReturnClose', self._ops(fake))
        self.assertFalse(replacement.luumos_shopify_line_id,
                         'the create response carries no order line id')
        # The ids survive: they are the only record the return exists.
        self.assertEqual(negative.luumos_shopify_return_id, RETURN_A)
        retry = self._finish_lines('exchange_finish')
        self.assertTrue(retry, 'the process/close step must be re-queued')
        self.assertEqual(retry.external_id, RETURN_A)

    def test_the_retry_lane_processes_and_closes_without_creating_anything(self):
        _o, _n, _p, _r, line, _problems = self._exchange_setup()
        self._run(line, process_exchange_errors=[{'message': 'nope'}])
        retry = self._finish_lines('exchange_finish')
        result, fake = self._run(retry, exchange_seed=[(VARIANT_SMOVE, 1, 0.0)])
        ops = self._ops(fake)
        self.assertNotIn('luumosShopifyReturnCreateExchange', ops)
        self.assertEqual(ops, ['luumosShopifyReturnExchangeState',
                               'luumosShopifyReturnProcessExchange', 'luumosShopifyReturnClose'])
        sent = [c for c in fake.calls
                if 'luumosShopifyReturnProcessExchange' in c[0]][0][1]['processInput']
        self.assertEqual(sent['exchangeLineItems'], [{'id': ELI_A, 'quantity': 1}])
        self.assertNotIn('financialTransfer', sent)
        self.assertIn('Closed Shopify exchange return', result['summary'])

    def test_the_retry_lane_never_re_processes_what_is_already_released(self):
        """``unprocessedQuantity``, not ``quantity`` — which is what makes this
        lane replayable. A timeout in the middle of returnProcess leaves the
        return half done, and asking Shopify to release the replacement a
        second time would ship a second free pair of shoes."""
        _o, _n, _p, _r, line, _problems = self._exchange_setup()
        self._run(line, process_exchange_errors=[{'message': 'nope'}])
        retry = self._finish_lines('exchange_finish')
        _result, fake = self._run(retry, exchange_seed=[(VARIANT_SMOVE, 1, 0.0)],
                                  state_released=True)
        sent = [c for c in fake.calls
                if 'luumosShopifyReturnProcessExchange' in c[0]][0][1]['processInput']
        self.assertNotIn('exchangeLineItems', sent)

    def test_the_retry_lane_is_a_no_op_on_a_return_already_closed(self):
        _o, _n, _p, _r, line, _problems = self._exchange_setup()
        self._run(line, process_exchange_errors=[{'message': 'nope'}])
        retry = self._finish_lines('exchange_finish')
        result, fake = self._run(retry, state_status='CLOSED')
        self.assertIn('is already CLOSED', result['summary'])
        self.assertEqual(self._ops(fake), ['luumosShopifyReturnExchangeState'])

    def test_the_retry_lane_raises_so_it_gets_another_attempt(self):
        """Nothing was written that a rollback would destroy — the process step
        is what writes, and it did not get that far."""
        _o, _n, _p, _r, line, _problems = self._exchange_setup()
        self._run(line, process_exchange_errors=[{'message': 'nope'}])
        retry = self._finish_lines('exchange_finish')
        exc, _fake = self._run_raises(
            retry, process_exchange_errors=[{'message': 'still nope'}])
        self.assertIn('could not be processed', str(exc))

    def test_a_close_failure_after_the_swap_queues_the_plain_finish_lane(self):
        """Closing moves no money, so the same lane the refund path uses can
        retry it forever."""
        _o, _n, _p, _r, line, _problems = self._exchange_setup()
        result, _fake = self._run(line, close_ok=False,
                                  close_errors=[{'message': 'not closable'}])
        self.assertIn('returnClose failed', result['summary'])
        self.assertTrue(self._finish_lines('finish'),
                        'a Finish line must be queued to close it later')
        self.assertFalse(self._finish_lines('exchange_finish'),
                         'the swap was processed — do not re-process it')


@tagged('post_install', '-at_install')
class TestLuumosShopifyReturnQueueMerged(_ReturnSyncCase):
    """One queue carries the whole return leg (18.0.2.71.0).

    `Shopify → Queues` used to list "Returns" and "Return Sync" side by side —
    two models for the two halves of one flow. These lock the merge in: the
    retired models must stay gone, both handlers must live on the survivor, and
    the chatter must not follow the outbound half onto the bulk import.
    """

    def _queue(self, trigger_source):
        return self.env['luumos.shopify.return.queue'].create({
            'luumos_shopify_instance_id': self.instance.id,
            'trigger_source': trigger_source,
        })

    def _line(self, direction, trigger_source):
        return self.Line.create({
            'luumos_shopify_queue_id': self._queue(trigger_source).id,
            'luumos_shopify_instance_id': self.instance.id,
            'entity_type': 'return',
            'direction': direction,
            'res_model': 'account.move',
            'res_id': 0,
            'external_id': RETURN_A,
        })

    def test_one_model_carries_both_directions(self):
        self.assertTrue(hasattr(self.Line, '_process_inbound'))
        self.assertTrue(hasattr(self.Line, '_process_outbound'))
        self.assertNotIn('luumos.shopify.return.sync.queue', self.env,
                         'the retired header model must be gone')
        self.assertNotIn('luumos.shopify.return.sync.queue.line', self.env,
                         'the retired line model must be gone')

    def test_one_entity_type_one_toggle_one_drain_cron(self):
        self.assertEqual(self.Line._luumos_shopify_entity_type, 'return')
        self.assertEqual(self.Line._luumos_shopify_header_model, 'luumos.shopify.return.queue')
        self.assertEqual(self.Line._luumos_shopify_sync_param,
                         'shopify_connector_by_luumos.sync_return')
        self.assertEqual(self.Line._luumos_shopify_drain_cron,
                         'shopify_connector_by_luumos.ir_cron_luumos_shopify_drain_return')
        self.assertIn('return', LUUMOS_SHOPIFY_READY_SYNCS)
        self.assertNotIn('return_sync', LUUMOS_SHOPIFY_READY_SYNCS)
        self.assertNotIn('luumos.shopify.return.sync.queue.line', LUUMOS_SHOPIFY_QUEUE_LINE_MODELS)
        self.assertIn('luumos.shopify.return.queue.line', LUUMOS_SHOPIFY_QUEUE_LINE_MODELS)

    def test_the_drain_cron_runs_the_merged_queue(self):
        cron = self.env.ref(self.Line._luumos_shopify_drain_cron)
        self.assertEqual(cron.model_id.model, 'luumos.shopify.return.queue.line')

    def test_an_outbound_outcome_reports_on_the_linked_record(self):
        # Not a manual batch: the mixin's own opt-in would not cover this one,
        # which is exactly what the retired model's blanket flag used to do.
        for source in ('hook', 'cron', 'webhook'):
            with self.subTest(trigger_source=source):
                self.assertTrue(
                    self._line('outbound', source)._luumos_shopify_chatter_wanted(),
                    'an outbound return outcome belongs on the linked record')

    def test_an_imported_return_stays_off_the_record_s_chatter(self):
        for source in ('webhook', 'cron', 'bulk'):
            with self.subTest(trigger_source=source):
                self.assertFalse(
                    self._line('inbound', source)._luumos_shopify_chatter_wanted(),
                    'a bulk import must not post a note per imported return')
