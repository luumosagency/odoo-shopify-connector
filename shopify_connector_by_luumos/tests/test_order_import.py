# -*- coding: utf-8 -*-
"""Unit tests for the order-CREATE inbound handler.

``_luumos_shopify_hydrate`` is monkeypatched to return the recorded fixture order dict, so
these run with NO network / no live client. They pre-seed a mapped product
variant + customer, then assert the CREATE business rules:

* a new Shopify order builds exactly one sale.order with the right line count,
* the partner resolves to the pre-mapped customer (no duplicate),
* the order's fiscal position comes from ``luumos.shopify.tax.mapping``,
* the Odoo total lands within €0.05 of Shopify's total (rounding reconciliation),
* an unresolved variant raises (retryable) rather than minting a placeholder,
* re-processing the same order is idempotent (no second sale.order).
"""
import json
import os

from odoo.tests import TransactionCase, tagged

FIXTURE_DIR = os.path.join(os.path.dirname(__file__), 'fixtures')

ORDER_GID = 'gid://shopify/Order/5001234567890'
CUSTOMER_GID = 'gid://shopify/Customer/7001234567890'
VARIANT_GID_1 = 'gid://shopify/ProductVariant/45001234567890'
VARIANT_GID_2 = 'gid://shopify/ProductVariant/45001234567891'


def _load_order():
    """Load the recorded order fixture, returning the inner `order` dict."""
    with open(os.path.join(FIXTURE_DIR, 'order_with_line_items.json'), encoding='utf-8') as fh:
        return json.load(fh)['data']['order']


