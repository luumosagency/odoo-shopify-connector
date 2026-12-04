# -*- coding: utf-8 -*-
"""Unit tests for the discount-rounding reconciliation.

A tax-inclusive discount is imported as a rounded *net*
(``round(gross / (1 + rate), 2)``); Odoo re-adds tax per line and the re-grossed
discount can miss Shopify's authoritative total by a cent or two — always on
discounted orders. ``_luumos_shopify_reconcile_rounding`` now absorbs that sub-tolerance
drift into the discount line(s) so the Odoo total matches Shopify to the cent,
rather than accepting it or bolting on a visible rounding line.

Fully offline: we build a sale.order with the reported line
shapes and drive the reconciler with a hand-built body — no network, no client.
"""
from odoo.exceptions import ValidationError
from odoo.tests import TransactionCase, tagged


def _money(amount):
    """Minimal MoneyBag the reconciler reads via ``_luumos_shopify_amount``."""
    return {'shopMoney': {'amount': str(amount), 'currencyCode': 'CHF'}}


@tagged('post_install', '-at_install')
class TestLuumosShopifyRoundingReconcile(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.company = cls.env.company
        # The absorb loop relies on per-line tax rounding (order total == sum of
        # line totals). It is Odoo's default, but pin it so the test is hermetic.
        cls.company.tax_calculation_rounding_method = 'round_per_line'

        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Rounding Recon Test Shop',
            'company_id': cls.company.id,
            'luumos_shopify_shop_domain': 'rounding-recon-test.myshopify.com',
            'luumos_shopify_currency_code': 'CHF',
        })
        header = cls.env['luumos.shopify.order.queue'].create({
            'luumos_shopify_instance_id': cls.instance.id,
        })
        # The import helpers under test live on the QUEUE LINE, not the header —
        # calling them on the header raised AttributeError and left this whole
        # class in the pre-existing failure baseline.
        cls.queue = cls.env['luumos.shopify.order.queue.line'].create({
            'luumos_shopify_queue_id': header.id,
            'luumos_shopify_instance_id': cls.instance.id,
            'direction': 'inbound',
        })
        cls.partner = cls.env['res.partner'].create({'name': 'Rounding Tester'})

        # Swiss 8.1% add-on (tax_excluded) — nets gross up by ×1.081.
        cls.tax = cls.env['account.tax'].create({
            'name': 'CH VAT 8.1% (recon test)',
            'amount': 8.1,
            'amount_type': 'percent',
            'type_tax_use': 'sale',
            'price_include_override': 'tax_excluded',
            'company_id': cls.company.id,
        })
        cls.product = cls.env['product.product'].create({
            'name': 'Test Product BBB',
            'type': 'consu',
            'invoice_policy': 'order',
            'taxes_id': [(6, 0, cls.tax.ids)],
        })
        # The discount product carries the SAME tax as the line it offsets.
        cls.discount_product = cls.env['product.product'].create({
            'name': 'Shopify Discount',
            'type': 'service',
            'invoice_policy': 'order',
            'taxes_id': [(6, 0, cls.tax.ids)],
        })

    def _order(self, lines):
        """Build a confirmed-shape sale.order from (product, net_price) pairs."""
        cmds = []
        for product, price in lines:
            cmds.append((0, 0, {
                'product_id': product.id,
                'name': product.name,
                'product_uom_qty': 1,
                'price_unit': price,
                'tax_ids': [(6, 0, self.tax.ids)],
            }))
        return self.env['sale.order'].create({
            'partner_id': self.partner.id,
            'order_line': cmds,
        })

    def test_shpf2177_two_cent_drift_absorbed(self):
        """2×(57.00 − 5.01) = 103.98 → reconciles to 104.00 exactly."""
        order = self._order([
            (self.product, 52.73),
            (self.discount_product, -4.63),
            (self.product, 52.73),
            (self.discount_product, -4.63),
        ])
        self.assertEqual(order.amount_total, 103.98)

        self.queue._luumos_shopify_reconcile_rounding(
            order, {'currentTotalPriceSet': _money('104.00')})

        self.assertEqual(order.amount_total, 104.00,
                         'drift must be absorbed so the total matches Shopify')
        # Absorbed into a discount line, not by adding a rounding line.
        self.assertEqual(len(order.order_line), 4, 'no extra rounding line added')
        discounts = order.order_line.filtered(lambda l: l.price_unit < 0)
        self.assertEqual(sorted(discounts.mapped('price_unit')), [-4.63, -4.62],
                         'exactly one discount line nudged by one cent')

    def test_shpf2173_one_cent_drift_absorbed(self):
        """119.99 → reconciles to 120.00 exactly, single-cent nudge."""
        order = self._order([
            (self.product, 55.50),
            (self.discount_product, -4.75),
            (self.product, 52.73),
            (self.discount_product, -4.51),
            (self.product, 12.03),   # shipping-shaped taxed line
        ])
        self.assertEqual(order.amount_total, 119.99)

        self.queue._luumos_shopify_reconcile_rounding(
            order, {'currentTotalPriceSet': _money('120.00')})

        self.assertEqual(order.amount_total, 120.00)
        self.assertEqual(len(order.order_line), 5, 'no extra rounding line added')

    def test_undiscounted_single_unit_drift_absorbed(self):
        """An undiscounted order is absorbed too: the drift is the same
        per-unit net-rounding artefact, and on a qty-1 line a cent of unit price
        is exactly a cent of total, so the product line is a usable sink."""
        order = self._order([(self.product, 52.73)])
        self.assertEqual(order.amount_total, 57.00)

        self.queue._luumos_shopify_reconcile_rounding(
            order, {'currentTotalPriceSet': _money('57.01')})

        self.assertEqual(order.amount_total, 57.01,
                         'no discount line is no longer a reason to accept drift')
        self.assertEqual(len(order.order_line), 1, 'absorbed, not a rounding line')
        self.assertEqual(order.order_line.price_unit, 52.74)

    def test_drift_above_tolerance_still_uses_rounding_line(self):
        """A genuine >€0.05 mismatch is not silently absorbed into a discount."""
        order = self._order([
            (self.product, 52.73),
            (self.discount_product, -4.63),
        ])
        self.assertEqual(order.amount_total, 51.99)

        # 2.00 gap is well past tolerance → the absorb path must NOT engage;
        # with no rounding product configured it records an auditable note line.
        self.queue._luumos_shopify_reconcile_rounding(
            order, {'currentTotalPriceSet': _money('53.99')})

        note_lines = order.order_line.filtered(
            lambda l: l.display_type == 'line_note')
        self.assertTrue(note_lines, 'over-tolerance drift is flagged, not absorbed')
        discounts = order.order_line.filtered(lambda l: l.price_unit < 0)
        self.assertEqual(discounts.mapped('price_unit'), [-4.63],
                         'discount line untouched for an over-tolerance mismatch')


