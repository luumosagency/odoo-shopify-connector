# -*- coding: utf-8 -*-
"""Unit tests for Shopify order tags → ``sale.order.tag_ids``.

The connector parked Shopify's tags in the ``luumos_shopify_tags`` Char and stopped
there, so nothing could filter, group or report on them the way Odoo order tags
do. They are now mirrored onto ``tag_ids``. These tests
pin the mirror and, just as importantly, its limits:

* CREATE writes one ``crm.tag`` per Shopify tag,
* a tag the shop already has is REUSED, matched case-insensitively,
* the space after Shopify's comma never becomes part of a tag name,
* an UPDATE that drops a tag in Shopify drops it in Odoo,
* a tag a human added in Odoo survives an UPDATE — it is not Shopify's to
  delete,
* a thin UPDATE body that carries no ``tags`` key leaves the tags alone (and
  reports no phantom diff).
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
    with open(os.path.join(FIXTURE_DIR, 'order_with_line_items.json'), encoding='utf-8') as fh:
        return json.load(fh)['data']['order']


@tagged('post_install', '-at_install')
class TestLuumosShopifyOrderTags(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.company = cls.env.company
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Order Tag Test Shop',
            'company_id': cls.company.id,
            'luumos_shopify_shop_domain': 'order-tag-test.myshopify.com',
            'luumos_shopify_currency_code': 'CHF',
        })
        cls.queue = cls.env['luumos.shopify.order.queue'].create({
            'luumos_shopify_instance_id': cls.instance.id,
        })
        cls.Mapper = cls.env['luumos.shopify.external.id']
        cls.Tag = cls.env['crm.tag']

        cls.partner = cls.env['res.partner'].create({
            'name': 'Tag Customer',
            'email': 'tag.customer@example.ch',
            'customer_rank': 1,
        })
        cls.Mapper._luumos_shopify_set(cls.instance, cls.partner, 'customer', CUSTOMER_GID)

        cls.tax = cls.env['account.tax'].create({
            'name': 'CH VAT 8.1% (tag test)',
            'amount': 8.1,
            'amount_type': 'percent',
            'type_tax_use': 'sale',
            'price_include_override': 'tax_excluded',
            'company_id': cls.company.id,
        })
        cls.product1 = cls.env['product.product'].create({
            'name': 'Tag Beanie - Charcoal',
            'default_code': 'TAG-BEANIE-CHR',
            'type': 'consu',
            'invoice_policy': 'order',
            'list_price': 27.66,
            'taxes_id': [(6, 0, cls.tax.ids)],
        })
        cls.product2 = cls.env['product.product'].create({
            'name': 'Tag Beanie - Oatmeal',
            'default_code': 'TAG-BEANIE-OAT',
            'type': 'consu',
            'invoice_policy': 'order',
            'list_price': 27.66,
            'taxes_id': [(6, 0, cls.tax.ids)],
        })
        cls.Mapper._luumos_shopify_set(cls.instance, cls.product1, 'variant', VARIANT_GID_1)
        cls.Mapper._luumos_shopify_set(cls.instance, cls.product2, 'variant', VARIANT_GID_2)

    # ---- helpers -------------------------------------------------------- #

    def _make_line(self, tags=None, drop_tags=False):
        """An inbound order line whose hydrate returns the fixture, retagged."""
        data = json.loads(json.dumps(_load_order()))
        if drop_tags:
            data.pop('tags', None)
        elif tags is not None:
            data['tags'] = tags
        line = self.env['luumos.shopify.order.queue.line'].create({
            'luumos_shopify_queue_id': self.queue.id,
            'luumos_shopify_instance_id': self.instance.id,
            'entity_type': 'order',
            'direction': 'inbound',
            'external_id': ORDER_GID,
            'payload': json.dumps({'body': {}}),
        })
        self.patch(type(line), '_luumos_shopify_hydrate', lambda self, _d=data: _d)
        return line

    def _import(self, **kwargs):
        """Run one inbound pass and return (order, result)."""
        result = self._make_line(**kwargs)._process_inbound()
        return self.Mapper._luumos_shopify_resolve(self.instance, 'order', ORDER_GID), result

    def _names(self, order):
        return sorted(order.tag_ids.mapped('name'))

    # ------------------------------------------------------------------ #
    #  CREATE                                                            #
    # ------------------------------------------------------------------ #

    def test_shopify_tags_become_odoo_order_tags(self):
        """Each Shopify tag lands as a crm.tag on the order."""
        order, _res = self._import()
        self.assertEqual(self._names(order), ['fw25', 'web'])
        self.assertEqual(order.luumos_shopify_tags, 'web, fw25',
                         'the stored string is unchanged by the mirror')

    def test_an_existing_tag_is_reused_not_duplicated(self):
        """A tag the shop already has is reused, matched case-insensitively."""
        existing = self.Tag.create({'name': 'Web'})
        order, _res = self._import()
        self.assertIn(existing, order.tag_ids,
                      'the shop tag is reused rather than near-duplicated')
        self.assertEqual(
            self.Tag.search_count([('name', '=ilike', 'web')]), 1,
            'no second "web" tag is created')

    def test_the_space_after_the_comma_is_not_part_of_the_name(self):
        """Shopify writes "amazon, channable" — the name is not " channable"."""
        order, _res = self._import(tags='amazon, channable')
        self.assertEqual(self._names(order), ['amazon', 'channable'])

    def test_blank_and_repeated_tags_are_dropped(self):
        """Empty segments and a case-variant repeat collapse to one tag each."""
        order, _res = self._import(tags='vip, , VIP,  sale ,')
        self.assertEqual(self._names(order), ['sale', 'vip'])

    def test_an_order_with_no_tags_gets_none(self):
        """An untagged Shopify order leaves tag_ids empty, and does not raise."""
        order, _res = self._import(tags=[])
        self.assertFalse(order.tag_ids)

    # ------------------------------------------------------------------ #
    #  UPDATE                                                            #
    # ------------------------------------------------------------------ #

    def test_a_tag_removed_in_shopify_is_removed_in_odoo(self):
        """Shopify drops `fw25` → the order loses it on the next update."""
        order, _res = self._import()
        self.assertIn('fw25', self._names(order))

        order, _res = self._import(tags=['web'])
        self.assertEqual(self._names(order), ['web'])

    def test_a_tag_added_in_odoo_survives_an_update(self):
        """A tag a human put on the order is not Shopify's to delete.

        This is the difference between a mirror and a clobber: the update adds
        what Shopify has and removes only what Shopify ITSELF used to have.
        """
        order, _res = self._import()
        manual = self.Tag.create({'name': 'phone-order'})
        order.write({'tag_ids': [(4, manual.id)]})

        order, _res = self._import(tags=['web'])
        self.assertEqual(self._names(order), ['phone-order', 'web'],
                         'the manual tag stays, the Shopify-dropped one goes')

    def test_a_thin_update_body_leaves_the_tags_alone(self):
        """No `tags` key (a thin webhook) must not clear the tags.

        Writing the key regardless cleared `luumos_shopify_tags` AND reported a phantom
        `tags "web, fw25" → ""` in the update note.
        """
        order, _res = self._import()
        self.assertEqual(self._names(order), ['fw25', 'web'])

        order, result = self._import(drop_tags=True)
        self.assertEqual(self._names(order), ['fw25', 'web'])
        self.assertEqual(order.luumos_shopify_tags, 'web, fw25')
        self.assertNotIn('tags', result.get('summary') or '',
                         'a body without tags reports no tag diff')

    # ------------------------------------------------------------------ #
    #  BACKFILL — orders the mirror predates                    #
    # ------------------------------------------------------------------ #

    def _backfill(self):
        return self.env['luumos.shopify.order.queue.line']._luumos_shopify_backfill_order_tags()

    def _strip_tags(self, order):
        """The state a pre-18.0.2.76.0 order is in: string yes, tags no."""
        order.write({'tag_ids': [(5, 0, 0)]})
        self.assertFalse(order.tag_ids)
        self.assertTrue(order.luumos_shopify_tags)

    def test_the_backfill_tags_an_order_imported_before_the_mirror(self):
        """The tags are built from the string already on the record."""
        order, _res = self._import()
        self._strip_tags(order)

        self.assertIn(order, self._backfill())
        self.assertEqual(self._names(order), ['fw25', 'web'])

    def test_the_backfill_reuses_an_existing_tag(self):
        """Same case-insensitive match as the import — no near-duplicate."""
        existing = self.Tag.create({'name': 'Web'})
        order, _res = self._import()
        self._strip_tags(order)

        self._backfill()
        self.assertIn(existing, order.tag_ids)
        self.assertEqual(
            self.Tag.search_count([('name', '=ilike', 'web')]), 1,
            'no second "web" tag is created')

    def test_the_backfill_never_removes_a_tag(self):
        """A tag a human put on the order is not a backfill's to prune."""
        order, _res = self._import()
        manual = self.Tag.create({'name': 'phone-order'})
        order.write({'tag_ids': [(4, manual.id)]})

        self._backfill()
        self.assertEqual(self._names(order), ['fw25', 'phone-order', 'web'])

    def test_a_second_backfill_run_changes_nothing(self):
        """Idempotent — an order already carrying its tags is not written."""
        order, _res = self._import()
        self._strip_tags(order)
        self._backfill()

        self.assertNotIn(order, self._backfill(),
                         'a second run has nothing left to fill')
        self.assertEqual(self._names(order), ['fw25', 'web'])
