# -*- coding: utf-8 -*-
"""The tax verification gate, the market column, and the tax stamps.

Network-free: the recorded order fixture is driven through the order queue with
``_luumos_shopify_hydrate`` patched, exactly as ``test_order_risk`` does.

What is asserted:

* an order whose tax agrees with Shopify is marked ``match`` and invoiced as
  before — the gate must not change the happy path;
* a total that does not add up, and a per-rate split that does not add up, are
  each caught on their own;
* a flagged order still imports and confirms but is NOT invoiced, and the
  instance switch can turn that hold off while keeping the flag;
* a DISCOUNTED order is not falsely flagged — the product line sits at full list
  price with a separate negative discount line, so per-line the two sides are
  supposed to differ and only the per-rate sum may be compared;
* a failure inside the gate leaves the order unchecked and lets the workflow run;
* the Shopify Market of a tax mapping row can finally match, resolved from the
  ship-to country;
* an imported order stamps the sync dates on the tax it resolved to.
"""
import json
import os

from odoo.tests import TransactionCase, tagged

FIXTURE_DIR = os.path.join(os.path.dirname(__file__), 'fixtures')

ORDER_GID = 'gid://shopify/Order/5001234567890'
CUSTOMER_GID = 'gid://shopify/Customer/7001234567890'
VARIANT_GID_1 = 'gid://shopify/ProductVariant/45001234567890'
VARIANT_GID_2 = 'gid://shopify/ProductVariant/45001234567891'
GATEWAY_CODE = 'shopify_payments'


def _load_order():
    with open(os.path.join(FIXTURE_DIR, 'order_with_line_items.json'), encoding='utf-8') as fh:
        return json.load(fh)['data']['order']


def _money(amount):
    return {'shopMoney': {'amount': amount, 'currencyCode': 'CHF'}}