@tagged('post_install', '-at_install')
class TestLuumosShopifyRoundingQuantity(TestLuumosShopifyRoundingReconcile):
    """Quantity is what breaks the cent-for-cent absorb.

    On a qty > 1 line, one cent of ``price_unit`` moves the order total by
    ``qty`` cents (re-grossed), so most drifts fall strictly *between* two
    reachable totals and the hill-climb — which only takes strictly-improving
    steps — correctly refuses to move. The drift then has to land on a rounding
    line instead of being silently accepted.
    """

    def _order_qty(self, product, price, qty):
        return self.env['sale.order'].create({
            'partner_id': self.partner.id,
            'order_line': [(0, 0, {
                'product_id': product.id,
                'name': product.name,
                'product_uom_qty': qty,
                'price_unit': price,
                'tax_ids': [(6, 0, self.tax.ids)],
            })],
        })

    def _set_rounding_product(self):
        rounding = self.env['product.product'].create({
            'name': 'Shopify Rounding (recon test)',
            'type': 'service',
            'invoice_policy': 'order',
            'taxes_id': [(6, 0, [])],
        })
        self.env['ir.config_parameter'].sudo().set_param(
            'shopify_connector_by_luumos.rounding_product_id', str(rounding.id))
        return rounding

    def test_shpf2219_five_units_lands_on_a_rounding_line(self):
        """5 × 145.00 gross. round(145.00/1.081, 2) = 134.14, so Odoo
        totals 725.03 against Shopify's 725.00 — and no unit price reaches it
        (134.13 undershoots to 724.97). The cent must be booked, not dropped."""
        order = self._order_qty(self.product, 134.14, 5)
        self.assertEqual(order.amount_total, 725.03)
        self._set_rounding_product()

        self.queue._luumos_shopify_reconcile_rounding(
            order, {'currentTotalPriceSet': _money('725.00')})

        self.assertEqual(order.amount_total, 725.00,
                         'the total must match what the customer actually paid')
        self.assertEqual(order.order_line[0].price_unit, 134.14,
                         'the product line keeps its list-derived net price')
        adjustment = order.order_line.filtered(lambda l: l.product_id.name.startswith('Shopify Rounding'))
        self.assertEqual(len(adjustment), 1)
        self.assertEqual(adjustment.price_unit, -0.03)
        self.assertFalse(adjustment.tax_ids, 'a rounding line carries no tax')

    def test_five_units_without_rounding_product_is_flagged(self):
        """Unconfigured rounding product: the drift becomes an auditable note
        rather than a silent mismatch — the total stays wrong, visibly."""
        order = self._order_qty(self.product, 134.14, 5)

        self.queue._luumos_shopify_reconcile_rounding(
            order, {'currentTotalPriceSet': _money('725.00')})

        notes = order.order_line.filtered(lambda l: l.display_type == 'line_note')
        self.assertTrue(notes, 'an unabsorbable drift is never dropped silently')
        self.assertIn('0.03', notes[0].name)

    def test_budget_scales_with_quantity(self):
        """A flat tolerance stops covering the artefact around ten units, so the
        budget is per-unit with a floor and a ceiling."""
        one = self._order_qty(self.product, 134.14, 1)
        fifty = self._order_qty(self.product, 134.14, 50)
        huge = self._order_qty(self.product, 134.14, 5000)

        self.assertEqual(self.queue._luumos_shopify_rounding_budget(one), 0.05,
                         'floor stays at the historical flat tolerance')
        self.assertEqual(self.queue._luumos_shopify_rounding_budget(fifty), 0.50)
        self.assertEqual(self.queue._luumos_shopify_rounding_budget(huge), 1.00,
                         'capped — beyond this it is a missing line, not rounding')

    def test_large_mismatch_on_a_big_order_still_flagged(self):
        """The scaled budget must not turn a real missing line into rounding."""
        order = self._order_qty(self.product, 134.14, 50)   # 7250.31

        self.queue._luumos_shopify_reconcile_rounding(
            order, {'currentTotalPriceSet': _money('7150.31')})

        notes = order.order_line.filtered(lambda l: l.display_type == 'line_note')
        self.assertTrue(notes, 'a 100.00 gap is a missing line, not a rounding cent')


