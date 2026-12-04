# -*- coding: utf-8 -*-
"""Discount import tests (network-free).

Monkeypatches ``luumos.shopify.instance._luumos_shopify_get_client`` with a fake that serves a
canned ``discountNodes`` page, built from the shapes the real shop has: a
percentage code discount, a fixed-amount automatic one, a free-shipping code,
and a buy-X-get-Y with no single value. Asserts:

  * every shape lands with the right method/kind/value;
  * Shopify's fraction percentage is stored as a percentage;
  * the import is idempotent — a second run updates, never duplicates;
  * pagination follows ``endCursor`` and stops;
  * a discount that disappears from Shopify is archived, not unlinked;
  * an unknown union member is skipped rather than half-imported.
"""
from unittest.mock import patch

from odoo.tests import TransactionCase, tagged


def _node(gid, typename, **fields):
    """One discountNodes node: the GID plus the union member's own fields."""
    discount = {'__typename': typename}
    discount.update(fields)
    return {'id': gid, 'discount': discount}


def _codes(*codes):
    return {
        'codesCount': {'count': len(codes)},
        'codes': {'nodes': [{'code': code} for code in codes]},
    }


def _percentage(fraction):
    return {'customerGets': {'value': {
        '__typename': 'DiscountPercentage', 'percentage': fraction,
    }}}


def _amount(amount, currency='CHF'):
    return {'customerGets': {'value': {
        '__typename': 'DiscountAmount',
        'amount': {'amount': amount, 'currencyCode': currency},
    }}}


WELCOME = 'gid://shopify/DiscountCodeNode/1'
SUMMER = 'gid://shopify/DiscountAutomaticNode/2'
SHIPPING = 'gid://shopify/DiscountCodeNode/3'
BXGY = 'gid://shopify/DiscountAutomaticNode/4'
ALIEN = 'gid://shopify/DiscountCodeNode/5'


def _page():
    """The canned shop: four mirrorable discounts plus one unknown type."""
    welcome = dict(
        title='Welcome 10%', status='ACTIVE', summary='10% off entire order',
        startsAt='2026-01-01T00:00:00Z', endsAt=None, usageLimit=None,
        appliesOncePerCustomer=True, asyncUsageCount=42,
        **_codes('WELCOME10', 'WELCOME10-B'), **_percentage(0.1),
    )
    summer = dict(
        title='Summer CHF 20', status='SCHEDULED', summary='CHF 20 off',
        startsAt='2026-07-01T00:00:00Z', endsAt='2026-07-31T22:00:00Z',
        asyncUsageCount=0, **_amount('20.00'),
    )
    shipping = dict(
        title='Free shipping week', status='EXPIRED',
        summary='Free shipping on all orders',
        startsAt='2026-03-01T00:00:00Z', endsAt='2026-03-08T00:00:00Z',
        usageLimit=100, appliesOncePerCustomer=False, asyncUsageCount=17,
        **_codes('SHIPFREE'),
    )
    bxgy = dict(
        title='Buy 2 get 1', status='ACTIVE', summary='Buy 2 get 1 free',
        startsAt='2026-02-01T00:00:00Z', endsAt=None, asyncUsageCount=3,
    )
    return [
        _node(WELCOME, 'DiscountCodeBasic', **welcome),
        _node(SUMMER, 'DiscountAutomaticBasic', **summer),
        _node(SHIPPING, 'DiscountCodeFreeShipping', **shipping),
        _node(BXGY, 'DiscountAutomaticBxgy', **bxgy),
        _node(ALIEN, 'DiscountCodeSomethingNew', title='From the future'),
    ]


class FakeShopifyClient:
    """Serves ``nodes`` one page at a time, recording the cursors it was given."""

    def __init__(self, nodes, page_size=None):
        self.nodes = nodes
        self.page_size = page_size or len(nodes) or 1
        self.cursors = []  # the `after` of each call, in order

    def execute(self, query, variables=None, **kwargs):
        assert 'discountNodes' in query, 'Unexpected operation: %s' % query[:80]
        variables = variables or {}
        self.cursors.append(variables.get('after'))
        start = 0
        if variables.get('after'):
            start = int(str(variables['after']).split(':')[-1])
        page = self.nodes[start:start + self.page_size]
        end = start + len(page)
        has_next = end < len(self.nodes)
        return {'data': {'discountNodes': {
            'pageInfo': {
                'hasNextPage': has_next,
                'endCursor': 'cursor:%d' % end if has_next else None,
            },
            'nodes': page,
        }}}