@tagged('post_install', '-at_install')
class TestLuumosShopifyOrderTaxGate(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.company = cls.env.company
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Tax Gate Test Shop',
            'company_id': cls.company.id,
            'luumos_shopify_shop_domain': 'tax-gate-test.myshopify.com',
            'luumos_shopify_currency_code': 'CHF',
        })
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

        cls.product1 = cls.env['product.product'].create({
            'name': 'Merino Wool Beanie - Charcoal',
            'default_code': 'TAXGATE-CHR',
            'type': 'consu',
            'invoice_policy': 'order',
            'list_price': 27.66,
            'taxes_id': [(6, 0, [])],
        })
        cls.product2 = cls.env['product.product'].create({
            'name': 'Merino Wool Beanie - Oatmeal',
            'default_code': 'TAXGATE-OAT',
            'type': 'consu',
            'invoice_policy': 'order',
            'list_price': 27.66,
            'taxes_id': [(6, 0, [])],
        })
        cls.Mapper._luumos_shopify_set(cls.instance, cls.product1, 'variant', VARIANT_GID_1)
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

    def _make_line(self, fixture, external_id=ORDER_GID):
        line = self.env['luumos.shopify.order.queue.line'].create({
            'luumos_shopify_queue_id': self.queue.id,
            'luumos_shopify_instance_id': self.instance.id,
            'entity_type': 'order',
            'direction': 'inbound',
            'external_id': external_id,
            'payload': json.dumps({'body': {}}),
        })
        data = json.loads(json.dumps(fixture))
        self.patch(type(line), '_luumos_shopify_hydrate', lambda self, _d=data: _d)
        return line

    def _imported_order(self, external_id=ORDER_GID):
        return self.env['sale.order'].search([
            ('luumos_shopify_instance_id', '=', self.instance.id),
            ('luumos_shopify_external_id', '=', external_id),
        ], limit=1)

    @staticmethod
    def _customer_invoices(order):
        return order.invoice_ids.filtered(lambda m: m.move_type == 'out_invoice')

    def _set_discount_product(self):
        product = self.env['product.product'].create({
            'name': 'Shopify Discount (tax gate test)',
            'default_code': 'TAXGATE-DISCOUNT',
            'type': 'service',
        })
        self.env['ir.config_parameter'].sudo().set_param(
            'shopify_connector_by_luumos.discount_product_id', str(product.id))
        return product

    # ------------------------------------------------------------------ #
    #  Happy path                                                         #
    # ------------------------------------------------------------------ #

    def test_an_order_whose_tax_agrees_is_marked_ok_and_still_invoiced(self):
        """The gate must be invisible when the tax is right."""
        self._make_gateway()
        self._make_line(_load_order())._process_inbound()

        order = self._imported_order()
        self.assertEqual(order.luumos_shopify_tax_status, 'match')
        self.assertFalse(order.luumos_shopify_tax_mismatch_note)
        invoices = self._customer_invoices(order)
        self.assertEqual(len(invoices), 1, 'a matching order must still be invoiced')
        self.assertEqual(invoices.state, 'posted')

    # ------------------------------------------------------------------ #
    #  The two questions the gate asks                                    #
    # ------------------------------------------------------------------ #

    def test_a_total_tax_that_does_not_add_up_is_caught(self):
        """Shopify's own order total disagrees with its line items."""
        self._make_gateway()
        body = _load_order()
        body['currentTotalTaxSet'] = _money('12.23')  # items still sum to 6.72
        self._make_line(body)._process_inbound()

        order = self._imported_order()
        self.assertEqual(order.luumos_shopify_tax_status, 'mismatch')
        self.assertIn('total tax', order.luumos_shopify_tax_mismatch_note)
        self.assertIn('12.23', order.luumos_shopify_tax_mismatch_note)

    def test_a_rate_whose_amount_does_not_add_up_is_caught(self):
        """Right rate, wrong money: Shopify charged more at 8.1% than Odoo did."""
        self._make_gateway()
        body = _load_order()
        body['lineItems']['nodes'][0]['taxLines'] = [
            {'title': 'VAT', 'rate': 0.081, 'priceSet': _money('9.99')}]
        body['currentTotalTaxSet'] = _money('12.23')
        self._make_line(body)._process_inbound()

        order = self._imported_order()
        self.assertEqual(order.luumos_shopify_tax_status, 'mismatch')
        self.assertIn('8.1%', order.luumos_shopify_tax_mismatch_note)

    def test_a_rate_odoo_never_used_is_named(self):
        """A rate present on Shopify and absent from Odoo is reported as such."""
        line = self.env['luumos.shopify.order.queue.line'].create({
            'luumos_shopify_queue_id': self.queue.id,
            'luumos_shopify_instance_id': self.instance.id,
            'entity_type': 'order',
            'direction': 'inbound',
            'external_id': 'gid://shopify/Order/5001234500000',
        })
        order = self.env['sale.order'].create({
            'partner_id': self.partner.id,
            'luumos_shopify_instance_id': self.instance.id,
            'order_line': [(0, 0, {
                'product_id': self.product1.id,
                'product_uom_qty': 1,
                'price_unit': 100.0,
                'tax_ids': [(6, 0, [])],
            })],
        })
        body = {
            'lineItems': {'nodes': [{
                'id': 'x',
                'taxLines': [{'title': 'VAT', 'rate': 0.081, 'priceSet': _money('8.10')}],
            }]},
            'currentTotalTaxSet': _money('8.10'),
        }
        note = line._luumos_shopify_verify_order_tax(order, body)
        self.assertIn('8.1%', note)
        self.assertIn('no line at that rate', note)

    # ------------------------------------------------------------------ #
    #  What a flag does                                                   #
    # ------------------------------------------------------------------ #

    def test_a_flagged_order_is_confirmed_but_not_invoiced(self):
        self._make_gateway()
        body = _load_order()
        body['currentTotalTaxSet'] = _money('12.23')
        self._make_line(body)._process_inbound()

        order = self._imported_order()
        self.assertEqual(order.state, 'sale', 'the goods still have to ship')
        self.assertFalse(self._customer_invoices(order),
                         'a tax mismatch must not raise an invoice')

    def test_a_later_update_does_not_invoice_a_held_order(self):
        """An orders/updated after the hold must not invoice behind it."""
        self._make_gateway()
        body = _load_order()
        body['currentTotalTaxSet'] = _money('12.23')
        self._make_line(body)._process_inbound()
        order = self._imported_order()
        self.assertEqual(order.luumos_shopify_tax_status, 'mismatch')

        self._make_line(body)._process_inbound()

        self.assertEqual(order.state, 'sale')
        self.assertFalse(self._customer_invoices(order),
                         'the update must keep the tax hold')

    def test_a_later_update_invoices_once_the_hold_is_off(self):
        """Turning the hold off lets the next update run the workflow as before."""
        self._make_gateway()
        body = _load_order()
        body['currentTotalTaxSet'] = _money('12.23')
        self._make_line(body)._process_inbound()
        order = self._imported_order()
        self.assertFalse(self._customer_invoices(order))

        self.instance.luumos_shopify_hold_on_tax_mismatch = False
        self._make_line(body)._process_inbound()

        self.assertEqual(len(self._customer_invoices(order)), 1)

    def test_an_update_on_a_locked_order_is_skipped(self):
        """A locked order takes no Shopify update and the line still succeeds."""
        self._make_gateway()
        body = _load_order()
        body['currentTotalTaxSet'] = _money('12.23')
        self._make_line(body)._process_inbound()
        order = self._imported_order()
        order.action_lock()
        self.assertTrue(order.locked)

        self.instance.luumos_shopify_hold_on_tax_mismatch = False
        body['tags'] = ['changed-after-lock']
        result = self._make_line(body)._process_inbound()

        self.assertIn('locked', result['summary'])
        self.assertEqual(result['res_id'], order.id)
        self.assertFalse(self._customer_invoices(order),
                         'a locked order must not run the workflow')

    def test_a_flagged_order_whose_confirm_fails_says_it_is_a_draft(self):
        """The hold must not claim "confirmed" when the confirm failed."""
        self._make_gateway()

        def _boom(self):
            raise ValueError('simulated confirm failure')

        self.patch(type(self.env['sale.order']), 'action_confirm', _boom)
        body = _load_order()
        body['currentTotalTaxSet'] = _money('12.23')
        self._make_line(body)._process_inbound()

        order = self._imported_order()
        self.assertEqual(order.state, 'draft')
        note = ' '.join(order.message_ids.filtered(
            lambda m: 'does not match' in (m.body or '')).mapped('body'))
        self.assertIn('still a draft', note)
        self.assertNotIn('has been confirmed', note)
        logs = self.env['luumos.shopify.log'].search([
            ('luumos_shopify_instance_id', '=', self.instance.id),
            ('summary', 'ilike', 'does not match what Shopify charged'),
        ])
        self.assertTrue(logs)
        self.assertTrue(all('still a draft' in s for s in logs.mapped('summary')))

    def test_the_hold_can_be_turned_off_without_losing_the_flag(self):
        self._make_gateway()
        self.instance.luumos_shopify_hold_on_tax_mismatch = False
        body = _load_order()
        body['currentTotalTaxSet'] = _money('12.23')
        self._make_line(body)._process_inbound()

        order = self._imported_order()
        self.assertEqual(order.luumos_shopify_tax_status, 'mismatch',
                         'the flag stays even when the hold is off')
        self.assertEqual(len(self._customer_invoices(order)), 1,
                         'with the hold off the workflow runs as before')

    # ------------------------------------------------------------------ #
    #  The false positive the gate must NOT produce                      #
    # ------------------------------------------------------------------ #

    def test_a_discounted_order_is_not_falsely_flagged(self):
        """The product line is at FULL list with a separate negative discount
        line, while Shopify reports tax on the DISCOUNTED subtotal. Per line the
        two disagree by design; per rate they must agree."""
        self._make_gateway()
        self._set_discount_product()
        body = _load_order()
        node = body['lineItems']['nodes'][0]
        node['discountAllocations'] = [{'allocatedAmountSet': _money('5.98')}]
        node['totalDiscountSet'] = _money('5.98')
        node['discountedUnitPriceSet'] = _money('26.91')
        node['taxLines'] = [
            {'title': 'VAT', 'rate': 0.081, 'priceSet': _money('4.03')}]
        for key in ('currentTotalPriceSet', 'totalPriceSet'):
            body[key] = _money('83.72')
        body['currentTotalTaxSet'] = _money('6.27')
        body['totalDiscountsSet'] = _money('5.98')

        self._make_line(body)._process_inbound()

        order = self._imported_order()
        self.assertTrue(order.order_line.filtered(lambda l: l.price_unit < 0),
                        'the discount really is a separate negative line')
        self.assertEqual(order.luumos_shopify_tax_status, 'match',
                         'a discounted order must not be flagged: %s'
                         % order.luumos_shopify_tax_mismatch_note)

    # ------------------------------------------------------------------ #
    #  The gate must never be the reason an import fails                  #
    # ------------------------------------------------------------------ #

    def test_a_failure_inside_the_gate_leaves_the_order_unchecked(self):
        self._make_gateway()
        line = self._make_line(_load_order())

        def _boom(self, order, body):
            raise ValueError('verification exploded')

        self.patch(type(line), '_luumos_shopify_verify_order_tax', _boom)
        line._process_inbound()

        order = self._imported_order()
        self.assertTrue(order, 'the order must still import')
        self.assertEqual(order.luumos_shopify_tax_status, 'not_checked')
        self.assertEqual(len(self._customer_invoices(order)), 1,
                         'a broken gate falls back to the previous behaviour')

    # ------------------------------------------------------------------ #
    #  Item-level tax lines beat the order-level summary                  #
    # ------------------------------------------------------------------ #

    def test_the_item_tax_lines_are_read_not_the_order_summary(self):
        """An order edit restates the items; the order-level block can be stale."""
        line = self.env['luumos.shopify.order.queue.line'].create({
            'luumos_shopify_queue_id': self.queue.id,
            'luumos_shopify_instance_id': self.instance.id,
            'entity_type': 'order',
            'direction': 'inbound',
            'external_id': 'gid://shopify/Order/5001234500001',
        })
        body = {
            'taxLines': [{'title': 'VAT', 'rate': 0.081, 'priceSet': _money('4.82')}],
            'lineItems': {'nodes': [
                {'taxLines': [{'title': 'VAT', 'rate': 0.081, 'priceSet': _money('4.48')}]},
                {'taxLines': [{'title': 'VAT', 'rate': 0.081, 'priceSet': _money('2.24')}]},
            ]},
        }
        self.assertEqual(line._luumos_shopify_shopify_tax_by_rate(body), {8.1: 6.72})

    def test_the_order_summary_is_the_fallback_when_items_carry_no_tax(self):
        line = self.env['luumos.shopify.order.queue.line'].create({
            'luumos_shopify_queue_id': self.queue.id,
            'luumos_shopify_instance_id': self.instance.id,
            'entity_type': 'order',
            'direction': 'inbound',
            'external_id': 'gid://shopify/Order/5001234500002',
        })
        body = {
            'tax_lines': [{'title': 'VAT', 'rate': 0.081, 'price': '4.82'}],
            'line_items': [{'id': 1}],
        }
        self.assertEqual(line._luumos_shopify_shopify_tax_by_rate(body), {8.1: 4.82})

    # ------------------------------------------------------------------ #
    #  Market resolution (the dead Market column)                         #
    # ------------------------------------------------------------------ #

    def _make_market(self, country):
        return self.env['luumos.shopify.market'].create({
            'luumos_shopify_instance_id': self.instance.id,
            'luumos_shopify_market_id': 'gid://shopify/Market/900001',
            'name': 'Switzerland',
            'region_country_ids': [(6, 0, [country.id])],
        })

    def test_the_market_is_resolved_from_the_ship_to_country(self):
        country = self.env.ref('base.ch')
        market = self._make_market(country)
        line = self.env['luumos.shopify.order.queue.line'].create({
            'luumos_shopify_queue_id': self.queue.id,
            'luumos_shopify_instance_id': self.instance.id,
            'entity_type': 'order',
            'direction': 'inbound',
            'external_id': 'gid://shopify/Order/5001234500003',
        })
        self.assertEqual(line._luumos_shopify_resolve_market(self.instance, country), market)
        self.assertFalse(
            line._luumos_shopify_resolve_market(self.instance, self.env.ref('base.de')),
            'a country outside every market region resolves to nothing')

    def test_a_mapping_row_with_a_market_can_finally_match(self):
        """The whole point: with market=None this row could never win."""
        country = self.env.ref('base.ch')
        market = self._make_market(country)
        fp_country = self.env['account.fiscal.position'].create({
            'name': 'Tax Gate CH country', 'company_id': self.company.id})
        fp_market = self.env['account.fiscal.position'].create({
            'name': 'Tax Gate CH market', 'company_id': self.company.id})
        Mapping = self.env['luumos.shopify.tax.mapping']
        Mapping.create({
            'luumos_shopify_instance_id': self.instance.id,
            'name': 'CH by country',
            'country_id': country.id,
            'fiscal_position_id': fp_country.id,
        })
        Mapping.create({
            'luumos_shopify_instance_id': self.instance.id,
            'name': 'CH by market',
            'luumos_shopify_market_id': market.id,
            'fiscal_position_id': fp_market.id,
        })

        self.assertEqual(
            Mapping._luumos_shopify_resolve(self.instance, market=None, country=country),
            fp_country, 'without a market the country row still wins')
        self.assertEqual(
            Mapping._luumos_shopify_resolve(self.instance, market=market, country=country),
            fp_market, 'the market row is more specific and must win')

    # ------------------------------------------------------------------ #
    #  Tax sync stamps                                                    #
    # ------------------------------------------------------------------ #

    def _resolved_tax(self):
        return self.env['account.tax'].search([
            ('type_tax_use', '=', 'sale'),
            ('amount', '=', 8.1),
            ('company_id', '=', self.company.id),
            ('luumos_shopify_last_sync_date', '!=', False),
        ], limit=1)

    def test_an_imported_order_stamps_the_tax_it_resolved_to(self):
        self._make_gateway()
        self._make_line(_load_order())._process_inbound()

        tax = self._resolved_tax()
        self.assertTrue(tax, 'the 8.1% tax the order landed on must be stamped')
        self.assertTrue(tax.luumos_shopify_initial_sync_date)
        self.assertEqual(tax.luumos_shopify_initial_sync_date, tax.luumos_shopify_last_sync_date,
                         'the first sync sets both stamps to the same moment')

    def test_a_second_order_moves_only_the_last_sync_stamp(self):
        self._make_gateway()
        self._make_line(_load_order())._process_inbound()
        tax = self._resolved_tax()
        first = tax.luumos_shopify_initial_sync_date
        tax.write({'luumos_shopify_last_sync_date': False})

        second = _load_order()
        second['id'] = 'gid://shopify/Order/5001234567899'
        second['name'] = '#1043'
        self._make_line(second, external_id=second['id'])._process_inbound()

        tax.invalidate_recordset()
        self.assertEqual(tax.luumos_shopify_initial_sync_date, first,
                         'the initial stamp is written once and never again')
        self.assertTrue(tax.luumos_shopify_last_sync_date, 'the last stamp moves')