@tagged('post_install', '-at_install')
class TestLuumosShopifyPriceIncludeGuard(TestLuumosShopifyRoundingReconcile):
    """A price-INCLUDED Odoo tax must not have the price stripped.

    The importer stores a NET ``price_unit`` and lets Odoo re-add an *excluded*
    tax. When the resolved tax is price-included Odoo already reads the stored
    price as gross, so stripping would remove the tax twice and under-state the
    line by the full rate.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.tax_incl = cls.env['account.tax'].create({
            'name': 'CH VAT 8.1% included (recon test)',
            'amount': 8.1,
            'amount_type': 'percent',
            'type_tax_use': 'sale',
            'price_include_override': 'tax_included',
            'company_id': cls.company.id,
        })

    @staticmethod
    def _node(gross=145.00, rate=0.081):
        """A GraphQL line node: Shopify quotes a GROSS unit price plus the rate."""
        return {
            'originalUnitPriceSet': _money('%.2f' % gross),
            'taxLines': [{'rate': rate, 'priceSet': _money(
                '%.2f' % (gross - gross / (1 + rate)))}],
        }

    def test_excluded_tax_still_strips_to_net(self):
        unit = self.queue._luumos_shopify_line_unit_net(self._node(), 5, self.tax.ids)
        self.assertEqual(unit, 134.14, 'excluded tax keeps the historical strip')

    def test_included_tax_keeps_the_gross_price(self):
        unit = self.queue._luumos_shopify_line_unit_net(
            self._node(), 5, self.tax_incl.ids)
        self.assertEqual(unit, 145.00,
                         'Odoo reads this price as gross — stripping would '
                         'under-state the line by the whole 8.1%')

    def test_included_tax_totals_match_shopify_exactly(self):
        """The structural payoff: with a price-included tax there is no drift to
        reconcile at all, at any quantity."""
        order = self.env['sale.order'].create({
            'partner_id': self.partner.id,
            'order_line': [(0, 0, {
                'product_id': self.product.id,
                'name': self.product.name,
                'product_uom_qty': 5,
                'price_unit': 145.00,
                'tax_ids': [(6, 0, self.tax_incl.ids)],
            })],
        })
        self.assertEqual(order.amount_total, 725.00)

    def test_no_resolved_tax_is_treated_as_excluded(self):
        """``None``/empty tax_ids means "leave Odoo's default" — historical
        behaviour, so the price is still stripped."""
        self.assertFalse(self.queue._luumos_shopify_taxes_price_included(None))
        self.assertFalse(self.queue._luumos_shopify_taxes_price_included([]))
        self.assertEqual(
            self.queue._luumos_shopify_line_unit_net(self._node(), 5, None), 134.14)

    def test_mixed_taxes_are_treated_as_included(self):
        """If ANY resolved tax is price-included the stored price is gross."""
        self.assertTrue(self.queue._luumos_shopify_taxes_price_included(
            (self.tax + self.tax_incl).ids))

    def test_discount_line_is_not_stripped_under_included_tax(self):
        """The discount strips against the same rate, so it needs the same
        guard — otherwise the discount under-offsets by 8.1%."""
        node = self._node()
        cmd = self.queue._luumos_shopify_build_line_discount_cmd(
            node, self.product, self.tax_incl.ids, 10.00, self.discount_product)
        self.assertEqual(cmd[2]['price_unit'], -10.00, 'gross discount stays gross')

        cmd_excl = self.queue._luumos_shopify_build_line_discount_cmd(
            node, self.product, self.tax.ids, 10.00, self.discount_product)
        self.assertEqual(cmd_excl[2]['price_unit'], -9.25,
                         'excluded tax keeps the historical net strip')


@tagged('post_install', '-at_install')
class TestLuumosShopifyDiscountPercentFallback(TestLuumosShopifyRoundingReconcile):
    """The native-% discount fallback must not mix gross with net.

    Used whenever ``shopify_connector_by_luumos.discount_product_id`` is unset. Shopify's
    allocation is GROSS while the stripped ``price_unit`` is NET, so dividing
    one by the other overstated every discount by the tax on it.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.tax_incl = cls.env['account.tax'].create({
            'name': 'CH VAT 8.1% included (discount test)',
            'amount': 8.1,
            'amount_type': 'percent',
            'type_tax_use': 'sale',
            'price_include_override': 'tax_included',
            'company_id': cls.company.id,
        })

    @staticmethod
    def _node(gross=75.00, discount=10.00, rate=0.081):
        """A 75.00 gross unit with a 10.00 gross discount."""
        return {
            'originalUnitPriceSet': _money('%.2f' % gross),
            'taxLines': [{'rate': rate, 'priceSet': _money(
                '%.2f' % (gross - gross / (1 + rate)))}],
            'discountAllocations': [
                {'allocatedAmountSet': _money('%.2f' % discount)}],
        }

    def test_shpf2186_percentage_no_longer_overstates_the_discount(self):
        node = self._node()
        unit_net = self.queue._luumos_shopify_line_unit_net(node, 1, self.tax.ids)
        self.assertEqual(unit_net, 69.38)

        pct = self.queue._luumos_shopify_line_discount_pct(node, unit_net, 1, self.tax.ids)

        self.assertNotAlmostEqual(pct, 14.41, places=2,
                                  msg='14.41% was the gross-over-net bug')
        self.assertAlmostEqual(pct, 13.3333, places=3)

    def test_shpf2186_line_total_matches_what_shopify_charged(self):
        """The real assertion: 75.00 less a 10.00 discount is 65.00."""
        node = self._node()
        unit_net = self.queue._luumos_shopify_line_unit_net(node, 1, self.tax.ids)
        pct = self.queue._luumos_shopify_line_discount_pct(node, unit_net, 1, self.tax.ids)
        order = self.env['sale.order'].create({
            'partner_id': self.partner.id,
            'order_line': [(0, 0, {
                'product_id': self.product.id,
                'name': self.product.name,
                'product_uom_qty': 1,
                'price_unit': unit_net,
                'discount': pct,
                'tax_ids': [(6, 0, self.tax.ids)],
            })],
        })
        self.assertEqual(order.amount_total, 65.00)

    def test_price_included_tax_keeps_the_gross_allocation(self):
        """With a price-included tax ``unit_net`` is gross too, so both sides of
        the ratio are gross already and stripping would UNDER-discount."""
        node = self._node()
        unit_gross = self.queue._luumos_shopify_line_unit_net(node, 1, self.tax_incl.ids)
        self.assertEqual(unit_gross, 75.00)

        pct = self.queue._luumos_shopify_line_discount_pct(
            node, unit_gross, 1, self.tax_incl.ids)

        self.assertAlmostEqual(pct, 13.3333, places=3)

    def test_tax_free_line_is_unchanged(self):
        """No rate, nothing to strip — the historical ratio stands."""
        node = {
            'originalUnitPriceSet': _money('50.00'),
            'discountAllocations': [{'allocatedAmountSet': _money('5.00')}],
        }
        pct = self.queue._luumos_shopify_line_discount_pct(node, 50.00, 1, None)
        self.assertAlmostEqual(pct, 10.0, places=4)

    def test_no_discount_is_zero(self):
        node = self._node(discount=0.0)
        self.assertEqual(
            self.queue._luumos_shopify_line_discount_pct(node, 69.38, 1, self.tax.ids), 0.0)


