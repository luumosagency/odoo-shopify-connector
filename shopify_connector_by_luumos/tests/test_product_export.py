# -*- coding: utf-8 -*-
"""Tier 2 — product / variant / price / image EXPORT (Odoo → Shopify) tests.

Network-free: `luumos.shopify.instance._luumos_shopify_get_client` is monkeypatched to a fake
recording client whose `execute` answers productSet / publications /
publishablePublish from scripted data, so `_process_outbound` runs end-to-end
(input build → GID storage → publish) without a live Shopify client.

Every queue line is created against a real header (luumos_shopify_queue_id is
required=True) and passes luumos_shopify_instance_id.
"""
from odoo.tests import TransactionCase, tagged

from odoo.addons.shopify_connector_by_luumos.models.queues import luumos_shopify_product_queue as pq_mod
from odoo.addons.shopify_connector_by_luumos.services.graphql_client import (
    ShopifyAPIError,
    ShopifyTransientError,
)

PRODUCT_GID = 'gid://shopify/Product/9009009009'
VARIANT_GIDS = {
    'BEANIE-CHR': 'gid://shopify/ProductVariant/45010000000001',
    'BEANIE-OAT': 'gid://shopify/ProductVariant/45010000000002',
}
INV_GIDS = {
    'BEANIE-CHR': 'gid://shopify/InventoryItem/46010000000001',
    'BEANIE-OAT': 'gid://shopify/InventoryItem/46010000000002',
}
MEDIA_GID = 'gid://shopify/MediaImage/70010000000001'
PUBLICATION_GID = 'gid://shopify/Publication/244171671'

# A 1x1 transparent PNG (base64) so image_1920 is truthy → a file is built.
PNG_1x1 = (
    b'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk'
    b'+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=='
)


class _FakeClient:
    """Records every call; answers productSet / publications / publish."""

    def __init__(self, product=None, product_errors=None,
                 publish_errors=None, publish_raises=False):
        self.calls = []
        self.product = product
        self.product_errors = product_errors or []
        self.publish_errors = publish_errors or []
        self.publish_raises = publish_raises

    def execute(self, query, variables=None):
        self.calls.append((query, variables))
        if 'productSet' in query:
            return {'data': {'productSet': {
                'product': self.product,
                'userErrors': self.product_errors,
            }}}
        if 'publications' in query:
            return {'data': {'publications': {'nodes': [{
                'id': PUBLICATION_GID,
                'name': 'Online Store',
                'catalog': {'title': 'Online Store'},
            }]}}}
        if 'publishablePublish' in query:
            if self.publish_raises:
                raise RuntimeError('simulated publish transport failure')
            return {'data': {'publishablePublish': {
                'publishable': {'resourcePublicationsCount': {'count': 1}},
                'userErrors': self.publish_errors,
            }}}
        return {'data': {}}

    def op_calls(self, marker):
        return [c for c in self.calls if marker in c[0]]


class _StagingClient:
    """Answers productSet + stagedUploadsCreate, minting a DISTINCT resourceUrl
    per staged filename so template vs. variant images get different sources
    (unlike the shared-URL fake in test_product_image_export). Lets a test see
    the variant file merged into the product files[] without collapsing on a
    single URL."""

    def __init__(self, product=None):
        self.calls = []
        self.product = product

    def execute(self, query, variables=None):
        self.calls.append((query, variables))
        if 'stagedUploadsCreate' in query:
            filename = (variables or {})['input'][0]['filename']
            return {'data': {'stagedUploadsCreate': {
                'stagedTargets': [{
                    'url': 'https://staged.example/upload',
                    'resourceUrl': 'https://staged.example/%s' % filename,
                    'parameters': [{'name': 'key', 'value': filename}],
                }],
                'userErrors': [],
            }}}
        if 'productSet' in query:
            return {'data': {'productSet': {
                'product': self.product, 'userErrors': [],
            }}}
        return {'data': {}}