@tagged('post_install', '-at_install')
class TestLuumosShopifyOrderImport(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.company = cls.env.company
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Order Import Test Shop',
            'company_id': cls.company.id,
            'luumos_shopify_shop_domain': 'order-import-test.myshopify.com',
            'luumos_shopify_currency_code': 'CHF',
        })
        # Queue lines require a header (luumos_shopify_queue_id is required=True).
        cls.queue = cls.env['luumos.shopify.order.queue'].create({
            'luumos_shopify_instance_id': cls.instance.id,
        })
        cls.Mapper = cls.env['luumos.shopify.external.id']
        cls.SaleOrder = cls.env['sale.order']

        # --- Pre-seed the customer (mapped) ---
        cls.partner = cls.env['res.partner'].create({
            'name': 'Lena Meier',
            'email': 'lena.meier@example.ch',
            'customer_rank': 1,
        })
        cls.Mapper._luumos_shopify_set(cls.instance, cls.partner, 'customer', CUSTOMER_GID)

        # --- Pre-seed a Swiss 8.1% exclude sale tax (net world per BACKLOG) ---
        cls.tax = cls.env['account.tax'].create({
            'name': 'CH VAT 8.1% (test)',
            'amount': 8.1,
            'amount_type': 'percent',
            'type_tax_use': 'sale',
            'price_include_override': 'tax_excluded',
            'company_id': cls.company.id,
        })

        # --- Pre-seed two mapped product variants (by SKU + external.id) ---
        cls.product1 = cls.env['product.product'].create({
            'name': 'Merino Wool Beanie - Charcoal',
            'default_code': 'BEANIE-CHR',
            'type': 'consu',
            'invoice_policy': 'order',
            'list_price': 27.66,
            'taxes_id': [(6, 0, cls.tax.ids)],
        })
        cls.product2 = cls.env['product.product'].create({
            'name': 'Merino Wool Beanie - Oatmeal',
            'default_code': 'BEANIE-OAT',
            'type': 'consu',
            'invoice_policy': 'order',
            'list_price': 27.66,
            'taxes_id': [(6, 0, cls.tax.ids)],
        })
        cls.Mapper._luumos_shopify_set(cls.instance, cls.product1, 'variant', VARIANT_GID_1)
        cls.Mapper._luumos_shopify_set(cls.instance, cls.product2, 'variant', VARIANT_GID_2)

        # --- Fiscal position + tax mapping (catch-all → this position) ---
        cls.fiscal_position = cls.env['account.fiscal.position'].create({
            'name': 'CH B2C (test)',
            'company_id': cls.company.id,
        })
        cls.env['luumos.shopify.tax.mapping'].create({
            'name': 'CH catch-all (test)',
            'luumos_shopify_instance_id': cls.instance.id,
            'fiscal_position_id': cls.fiscal_position.id,
        })

    def _make_line(self, external_id=ORDER_GID, fixture=None):
        """Create an inbound order line whose hydrate is patched to `fixture`."""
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

    # ------------------------------------------------------------------ #
    #  Happy path                                                         #
    # ------------------------------------------------------------------ #

    def test_order_create_builds_sale_order(self):
        """A new Shopify order creates one sale.order with 2 product lines."""
        line = self._make_line()

        result = line._process_inbound()

        self.assertIsInstance(result, dict)
        self.assertIn('actual_cost', result)

        order = self.Mapper._luumos_shopify_resolve(self.instance, 'order', ORDER_GID)
        self.assertTrue(order, 'order external.id mapping must be written')
        self.assertEqual(order._name, 'sale.order')

        # Exactly two real product lines (note/section lines excluded).
        product_lines = order.order_line.filtered(lambda l: l.product_id)
        self.assertEqual(len(product_lines), 2, 'one sale line per Shopify line item')
        self.assertEqual(
            set(product_lines.mapped('product_id')),
            {self.product1, self.product2},
            'lines bind to the pre-mapped variants',
        )

        # Header fields the UPDATE path also writes.
        self.assertEqual(order.luumos_shopify_order_number, '#1042')
        self.assertEqual(order.luumos_shopify_financial_status, 'PAID')
        self.assertEqual(order.luumos_shopify_fulfillment_status, 'UNFULFILLED')
        self.assertIn('web', order.luumos_shopify_tags)

    def test_order_partner_resolves_to_mapped_customer(self):
        """The order partner is the pre-mapped customer, not a fresh partner."""
        line = self._make_line()
        line._process_inbound()
        order = self.Mapper._luumos_shopify_resolve(self.instance, 'order', ORDER_GID)
        self.assertEqual(order.partner_id, self.partner)

    def test_order_gets_fiscal_position_from_tax_mapping(self):
        """The fiscal position comes from luumos.shopify.tax.mapping._luumos_shopify_resolve."""
        line = self._make_line()
        line._process_inbound()
        order = self.Mapper._luumos_shopify_resolve(self.instance, 'order', ORDER_GID)
        self.assertEqual(order.fiscal_position_id, self.fiscal_position)

    def test_order_total_within_tolerance(self):
        """Odoo total lands within €0.05 of Shopify's total (rounding recon)."""
        line = self._make_line()
        line._process_inbound()
        order = self.Mapper._luumos_shopify_resolve(self.instance, 'order', ORDER_GID)
        shopify_total = float(
            _load_order()['currentTotalPriceSet']['shopMoney']['amount'])
        self.assertLessEqual(
            abs(order.amount_total - shopify_total), 0.05,
            'order total must reconcile to Shopify within the €0.05 tolerance',
        )

    def test_payment_gateway_recorded(self):
        """The Shopify gateway code is stamped on the order for routing."""
        line = self._make_line()
        line._process_inbound()
        order = self.Mapper._luumos_shopify_resolve(self.instance, 'order', ORDER_GID)
        self.assertEqual(order.luumos_shopify_payment_gateway, 'shopify_payments')

    # ------------------------------------------------------------------ #
    #  Discounts → separate negative discount line               #
    # ------------------------------------------------------------------ #

    def _set_discount_product(self):
        """Create + configure the Shopify discount service product."""
        product = self.env['product.product'].create({
            'name': 'Shopify Discount (test)',
            'default_code': 'LUUMOS-SHOPIFY-DISCOUNT',
            'type': 'service',
        })
        self.env['ir.config_parameter'].sudo().set_param(
            'shopify_connector_by_luumos.discount_product_id', str(product.id))
        return product

    def _order_with_line_discount(self):
        """Fixture copy with a 5.98 (gross) discount allocated to line 1.

        Line 1 (Charcoal): 29.90 × 2 = 59.80 gross, less a 5.98 discount →
        discounted subtotal 53.82 gross, so the tax line reflects tax on the
        DISCOUNTED amount (53.82 × 0.081/1.081 = 4.03). The order total drops to
        83.72 (89.70 − 5.98). This is the realistic Shopify shape: the tax line
        is on the discounted subtotal while ``originalUnitPriceSet`` stays at the
        full pre-discount price.
        """
        order = _load_order()
        node = order['lineItems']['nodes'][0]
        node['discountAllocations'] = [
            {'allocatedAmountSet': {'shopMoney': {'amount': '5.98', 'currencyCode': 'CHF'}}}
        ]
        node['totalDiscountSet'] = {'shopMoney': {'amount': '5.98', 'currencyCode': 'CHF'}}
        node['discountedUnitPriceSet'] = {'shopMoney': {'amount': '26.91', 'currencyCode': 'CHF'}}
        node['taxLines'] = [
            {'title': 'VAT', 'rate': 0.081,
             'priceSet': {'shopMoney': {'amount': '4.03', 'currencyCode': 'CHF'}}}
        ]
        for key in ('currentTotalPriceSet', 'totalPriceSet'):
            order[key] = {'shopMoney': {'amount': '83.72', 'currencyCode': 'CHF'}}
        order['totalDiscountsSet'] = {'shopMoney': {'amount': '5.98', 'currencyCode': 'CHF'}}
        return order

    def test_line_discount_books_negative_discount_line(self):
        """A Shopify line discount imports as: product line at FULL list price +
        a SEPARATE negative line on the discount product."""
        discount_product = self._set_discount_product()
        line = self._make_line(fixture=self._order_with_line_discount())
        line._process_inbound()
        order = self.Mapper._luumos_shopify_resolve(self.instance, 'order', ORDER_GID)

        # The fixture order carries "taxesIncluded": true, so the line keeps
        # Shopify's GROSS price verbatim (29.90) against a price-included tax.
        # It previously asserted the stripped net
        # 27.66, which is what produced per-unit rounding drift.
        charcoal = order.order_line.filtered(lambda l: l.product_id == self.product1)
        self.assertEqual(len(charcoal), 1)
        self.assertAlmostEqual(charcoal.price_unit, 29.90, places=2,
                               msg='tax-inclusive line keeps Shopify gross price')
        self.assertEqual(charcoal.discount, 0.0,
                         'the product line must NOT carry a % discount anymore')

        # Exactly one negative line, on the discount product.
        disc = order.order_line.filtered(lambda l: l.product_id == discount_product)
        self.assertEqual(len(disc), 1, 'exactly one negative discount line')
        self.assertLess(disc.price_unit, 0.0, 'discount line is negative')
        # Gross too, for the same reason — Shopify discounted 5.98 gross.
        self.assertAlmostEqual(disc.price_unit, -5.98, places=2)
        self.assertAlmostEqual(disc.price_total, -5.98, places=2)

        # And the order lands exactly on what Shopify charged — no drift, so
        # nothing for the rounding reconciliation to absorb.
        self.assertEqual(order.amount_total, 83.72)

    def test_discount_line_carries_discounted_line_taxes(self):
        """The negative line replicates the discounted product line's taxes, so
        the tax offsets exactly (accounting-correct)."""
        self._set_discount_product()
        line = self._make_line(fixture=self._order_with_line_discount())
        line._process_inbound()
        order = self.Mapper._luumos_shopify_resolve(self.instance, 'order', ORDER_GID)
        charcoal = order.order_line.filtered(lambda l: l.product_id == self.product1)
        disc = order.order_line.filtered(
            lambda l: l.product_id.default_code == 'LUUMOS-SHOPIFY-DISCOUNT')
        self.assertTrue(disc.tax_ids, 'discount line must carry tax')
        self.assertEqual(disc.tax_ids, charcoal.tax_ids,
                         'discount line taxes must match the discounted line')

    def test_line_discount_total_within_tolerance(self):
        """With the discount as a negative line, the Odoo total still reconciles
        to Shopify within the €0.05 tolerance (here: exactly)."""
        self._set_discount_product()
        fixture = self._order_with_line_discount()
        line = self._make_line(fixture=fixture)
        line._process_inbound()
        order = self.Mapper._luumos_shopify_resolve(self.instance, 'order', ORDER_GID)
        shopify_total = float(fixture['currentTotalPriceSet']['shopMoney']['amount'])
        self.assertLessEqual(
            abs(order.amount_total - shopify_total), 0.05,
            'discounted order total must reconcile within the €0.05 tolerance')

    def test_line_discount_without_product_falls_back_to_percentage(self):
        """No discount product configured → the handler falls back to a native
        per-line % discount (total stays correct, never mis-booked); no separate
        discount line appears."""
        self.env['ir.config_parameter'].sudo().set_param(
            'shopify_connector_by_luumos.discount_product_id', '')
        # A ``shopifydiscountproduct`` product is the second fallback; a DB
        # that has one must not turn this into a discount-line test.
        self.env['product.product'].search(
            [('default_code', '=ilike', 'shopifydiscountproduct')]).write(
                {'default_code': 'shopifydiscountproduct-off'})
        fixture = self._order_with_line_discount()
        line = self._make_line(fixture=fixture)
        line._process_inbound()
        order = self.Mapper._luumos_shopify_resolve(self.instance, 'order', ORDER_GID)

        # The product line carries a % discount instead of a separate line.
        charcoal = order.order_line.filtered(lambda l: l.product_id == self.product1)
        self.assertGreater(charcoal.discount, 0.0,
                           'fallback folds the discount into the product line %')
        # No line bound to the discount service product exists.
        self.assertFalse(
            order.order_line.filtered(lambda l: l.product_id.default_code == 'LUUMOS-SHOPIFY-DISCOUNT'),
            'no separate discount line when unconfigured')
        # Total still reconciles.
        self.assertLessEqual(abs(order.amount_total - 83.72), 0.05)

    def test_line_discount_falls_back_to_ept_discount_product(self):
        """No configured product, but a ``shopifydiscountproduct`` exists →
        the discount is booked as a separate negative line on it, not a %."""
        self.env['ir.config_parameter'].sudo().set_param(
            'shopify_connector_by_luumos.discount_product_id', '')
        self.env['product.product'].search(
            [('default_code', '=ilike', 'shopifydiscountproduct')]).write(
                {'default_code': 'shopifydiscountproduct-off'})
        ept_discount = self.env['product.product'].create({
            'name': 'Shopify Discount Product (old)',
            'default_code': 'shopifydiscountproduct',
            'type': 'service',
        })
        line = self._make_line(fixture=self._order_with_line_discount())
        line._process_inbound()
        order = self.Mapper._luumos_shopify_resolve(self.instance, 'order', ORDER_GID)

        discount_lines = order.order_line.filtered(lambda l: l.product_id == ept_discount)
        self.assertEqual(len(discount_lines), 1)
        self.assertLess(discount_lines.price_unit, 0)
        self.assertFalse(any(order.order_line.mapped('discount')),
                         'no line % once a discount product is found')
        self.assertLessEqual(abs(order.amount_total - 83.72), 0.05)

    # ------------------------------------------------------------------ #
    #  Warehouse, sales team, contact language                   #
    # ------------------------------------------------------------------ #

    def _order_at_location(self, location_gid):
        order = _load_order()
        order['fulfillmentOrders'] = {'nodes': [{
            'id': 'gid://shopify/FulfillmentOrder/880001',
            'status': 'OPEN',
            'assignedLocation': {'location': {'id': location_gid, 'name': 'SVL'}},
            'lineItems': {'nodes': []},
        }]}
        return order

    def _second_warehouse(self):
        return self.env['stock.warehouse'].create({
            'name': '3PL (test)', 'code': 'GMT', 'company_id': self.company.id,
        })

    def test_single_location_order_ships_from_the_mapped_warehouse(self):
        """One fulfillment order at a mapped location → that warehouse.

        The multi-location router only acts on two or more FOs, so a plain
        order kept the company's first warehouse."""
        second = self._second_warehouse()
        self.env['luumos.shopify.location.mapping'].create({
            'luumos_shopify_instance_id': self.instance.id,
            'luumos_shopify_location_id': 'gid://shopify/Location/63011782750',
            'luumos_shopify_location_name': 'SVL',
            'warehouse_id': second.id,
        })
        line = self._make_line(fixture=self._order_at_location(
            'gid://shopify/Location/63011782750'))
        line._process_inbound()
        order = self.Mapper._luumos_shopify_resolve(self.instance, 'order', ORDER_GID)
        self.assertEqual(order.warehouse_id, second)

    def test_unmapped_location_falls_back_to_the_instance_warehouse(self):
        second = self._second_warehouse()
        self.instance.warehouse_id = second
        line = self._make_line(fixture=self._order_at_location(
            'gid://shopify/Location/1'))
        line._process_inbound()
        order = self.Mapper._luumos_shopify_resolve(self.instance, 'order', ORDER_GID)
        self.assertEqual(order.warehouse_id, second)

    def test_order_takes_the_instance_sales_team(self):
        team = self.env['crm.team'].create({'name': 'Shopify Europe (test)'})
        self.instance.team_id = team
        line = self._make_line()
        line._process_inbound()
        order = self.Mapper._luumos_shopify_resolve(self.instance, 'order', ORDER_GID)
        self.assertEqual(order.team_id, team)

    def test_new_guest_partner_gets_the_customer_locale(self):
        lang = self.env['res.lang']._activate_lang('de_CH')
        fixture = _load_order()
        fixture['customer'] = None
        fixture['email'] = 'new.guest@example.ch'
        fixture['customerLocale'] = 'de-CH'
        line = self._make_line(fixture=fixture)
        line._process_inbound()
        order = self.Mapper._luumos_shopify_resolve(self.instance, 'order', ORDER_GID)
        self.assertEqual(order.partner_id.lang, lang.code)

    def test_returning_customer_takes_the_order_locale(self):
        """A known customer's language follows the locale of their new order."""
        lang = self.env['res.lang']._activate_lang('fr_FR')
        self.partner.lang = 'en_US'
        fixture = _load_order()
        fixture['customerLocale'] = 'fr'
        line = self._make_line(fixture=fixture)
        line._process_inbound()
        order = self.Mapper._luumos_shopify_resolve(self.instance, 'order', ORDER_GID)
        self.assertEqual(order.partner_id, self.partner)
        self.assertEqual(self.partner.lang, lang.code)
        if 'lang' in order._fields:
            self.assertEqual(order.lang, lang.code)

    def test_unknown_locale_leaves_the_customer_language(self):
        self.partner.lang = 'en_US'
        fixture = _load_order()
        fixture['customerLocale'] = 'xx-YY'
        line = self._make_line(fixture=fixture)
        line._process_inbound()
        self.assertEqual(self.partner.lang, 'en_US')

    def test_staff_partner_language_is_never_rewritten(self):
        self.env['res.lang']._activate_lang('fr_FR')
        staff = self.env.user.partner_id
        staff.lang = 'en_US'
        self.env['luumos.shopify.order.queue.line']._luumos_shopify_apply_partner_lang(staff, 'fr_FR')
        self.assertEqual(staff.lang, 'en_US')

    def test_update_fills_an_empty_order_language(self):
        if 'lang' not in self.SaleOrder._fields:
            self.skipTest('sale.order has no Language field in this database')
        lang = self.env['res.lang']._activate_lang('fr_FR')
        fixture = _load_order()
        fixture['customerLocale'] = 'fr-FR'
        self._make_line(fixture=fixture)._process_inbound()
        order = self.Mapper._luumos_shopify_resolve(self.instance, 'order', ORDER_GID)
        order.lang = False
        self._make_line(fixture=fixture)._process_inbound()
        self.assertEqual(order.lang, lang.code)

    def test_locale_maps_to_an_active_language(self):
        self.env['res.lang']._activate_lang('de_CH')
        Queue = self.env['luumos.shopify.order.queue.line']
        self.assertEqual(Queue._luumos_shopify_locale_lang('de-CH'), 'de_CH')
        self.assertEqual(Queue._luumos_shopify_locale_lang('de'), 'de_CH',
                         'a bare family picks an active language of that family')
        self.assertFalse(Queue._luumos_shopify_locale_lang('xx-YY'))
        self.assertFalse(Queue._luumos_shopify_locale_lang(False))

    # ------------------------------------------------------------------ #
    #  Unresolved variant → retryable raise                               #
    # ------------------------------------------------------------------ #

    def test_unresolved_variant_raises_retryable(self):
        """An order line whose variant isn't imported/linked raises (no stub)."""
        fixture = _load_order()
        # Point line 1 at an unknown variant with an unknown SKU/barcode.
        node = fixture['lineItems']['nodes'][0]
        node['variant'] = {'id': 'gid://shopify/ProductVariant/99999999999999',
                           'sku': 'UNKNOWN-SKU', 'barcode': None}
        node['sku'] = 'UNKNOWN-SKU'

        line = self._make_line(fixture=fixture)
        with self.assertRaises(ValueError):
            line._process_inbound()
        # Nothing was mapped — a retry can still succeed once the product lands.
        self.assertFalse(self.Mapper._luumos_shopify_resolve(self.instance, 'order', ORDER_GID))

    # ------------------------------------------------------------------ #
    #  Idempotency                                                        #
    # ------------------------------------------------------------------ #

    def test_an_imported_order_line_links_to_its_order(self):
        """The finished line points at the order it created.

        The link is stamped by ``_luumos_shopify_process`` from what the handler returns,
        so the test drives the dispatcher the drain uses — not
        ``_process_inbound`` directly.
        """
        line = self._make_line()
        line._luumos_shopify_process()

        order = self.Mapper._luumos_shopify_resolve(self.instance, 'order', ORDER_GID)
        self.assertEqual(line.res_model, 'sale.order')
        self.assertEqual(line.res_id, order.id)

    def test_an_updated_order_line_links_to_its_order(self):
        """The UPDATE path links too — a line for an order Odoo already has."""
        self._make_line()._luumos_shopify_process()
        order = self.Mapper._luumos_shopify_resolve(self.instance, 'order', ORDER_GID)

        second = self._make_line()          # same GID → UPDATE path
        second._luumos_shopify_process()

        self.assertEqual(second.res_model, 'sale.order')
        self.assertEqual(second.res_id, order.id)

    def test_reprocessing_is_idempotent(self):
        """Re-running the same order line does not create a second sale.order."""
        line = self._make_line()
        line._process_inbound()
        first = self.Mapper._luumos_shopify_resolve(self.instance, 'order', ORDER_GID)

        line._process_inbound()  # replay → UPDATE path, no new order

        count = self.SaleOrder.search_count([
            ('luumos_shopify_instance_id', '=', self.instance.id),
            ('luumos_shopify_external_id', '=', ORDER_GID),
        ])
        self.assertEqual(count, 1, 'replay must not spawn a second sale.order')
        self.assertEqual(
            self.Mapper._luumos_shopify_resolve(self.instance, 'order', ORDER_GID), first)

    # ------------------------------------------------------------------ #
    #  Order-edit quantity sync — currentQuantity, not quantity  #
    # ------------------------------------------------------------------ #

    def _make_uninvoiced_order(self, qty=1, line_gid='gid://shopify/LineItem/111'):
        return self.SaleOrder.create({
            'partner_id': self.partner.id,
            'luumos_shopify_instance_id': self.instance.id,
            'luumos_shopify_external_id': ORDER_GID,
            'order_line': [(0, 0, {
                'product_id': self.product1.id,
                'product_uom_qty': qty,
                'price_unit': 27.66,
                'luumos_shopify_line_id': line_gid,
            })],
        })

    def test_qty_sync_reads_current_quantity(self):
        """A Shopify order EDIT moves currentQuantity while quantity stays at the
        original — the sync must reflect currentQuantity (the 1 → 2 bug)."""
        order = self._make_uninvoiced_order(qty=1)
        line = self._make_line()
        body = {'lineItems': {'nodes': [
            # quantity is the immutable original (1); currentQuantity is the edit (2).
            {'id': 'gid://shopify/LineItem/111', 'quantity': 1, 'currentQuantity': 2},
        ]}}
        line._luumos_shopify_sync_order_line_quantities(order, body)
        self.assertEqual(
            order.order_line.product_uom_qty, 2,
            'sync must reflect currentQuantity, not the immutable quantity')

    def test_qty_sync_falls_back_to_quantity(self):
        """When currentQuantity is absent (un-edited / older payload) the sync
        still works off quantity — no regression."""
        order = self._make_uninvoiced_order(qty=1)
        line = self._make_line()
        body = {'lineItems': {'nodes': [
            {'id': 'gid://shopify/LineItem/111', 'quantity': 3},
        ]}}
        line._luumos_shopify_sync_order_line_quantities(order, body)
        self.assertEqual(order.order_line.product_uom_qty, 3)

    def test_qty_sync_keeps_the_price_the_customer_was_charged(self):
        """Zeroing a line must not re-price it off the pricelist.

        ``price_unit`` is a stored compute (readonly=False) depending on
        ``product_uom_qty``, so writing the quantity re-prices the line to the
        product's Odoo list price and destroys what the customer was actually
        charged — a CHF 75.00 line came back as CHF 1.00, the Odoo default list
        price of a Shopify-imported product.
        """
        order = self._make_uninvoiced_order(qty=1)
        # Charged 75.00 while the product's own list price is 27.66 — exactly
        # the gap the recompute used to close. `technical_price_unit` is set to
        # match, which is how imported lines actually look (Odoo reads a DIFFERENT
        # technical price as "the user typed this price, leave it alone" and would
        # otherwise mask the bug — every live line has the two equal).
        order.order_line.write({'price_unit': 75.0, 'technical_price_unit': 75.0})
        self.assertNotEqual(order.order_line.price_unit, self.product1.list_price)
        line = self._make_line()
        body = {'lineItems': {'nodes': [
            {'id': 'gid://shopify/LineItem/111', 'quantity': 1, 'currentQuantity': 0},
        ]}}

        line._luumos_shopify_sync_order_line_quantities(order, body)

        self.assertEqual(order.order_line.product_uom_qty, 0)
        self.assertEqual(order.order_line.price_unit, 75.0,
                         'the removed line still records what was charged')

    def test_a_shopify_line_never_offers_its_product_for_editing(self):
        """Swapping the product would desync Odoo from Shopify.

        Odoo frees the product again the moment a line stops being invoiced —
        which is precisely what removing an item does. Beyond the desync, that
        also flipped the cell from a read-only link to an editable field, so a
        removed line looked different from the untouched line next to it.
        """
        order = self._make_uninvoiced_order(qty=1)
        shopify_line = order.order_line
        manual_line = self.env['sale.order.line'].create({
            'order_id': order.id,
            'product_id': self.product2.id,
            'product_uom_qty': 1,
            'price_unit': 27.66,
        })

        self.assertFalse(shopify_line.product_updatable)
        self.assertTrue(manual_line.product_updatable,
                        'a line Shopify does not own stays editable')

    def _make_invoiced_order(self, qty=1, line_gid='gid://shopify/LineItem/111'):
        order = self._make_uninvoiced_order(qty=qty, line_gid=line_gid)
        order.action_confirm()
        order._create_invoices().action_post()
        return order

    def test_qty_sync_way_b_increase_invoices_delta(self):
        """Way b: an increase on an ALREADY-invoiced order is applied,
        and the delta is left to invoice (the workflow books a second invoice for
        it)."""
        order = self._make_invoiced_order(qty=1)
        self.assertEqual(order.order_line.qty_invoiced, 1)
        line = self._make_line()
        body = {'lineItems': {'nodes': [
            {'id': 'gid://shopify/LineItem/111', 'quantity': 1, 'currentQuantity': 3},
        ]}}
        line._luumos_shopify_sync_order_line_quantities(order, body)
        self.assertEqual(
            order.order_line.product_uom_qty, 3,
            'Way b applies the increase even on an invoiced order')
        self.assertEqual(
            order.invoice_status, 'to invoice',
            'the 2-unit delta is left to invoice for the workflow to book')

    def test_qty_sync_way_b_decrease_deferred_on_invoiced(self):
        """Way b: a decrease on an INVOICED line is left to the refund /
        credit-note path — reducing it here too would double-count."""
        order = self._make_invoiced_order(qty=2)
        line = self._make_line()
        body = {'lineItems': {'nodes': [
            {'id': 'gid://shopify/LineItem/111', 'quantity': 2, 'currentQuantity': 1},
        ]}}
        line._luumos_shopify_sync_order_line_quantities(order, body)
        self.assertEqual(
            order.order_line.product_uom_qty, 2,
            'an invoiced-line reduction is deferred to the refund path')

    def test_qty_sync_removes_line_to_zero(self):
        """A line removed in Shopify returns with currentQuantity 0 on an
        un-invoiced order → the SO line is reduced to 0 (the un-invoiced
        half)."""
        order = self._make_uninvoiced_order(qty=1)
        line = self._make_line()
        body = {'lineItems': {'nodes': [
            {'id': 'gid://shopify/LineItem/111', 'quantity': 1, 'currentQuantity': 0},
        ]}}
        line._luumos_shopify_sync_order_line_quantities(order, body)
        self.assertEqual(
            order.order_line.product_uom_qty, 0,
            'a removed line (currentQuantity 0) must be reduced to 0')

    def test_qty_sync_leaves_lines_absent_from_body(self):
        """A SO line whose GID isn't in the current body is left untouched
        (defensive against a partial payload — never blindly zeroed)."""
        order = self._make_uninvoiced_order(qty=2)
        line = self._make_line()
        body = {'lineItems': {'nodes': [
            {'id': 'gid://shopify/LineItem/999', 'currentQuantity': 5},
        ]}}
        line._luumos_shopify_sync_order_line_quantities(order, body)
        self.assertEqual(
            order.order_line.product_uom_qty, 2,
            'a line Shopify did not send must not be touched')

    # ------------------------------------------------------------------ #
    #  Re-import after delete — stale external-id mapping         #
    # ------------------------------------------------------------------ #

    def test_resolve_drops_stale_mapping_for_deleted_record(self):
        """A mapping whose Odoo record was deleted resolves to False (and the
        dangling mapping is cleaned up) instead of returning a ghost recordset
        that raises "Record does not exist" on first field access."""
        victim = self.env['res.partner'].create({'name': 'To Delete 16619'})
        DEL_GID = 'gid://shopify/Order/DEL16619'
        self.Mapper._luumos_shopify_set(self.instance, victim, 'order', DEL_GID)
        victim.unlink()

        self.assertFalse(
            self.Mapper._luumos_shopify_resolve(self.instance, 'order', DEL_GID),
            'a deleted record must resolve to False, not a ghost recordset')
        self.assertFalse(
            self.Mapper.search([
                ('luumos_shopify_instance_id', '=', self.instance.id),
                ('external_id', '=', DEL_GID),
            ]),
            'the dangling mapping must be dropped so a re-import re-maps cleanly')

    # ------------------------------------------------------------------ #
    #  Product added to an existing order (order edit)                    #
    # ------------------------------------------------------------------ #

    def test_add_new_order_lines_appends_added_product(self):
        """A product ADDED to an existing Shopify order (order edit) is appended
        as a new SO line. Fixture has two line items; start with only
        the first on the order, then the second must be added."""
        order = self.SaleOrder.create({
            'partner_id': self.partner.id,
            'luumos_shopify_instance_id': self.instance.id,
            'luumos_shopify_external_id': ORDER_GID,
            'order_line': [(0, 0, {
                'product_id': self.product1.id,
                'product_uom_qty': 2,
                'price_unit': 27.66,
                'luumos_shopify_line_id': 'gid://shopify/LineItem/13001234567890',
            })],
        })
        line = self._make_line()  # hydrate patched to the full 2-line fixture
        line._luumos_shopify_add_new_order_lines(self.instance, order, line._luumos_shopify_hydrate())

        added = order.order_line.filtered(
            lambda l: l.luumos_shopify_line_id == 'gid://shopify/LineItem/13001234567891')
        self.assertTrue(added, 'the added product must appear as a new SO line')
        self.assertEqual(added.product_id, self.product2)

    # ------------------------------------------------------------------ #
    #  Already-fulfilled import → validate the delivery to done   #
    # ------------------------------------------------------------------ #

    LINE_GID_1 = 'gid://shopify/LineItem/13001234567890'  # BEANIE-CHR, qty 2
    LINE_GID_2 = 'gid://shopify/LineItem/13001234567891'  # BEANIE-OAT, qty 1
    FULFILLMENT_GID = 'gid://shopify/Fulfillment/6001234567890'

    def _fulfilled_fixture(self, status, fulfilled):
        """Base fixture with a ``displayFulfillmentStatus`` + a fulfillments block.

        ``fulfilled`` maps an order LineItem GID → fulfilled quantity; only lines
        with a positive quantity are included in the (single) SUCCESS fulfillment,
        mirroring how Shopify reports a partial ship.
        """
        fixture = _load_order()
        fixture['displayFulfillmentStatus'] = status
        nodes = [
            {'id': 'gid://shopify/FulfillmentLineItem/%d' % i,
             'quantity': qty, 'lineItem': {'id': gid}}
            for i, (gid, qty) in enumerate(fulfilled.items(), start=1) if qty
        ]
        fixture['fulfillments'] = [{
            'id': self.FULFILLMENT_GID,
            'status': 'SUCCESS',
            'fulfillmentLineItems': {'nodes': nodes},
        }] if nodes else []
        return fixture

    @staticmethod
    def _outgoing(order):
        return order.picking_ids.filtered(lambda p: p.picking_type_code == 'outgoing')

    def test_fulfilled_order_validates_delivery_to_done(self):
        """An order imported FULFILLED drives its delivery to done for the fulfilled
        quantities (goods already shipped on Shopify) — stock actually moves."""
        fixture = self._fulfilled_fixture(
            'FULFILLED', {self.LINE_GID_1: 2, self.LINE_GID_2: 1})
        line = self._make_line(fixture=fixture)
        line._process_inbound()

        order = self.Mapper._luumos_shopify_resolve(self.instance, 'order', ORDER_GID)
        picking = self._outgoing(order)
        self.assertTrue(picking, 'confirming the imported order must create a delivery')
        self.assertEqual(
            picking.state, 'done',
            'a fully-fulfilled Shopify order must land its delivery at done')
        self.assertFalse(
            picking.backorder_ids, 'a fully-fulfilled order leaves no backorder')
        # Quantities moved match the Shopify fulfilled quantities per line.
        moved = {m.sale_line_id.luumos_shopify_line_id: m.quantity for m in picking.move_ids}
        self.assertEqual(moved.get(self.LINE_GID_1), 2)
        self.assertEqual(moved.get(self.LINE_GID_2), 1)
        # The mirrored fulfillment GID is stamped (returns/tracking resolution)…
        self.assertEqual(picking.luumos_shopify_fulfillment_id, self.FULFILLMENT_GID)
        # …and mapped so a later fulfillments/create webhook hits the echo guard.
        self.assertEqual(
            self.Mapper._luumos_shopify_resolve(self.instance, 'fulfillment', self.FULFILLMENT_GID),
            picking)

    def test_unfulfilled_order_leaves_delivery_open(self):
        """Regression guard: an UNFULFILLED order must NOT validate the delivery —
        the goods have not shipped, so the picking stays open."""
        line = self._make_line()  # default fixture is UNFULFILLED, no fulfillments
        line._process_inbound()

        order = self.Mapper._luumos_shopify_resolve(self.instance, 'order', ORDER_GID)
        picking = self._outgoing(order)
        self.assertTrue(picking, 'confirming the imported order must create a delivery')
        self.assertNotEqual(
            picking.state, 'done',
            'an unfulfilled order must leave its delivery un-validated')
        self.assertFalse(picking.luumos_shopify_fulfillment_id)

    def test_partially_fulfilled_order_validates_and_backorders(self):
        """A PARTIALLY_FULFILLED order validates only the fulfilled quantity and
        leaves a backorder for the unfulfilled remainder."""
        # Line 1: 1 of 2 fulfilled; line 2: 0 of 1 fulfilled.
        fixture = self._fulfilled_fixture(
            'PARTIALLY_FULFILLED', {self.LINE_GID_1: 1})
        line = self._make_line(fixture=fixture)
        line._process_inbound()

        order = self.Mapper._luumos_shopify_resolve(self.instance, 'order', ORDER_GID)
        picking = self._outgoing(order).filtered(lambda p: p.state == 'done')
        self.assertTrue(picking, 'the fulfilled part must be validated to done')
        moved = {m.sale_line_id.luumos_shopify_line_id: m.quantity for m in picking.move_ids}
        self.assertEqual(moved.get(self.LINE_GID_1), 1, 'only the fulfilled unit ships')
        # A backorder holds the unfulfilled remainder (1 of line 1 + all of line 2).
        self.assertTrue(
            picking.backorder_ids,
            'the unfulfilled remainder must go to a backorder, not be lost')
        backorder = picking.backorder_ids
        self.assertNotEqual(backorder.state, 'done', 'the backorder stays open')

    def test_fulfilled_mirror_is_idempotent_on_reimport(self):
        """Re-importing the same already-fulfilled order must not error or
        re-validate — the delivery is already done."""
        fixture = self._fulfilled_fixture(
            'FULFILLED', {self.LINE_GID_1: 2, self.LINE_GID_2: 1})
        line = self._make_line(fixture=fixture)
        line._process_inbound()
        order = self.Mapper._luumos_shopify_resolve(self.instance, 'order', ORDER_GID)
        picking = self._outgoing(order)
        self.assertEqual(picking.state, 'done')

        # Replay routes through the UPDATE path; the mirror is a clean no-op.
        line._process_inbound()
        self.assertEqual(
            self._outgoing(order).filtered(lambda p: p.state == 'done'), picking,
            'replay must not spawn or re-validate a second delivery')

    def test_fulfilled_qty_by_line_sums_and_skips_cancelled(self):
        """Unit: fulfilled quantities are summed per order-line GID across
        fulfillments, and a cancelled fulfillment is ignored."""
        line = self._make_line()
        body = {'fulfillments': [
            {'id': 'gid://shopify/Fulfillment/1', 'status': 'SUCCESS',
             'fulfillmentLineItems': {'nodes': [
                 {'quantity': 1, 'lineItem': {'id': self.LINE_GID_1}}]}},
            {'id': 'gid://shopify/Fulfillment/2', 'status': 'SUCCESS',
             'fulfillmentLineItems': {'nodes': [
                 {'quantity': 1, 'lineItem': {'id': self.LINE_GID_1}}]}},
            {'id': 'gid://shopify/Fulfillment/3', 'status': 'CANCELLED',
             'fulfillmentLineItems': {'nodes': [
                 {'quantity': 5, 'lineItem': {'id': self.LINE_GID_2}}]}},
        ]}
        result = line._luumos_shopify_fulfilled_qty_by_line(body)
        self.assertEqual(result.get(self.LINE_GID_1), 2, 'quantities sum across fulfillments')
        self.assertNotIn(
            self.LINE_GID_2, result, 'a cancelled fulfillment contributes nothing')

    # ------------------------------------------------------------------ #
    #  A removed line takes its discount line with it           #
    # ------------------------------------------------------------------ #

    def _with_discount_line(self, order, price=-20.0):
        discount_product = self.env['product.product'].create({
            'name': 'Shopify Discount', 'default_code': 'shopifydiscountproduct',
            'type': 'service', 'invoice_policy': 'order', 'list_price': 0.0,
        })
        return self.env['sale.order.line'].create({
            'order_id': order.id,
            'name': 'Discount for %s' % self.product1.name,
            'product_id': discount_product.id,
            'product_uom_qty': 1,
            'price_unit': price,
            'technical_price_unit': price,
        })

    def test_qty_sync_zeroes_the_discount_of_a_removed_line(self):
        """Shopify's cancel sets currentQuantity 0 on every line item. The
        product line went to 0 but its discount line (no LineItem id) stayed at
        1 x -20.00, so the cancelled order totalled -20.00."""
        order = self._make_uninvoiced_order(qty=1)
        discount = self._with_discount_line(order)
        line = self._make_line()
        body = {'lineItems': {'nodes': [
            {'id': 'gid://shopify/LineItem/111', 'quantity': 1, 'currentQuantity': 0},
        ]}}

        line._luumos_shopify_sync_order_line_quantities(order, body)

        product_line = order.order_line - discount
        self.assertEqual(product_line.product_uom_qty, 0)
        self.assertEqual(discount.product_uom_qty, 0,
                         'the discount follows its product line to 0')
        self.assertEqual(discount.price_unit, -20.0,
                         'the discount line still records what was granted')
        self.assertEqual(order.amount_total, 0.0)

    def test_qty_sync_partial_decrease_leaves_the_discount(self):
        """Only a line removed outright drops its discount; 2 -> 1 is left for
        the discount Shopify reports (no proration guess here)."""
        order = self._make_uninvoiced_order(qty=2)
        discount = self._with_discount_line(order)
        line = self._make_line()
        body = {'lineItems': {'nodes': [
            {'id': 'gid://shopify/LineItem/111', 'quantity': 2, 'currentQuantity': 1},
        ]}}

        line._luumos_shopify_sync_order_line_quantities(order, body)

        self.assertEqual((order.order_line - discount).product_uom_qty, 1)
        self.assertEqual(discount.product_uom_qty, 1)
