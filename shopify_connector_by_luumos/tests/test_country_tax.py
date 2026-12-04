# -*- coding: utf-8 -*-
"""Country taxes and the fallback tax, for a line Shopify charged no tax on.

The resolution order, a general connector setting:

* a line WITH Shopify tax lines keeps the tax Shopify charged — the table and
  the fallback never override it;
* a line without: the ship-to country's row, else the fallback tax, and both
  win over the product's own default tax;
* nothing configured → the product's default tax, as before;
* ship-to only: the billing country never picks a row;
* ``odoo_tax`` mode is untouched — Odoo is the tax authority there;
* the tip line (no order body) keeps its product tax.
"""
from odoo.tests import TransactionCase, tagged

VARIANT_GID = 'gid://shopify/ProductVariant/46000000000901'
LINE_GID = 'gid://shopify/LineItem/12000000000901'


def _money(amount):
    return {'shopMoney': {'amount': '%.2f' % amount, 'currencyCode': 'CHF'},
            'presentmentMoney': {'amount': '%.2f' % amount, 'currencyCode': 'CHF'}}


def _line_node(tax_lines=None):
    return {
        'id': LINE_GID,
        'name': 'Latin Heel 7cm - Tan',
        'quantity': 1,
        'variant': {'id': VARIANT_GID},
        'originalUnitPriceSet': _money(100.0),
        'discountedUnitPriceSet': _money(100.0),
        'taxLines': tax_lines or [],
    }


def _order_body(ship='CH', bill=None, line=None):
    body = {
        'id': 'gid://shopify/Order/9900000000901',
        'name': '#TEST9901',
        'tags': [],
        'taxesIncluded': True,
        'lineItems': {'nodes': [line or _line_node()]},
    }
    if ship:
        body['shippingAddress'] = {'countryCodeV2': ship}
    if bill:
        body['billingAddress'] = {'countryCodeV2': bill}
    return body


@tagged('post_install', '-at_install')
class TestLuumosShopifyCountryTax(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.company = cls.env.company
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Country Tax Test Shop', 'company_id': cls.company.id,
            'luumos_shopify_shop_domain': 'country-tax-test.myshopify.com',
            'luumos_shopify_currency_code': 'CHF',
        })

        def _tax(name, amount, included=True):
            return cls.env['account.tax'].create({
                'name': name, 'amount': amount, 'amount_type': 'percent',
                'type_tax_use': 'sale', 'company_id': cls.company.id,
                'price_include_override': 'tax_included' if included else 'tax_excluded',
            })
        cls.tax_product = _tax('Product Default 8.1%', 8.1)
        cls.tax_country = _tax('Country CH 2.6%', 2.6)
        cls.tax_fallback = _tax('Fallback 0%', 0.0)

        # A product WITH a default tax: the table and the fallback must beat it.
        cls.product = cls.env['product.product'].create({
            'name': 'Latin Heel 7cm - Tan', 'default_code': 'CTAX-TAN-7',
            'type': 'consu', 'list_price': 100.0,
            'taxes_id': [(6, 0, cls.tax_product.ids)],
        })
        cls.env['luumos.shopify.external.id']._luumos_shopify_set(cls.instance, cls.product, 'variant', VARIANT_GID)
        cls.queue = cls.env['luumos.shopify.order.queue'].create({'luumos_shopify_instance_id': cls.instance.id})

    # ------------------------------------------------------------------ #
    #  Helpers                                                            #
    # ------------------------------------------------------------------ #

    def _queue_line(self):
        return self.env['luumos.shopify.order.queue.line'].create({
            'luumos_shopify_queue_id': self.queue.id,
            'luumos_shopify_instance_id': self.instance.id,
            'entity_type': 'order',
            'direction': 'inbound',
            'external_id': 'gid://shopify/Order/9900000000901',
        })

    def _build(self, body):
        cmds = self._queue_line()._luumos_shopify_build_product_lines(
            self.instance, body, self.env['account.fiscal.position'])
        vals = [c[2] for c in cmds if c[2].get('product_id') == self.product.id]
        self.assertEqual(len(vals), 1)
        return vals[0]

    @staticmethod
    def _tax_ids(vals):
        cmd = vals.get('tax_ids')
        return cmd[0][2] if cmd else None

    def _country_row(self, code='base.ch', taxes=None):
        return self.env['luumos.shopify.country.tax'].create({
            'luumos_shopify_instance_id': self.instance.id,
            'country_id': self.env.ref(code).id,
            'tax_ids': [(6, 0, (taxes or self.tax_country).ids)],
        })

    # ------------------------------------------------------------------ #
    #  The resolution order                                               #
    # ------------------------------------------------------------------ #

    def test_country_row_beats_fallback_and_product_tax(self):
        self._country_row()
        self.instance.luumos_shopify_fallback_tax_id = self.tax_fallback
        vals = self._build(_order_body(ship='CH'))
        self.assertEqual(self._tax_ids(vals), self.tax_country.ids)

    def test_fallback_when_the_country_has_no_row(self):
        self._country_row()
        self.instance.luumos_shopify_fallback_tax_id = self.tax_fallback
        vals = self._build(_order_body(ship='DE'))
        self.assertEqual(self._tax_ids(vals), self.tax_fallback.ids,
                         'the fallback comes before the product default tax')

    def test_nothing_configured_keeps_the_product_tax(self):
        vals = self._build(_order_body(ship='CH'))
        self.assertEqual(self._tax_ids(vals), self.tax_product.ids)

    def test_shopify_tax_is_never_overridden(self):
        self._country_row()
        self.instance.luumos_shopify_fallback_tax_id = self.tax_fallback
        line = _line_node(tax_lines=[
            {'title': 'MwSt', 'rate': 0.081, 'priceSet': _money(7.49)}])
        tax_ids = self._tax_ids(self._build(_order_body(ship='CH', line=line)))
        self.assertTrue(tax_ids)
        self.assertNotIn(self.tax_country.id, tax_ids)
        self.assertNotIn(self.tax_fallback.id, tax_ids)

    def test_billing_country_does_not_pick_a_row(self):
        """Ship-to only; the billing country is not read."""
        self._country_row()
        vals = self._build(_order_body(ship=None, bill='CH'))
        self.assertEqual(self._tax_ids(vals), self.tax_product.ids)

    def test_webhook_shape_ship_to_is_read(self):
        self._country_row()
        body = _order_body(ship=None)
        body['shipping_address'] = {'country_code': 'ch'}
        vals = self._build(body)
        self.assertEqual(self._tax_ids(vals), self.tax_country.ids)

    def test_odoo_tax_mode_is_untouched(self):
        self._country_row()
        self.instance.luumos_shopify_fallback_tax_id = self.tax_fallback
        self.instance.luumos_shopify_apply_tax_in_order = 'odoo_tax'
        vals = self._build(_order_body(ship='CH'))
        self.assertEqual(self._tax_ids(vals), self.tax_product.ids)

    def test_tip_line_without_body_keeps_its_product_tax(self):
        self.instance.luumos_shopify_fallback_tax_id = self.tax_fallback
        ids = self._queue_line()._luumos_shopify_line_tax_ids(
            {}, self.product, self.env['account.fiscal.position'])
        self.assertEqual(ids, self.tax_product.ids)

    def test_one_row_per_country_and_instance(self):
        self._country_row()
        with self.assertRaises(Exception), self.cr.savepoint():
            self._country_row()
