# -*- coding: utf-8 -*-
"""Unit tests for the currency an imported order is booked in.

Network-free: the recorded order fixture is loaded and driven through the order
queue whose ``_luumos_shopify_hydrate`` is patched to it, exactly as the risk tests do.
The fixture is a CHF, shopMoney-only payload; ``_as_presentment`` walks it and
adds the ``presentmentMoney`` side Shopify really sends, so one fixture covers
both shapes.

What is asserted:

* a EUR order (presentment EUR, shop CHF) arrives as a EUR sale order, priced
  with the EUR figures, on a pricelist that prices in EUR — not as the CHF
  amounts Shopify pre-converted;
* the same payload on an instance set to ``shop`` books the CHF side, i.e. the
  behaviour before this task is still one setting away;
* a payload with no presentment side at all falls back to ``shopMoney``;
* the pricelist precedence: the market's mapped pricelist, then the partner's
  own, then one named after the currency, then one created on the spot;
* a currency Odoo does not have fails the line loudly instead of booking the
  foreign amounts under the shop currency;
* the tax gate reads its Shopify total from the same side as the lines.

Nothing here asserts a rate: no conversion happens in presentment mode, which
is the whole point — the customer's own figures are booked verbatim.
"""
import json
import os

from odoo.tests import TransactionCase, tagged

FIXTURE_DIR = os.path.join(os.path.dirname(__file__), 'fixtures')

ORDER_GID = 'gid://shopify/Order/5001234567890'
CUSTOMER_GID = 'gid://shopify/Customer/7001234567890'
VARIANT_GID_1 = 'gid://shopify/ProductVariant/45001234567890'
VARIANT_GID_2 = 'gid://shopify/ProductVariant/45001234567891'

# The fixture's own CHF figures, and the EUR figures a German customer would
# have been charged for the same two beanies.
CHF_TOTAL = 89.70
CHF_UNIT = 29.90
EUR_TOTAL = 96.00
EUR_UNIT = 32.00
EUR_RATE = EUR_UNIT / CHF_UNIT  # applied to every money block for consistency


def _load_order():
    with open(os.path.join(FIXTURE_DIR, 'order_with_line_items.json'), encoding='utf-8') as fh:
        return json.load(fh)['data']['order']


def _as_presentment(node, code='EUR', rate=EUR_RATE):
    """Add a ``presentmentMoney`` side, in ``code``, to every price set below.

    Recurses the whole payload so line items, tax lines, shipping lines,
    transactions and the header totals all gain the second side — which is what
    Shopify sends for a shop with more than one presentment currency.
    """
    if isinstance(node, dict):
        shop = node.get('shopMoney')
        if isinstance(shop, dict) and 'amount' in shop:
            node['presentmentMoney'] = {
                'amount': '%.2f' % round(float(shop.get('amount') or 0.0) * rate, 2),
                'currencyCode': code,
            }
        for value in node.values():
            _as_presentment(value, code=code, rate=rate)
    elif isinstance(node, list):
        for value in node:
            _as_presentment(value, code=code, rate=rate)
    return node