@tagged('post_install', '-at_install')
class TestLuumosShopifyTaxesIncluded(TestLuumosShopifyRoundingReconcile):
    """Honour Shopify's ``taxesIncluded`` so there is no drift to absorb.

    Example: 2 + 3 units at CHF 145.00 gross, MwSt 8.1% INCLUDED, Shopify
    total CHF 725.00. Resolving the company's price-EXCLUDED 8.1% tax strips
    145.00 to 134.14 and re-grosses five units to 725.03 — then reports the
    0.03 as rounding drift. Reading ``taxesIncluded`` and resolving a
    ``price_include`` tax stores the gross price verbatim instead.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.tax_incl = cls.env['account.tax'].create({
            'name': 'CH VAT 8.1% included (taxesIncluded test)',
            'amount': 8.1,
            'amount_type': 'percent',
            'type_tax_use': 'sale',
            'price_include_override': 'tax_included',
            'company_id': cls.company.id,
        })

    @staticmethod
    def _node(gross=145.00, rate=0.081):
        return {
            'originalUnitPriceSet': _money('%.2f' % gross),
            'taxLines': [{'title': 'MwSt', 'rate': rate, 'priceSet': _money(
                '%.2f' % (gross - gross / (1 + rate)))}],
        }

    def test_inclusive_order_resolves_the_price_included_tax(self):
        ids = self.queue._luumos_shopify_line_tax_ids(
            self._node(), self.env['product.product'],
            self.env['account.fiscal.position'], {'taxesIncluded': True})

        self.assertEqual(ids, self.tax_incl.ids,
                         'must reuse the existing included tax, not create one')

    def test_exclusive_order_still_resolves_an_excluded_tax(self):
        ids = self.queue._luumos_shopify_line_tax_ids(
            self._node(), self.env['product.product'],
            self.env['account.fiscal.position'], {'taxesIncluded': False})

        self.assertTrue(ids)
        self.assertFalse(self.env['account.tax'].browse(ids).price_include)

    def test_price_included_tax_keeps_the_gross_price_verbatim(self):
        """The whole point: no stripping, so no per-unit rounding error."""
        unit = self.queue._luumos_shopify_line_unit_net(self._node(), 5, self.tax_incl.ids)

        self.assertEqual(unit, 145.00)

    def test_shpf2220_total_is_exactly_what_shopify_charged(self):
        node = self._node()
        tax_ids = self.queue._luumos_shopify_line_tax_ids(
            node, self.env['product.product'],
            self.env['account.fiscal.position'], {'taxesIncluded': True})
        unit = self.queue._luumos_shopify_line_unit_net(node, 5, tax_ids)
        order = self.env['sale.order'].create({
            'partner_id': self.partner.id,
            'order_line': [
                (0, 0, {'product_id': self.product.id, 'product_uom_qty': qty,
                        'price_unit': unit, 'tax_ids': [(6, 0, tax_ids)]})
                for qty in (2, 3)
            ],
        })

        self.assertEqual(order.amount_total, 725.00)
        self.assertAlmostEqual(order.amount_tax, 54.32, places=2)

    def test_odoo_tax_mode_keeps_the_old_behaviour(self):
        """Opting out must still give Odoo's own fiscal-position answer."""
        self.instance.luumos_shopify_apply_tax_in_order = 'odoo_tax'

        ids = self.queue._luumos_shopify_line_tax_ids(
            self._node(), self.product,
            self.env['account.fiscal.position'], {'taxesIncluded': True})

        self.assertEqual(ids, self.product.taxes_id.ids)

    def test_missing_tax_is_created_rather_than_dropped(self):
        node = self._node(rate=0.077)   # old Swiss rate, nothing in the books

        ids = self.queue._luumos_shopify_line_tax_ids(
            node, self.env['product.product'],
            self.env['account.fiscal.position'], {'taxesIncluded': True})

        created = self.env['account.tax'].browse(ids)
        self.assertEqual(created.amount, 7.7)
        self.assertTrue(created.price_include)

    def test_webhook_rest_shape_is_understood_too(self):
        """Webhook bodies are snake_case — missing that re-broke every one."""
        node = {'originalUnitPriceSet': _money('145.00'),
                'tax_lines': [{'title': 'MwSt', 'rate': 0.081}]}

        ids = self.queue._luumos_shopify_line_tax_ids(
            node, self.env['product.product'],
            self.env['account.fiscal.position'], {'taxes_included': True})

        self.assertEqual(ids, self.tax_incl.ids)
        self.assertEqual(self.queue._luumos_shopify_line_unit_net(node, 5, ids), 145.00)