@tagged('post_install', '-at_install')
class TestLuumosShopifyProductExport(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Product Export Test Shop',
            'company_id': cls.env.company.id,
            'luumos_shopify_shop_domain': 'product-export-test.myshopify.com',
            'state': 'active',
        })
        cls.ExternalId = cls.env['luumos.shopify.external.id']

        attr = cls.env['product.attribute'].create({'name': 'Beanie Colour'})
        values = cls.env['product.attribute.value'].create([
            {'name': 'Charcoal', 'attribute_id': attr.id},
            {'name': 'Oatmeal', 'attribute_id': attr.id},
        ])
        cls.template = cls.env['product.template'].create({
            'name': 'Merino Wool Beanie',
            'list_price': 39.0,
            'luumos_shopify_status': 'active',
            'image_1920': PNG_1x1,
            'attribute_line_ids': [(0, 0, {
                'attribute_id': attr.id,
                'value_ids': [(6, 0, values.ids)],
            })],
        })
        by_name = {
            v.product_template_variant_value_ids.name: v
            for v in cls.template.product_variant_ids
        }
        by_name['Charcoal'].default_code = 'BEANIE-CHR'
        by_name['Oatmeal'].default_code = 'BEANIE-OAT'

        # A mono-variant template (no variant-defining attribute lines) — this is
        # the shape that used to omit productOptions/optionValues and crash
        # productSet with "variants.0.optionValues Expected value to not be null".
        cls.simple_template = cls.env['product.template'].create({
            'name': 'Plain Tote Bag',
            'list_price': 12.0,
            'luumos_shopify_status': 'active',
        })
        cls.simple_template.product_variant_ids.default_code = 'TOTE-1'

    # -- helpers ------------------------------------------------------- #

    def _make_line(self, external_id=None):
        queue = self.env['luumos.shopify.product.queue'].create({
            'luumos_shopify_instance_id': self.instance.id,
        })
        return self.env['luumos.shopify.product.queue.line'].create({
            'luumos_shopify_queue_id': queue.id,
            'luumos_shopify_instance_id': self.instance.id,
            'entity_type': 'product',
            'direction': 'outbound',
            'res_model': 'product.template',
            'res_id': self.template.id,
            'external_id': external_id or None,
        })

    def _product_node(self, published_at=None):
        """Canned productSet.product reflecting the seeded template's variants."""
        nodes = []
        for variant in self.template.product_variant_ids:
            sku = variant.default_code
            nodes.append({
                'id': VARIANT_GIDS[sku],
                'sku': sku,
                'barcode': variant.barcode or None,
                'selectedOptions': [{
                    'name': 'Beanie Colour',
                    'value': variant.product_template_variant_value_ids.name,
                }],
                'inventoryItem': {'id': INV_GIDS[sku], 'sku': sku},
                'media': {'nodes': []},
            })
        return {
            'id': PRODUCT_GID,
            'handle': 'merino-wool-beanie',
            'status': 'ACTIVE',
            'publishedAt': published_at,
            'variants': {'nodes': nodes},
            'media': {'nodes': [{'id': MEDIA_GID, 'mediaContentType': 'IMAGE'}]},
        }

    def _product_node_status(self, status, published_at=None):
        """A productSet.product node with an explicit reconciled status."""
        node = self._product_node(published_at=published_at)
        node['status'] = status
        return node

    def _patch_client(self, fake):
        self.patch(type(self.instance), '_luumos_shopify_get_client', lambda self: fake)

    # -- tests --------------------------------------------------------- #

    def test_export_reads_online_store_url_after_first_publish(self):
        """productSet answers before the publish, so its link is still empty."""
        url = 'https://www.example.com/products/beanie'

        class Client(_FakeClient):
            def execute(self, query, variables=None):
                if 'luumosShopifyProductOnlineStoreUrl' in query:
                    self.calls.append((query, variables))
                    return {'data': {'product': {'onlineStoreUrl': url}}}
                return super().execute(query, variables)

        self._patch_client(Client(product=self._product_node()))
        self._make_line()._process_outbound()
        self.assertEqual(self.template.luumos_shopify_online_store_url, url)

    def test_export_survives_online_store_url_read_failure(self):
        class Client(_FakeClient):
            def execute(self, query, variables=None):
                if 'luumosShopifyProductOnlineStoreUrl' in query:
                    raise RuntimeError('simulated transport failure')
                return super().execute(query, variables)

        self._patch_client(Client(product=self._product_node()))
        result = self._make_line()._process_outbound()
        self.assertEqual(result['actual_cost'], 10)
        self.assertFalse(self.template.luumos_shopify_online_store_url)

    def test_export_takes_online_store_url_from_product_set(self):
        url = 'https://www.example.com/products/beanie'
        node = self._product_node()
        node['onlineStoreUrl'] = url
        fake = _FakeClient(product=node)
        self._patch_client(fake)
        self._make_line()._process_outbound()
        self.assertEqual(self.template.luumos_shopify_online_store_url, url)
        self.assertFalse(fake.op_calls('luumosShopifyProductOnlineStoreUrl'))

    def test_sku_write_on_linked_variant_enqueues_export(self):
        """Writing default_code on a Shopify-LINKED variant enqueues
        exactly one outbound product line for its template, gated on sync_product
        and only when the variant carries a Variant GID."""
        Param = self.env['ir.config_parameter'].sudo()
        QueueLine = self.env['luumos.shopify.product.queue.line']
        self.template.luumos_shopify_external_id = PRODUCT_GID
        self.template.luumos_shopify_instance_id = self.instance.id
        variant = self.template.product_variant_ids[0]
        variant.luumos_shopify_external_id = VARIANT_GIDS[variant.default_code]

        domain = [
            ('res_model', '=', 'product.template'),
            ('res_id', '=', self.template.id),
            ('direction', '=', 'outbound'),
        ]

        # Gate OFF (sync_product disabled) → no line enqueued on a SKU write.
        Param.set_param('shopify_connector_by_luumos.sync_product', '')
        variant.default_code = 'BEANIE-CHR-OFF'
        self.assertEqual(QueueLine.search_count(domain), 0,
                         'SKU export must not enqueue while sync_product is off.')

        # Gate ON → exactly one outbound product line for the template.
        Param.set_param('shopify_connector_by_luumos.sync_product', '1')
        variant.default_code = 'BEANIE-CHR-ON'
        lines = QueueLine.search(domain)
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines.res_id, self.template.id)

    def test_sku_write_on_unlinked_variant_does_not_enqueue(self):
        """A default_code write on a variant with NO Variant GID never enqueues,
        even with sync_product on — the hook is scoped to already-linked variants."""
        Param = self.env['ir.config_parameter'].sudo()
        QueueLine = self.env['luumos.shopify.product.queue.line']
        Param.set_param('shopify_connector_by_luumos.sync_product', '1')
        self.template.luumos_shopify_instance_id = self.instance.id
        variant = self.template.product_variant_ids[0]
        # Deliberately NOT linked (no luumos_shopify_external_id).
        variant.default_code = 'BEANIE-CHR-UNLINKED'

        self.assertEqual(QueueLine.search_count([
            ('res_model', '=', 'product.template'),
            ('res_id', '=', self.template.id),
            ('direction', '=', 'outbound'),
        ]), 0)

    def test_export_create_calls_mutation_and_stores_gids(self):
        """No external id → productSet CREATE, product + variant + inventoryItem
        + image GIDs stored, product published, published_at stamped."""
        fake = _FakeClient(product=self._product_node())
        self._patch_client(fake)
        line = self._make_line()

        result = line._process_outbound()
        self.assertEqual(result['actual_cost'], 10)

        # productSet was called with a CREATE input (no id) + the field set.
        set_calls = fake.op_calls('productSet')
        self.assertEqual(len(set_calls), 1)
        product_input = set_calls[0][1]['input']
        self.assertNotIn('id', product_input)
        self.assertEqual(product_input['title'], 'Merino Wool Beanie')
        self.assertEqual(product_input['status'], 'ACTIVE')
        self.assertEqual(len(product_input['variants']), 2)
        self.assertEqual(len(product_input['productOptions']), 1)
        # SKU + tracked live under inventoryItem (schema-correct placement).
        skus = {v['inventoryItem']['sku'] for v in product_input['variants']}
        self.assertEqual(skus, {'BEANIE-CHR', 'BEANIE-OAT'})
        self.assertTrue(all(v['inventoryItem']['tracked'] for v in product_input['variants']))
        # Image file included from image_1920.
        self.assertTrue(product_input.get('files'))

        # Product GID stored on template + external.id.
        self.template.invalidate_recordset()
        self.assertEqual(self.template.luumos_shopify_external_id, PRODUCT_GID)
        self.assertEqual(
            self.ExternalId._luumos_shopify_resolve(self.instance, 'product', PRODUCT_GID),
            self.template,
        )
        # Both variants mapped back + inventoryItem GID captured.
        chr_variant = self.ExternalId._luumos_shopify_resolve(
            self.instance, 'variant', VARIANT_GIDS['BEANIE-CHR'])
        self.assertTrue(chr_variant)
        self.assertEqual(chr_variant.default_code, 'BEANIE-CHR')
        self.assertEqual(chr_variant.luumos_shopify_inventory_item_id, INV_GIDS['BEANIE-CHR'])
        # inventory_level reverse-mapping written (mirror of the import).
        self.assertEqual(
            self.ExternalId._luumos_shopify_resolve(
                self.instance, 'inventory_level', INV_GIDS['BEANIE-CHR']),
            chr_variant,
        )
        # Featured media GID stored.
        self.assertEqual(
            self.ExternalId._luumos_shopify_lookup(
                self.instance, 'product.template', self.template.id, 'image'),
            MEDIA_GID,
        )
        # Published to Online Store + published_at stamped.
        self.assertEqual(len(fake.op_calls('publications')), 1)
        publish_calls = fake.op_calls('publishablePublish')
        self.assertEqual(len(publish_calls), 1)
        self.assertEqual(publish_calls[0][1]['input'], [{'publicationId': PUBLICATION_GID}])
        self.assertTrue(self.template.luumos_shopify_published_at)

    def test_draft_status_is_sent_in_product_set_input(self):
        """luumos_shopify_status='draft' → ProductSetInput carries status DRAFT.

        The status field itself was never the bug — this pins the contract so a
        regression on the input build is caught: DRAFT (and ARCHIVED) must reach
        productSet verbatim, never be coerced back to ACTIVE."""
        self.template.write({'luumos_shopify_status': 'draft'})
        line = self._make_line()
        product_input = line._luumos_shopify_build_product_set_input(self.template, False)
        self.assertEqual(product_input['status'], 'DRAFT')

        self.template.write({'luumos_shopify_status': 'archived'})
        product_input = line._luumos_shopify_build_product_set_input(self.template, False)
        self.assertEqual(product_input['status'], 'ARCHIVED')

    def test_draft_export_is_not_published(self):
        """A DRAFT export must NOT be force-published to the Online Store.

        Root cause: the publish step ignored product status, so a
        draft product got published (appearing live on the storefront). It is
        now gated on ACTIVE status — productSet still runs, publish does not."""
        self.template.write({'luumos_shopify_status': 'draft'})
        fake = _FakeClient(product=self._product_node_status('DRAFT'))
        self._patch_client(fake)
        line = self._make_line()

        result = line._process_outbound()
        self.assertEqual(result['actual_cost'], 10)

        # productSet ran and carried DRAFT...
        set_calls = fake.op_calls('productSet')
        self.assertEqual(len(set_calls), 1)
        self.assertEqual(set_calls[0][1]['input']['status'], 'DRAFT')
        # ...but the product was NOT published/activated (no publications lookup,
        # no publishablePublish) and published_at was never stamped.
        self.assertFalse(fake.op_calls('publications'))
        self.assertFalse(fake.op_calls('publishablePublish'))
        self.template.invalidate_recordset()
        self.assertFalse(self.template.luumos_shopify_published_at)

    def test_archived_export_is_not_published(self):
        """An ARCHIVED export is likewise never published."""
        self.template.write({'luumos_shopify_status': 'archived'})
        fake = _FakeClient(product=self._product_node_status('ARCHIVED'))
        self._patch_client(fake)
        line = self._make_line()

        line._process_outbound()

        self.assertFalse(fake.op_calls('publishablePublish'))

    def test_active_export_is_still_published(self):
        """The happy path is unchanged: an ACTIVE created product IS published."""
        fake = _FakeClient(product=self._product_node_status('ACTIVE'))
        self._patch_client(fake)
        line = self._make_line()

        line._process_outbound()

        self.assertEqual(len(fake.op_calls('publishablePublish')), 1)
        self.template.invalidate_recordset()
        self.assertTrue(self.template.luumos_shopify_published_at)

    def test_tags_are_exported_when_luumos_shopify_tags_populated(self):
        """luumos_shopify_tags (many2many luumos.shopify.tag) → ProductSetInput.tags as the tag
        names; an empty relation leaves the key off entirely.

        luumos_shopify_tags is a relational m2m to luumos.shopify.tag rather
        than a comma-separated Char. The export maps the linked tags' names."""
        Tag = self.env['luumos.shopify.tag']
        foo, bar = Tag.create([{'name': 'foo'}, {'name': 'bar'}])
        self.template.write({'luumos_shopify_tags': [(6, 0, (foo | bar).ids)]})
        line = self._make_line()
        product_input = line._luumos_shopify_build_product_set_input(self.template, False)
        self.assertEqual(sorted(product_input['tags']), ['bar', 'foo'])

        # No linked tags → no tags key at all (nothing to sync).
        self.template.write({'luumos_shopify_tags': [(5, 0, 0)]})
        product_input = line._luumos_shopify_build_product_set_input(self.template, False)
        self.assertNotIn('tags', product_input)

    def test_import_tags_populate_m2m_without_dupes(self):
        """Shopify `tags` (list or CSV) → the m2m via luumos.shopify.tag._luumos_shopify_get_or_create,
        with no duplicate luumos.shopify.tag records even across casing / repeats."""
        line = self._make_line()

        # GraphQL list shape, with a case-variant + a repeat that must collapse.
        cmds = line._luumos_shopify_import_tag_commands(['Sale', 'sale', 'New', ' New '])
        self.assertEqual(cmds[0][0], 6)
        tags = self.env['luumos.shopify.tag'].browse(cmds[0][2])
        self.assertEqual({t.name.lower() for t in tags}, {'sale', 'new'})
        self.assertEqual(len(tags), 2)

        # Webhook CSV shape resolves to the SAME records (no new rows minted).
        Tag = self.env['luumos.shopify.tag']
        before = Tag.search_count([])
        cmds2 = line._luumos_shopify_import_tag_commands('Sale, New')
        self.assertEqual(set(cmds2[0][2]), set(tags.ids))
        self.assertEqual(Tag.search_count([]), before)

        # Empty / falsy → a clear command that mirrors "no tags on Shopify".
        self.assertEqual(line._luumos_shopify_import_tag_commands([]), [(6, 0, [])])
        self.assertEqual(line._luumos_shopify_import_tag_commands(None), [(6, 0, [])])

    def test_multi_attribute_options_and_option_values(self):
        """A template WITH a variant-defining attribute maps each axis onto
        productOptions and every variant carries the aligned optionValues."""
        line = self._make_line()
        product_input = line._luumos_shopify_build_product_set_input(self.template, False)

        # One product option ("Beanie Colour") covering both values.
        self.assertEqual(len(product_input['productOptions']), 1)
        option = product_input['productOptions'][0]
        self.assertEqual(option['name'], 'Beanie Colour')
        self.assertEqual(
            {v['name'] for v in option['values']}, {'Charcoal', 'Oatmeal'},
        )
        # Every variant carries optionValues aligned to that option by optionName.
        self.assertEqual(len(product_input['variants']), 2)
        for variant in product_input['variants']:
            self.assertTrue(variant['optionValues'])
            for ov in variant['optionValues']:
                self.assertEqual(ov['optionName'], 'Beanie Colour')
                self.assertIn(ov['name'], {'Charcoal', 'Oatmeal'})

    def test_mono_variant_gets_default_title_option(self):
        """A template with NO variant-defining attribute must still emit a single
        Title/Default Title product option AND a matching optionValues on its one
        variant — the previously-missing optionValues that crashed productSet."""
        queue = self.env['luumos.shopify.product.queue'].create({
            'luumos_shopify_instance_id': self.instance.id,
        })
        line = self.env['luumos.shopify.product.queue.line'].create({
            'luumos_shopify_queue_id': queue.id,
            'luumos_shopify_instance_id': self.instance.id,
            'entity_type': 'product',
            'direction': 'outbound',
            'res_model': 'product.template',
            'res_id': self.simple_template.id,
        })
        product_input = line._luumos_shopify_build_product_set_input(self.simple_template, False)

        # Exactly one default option on the product.
        self.assertEqual(product_input['productOptions'], [{
            'name': 'Title',
            'values': [{'name': 'Default Title'}],
        }])
        # Single variant carries the aligned default optionValues (never null).
        self.assertEqual(len(product_input['variants']), 1)
        self.assertEqual(
            product_input['variants'][0]['optionValues'],
            [{'optionName': 'Title', 'name': 'Default Title'}],
        )

    def test_export_update_passes_existing_gid(self):
        """Existing external id → productSet UPDATE (input carries the GID)."""
        self.template.write({'luumos_shopify_external_id': PRODUCT_GID})
        self.ExternalId._luumos_shopify_set(self.instance, self.template, 'product', PRODUCT_GID)

        fake = _FakeClient(product=self._product_node(published_at='2026-07-01T10:00:00Z'))
        self._patch_client(fake)
        line = self._make_line(external_id=PRODUCT_GID)

        line._process_outbound()

        product_input = fake.op_calls('productSet')[0][1]['input']
        self.assertEqual(product_input['id'], PRODUCT_GID)

    def test_export_is_idempotent(self):
        """Re-running create-then-export produces no duplicate mappings."""
        fake = _FakeClient(product=self._product_node())
        self._patch_client(fake)

        self._make_line()._process_outbound()
        self._make_line(external_id=PRODUCT_GID)._process_outbound()

        product_rows = self.ExternalId.search([
            ('luumos_shopify_instance_id', '=', self.instance.id),
            ('external_type', '=', 'product'),
        ])
        variant_rows = self.ExternalId.search([
            ('luumos_shopify_instance_id', '=', self.instance.id),
            ('external_type', '=', 'variant'),
        ])
        self.assertEqual(len(product_rows), 1)
        self.assertEqual(len(variant_rows), 2)

    def test_validation_user_errors_raise(self):
        """productSet validation userErrors → ShopifyAPIError (non-transient)."""
        fake = _FakeClient(product=None, product_errors=[
            {'field': ['input', 'title'], 'message': 'Title cannot be blank', 'code': 'BLANK'},
        ])
        self._patch_client(fake)
        line = self._make_line()

        with self.assertRaises(ShopifyAPIError):
            line._process_outbound()
        # Nothing published when the mutation itself failed.
        self.assertFalse(fake.op_calls('publishablePublish'))

    def test_transient_user_errors_raise_transient(self):
        """A throttle-flavoured userError → ShopifyTransientError (retryable)."""
        fake = _FakeClient(product=None, product_errors=[
            {'field': None, 'message': 'Throttled, please try again', 'code': 'THROTTLED'},
        ])
        self._patch_client(fake)
        line = self._make_line()

        with self.assertRaises(ShopifyTransientError):
            line._process_outbound()

    def test_publish_failure_is_swallowed(self):
        """A publish transport failure must NOT fail the export."""
        fake = _FakeClient(product=self._product_node(), publish_raises=True)
        self._patch_client(fake)
        line = self._make_line()

        result = line._process_outbound()
        # Export still succeeded: product GID stored, no exception raised.
        self.assertEqual(result['actual_cost'], 10)
        self.template.invalidate_recordset()
        self.assertEqual(self.template.luumos_shopify_external_id, PRODUCT_GID)
        # Publish failed → published_at NOT stamped.
        self.assertFalse(self.template.luumos_shopify_published_at)

    def test_variant_file_is_mirrored_into_product_files(self):
        """A variant carrying its OWN image must have its file.originalSource
        ALSO present in the product-level files[] set — productSet rejects an
        orphan variant file with "File original source missing from the product
        files input". Assert the merge de-dupes and leaves no orphan.

        Network-free: the client answers stagedUploadsCreate with a distinct
        resourceUrl per filename and the multipart POST is stubbed True, so
        _luumos_shopify_build_product_set_input builds real FileSetInput dicts without any
        network."""
        # A distinct 2x2 red PNG so the variant image differs from the template
        # image (else the variant file is skipped as a duplicate upload).
        red_png = (
            b'iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAYAAABytg0kAAAAEklEQVR4nGP8'
            b'z8Dwn4EIwDiqEF0RAF9zAv9V4B7BAAAAAElFTkSuQmCC'
        )
        variant = self.template.product_variant_ids[:1]
        variant.image_variant_1920 = red_png

        fake = _StagingClient(product=self._product_node())
        self._patch_client(fake)
        # Stub the module-level multipart POST so staging "succeeds" offline.
        self.patch(pq_mod, '_luumos_shopify_post_staged_upload', lambda *a, **k: True)
        line = self._make_line()

        product_input = line._luumos_shopify_build_product_set_input(self.template, False)

        product_files = product_input.get('files') or []
        product_sources = [
            f['originalSource'] for f in product_files if f.get('originalSource')
        ]
        product_source_set = set(product_sources)
        # The template image is staged at the product level...
        self.assertTrue(any('template-' in s for s in product_sources))
        # ...and exactly one variant carries its OWN (distinct) file.
        variant_files = [
            v['file'] for v in product_input['variants'] if v.get('file')
        ]
        self.assertEqual(len(variant_files), 1)
        variant_source = variant_files[0]['originalSource']
        self.assertIn('variant-', variant_source)

        # INVARIANT (the fix): every variant file.originalSource is ALSO a
        # product-level file originalSource — no orphan variant file.
        for vfile in variant_files:
            self.assertIn(vfile['originalSource'], product_source_set)
        # The distinct variant source was specifically merged into product files.
        self.assertIn(variant_source, product_source_set)
        # De-dupe: the merged variant source appears exactly once in files[].
        self.assertEqual(product_sources.count(variant_source), 1)

    def test_variant_file_over_image_cap_is_dropped_not_orphaned(self):
        """If declaring a variant file at product level would exceed the shared
        image cap, the variant reference is DROPPED (never left orphaned).

        We shrink the cap to 1 so the single template image fills it; the
        variant's own file can then no longer be mirrored into product files, so
        _luumos_shopify_merge_variant_files must strip the variant `file` rather than emit
        an orphan that productSet would reject."""
        red_png = (
            b'iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAYAAABytg0kAAAAEklEQVR4nGP8'
            b'z8Dwn4EIwDiqEF0RAF9zAv9V4B7BAAAAAElFTkSuQmCC'
        )
        variant = self.template.product_variant_ids[:1]
        variant.image_variant_1920 = red_png

        fake = _StagingClient(product=self._product_node())
        self._patch_client(fake)
        self.patch(pq_mod, '_luumos_shopify_post_staged_upload', lambda *a, **k: True)
        # Cap of 1: the template image alone exhausts the shared budget.
        self.patch(pq_mod, '_LUUMOS_SHOPIFY_MAX_EXPORT_IMAGES', 1)
        line = self._make_line()

        product_input = line._luumos_shopify_build_product_set_input(self.template, False)

        product_files = product_input.get('files') or []
        product_source_set = {
            f['originalSource'] for f in product_files if f.get('originalSource')
        }
        self.assertEqual(len(product_files), 1)
        # No variant carries a file (it was dropped with its would-be orphan).
        for variant_input in product_input['variants']:
            self.assertNotIn('file', variant_input)
        # And no product file references the (unstaged-at-product-level) variant.
        self.assertFalse(any('variant-' in s for s in product_source_set))