@tagged('post_install', '-at_install')
class TestLuumosShopifyOrderCurrency(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.company = cls.env.company
        cls.eur = cls.env.ref('base.EUR')
        cls.eur.sudo().write({'active': True})
        cls.chf = cls.env.ref('base.CHF')
        cls.chf.sudo().write({'active': True})

        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Order Currency Test Shop',
            'company_id': cls.company.id,
            'luumos_shopify_shop_domain': 'order-currency-test.myshopify.com',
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

    # ------------------------------------------------------------------ #
    #  Helpers                                                            #
    # ------------------------------------------------------------------ #

    def _eur_order(self, code='EUR', rate=EUR_RATE):
        """The fixture with a ``presentmentMoney`` side in ``code``."""
        return _as_presentment(json.loads(json.dumps(_load_order())),
                               code=code, rate=rate)

    def _shop_only_order(self):
        """The fixture as recorded: shopMoney only, no presentment side."""
        return json.loads(json.dumps(_load_order()))

    def _make_queue_line(self, fixture, external_id=ORDER_GID):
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

    def _import(self, fixture, external_id=ORDER_GID):
        self._make_queue_line(fixture, external_id=external_id)._process_inbound()
        return self.env['sale.order'].search([
            ('luumos_shopify_instance_id', '=', self.instance.id),
            ('luumos_shopify_external_id', '=', external_id),
        ], limit=1)

    def _pricelist(self, name, currency):
        return self.env['product.pricelist'].create({
            'name': name,
            'currency_id': currency.id,
            'company_id': self.company.id,
        })

    # ------------------------------------------------------------------ #
    #  The bug: a EUR order must not arrive as CHF                        #
    # ------------------------------------------------------------------ #

    def test_a_eur_order_arrives_as_a_eur_order(self):
        order = self._import(self._eur_order())

        self.assertTrue(order, 'the EUR order should have been imported')
        self.assertEqual(order.currency_id, self.eur,
                         'the order must be booked in the currency the customer paid')
        self.assertEqual(order.pricelist_id.currency_id, self.eur,
                         'the pricelist must price in the order currency, or the '
                         'stored currency compute puts CHF back')
        self.assertAlmostEqual(order.order_line[:1].price_unit, EUR_UNIT, places=2)
        self.assertAlmostEqual(order.amount_total, EUR_TOTAL, places=2)

    def test_the_shop_setting_still_books_the_converted_amounts(self):
        """The shop-currency behaviour, one setting away."""
        self.instance.luumos_shopify_order_currency = 'shop'

        order = self._import(self._eur_order())

        self.assertEqual(order.currency_id, self.chf)
        self.assertAlmostEqual(order.order_line[:1].price_unit, CHF_UNIT, places=2)
        self.assertAlmostEqual(order.amount_total, CHF_TOTAL, places=2)

    def test_a_payload_without_presentment_falls_back_to_shop_money(self):
        """Older payloads (and single-currency shops) carry one side only."""
        order = self._import(self._shop_only_order())

        self.assertEqual(order.currency_id, self.chf)
        self.assertAlmostEqual(order.order_line[:1].price_unit, CHF_UNIT, places=2)

    def test_a_chf_order_is_untouched_by_the_new_default(self):
        """Presentment == shop for a Swiss customer: nothing moves."""
        order = self._import(self._eur_order(code='CHF', rate=1.0))

        self.assertEqual(order.currency_id, self.chf)
        self.assertAlmostEqual(order.amount_total, CHF_TOTAL, places=2)

    # ------------------------------------------------------------------ #
    #  Pricelist precedence                                              #
    # ------------------------------------------------------------------ #

    def test_the_pricelist_is_created_when_none_prices_in_the_currency(self):
        self.env['product.pricelist'].search([('currency_id', '=', self.eur.id)]).unlink()

        order = self._import(self._eur_order())

        self.assertEqual(order.pricelist_id.currency_id, self.eur)
        self.assertEqual(order.pricelist_id.name, 'EUR',
                         'a pricelist created for an import is named after its currency')

    def test_an_existing_pricelist_named_after_the_currency_is_reused(self):
        self.env['product.pricelist'].search([('currency_id', '=', self.eur.id)]).unlink()
        decoy = self._pricelist('Wholesale Europe', self.eur)
        wanted = self._pricelist('EUR', self.eur)

        order = self._import(self._eur_order())

        self.assertEqual(order.pricelist_id, wanted,
                         'the name match is the deterministic tiebreak')
        self.assertTrue(decoy.exists(), 'nothing else is touched')

    def test_the_partners_own_pricelist_is_kept_when_it_matches(self):
        own = self._pricelist('Lena Private EUR', self.eur)
        self._pricelist('EUR', self.eur)
        self.partner.property_product_pricelist = own

        order = self._import(self._eur_order())

        self.assertEqual(order.pricelist_id, own,
                         "a partner already priced in EUR keeps their pricelist")

    def test_the_markets_mapped_pricelist_wins(self):
        mapped = self._pricelist('Market EUR', self.eur)
        self._pricelist('EUR', self.eur)
        self.env['luumos.shopify.market'].create({
            'luumos_shopify_instance_id': self.instance.id,
            'luumos_shopify_market_id': 'gid://shopify/Market/900001',
            'name': 'Europe',
            'is_primary': True,
            'pricelist_id': mapped.id,
            'region_country_ids': [(6, 0, [self.env.ref('base.ch').id])],
        })

        order = self._import(self._eur_order())

        self.assertEqual(order.pricelist_id, mapped,
                         'the market mapping is the most specific answer we have')

    def test_a_market_pricelist_in_another_currency_is_ignored(self):
        chf_list = self._pricelist('Market CHF', self.chf)
        self.env['luumos.shopify.market'].create({
            'luumos_shopify_instance_id': self.instance.id,
            'luumos_shopify_market_id': 'gid://shopify/Market/900002',
            'name': 'Europe',
            'is_primary': True,
            'pricelist_id': chf_list.id,
            'region_country_ids': [(6, 0, [self.env.ref('base.ch').id])],
        })

        order = self._import(self._eur_order())

        self.assertEqual(order.pricelist_id.currency_id, self.eur,
                         'a mapped pricelist in the wrong currency would restate '
                         'the order, so it is skipped')

    # ------------------------------------------------------------------ #
    #  Guard rails                                                        #
    # ------------------------------------------------------------------ #

    def test_a_currency_odoo_does_not_have_fails_the_line(self):
        """Better a failed queue line than EUR figures labelled CHF."""
        with self.assertRaises(ValueError):
            self._make_queue_line(self._eur_order(code='ZZZ'))._process_inbound()

    def test_the_tax_gate_reads_the_booked_side(self):
        line = self._make_queue_line(self._eur_order())
        body = self._eur_order()

        self.assertAlmostEqual(line._luumos_shopify_order_tax_total(body),
                               round(6.72 * EUR_RATE, 2), places=2)
        self.assertAlmostEqual(
            line._luumos_shopify_tax_line_amount(
                {'priceSet': body['taxLines'][0]['priceSet']}),
            round(4.82 * EUR_RATE, 2), places=2)

        line.luumos_shopify_instance_id.luumos_shopify_order_currency = 'shop'
        self.assertAlmostEqual(line._luumos_shopify_order_tax_total(body), 6.72, places=2)