@tagged('post_install', '-at_install')
class TestLuumosShopifyTaxCode(TestLuumosShopifyRoundingReconcile):
    """Explicit Shopify→Odoo tax mapping via ``account.tax.luumos_shopify_tax_code``.

    Matching on the accounting facts alone (rate + inclusion) identifies a tax
    only while there is exactly one per pair. Two 8.1%-included taxes posting to
    different accounts are not interchangeable, and ``limit=1`` would silently
    pick whichever sorted first. A code settles it — and because it is a code
    and not the NAME, the taxes stay free to be renamed, which is why tax
    matching never relies on names.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.tax_incl = cls.env['account.tax'].create({
            'name': 'CH VAT 8.1% included (tax code test)',
            'amount': 8.1,
            'amount_type': 'percent',
            'type_tax_use': 'sale',
            'price_include_override': 'tax_included',
            'company_id': cls.company.id,
        })

    @staticmethod
    def _tax_lines(title='MwSt', rate=0.081):
        return [{'title': title, 'rate': rate}]

    def _resolve(self, title='MwSt', rate=0.081, included=True):
        return self.queue._luumos_shopify_shopify_tax_ids(
            self.instance, self._tax_lines(title, rate), included)

    # ---- The key itself --------------------------------------------------- #

    def test_code_carries_title_rate_and_inclusion(self):
        Tax = self.env['account.tax']

        self.assertEqual(Tax._luumos_shopify_build_tax_code('MwSt', 8.1, True),
                         'mwst|8.1|incl')
        self.assertEqual(Tax._luumos_shopify_build_tax_code('VAT', 20.0, False),
                         'vat|20|excl')

    def test_rate_is_part_of_the_key(self):
        """A title-only key would book 8.1% VAT forever after a rate change."""
        Tax = self.env['account.tax']

        self.assertNotEqual(Tax._luumos_shopify_build_tax_code('MwSt', 8.1, True),
                            Tax._luumos_shopify_build_tax_code('MwSt', 8.5, True))

    def test_codes_are_stored_normalised(self):
        self.tax_incl.luumos_shopify_tax_code = '  MwSt|8.1|INCL  '

        self.assertEqual(self.tax_incl.luumos_shopify_tax_code, 'mwst|8.1|incl')

    # ---- Resolution order ------------------------------------------------- #

    def test_code_wins_over_the_accounting_facts(self):
        other = self.env['account.tax'].create({
            'name': 'CH VAT 8.1% included — second account',
            'amount': 8.1,
            'amount_type': 'percent',
            'type_tax_use': 'sale',
            'price_include_override': 'tax_included',
            'company_id': self.company.id,
            'luumos_shopify_tax_code': 'mwst|8.1|incl',
        })

        self.assertEqual(self._resolve(), other.ids,
                         'the coded tax must win, not whichever sorts first')

    def test_facts_still_resolve_when_no_code_is_set(self):
        """Nothing regresses for a company that never uploads a mapping."""
        resolved = self.env['account.tax'].browse(self._resolve())

        self.assertTrue(resolved.price_include)
        self.assertEqual(resolved.amount, 8.1)

    def test_renaming_the_tax_does_not_break_matching(self):
        """Taxes can be renamed in accounting without breaking the match."""
        self.tax_incl.luumos_shopify_tax_code = 'mwst|8.1|incl'
        self.tax_incl.name = 'MwSt 8.1% Inland'

        self.assertEqual(self._resolve(), self.tax_incl.ids)

    def test_unknown_tax_is_created_stamped_and_then_reused(self):
        first = self._resolve(title='GST', rate=0.123)
        created = self.env['account.tax'].browse(first)

        self.assertEqual(created.luumos_shopify_tax_code, 'gst|12.3|incl')
        self.assertEqual(self._resolve(title='GST', rate=0.123), first,
                         'the stamped code must make the next order reuse it')

    def test_archived_tax_does_not_claim_the_code(self):
        archived = self.env['account.tax'].create({
            'name': 'Retired 8.1% included',
            'amount': 8.1,
            'amount_type': 'percent',
            'type_tax_use': 'sale',
            'price_include_override': 'tax_included',
            'company_id': self.company.id,
            'luumos_shopify_tax_code': 'mwst|8.1|incl',
            'active': False,
        })

        self.assertNotEqual(self._resolve(), archived.ids)

    # ---- Guard rails ------------------------------------------------------ #

    def test_a_code_may_only_identify_one_tax(self):
        self.tax_incl.luumos_shopify_tax_code = 'mwst|8.1|incl'

        with self.assertRaises(ValidationError):
            self.env['account.tax'].create({
                'name': 'Colliding 8.1% included',
                'amount': 8.1,
                'amount_type': 'percent',
                'type_tax_use': 'sale',
                'price_include_override': 'tax_included',
                'company_id': self.company.id,
                'luumos_shopify_tax_code': 'MwSt|8.1|incl',
            })


@tagged('post_install', '-at_install')
class TestLuumosShopifyShippingLineTax(TestLuumosShopifyRoundingReconcile):
    """The shipping line obeys ``taxesIncluded`` too.

    Example: CHF 13.00 of shipping on a tax-INCLUDED shop was
    imported as 12.03, because the shipping builder always stripped gross − tax
    while the resolved MwSt is price-included — so Odoo took the 8.1% off a
    second time. The missing 0.97 then surfaced as a "Shopify Rounding
    Adjustment" line, which made a plain tax bug look like a rounding problem.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.tax_incl = cls.env['account.tax'].create({
            'name': 'CH VAT 8.1% included (shipping test)',
            'amount': 8.1,
            'amount_type': 'percent',
            'type_tax_use': 'sale',
            'price_include_override': 'tax_included',
            'company_id': cls.company.id,
        })
        cls.shipping_product = cls.env['product.product'].create({
            'name': 'Shopify Shipping (shipping test)',
            'type': 'service',
            'invoice_policy': 'order',
            'taxes_id': [(6, 0, [])],
        })
        cls.env['ir.config_parameter'].sudo().set_param(
            'shopify_connector_by_luumos.shipping_product_id', str(cls.shipping_product.id))

    @staticmethod
    def _body(taxes_included, gross=13.00, rate=0.081):
        tax = round(gross - gross / (1 + rate), 2)
        return {
            'taxesIncluded': taxes_included,
            'shippingLines': {'nodes': [{
                'title': 'Standard',
                'discountedPriceSet': _money('%.2f' % gross),
                'taxLines': [{'title': 'MwSt', 'rate': rate,
                              'priceSet': _money('%.2f' % tax)}],
            }]},
        }

    def _line(self, taxes_included):
        cmds = self.queue._luumos_shopify_build_shipping_lines(
            self._body(taxes_included), self.env['account.fiscal.position'])
        self.assertEqual(len(cmds), 1)
        return cmds[0][2]

    def test_included_tax_books_the_shipping_gross_verbatim(self):
        vals = self._line(True)
        self.assertEqual(vals['price_unit'], 13.00,
                         'Odoo reads this as gross — 12.03 charges the customer '
                         'the VAT twice over')
        self.assertEqual(vals['tax_ids'], [(6, 0, self.tax_incl.ids)])

    def test_excluded_tax_still_strips_the_shipping_to_net(self):
        vals = self._line(False)
        self.assertEqual(vals['price_unit'], 12.03)
        self.assertEqual(vals['tax_ids'], [(6, 0, self.tax.ids)])

    def test_included_shipping_totals_exactly_what_shopify_charged(self):
        vals = self._line(True)
        order = self.env['sale.order'].create({
            'partner_id': self.partner.id,
            'order_line': [(0, 0, vals)],
        })
        self.assertEqual(order.amount_total, 13.00,
                         'no residue for the rounding line to invent')
        self.assertEqual(order.amount_tax, 0.97)
