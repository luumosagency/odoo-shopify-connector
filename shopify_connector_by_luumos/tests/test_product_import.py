# -*- coding: utf-8 -*-
"""Product/variant import inbound handler tests.

No network: `_luumos_shopify_hydrate` is monkeypatched to return a fixture product dict
(the same shape the hydrate mixin yields after unwrapping `data.product`), so
these exercise `_process_inbound` end-to-end — template create/update, variant
linking, inventoryItem GID capture, external.id rows, and products/delete —
without a live Shopify client.
"""
import json
import os

from odoo.tests import TransactionCase, tagged

FIXTURE_DIR = os.path.join(os.path.dirname(__file__), 'fixtures')


def _load_product():
    """Return the `product` object out of the recorded GraphQL response."""
    path = os.path.join(FIXTURE_DIR, 'product_with_variants.json')
    with open(path, encoding='utf-8') as fh:
        return json.load(fh)['data']['product']


@tagged('post_install', '-at_install')
class TestLuumosShopifyProductImport(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Product Import Test Shop',
            'company_id': cls.env.company.id,
            'luumos_shopify_shop_domain': 'product-import-test.myshopify.com',
        })
        # Queue lines require a header (luumos_shopify_queue_id is required=True).
        cls.queue = cls.env['luumos.shopify.product.queue'].create({
            'luumos_shopify_instance_id': cls.instance.id,
        })
        cls.ExternalId = cls.env['luumos.shopify.external.id']

    # -- helpers ------------------------------------------------------- #

    def _make_line(self, *, external_id=None, payload=None):
        return self.env['luumos.shopify.product.queue.line'].create({
            'luumos_shopify_queue_id': self.queue.id,
            'luumos_shopify_instance_id': self.instance.id,
            'entity_type': 'product',
            'direction': 'inbound',
            'external_id': external_id or 'gid://shopify/Product/8001234567890',
            'payload': json.dumps(payload) if payload is not None else False,
        })

    def _patch_hydrate(self, line, data):
        """Force `_luumos_shopify_hydrate` to return `data` — no client, no network."""
        self.patch(type(line), '_luumos_shopify_hydrate', lambda self: data)

    def _seed_matching_variants(self):
        """Create an Odoo template whose two variants carry the fixture SKUs, so
        the SKU-match rule has something to bind to (native product.product)."""
        attr = self.env['product.attribute'].create({'name': 'Beanie Colour'})
        vals = self.env['product.attribute.value'].create([
            {'name': 'Charcoal', 'attribute_id': attr.id},
            {'name': 'Oatmeal', 'attribute_id': attr.id},
        ])
        tmpl = self.env['product.template'].create({
            'name': 'Local Beanie',
            'attribute_line_ids': [(0, 0, {
                'attribute_id': attr.id,
                'value_ids': [(6, 0, vals.ids)],
            })],
        })
        variants = tmpl.product_variant_ids
        # default_code is on product.product; map by the value name.
        by_name = {v.product_template_variant_value_ids.name: v for v in variants}
        by_name['Charcoal'].default_code = 'BEANIE-CHR'
        by_name['Oatmeal'].default_code = 'BEANIE-OAT'
        return tmpl

    # -- tests --------------------------------------------------------- #

    def test_import_links_template_variants_and_external_ids(self):
        """Full happy path: template mapped, both variants linked by SKU, their
        inventoryItem GIDs stored, and external.id rows written for each."""
        seed_tmpl = self._seed_matching_variants()
        data = _load_product()
        line = self._make_line()
        self._patch_hydrate(line, data)

        result = line._process_inbound()
        self.assertEqual(result['actual_cost'], 0)

        # Template resolved to the seeded one (via SKU match) and stamped.
        tmpl = self.ExternalId._luumos_shopify_resolve(
            self.instance, 'product', 'gid://shopify/Product/8001234567890')
        self.assertTrue(tmpl)
        self.assertEqual(tmpl, seed_tmpl)
        self.assertEqual(tmpl.luumos_shopify_external_id, 'gid://shopify/Product/8001234567890')
        self.assertEqual(tmpl.luumos_shopify_handle, 'merino-wool-beanie')
        self.assertEqual(tmpl.luumos_shopify_status, 'active')

        # Both variants linked + inventoryItem GID captured.
        chr_variant = self.ExternalId._luumos_shopify_resolve(
            self.instance, 'variant', 'gid://shopify/ProductVariant/45001234567890')
        oat_variant = self.ExternalId._luumos_shopify_resolve(
            self.instance, 'variant', 'gid://shopify/ProductVariant/45001234567891')
        self.assertTrue(chr_variant)
        self.assertTrue(oat_variant)
        self.assertEqual(chr_variant.default_code, 'BEANIE-CHR')
        self.assertEqual(
            chr_variant.luumos_shopify_inventory_item_id,
            'gid://shopify/InventoryItem/46001234567890')
        self.assertEqual(
            oat_variant.luumos_shopify_inventory_item_id,
            'gid://shopify/InventoryItem/46001234567891')

        # inventory_level mapping written too (stock reverse-lookup).
        inv = self.ExternalId._luumos_shopify_resolve(
            self.instance, 'inventory_level',
            'gid://shopify/InventoryItem/46001234567890')
        self.assertEqual(inv, chr_variant)

    def test_import_updates_default_code_when_shopify_sku_changed(self):
        """Once a variant is LINKED, a SKU changed in Shopify lands
        on default_code on the next import (previously matched-by-SKU but the sku
        was only ever written when default_code was empty, so it never updated)."""
        import copy

        seed_tmpl = self._seed_matching_variants()
        data = _load_product()

        # First import links both variants by GID (default_code == fixture SKUs).
        line1 = self._make_line()
        self._patch_hydrate(line1, data)
        line1._process_inbound()

        chr_variant = self.ExternalId._luumos_shopify_resolve(
            self.instance, 'variant', 'gid://shopify/ProductVariant/45001234567890')
        self.assertEqual(chr_variant.default_code, 'BEANIE-CHR')

        # Now Shopify renames the Charcoal variant's SKU; re-import the SAME GID.
        changed = copy.deepcopy(data)
        changed['variants']['nodes'][0]['sku'] = 'BEANIE-CHR-V2'
        line2 = self._make_line(external_id='gid://shopify/Product/8001234567890')
        self._patch_hydrate(line2, changed)
        line2._process_inbound()

        # Linked variant's default_code now reflects the Shopify change.
        self.assertEqual(chr_variant.default_code, 'BEANIE-CHR-V2')
        # The other variant is untouched (its sku did not change).
        oat_variant = self.ExternalId._luumos_shopify_resolve(
            self.instance, 'variant', 'gid://shopify/ProductVariant/45001234567891')
        self.assertEqual(oat_variant.default_code, 'BEANIE-OAT')

    def test_import_does_not_clobber_default_code_with_empty_sku(self):
        """A LINKED variant whose Shopify sku arrives empty keeps its Odoo SKU —
        an empty upstream sku must never wipe a real default_code."""
        import copy

        self._seed_matching_variants()
        data = _load_product()

        line1 = self._make_line()
        self._patch_hydrate(line1, data)
        line1._process_inbound()

        chr_variant = self.ExternalId._luumos_shopify_resolve(
            self.instance, 'variant', 'gid://shopify/ProductVariant/45001234567890')
        self.assertEqual(chr_variant.default_code, 'BEANIE-CHR')

        blanked = copy.deepcopy(data)
        blanked['variants']['nodes'][0]['sku'] = ''
        line2 = self._make_line(external_id='gid://shopify/Product/8001234567890')
        self._patch_hydrate(line2, blanked)
        line2._process_inbound()

        self.assertEqual(chr_variant.default_code, 'BEANIE-CHR')

    def test_import_is_idempotent(self):
        """Re-running the same import creates no duplicate mappings."""
        self._seed_matching_variants()
        data = _load_product()

        line1 = self._make_line()
        self._patch_hydrate(line1, data)
        line1._process_inbound()

        line2 = self._make_line(external_id='gid://shopify/Product/8001234567890')
        self._patch_hydrate(line2, data)
        line2._process_inbound()

        mappings = self.ExternalId.search([
            ('luumos_shopify_instance_id', '=', self.instance.id),
            ('external_type', '=', 'variant'),
        ])
        # Exactly two variant mappings — no duplication on the second run.
        self.assertEqual(len(mappings), 2)

    def test_import_refuses_to_create_template_when_no_match(self):
        """No SKU/barcode match → the line FAILS; nothing is created.

        Inbound product sync is update-only: Odoo is the catalog master. The
        old behaviour created a template here, and because
        `_luumos_shopify_template_vals` writes no attribute lines the result was a
        one-variant record that every Shopify variant then overwrote in turn.
        """
        data = _load_product()
        line = self._make_line()
        self._patch_hydrate(line, data)

        before_count = self.env['product.template'].search_count([])
        with self.assertRaises(ValueError) as ctx:
            line._process_inbound()
        self.assertIn('only updates products that already exist', str(ctx.exception))

        # Nothing created, nothing mapped.
        self.assertEqual(self.env['product.template'].search_count([]), before_count)
        self.assertFalse(self.ExternalId._luumos_shopify_resolve(
            self.instance, 'product', 'gid://shopify/Product/8001234567890'))

    def test_import_never_repoints_an_already_linked_variant(self):
        """Two Shopify variants sharing one SKU must not collapse onto a single
        Odoo variant.

        The SKU fallback resolves the second variant to the record the first
        one was just linked to; writing its GID there would REPLACE the first
        mapping rather than add one, losing a variant silently.
        """
        seed_tmpl = self._seed_matching_variants()
        data = _load_product()
        # Force the collision: both Shopify variants now carry BEANIE-CHR.
        for node in data['variants']['nodes']:
            node['sku'] = 'BEANIE-CHR'
            node['barcode'] = None

        line = self._make_line()
        self._patch_hydrate(line, data)
        line._process_inbound()

        first = self.ExternalId._luumos_shopify_resolve(
            self.instance, 'variant', 'gid://shopify/ProductVariant/45001234567890')
        second = self.ExternalId._luumos_shopify_resolve(
            self.instance, 'variant', 'gid://shopify/ProductVariant/45001234567891')
        # The first variant keeps its mapping; the second is refused, not
        # silently pointed at the same Odoo record.
        self.assertTrue(first)
        self.assertFalse(second)
        self.assertEqual(
            len(seed_tmpl.product_variant_ids.filtered('luumos_shopify_external_id')), 1)

    def test_mono_variant_fallback_does_not_fire_for_multi_variant(self):
        """The single-Odoo-variant fallback only applies to a Shopify product
        that genuinely has ONE variant."""
        tmpl = self.env['product.template'].create({'name': 'Plain Beanie'})
        tmpl.luumos_shopify_external_id = 'gid://shopify/Product/8001234567890'
        tmpl.luumos_shopify_instance_id = self.instance
        self.assertEqual(len(tmpl.product_variant_ids), 1)

        data = _load_product()  # two variants, neither SKU present in Odoo
        line = self._make_line()
        self._patch_hydrate(line, data)
        line._process_inbound()

        # Nothing bound: the lone Odoo variant is not a stand-in for two
        # Shopify variants.
        self.assertFalse(tmpl.product_variant_ids.filtered('luumos_shopify_external_id'))

    def test_products_delete_drops_mapping_not_product(self):
        """products/delete unlinks external.id rows + clears Shopify markers,
        but leaves the Odoo product.template alive."""
        seed_tmpl = self._seed_matching_variants()
        data = _load_product()

        imp = self._make_line()
        self._patch_hydrate(imp, data)
        imp._process_inbound()
        self.assertTrue(seed_tmpl.luumos_shopify_external_id)

        # Now a delete webhook for the same product GID.
        delete_line = self._make_line(payload={
            'topic': 'products/delete',
            'body': {'id': 8001234567890,
                     'admin_graphql_api_id': 'gid://shopify/Product/8001234567890'},
        })
        result = delete_line._process_inbound()
        self.assertEqual(result['actual_cost'], 0)

        # Mapping gone.
        self.assertFalse(self.ExternalId._luumos_shopify_resolve(
            self.instance, 'product', 'gid://shopify/Product/8001234567890'))
        self.assertFalse(self.ExternalId.search([
            ('luumos_shopify_instance_id', '=', self.instance.id),
            ('external_type', 'in', ('variant', 'inventory_level')),
        ]))
        # Product survives; Shopify markers cleared.
        self.assertTrue(seed_tmpl.exists())
        self.assertFalse(seed_tmpl.luumos_shopify_external_id)
        self.assertFalse(seed_tmpl.product_variant_ids.mapped('luumos_shopify_external_id'))
        self.assertFalse(seed_tmpl.product_variant_ids.mapped('luumos_shopify_inventory_item_id'))

    # -- online store link --------------------------------------------- #

    def _import_with_url(self, url):
        data = _load_product()
        data['onlineStoreUrl'] = url
        line = self._make_line()
        self._patch_hydrate(line, data)
        line._process_inbound()
        return self.ExternalId._luumos_shopify_resolve(
            self.instance, 'product', 'gid://shopify/Product/8001234567890')

    def test_import_stores_online_store_url_on_template_and_variants(self):
        self._seed_matching_variants()
        url = 'https://www.example.com/products/merino-wool-beanie'
        tmpl = self._import_with_url(url)
        self.assertEqual(tmpl.luumos_shopify_online_store_url, url)
        variant = self.ExternalId._luumos_shopify_resolve(
            self.instance, 'variant', 'gid://shopify/ProductVariant/45001234567890')
        self.assertEqual(variant.luumos_shopify_variant_online_store_url, url + '?variant=45001234567890')

    def test_import_clears_online_store_url_when_unpublished(self):
        self._seed_matching_variants()
        tmpl = self._import_with_url('https://www.example.com/products/merino-wool-beanie')
        self.assertTrue(tmpl.luumos_shopify_online_store_url)
        tmpl = self._import_with_url(None)
        self.assertFalse(tmpl.luumos_shopify_online_store_url)
        self.assertFalse(any(tmpl.product_variant_ids.mapped('luumos_shopify_variant_online_store_url')))

    def test_unlinked_variant_has_no_online_store_url(self):
        tmpl = self._seed_matching_variants()
        tmpl.luumos_shopify_online_store_url = 'https://www.example.com/products/merino-wool-beanie'
        self.assertFalse(tmpl.product_variant_ids[0].luumos_shopify_external_id)
        self.assertFalse(tmpl.product_variant_ids[0].luumos_shopify_variant_online_store_url)
