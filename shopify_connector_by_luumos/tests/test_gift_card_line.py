# -*- coding: utf-8 -*-
"""A gift-card line must stay recognisable after import.

Shopify gift cards have no sellable ``product.product``: the import books them
against the configured gift-card service product, which makes them
indistinguishable from any other service line the moment they land. They also
carried no ``luumos_shopify_line_id``, so the refund handler could not correlate a
refunded gift card back to its Odoo line at all.

``luumos_shopify_is_gift_card`` marks such a line; the LineItem GID is stamped
alongside it.
"""
from odoo.tests import TransactionCase, tagged

GIFTCARD_GID = 'gid://shopify/LineItem/8099999999991'


def _body(amount='50.00', quantity=1):
    return {'lineItems': {'nodes': [{
        'id': GIFTCARD_GID,
        'isGiftCard': True,
        'name': 'Gift card 50',
        'quantity': quantity,
        'originalUnitPriceSet': {'shopMoney': {'amount': amount}},
    }]}}


@tagged('post_install', '-at_install')
class TestLuumosShopifyGiftCardLine(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Gift Card Shop',
            'company_id': cls.env.company.id,
            'luumos_shopify_shop_domain': 'gift-card-shop.myshopify.com',
            'luumos_shopify_currency_code': 'CHF',
        })
        cls.instance.state = 'active'
        cls.giftcard_product = cls.env['product.product'].create({
            'name': 'GC Gift Card', 'type': 'service', 'list_price': 0.0})
        cls.Queue = cls.env['luumos.shopify.order.queue.line']

    def _set_giftcard_product(self, product):
        self.env['ir.config_parameter'].sudo().set_param(
            'shopify_connector_by_luumos.giftcard_product_id',
            str(product.id) if product else '')

    def _extra_lines(self, body):
        return [cmd[2] for cmd in self.Queue._luumos_shopify_build_extra_lines(
            self.instance, body, self.env['account.fiscal.position'])]

    def test_a_gift_card_line_is_marked_and_keeps_its_line_item_gid(self):
        self._set_giftcard_product(self.giftcard_product)

        vals = self._extra_lines(_body())

        self.assertEqual(len(vals), 1)
        self.assertEqual(vals[0]['product_id'], self.giftcard_product.id)
        self.assertTrue(vals[0]['luumos_shopify_is_gift_card'])
        self.assertEqual(vals[0]['luumos_shopify_line_id'], GIFTCARD_GID)

    def test_the_note_fallback_is_marked_too(self):
        """An unconfigured gift-card product must not lose the marker as well."""
        self._set_giftcard_product(None)
        # A ``shopifygifcardproduct`` product is the fallback for an unset
        # key; an existing database may have one, so hide it to reach the
        # note line.
        self.env['product.product'].search(
            [('default_code', '=ilike', 'shopifygifcardproduct')]).write(
                {'default_code': 'shopifygifcardproduct-off'})

        vals = self._extra_lines(_body())

        self.assertEqual(len(vals), 1)
        self.assertEqual(vals[0]['display_type'], 'line_note')
        self.assertTrue(vals[0]['luumos_shopify_is_gift_card'])
        self.assertEqual(vals[0]['luumos_shopify_line_id'], GIFTCARD_GID)

    def test_the_gift_card_is_booked_exactly_once(self):
        """The product builder skips it; only the extra-lines builder books it."""
        self._set_giftcard_product(self.giftcard_product)
        body = _body()

        product_cmds = self.Queue._luumos_shopify_build_product_lines(
            self.instance, body, self.env['account.fiscal.position'])

        self.assertEqual(product_cmds, [])
        self.assertEqual(len(self._extra_lines(body)), 1)

    def test_an_ordinary_line_is_not_marked_as_a_gift_card(self):
        partner = self.env['res.partner'].create({'name': 'GC Customer'})
        order = self.env['sale.order'].create({
            'partner_id': partner.id,
            'order_line': [(0, 0, {
                'product_id': self.giftcard_product.id,
                'product_uom_qty': 1,
            })],
        })

        self.assertFalse(order.order_line.luumos_shopify_is_gift_card)