@tagged('post_install', '-at_install')
class TestLuumosShopifyProductSyncActions(TransactionCase):
    """"Shopify: Sync Template" / "Shopify: Sync Variant" gear-menu actions
    (18.0.2.43.0): manual outbound lines, queued notes, outcome on the chatter.

    Own fixture WITHOUT an image so the class runs where the local PIL rejects
    the export fixture's 1×1 PNG; the export itself is covered above."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Sync Actions Test Shop',
            'company_id': cls.env.company.id,
            'luumos_shopify_shop_domain': 'sync-actions-test.myshopify.com',
            'state': 'active',
        })
        attr = cls.env['product.attribute'].create({'name': 'Beanie Colour'})
        values = cls.env['product.attribute.value'].create([
            {'name': 'Charcoal', 'attribute_id': attr.id},
            {'name': 'Oatmeal', 'attribute_id': attr.id},
        ])
        cls.template = cls.env['product.template'].create({
            'name': 'Merino Wool Beanie',
            'list_price': 39.0,
            'luumos_shopify_status': 'active',
            'attribute_line_ids': [(0, 0, {
                'attribute_id': attr.id,
                'value_ids': [(6, 0, values.ids)],
            })],
        })
        by_name = {
            v.product_template_variant_value_ids.name: v
            for v in cls.template.product_variant_ids
        }
        by_name['Charcoal'].default_code = 'BEANIE-CHR'
        by_name['Oatmeal'].default_code = 'BEANIE-OAT'
        cls.simple_template = cls.env['product.template'].create({
            'name': 'Plain Tote Bag', 'list_price': 12.0, 'luumos_shopify_status': 'active',
        })
        cls.simple_template.product_variant_ids.default_code = 'TOTE-1'

    def _make_line(self):
        queue = self.env['luumos.shopify.product.queue'].create({
            'luumos_shopify_instance_id': self.instance.id, 'trigger_source': 'cron',
        })
        return self.env['luumos.shopify.product.queue.line'].create({
            'luumos_shopify_queue_id': queue.id,
            'luumos_shopify_instance_id': self.instance.id,
            'entity_type': 'product',
            'direction': 'outbound',
            'res_model': 'product.template',
            'res_id': self.template.id,
        })

    def _product_node(self):
        nodes = []
        for variant in self.template.product_variant_ids:
            sku = variant.default_code
            nodes.append({
                'id': VARIANT_GIDS[sku], 'sku': sku, 'barcode': None,
                'selectedOptions': [{'name': 'Beanie Colour',
                                     'value': variant.product_template_variant_value_ids.name}],
                'inventoryItem': {'id': INV_GIDS[sku], 'sku': sku},
                'media': {'nodes': []},
            })
        return {'id': PRODUCT_GID, 'handle': 'merino-wool-beanie', 'status': 'ACTIVE',
                'publishedAt': None, 'variants': {'nodes': nodes}, 'media': {'nodes': []}}

    def _notes(self, record):
        return record.message_ids.filtered(lambda m: m.message_type == 'comment')

    def test_sync_template_action_enqueues_manual_line_and_posts_chatter(self):
        before = self._notes(self.template)
        action = self.template.action_luumos_shopify_export_to_shopify()
        line = self.env['luumos.shopify.product.queue.line'].browse(action['res_id'])
        self.assertEqual(action['view_mode'], 'form')
        self.assertEqual(line.direction, 'outbound')
        self.assertEqual((line.res_model, line.res_id), ('product.template', self.template.id))
        self.assertEqual(line.luumos_shopify_queue_id.trigger_source, 'manual')
        new_notes = self._notes(self.template) - before
        self.assertEqual(len(new_notes), 1)
        self.assertIn('Shopify template sync queued', new_notes.body)
        self.assertIn('create on Shopify', new_notes.body)
        # A second click while the line is pending dedups onto the same line.
        action2 = self.template.action_luumos_shopify_export_to_shopify()
        self.assertEqual(action2['res_id'], line.id)

    def test_sync_variant_action_collapses_onto_parent_template(self):
        variants = self.template.product_variant_ids
        before_t = self._notes(self.template)
        action = variants.action_luumos_shopify_sync_variant()
        line = self.env['luumos.shopify.product.queue.line'].browse(action['res_id'])
        self.assertEqual(line.res_id, self.template.id)
        self.assertEqual(sorted(line._luumos_shopify_payload_dict()['variant_skus']),
                         ['BEANIE-CHR', 'BEANIE-OAT'])
        self.assertIn('Shopify variant sync queued for', (self._notes(self.template) - before_t).body)
        for variant in variants:
            self.assertIn('Shopify variant sync queued', self._notes(variant)[:1].body)
        # Two templates' variants → two lines, opened as a list.
        both = variants | self.simple_template.product_variant_ids
        action = both.action_luumos_shopify_sync_variant()
        self.assertEqual(action['view_mode'], 'list,form')
        self.assertEqual(len(action['domain'][0][2]), 2)

    def test_manual_outbound_outcome_lands_on_template_chatter(self):
        line = self.template.action_luumos_shopify_export_to_shopify()
        line = self.env['luumos.shopify.product.queue.line'].browse(line['res_id'])
        fake = _FakeClient(product=self._product_node())
        self.patch(type(self.instance), '_luumos_shopify_get_client', lambda self: fake)
        before = self._notes(self.template)
        line._luumos_shopify_mark_done(line._process_outbound())
        done = self._notes(self.template) - before
        self.assertEqual(len(done), 1)
        self.assertIn('Shopify sync done', done.body)
        self.assertIn('Created product "Merino Wool Beanie"', done.body)
        # And a failure reports too.
        line2 = self._make_line()  # NOT manual: a hook/cron line stays quiet
        line2._luumos_shopify_mark_retry('boom', retryable=False)
        self.assertEqual(len(self._notes(self.template) - before), 1)
        line.write({'state': 'pending'})
        line._luumos_shopify_mark_retry('productSet userErrors: boom', retryable=False)
        failed = self._notes(self.template) - before - done
        self.assertEqual(len(failed), 1)
        self.assertIn('FAILED', failed.body)

    def test_barcode_write_on_linked_variant_enqueues_export(self):
        """A barcode write on a Shopify-LINKED variant enqueues one outbound
        product line, like a SKU write: GTINs allocated in Odoo (gs1_gtin_connector)
        must reach the Shopify variant. Same gates as the SKU hook; an inbound
        write (`luumos_shopify_skip_outbound`) never ping-pongs; an unrelated write on
        the variant does not enqueue."""
        Param = self.env['ir.config_parameter'].sudo()
        QueueLine = self.env['luumos.shopify.product.queue.line']
        self.template.luumos_shopify_external_id = PRODUCT_GID
        self.template.luumos_shopify_instance_id = self.instance.id
        variant = self.template.product_variant_ids[0]
        variant.luumos_shopify_external_id = VARIANT_GIDS[variant.default_code]
        domain = [
            ('res_model', '=', 'product.template'),
            ('res_id', '=', self.template.id),
            ('direction', '=', 'outbound'),
        ]

        Param.set_param('shopify_connector_by_luumos.sync_product', '')
        variant.barcode = '9999999900013'
        self.assertEqual(QueueLine.search_count(domain), 0,
                         'barcode export must not enqueue while sync_product is off.')

        Param.set_param('shopify_connector_by_luumos.sync_product', '1')
        variant.with_context(luumos_shopify_skip_outbound=True).barcode = '9999999900020'
        self.assertEqual(QueueLine.search_count(domain), 0,
                         'an inbound barcode write must not re-export.')

        variant.weight = 0.4
        self.assertEqual(QueueLine.search_count(domain), 0,
                         'a write without SKU or barcode must not enqueue.')

        variant.barcode = '9999999900037'
        lines = QueueLine.search(domain)
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines.res_id, self.template.id)

        # the payload the queue builds for that variant carries the new barcode
        variant_input = QueueLine._luumos_shopify_build_variant_set_input(variant, True)
        self.assertEqual(variant_input.get('barcode'), '9999999900037')