@tagged('post_install', '-at_install')
class TestLuumosShopifyDiscountImport(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Discount Shop',
            'company_id': cls.env.company.id,
            'luumos_shopify_shop_domain': 'discount-test.myshopify.com',
            'state': 'active',
        })
        cls.Discount = cls.env['luumos.shopify.discount']

    def _import(self, nodes=None, page_size=None):
        fake = FakeShopifyClient(_page() if nodes is None else nodes, page_size)
        InstanceModel = type(self.instance)
        with patch.object(InstanceModel, '_luumos_shopify_get_client', lambda self: fake):
            self.instance._luumos_shopify_import_discounts()
        return fake

    def _mirror(self):
        return self.Discount.with_context(active_test=False).search([
            ('luumos_shopify_instance_id', '=', self.instance.id),
        ])

    def _one(self, gid):
        return self.Discount.with_context(active_test=False).search([
            ('luumos_shopify_instance_id', '=', self.instance.id),
            ('luumos_shopify_discount_id', '=', gid),
        ])

    # ------------------------------------------------------------------ #

    def test_the_shops_discounts_arrive(self):
        self._import()
        self.assertEqual(len(self._mirror()), 4,
                         'the four known shapes mirror, the unknown one does not')
        self.assertFalse(self._one(ALIEN),
                         'an unknown union member is skipped, not half-imported')

    def test_a_percentage_code_discount_reads_as_a_percentage(self):
        self._import()
        welcome = self._one(WELCOME)
        self.assertEqual(welcome.name, 'Welcome 10%')
        self.assertEqual(welcome.discount_method, 'code')
        self.assertEqual(welcome.discount_kind, 'basic')
        self.assertEqual(welcome.status, 'ACTIVE')
        self.assertEqual(welcome.value_type, 'percentage')
        # Shopify sends 0.1; a merchant reads 10%.
        self.assertEqual(welcome.value_percentage, 10.0)
        self.assertEqual(welcome.discount_value, '10%')
        self.assertEqual(welcome.code, 'WELCOME10', 'the first code is shown')
        self.assertEqual(welcome.code_count, 2, 'and the real count recorded')
        self.assertTrue(welcome.applies_once_per_customer)
        self.assertEqual(welcome.usage_count, 42)
        self.assertEqual(welcome.usage_limit, 0, 'no limit reads as unlimited')
        self.assertFalse(welcome.ends_at, 'an open-ended discount has no end')

    def test_a_fixed_amount_automatic_discount_carries_its_currency(self):
        self._import()
        summer = self._one(SUMMER)
        self.assertEqual(summer.discount_method, 'automatic')
        self.assertEqual(summer.discount_kind, 'basic')
        self.assertEqual(summer.status, 'SCHEDULED')
        self.assertEqual(summer.value_type, 'amount')
        self.assertEqual(summer.value_amount, 20.0)
        self.assertEqual(summer.currency_id, self.env.ref('base.CHF'))
        self.assertFalse(summer.code, 'an automatic discount has no code')
        self.assertTrue(summer.ends_at, 'the end of the window is parsed')

    def test_free_shipping_shows_as_free_shipping(self):
        self._import()
        shipping = self._one(SHIPPING)
        self.assertEqual(shipping.discount_kind, 'free_shipping')
        self.assertEqual(shipping.status, 'EXPIRED')
        self.assertFalse(shipping.value_type, 'it has no amount or percentage')
        self.assertEqual(shipping.discount_value, 'Free shipping')
        self.assertEqual(shipping.usage_limit, 100)

    def test_buy_x_get_y_has_no_single_value(self):
        self._import()
        bxgy = self._one(BXGY)
        self.assertEqual(bxgy.discount_kind, 'bxgy')
        self.assertFalse(bxgy.value_type)
        self.assertEqual(bxgy.discount_value, '',
                         'the terms live in the summary, not in a value')
        self.assertEqual(bxgy.summary, 'Buy 2 get 1 free')

    def test_a_second_import_updates_instead_of_duplicating(self):
        self._import()
        first = self._mirror()
        self.assertEqual(len(first), 4)
        stamp = self._one(WELCOME).luumos_shopify_last_sync

        # Shopify now reports a different usage count for the same discount.
        nodes = _page()
        for node in nodes:
            if node['id'] == WELCOME:
                node['discount']['asyncUsageCount'] = 99
        self._import(nodes)

        self.assertEqual(self._mirror().ids, first.ids, 'same rows, no duplicates')
        self.assertEqual(self._one(WELCOME).usage_count, 99)
        self.assertTrue(self._one(WELCOME).luumos_shopify_last_sync >= stamp)

    def test_pagination_walks_every_page(self):
        fake = self._import(page_size=2)
        self.assertEqual(len(self._mirror()), 4, 'nothing lost between pages')
        # First call has no cursor, then one per following page.
        self.assertEqual(fake.cursors, [None, 'cursor:2', 'cursor:4'])

    def test_a_discount_removed_in_shopify_is_archived(self):
        self._import()
        kept = [n for n in _page() if n['id'] != WELCOME]
        self._import(kept)

        gone = self._one(WELCOME)
        self.assertTrue(gone, 'the row survives — nothing is unlinked')
        self.assertFalse(gone.active, 'but it is archived')
        self.assertTrue(self._one(SUMMER).active, 'the others stay visible')

        # And it comes back if Shopify serves it again.
        self._import()
        self.assertTrue(self._one(WELCOME).active)

    def test_an_empty_shop_imports_nothing(self):
        self._import([])
        self.assertFalse(self._mirror())
