# -*- coding: utf-8 -*-
"""The product -> Shopify variant GID resolution.

A product this connector synced itself gets a ``luumos.shopify.external.id`` mapper row.
A product whose GID was set directly does NOT — it keeps its GID on
``product.product.luumos_shopify_external_id``. Three call sites used to read only the
mapper, so for such a product they concluded "unmapped": the replacement
wizard froze ``variant_gid=False`` into its payload (dead-lettering the queue
line and burning all 8 attempts, since the payload never changes),
and the order export silently dropped the line instead.

``luumos.shopify.external.id._luumos_shopify_variant_gid`` is now the single answer to that
question, and the replacement handler re-resolves at RUN time so a line that
was enqueued before the product was mapped can be replayed.
"""
import json

from odoo.tests import TransactionCase, tagged

ORDER_GID = 'gid://shopify/Order/9301'
MAPPED_GID = 'gid://shopify/ProductVariant/5301'
FIELD_GID = 'gid://shopify/ProductVariant/5302'


@tagged('post_install', '-at_install')
class TestLuumosShopifyVariantGidResolution(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Variant GID Test Shop',
            'company_id': cls.env.company.id,
            'luumos_shopify_shop_domain': 'variant-gid-test.myshopify.com',
            'luumos_shopify_currency_code': 'CHF',
        })
        cls.Mapper = cls.env['luumos.shopify.external.id']

    def _product(self, name, **vals):
        return self.env['product.product'].create(dict({
            'name': name, 'type': 'consu', 'list_price': 10.0,
        }, **vals))

    # --- the resolver itself ------------------------------------------- #

    def test_a_mapped_product_resolves_from_the_mapper(self):
        product = self._product('Mapped')
        self.Mapper._luumos_shopify_set(self.instance, product, 'variant', MAPPED_GID)
        self.assertEqual(
            self.Mapper._luumos_shopify_variant_gid(self.instance, product), MAPPED_GID)

    def test_a_migrated_product_resolves_from_the_field(self):
        """The imported-GID case: GID on the product, no mapper row. This is
        the one that reported "unmapped" and broke the replacement."""
        product = self._product('Migrated', luumos_shopify_external_id=FIELD_GID)
        self.assertEqual(
            self.Mapper._luumos_shopify_variant_gid(self.instance, product), FIELD_GID)

    def test_the_mapper_wins_over_the_field(self):
        """The field is not instance-scoped, so wherever an instance-scoped
        mapper row exists it must be the answer."""
        product = self._product('Both', luumos_shopify_external_id=FIELD_GID)
        self.Mapper._luumos_shopify_set(self.instance, product, 'variant', MAPPED_GID)
        self.assertEqual(
            self.Mapper._luumos_shopify_variant_gid(self.instance, product), MAPPED_GID)

    def test_an_unsynced_product_resolves_to_false(self):
        """Shipping / discount products have no variant anywhere, and must
        still come back False rather than something truthy."""
        self.assertFalse(
            self.Mapper._luumos_shopify_variant_gid(self.instance, self._product('Unsynced')))
        self.assertFalse(self.Mapper._luumos_shopify_variant_gid(
            self.instance, self.env['product.product']))

    # --- the replacement handler's run-time re-resolution --------------- #

    def _replacement_line(self, product, variant_gid=False):
        order = self.env['sale.order'].create({
            'partner_id': self.env['res.partner'].create({'name': 'GID Test'}).id,
        })
        sol = self.env['sale.order.line'].create({
            'order_id': order.id, 'product_id': product.id, 'product_uom_qty': 1,
        })
        queue = self.env['luumos.shopify.order.replacement.queue'].create({
            'luumos_shopify_instance_id': self.instance.id, 'trigger_source': 'manual',
        })
        return self.env['luumos.shopify.order.replacement.queue.line'].create({
            'luumos_shopify_queue_id': queue.id,
            'luumos_shopify_instance_id': self.instance.id,
            'entity_type': 'order_replacement',
            'direction': 'outbound',
            'res_model': 'sale.order',
            'res_id': order.id,
            'external_id': ORDER_GID,
            'source_event_id': 'gid-test-%s' % sol.id,
            'idempotency_key': 'gid-test-key-%s' % sol.id,
            'payload': json.dumps({'lines': [
                {'sale_line_id': sol.id, 'variant_gid': variant_gid, 'quantity': 1},
            ]}),
        }), sol

    def test_a_frozen_false_is_re_resolved_at_run_time(self):
        """The dead-lettered shape: the payload snapshot says False,
        but the product does carry a GID. A replay must now succeed instead of
        re-reading the same False forever."""
        product = self._product('Late mapped', luumos_shopify_external_id=FIELD_GID)
        line, _sol = self._replacement_line(product, variant_gid=False)
        payload = json.loads(line.payload)
        self.assertEqual(
            line._luumos_shopify_line_variant_gid(payload['lines'][0]), FIELD_GID)

    def test_the_payload_snapshot_is_preferred_when_present(self):
        product = self._product('Snapshotted', luumos_shopify_external_id=FIELD_GID)
        line, _sol = self._replacement_line(product, variant_gid=MAPPED_GID)
        payload = json.loads(line.payload)
        self.assertEqual(
            line._luumos_shopify_line_variant_gid(payload['lines'][0]), MAPPED_GID)

    def test_a_truly_unmapped_product_raises_naming_the_product(self):
        """Still a hard failure when Shopify knows the product nowhere — but
        the error has to say WHICH product, or it is unactionable."""
        product = self._product('Never synced')
        line, _sol = self._replacement_line(product, variant_gid=False)
        payload = json.loads(line.payload)
        with self.assertRaises(ValueError) as caught:
            line._luumos_shopify_line_variant_gid(payload['lines'][0])
        self.assertIn('Never synced', str(caught.exception))

    # --- the order export's silent skip -------------------------------- #

    def test_the_order_export_no_longer_drops_a_migrated_product(self):
        """The same root cause, but silent: the export skipped any line whose
        product had no mapper row, so such a product never reached Shopify
        and nothing reported it."""
        product = self._product('Export migrated', luumos_shopify_external_id=FIELD_GID)
        self.assertEqual(
            self.Mapper._luumos_shopify_variant_gid(self.instance, product), FIELD_GID,
            'the export builder skips exactly when this is falsy')
