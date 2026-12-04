# -*- coding: utf-8 -*-
"""Outbound tests for the ORDER EXPORT path.

A product added to a Shopify-linked Odoo order is pushed onto the Shopify order
via an order edit — begin → addVariant → commit — and the committed LineItem GID
is written back onto the added ``sale.order.line.luumos_shopify_line_id``. Unlike the
free-replacement flow, the added product is CHARGED, so NO 100% line-item
discount is applied (assert no ``orderEditAddLineItemDiscount`` call).

Network-free: the instance's ``_luumos_shopify_get_client`` is patched to a fake whose
``execute`` records the (query, variables) and returns canned successes, keyed by
the operation name in the query. The un-exported line is matched to a Shopify
variant GID through a real ``luumos.shopify.external.id`` ('variant') mapping.
"""

from odoo.exceptions import UserError
from odoo.tests import TransactionCase, tagged

ORDER_GID = 'gid://shopify/Order/9100'
VARIANT_GID = 'gid://shopify/ProductVariant/5100'
MAPPED_LINE_ITEM_GID = 'gid://shopify/LineItem/7100'
NEW_LINE_ITEM_GID = 'gid://shopify/LineItem/7199'


class _FakeEditClient:
    """Fakes the order-edit sequence, dispatching on the operation in the query.

    STATEFUL on purpose: the order's line items are what Shopify holds *right
    now*, so a line-items read BEFORE the commit does not see the line the
    commit is about to create. The export reads them twice for different
    reasons — once to find out whether Shopify already has the variant, once
    after the commit to map the new line item back — and a fake that answered
    both the same way would hide the difference.
    """

    def __init__(self, pre_existing=None, committed=False):
        self.calls = []
        self.committed = committed
        self.commit_raises = None
        # What the Shopify order holds before this client edits anything.
        self.nodes = list(pre_existing) if pre_existing is not None else [
            {'id': MAPPED_LINE_ITEM_GID, 'quantity': 1, 'sku': 'OLD',
             'variant': {'id': 'gid://shopify/ProductVariant/5000'}},
        ]
        if committed:
            self.nodes.append(self._new_node())

    @staticmethod
    def _new_node():
        return {'id': NEW_LINE_ITEM_GID, 'quantity': 2, 'sku': 'NEW',
                'variant': {'id': VARIANT_GID}}

    def execute(self, query, variables=None, **kwargs):
        self.calls.append((query, variables))
        if 'orderEditBegin' in query:
            return {'data': {'orderEditBegin': {
                'calculatedOrder': {'id': 'gid://shopify/CalculatedOrder/1'},
                'userErrors': [],
            }}}
        if 'orderEditAddVariant' in query:
            return {'data': {'orderEditAddVariant': {
                'calculatedLineItem': {'id': 'gid://shopify/CalculatedLineItem/1'},
                'calculatedOrder': {'id': 'gid://shopify/CalculatedOrder/1'},
                'userErrors': [],
            }}}
        if 'orderEditAddLineItemDiscount' in query:
            # Should NEVER be reached on the export path — the product is charged.
            raise AssertionError('order export must not apply a line-item discount')
        if 'orderEditCommit' in query:
            # Shopify applies the edit, THEN answers. `commit_raises` models the
            # answer going missing — a timeout, a 5xx, a dropped connection —
            # with the edit already applied.
            self.committed = True
            self.nodes.append(self._new_node())
            if self.commit_raises:
                raise self.commit_raises
            return {'data': {'orderEditCommit': {
                'order': {'id': ORDER_GID},
                'userErrors': [],
            }}}
        # ORDER_LINE_ITEMS read — whatever the order holds at this moment.
        return {'data': {'order': {
            'id': ORDER_GID,
            'lineItems': {'nodes': list(self.nodes)},
        }}}


@tagged('post_install', '-at_install')
class TestLuumosShopifyOrderExportOutbound(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Export Test Shop',
            'company_id': cls.env.company.id,
            'luumos_shopify_shop_domain': 'export-test.myshopify.com',
            'state': 'active',
        })
        cls.partner = cls.env['res.partner'].create({'name': 'Export Customer'})
        # An already-exported product (line carries a luumos_shopify_line_id) and a freshly
        # added one (no luumos_shopify_line_id) that must reach Shopify.
        cls.product_old = cls.env['product.product'].create({
            'name': 'Old Widget', 'type': 'consu',
        })
        cls.product_new = cls.env['product.product'].create({
            'name': 'Added Widget', 'type': 'consu',
        })
        cls.order = cls.env['sale.order'].create({
            'partner_id': cls.partner.id,
            'luumos_shopify_instance_id': cls.instance.id,
            'luumos_shopify_external_id': ORDER_GID,
        })
        cls.old_line = cls.env['sale.order.line'].create({
            'order_id': cls.order.id,
            'product_id': cls.product_old.id,
            'product_uom_qty': 1.0,
            'luumos_shopify_line_id': MAPPED_LINE_ITEM_GID,
        })
        cls.new_line = cls.env['sale.order.line'].create({
            'order_id': cls.order.id,
            'product_id': cls.product_new.id,
            'product_uom_qty': 2.0,
        })
        # The added product resolves to a Shopify variant GID.
        cls.env['luumos.shopify.external.id'].sudo()._luumos_shopify_set(
            cls.instance, cls.product_new, 'variant', VARIANT_GID)
        cls.queue = cls.env['luumos.shopify.order.queue'].create({
            'luumos_shopify_instance_id': cls.instance.id,
        })

    def _make_line(self):
        return self.env['luumos.shopify.order.queue.line'].create({
            'luumos_shopify_queue_id': self.queue.id,
            'luumos_shopify_instance_id': self.instance.id,
            'entity_type': 'order',
            'direction': 'outbound',
            'res_model': 'sale.order',
            'res_id': self.order.id,
            'external_id': ORDER_GID,
        })

    def _patch_client(self, **kwargs):
        fake = _FakeEditClient(**kwargs)
        self.patch(type(self.instance), '_luumos_shopify_get_client', lambda inst: fake)
        return fake

    def test_runs_edit_without_discount_and_writes_back(self):
        line = self._make_line()
        fake = self._patch_client()
        result = line._process_outbound()

        ops = [q for q, _v in fake.calls]
        self.assertTrue(any('orderEditBegin' in q for q in ops))
        self.assertTrue(any('orderEditAddVariant' in q for q in ops))
        self.assertTrue(any('orderEditCommit' in q for q in ops))
        # CHARGED — no discount mutation on the export path.
        self.assertFalse(any('orderEditAddLineItemDiscount' in q for q in ops))
        # line-items read (does Shopify already have it?) → begin → addVariant
        # → commit → line-items re-read (5 calls, no discount).
        self.assertEqual(len(fake.calls), 5)

        # Only the UN-mapped line was added, carrying its variant GID + quantity.
        add = next(v for q, v in fake.calls if 'orderEditAddVariant' in q)
        self.assertEqual(add['variantId'], VARIANT_GID)
        self.assertEqual(add['quantity'], 2)

        commit = next(v for q, v in fake.calls if 'orderEditCommit' in q)
        self.assertFalse(commit['notifyCustomer'])

        # The committed LineItem GID was written back onto the added sale line;
        # the already-mapped line is untouched.
        self.assertEqual(self.new_line.luumos_shopify_line_id, NEW_LINE_ITEM_GID)
        self.assertEqual(self.old_line.luumos_shopify_line_id, MAPPED_LINE_ITEM_GID)
        self.assertTrue(line.luumos_shopify_order_edit_committed)
        self.assertEqual(result['actual_cost'], 10)
        self.assertIn('Exported 1 line', result['summary'])

    def test_all_lines_mapped_is_clean_noop(self):
        # Map the added line too → nothing left to export.
        self.new_line.luumos_shopify_line_id = 'gid://shopify/LineItem/already'
        line = self._make_line()
        fake = self._patch_client()
        result = line._process_outbound()
        self.assertEqual(len(fake.calls), 0)
        self.assertEqual(result['actual_cost'], 10)
        self.assertIn('No new line', result['summary'])

    def test_retry_after_commit_skips_edit_and_only_writes_back(self):
        line = self._make_line()
        # Simulate a line that committed on Shopify but failed write-back.
        line.luumos_shopify_order_edit_committed = True
        self.new_line.luumos_shopify_line_id = False
        fake = self._patch_client(committed=True)
        line._process_outbound()
        ops = [q for q, _v in fake.calls]
        self.assertFalse(any('orderEditBegin' in q for q in ops))
        self.assertFalse(any('orderEditCommit' in q for q in ops))
        # Only the ORDER_LINE_ITEMS re-read runs.
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(self.new_line.luumos_shopify_line_id, NEW_LINE_ITEM_GID)

    def test_sale_order_action_enqueues_one_outbound_line(self):
        lines_before = self.env['luumos.shopify.order.queue.line'].search_count([
            ('res_model', '=', 'sale.order'),
            ('res_id', '=', self.order.id),
            ('direction', '=', 'outbound'),
        ])
        action = self.order.action_luumos_shopify_export_order()
        line = self.env['luumos.shopify.order.queue.line'].browse(action['res_id'])
        self.assertEqual(line.direction, 'outbound')
        self.assertEqual(line.res_model, 'sale.order')
        self.assertEqual(line.res_id, self.order.id)
        self.assertEqual(line.external_id, ORDER_GID)
        lines_after = self.env['luumos.shopify.order.queue.line'].search_count([
            ('res_model', '=', 'sale.order'),
            ('res_id', '=', self.order.id),
            ('direction', '=', 'outbound'),
        ])
        self.assertEqual(lines_after, lines_before + 1)

    def test_manual_op_handler_enqueues_outbound_line(self):
        wizard = self.env['luumos.shopify.manual.operation.wizard'].create({
            'luumos_shopify_instance_id': self.instance.id,
            'operation': 'order',
            'direction': 'outbound',
            'order_export_ids': [(6, 0, self.order.ids)],
        })
        lines, summary = wizard._luumos_shopify_wizard_order_outbound(self.instance)
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines.direction, 'outbound')
        self.assertEqual(lines.res_id, self.order.id)
        self.assertEqual(lines.external_id, ORDER_GID)
        self.assertIn('Order export', summary)


@tagged('post_install', '-at_install')
class TestLuumosShopifyOrderExportSkipReporting(TransactionCase):
    """A line the export cannot push must SAY so.

    The first report of this problem was a summary reading "No new line(s) to
    export to Shopify order ..." while the newly added product was, in fact, not
    in Shopify. The underlying cause there was a variant-resolution bug, but
    the summary is the reason it took a round trip to find: the
    handler answered "nothing to do" to a question that was really "I could not
    do it". These tests pin the reporting, not the resolution.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Skip Report Shop',
            'company_id': cls.env.company.id,
            'luumos_shopify_shop_domain': 'skip-report.myshopify.com',
            'state': 'active',
        })
        cls.partner = cls.env['res.partner'].create({'name': 'Skip Customer'})
        cls.product_synced = cls.env['product.product'].create({
            'name': 'Synced Widget', 'type': 'consu',
        })
        cls.product_unsynced = cls.env['product.product'].create({
            'name': 'Never Synced Widget', 'type': 'consu',
        })
        cls.order = cls.env['sale.order'].create({
            'partner_id': cls.partner.id,
            'luumos_shopify_instance_id': cls.instance.id,
            'luumos_shopify_external_id': ORDER_GID,
        })
        cls.line_synced = cls.env['sale.order.line'].create({
            'order_id': cls.order.id,
            'product_id': cls.product_synced.id,
            'product_uom_qty': 2.0,
        })
        cls.line_unsynced = cls.env['sale.order.line'].create({
            'order_id': cls.order.id,
            'product_id': cls.product_unsynced.id,
            'product_uom_qty': 1.0,
        })
        cls.env['luumos.shopify.external.id'].sudo()._luumos_shopify_set(
            cls.instance, cls.product_synced, 'variant', VARIANT_GID)
        cls.queue = cls.env['luumos.shopify.order.queue'].create({
            'luumos_shopify_instance_id': cls.instance.id,
        })

    def _make_line(self):
        return self.env['luumos.shopify.order.queue.line'].create({
            'luumos_shopify_queue_id': self.queue.id,
            'luumos_shopify_instance_id': self.instance.id,
            'entity_type': 'order',
            'direction': 'outbound',
            'res_model': 'sale.order',
            'res_id': self.order.id,
            'external_id': ORDER_GID,
        })

    def _patch_client(self, **kwargs):
        fake = _FakeEditClient(**kwargs)
        self.patch(type(self.instance), '_luumos_shopify_get_client', lambda inst: fake)
        return fake

    def _logs(self):
        return self.env['luumos.shopify.log'].search([
            ('luumos_shopify_instance_id', '=', self.instance.id),
        ])

    # -- a partial export ------------------------------------------------- #

    def test_a_skipped_line_does_not_stop_the_exportable_one(self):
        line = self._make_line()
        fake = self._patch_client()
        line._process_outbound()
        # The synced product still reached Shopify.
        self.assertTrue(any('orderEditCommit' in q for q, _v in fake.calls))
        self.assertEqual(self.line_synced.luumos_shopify_line_id, NEW_LINE_ITEM_GID)
        self.assertFalse(self.line_unsynced.luumos_shopify_line_id)

    def test_the_summary_names_the_product_it_could_not_export(self):
        line = self._make_line()
        self._patch_client()
        result = line._process_outbound()
        self.assertIn('Exported 1 line', result['summary'])
        self.assertIn('1 line(s) skipped', result['summary'])
        self.assertIn('Never Synced Widget', result['summary'])

    # -- nothing exportable at all ---------------------------------------- #

    def test_nothing_exportable_is_not_reported_as_nothing_to_do(self):
        self.line_synced.luumos_shopify_line_id = 'gid://shopify/LineItem/already'
        line = self._make_line()
        fake = self._patch_client()
        result = line._process_outbound()
        # No Shopify call — there is nothing to add.
        self.assertEqual(len(fake.calls), 0)
        summary = result['summary']
        self.assertIn('Nothing exported', summary)
        self.assertIn('Never Synced Widget', summary)
        self.assertIn('Sync the product(s)', summary)
        # And explicitly NOT the reassuring wording.
        self.assertNotIn('No new line', summary)

    def test_every_line_already_on_shopify_stays_a_clean_noop(self):
        self.line_synced.luumos_shopify_line_id = 'gid://shopify/LineItem/already'
        self.line_unsynced.luumos_shopify_line_id = 'gid://shopify/LineItem/already2'
        logs_before = len(self._logs())
        line = self._make_line()
        fake = self._patch_client()
        result = line._process_outbound()
        self.assertEqual(len(fake.calls), 0)
        self.assertIn('No new line', result['summary'])
        self.assertIn('already on Shopify', result['summary'])
        # Nothing was held back, so nothing is logged.
        self.assertEqual(len(self._logs()), logs_before)

    # -- the Shopify log --------------------------------------------------- #

    def test_a_skip_writes_one_warning_log_naming_the_product(self):
        line = self._make_line()
        self._patch_client()
        line._process_outbound()
        logs = self._logs().filtered(
            lambda log: 'Order export skipped' in (log.summary or ''))
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs.level, 'warning')
        self.assertEqual(logs.direction, 'outbound')
        self.assertIn('Never Synced Widget', logs.message)
        self.assertIn('Sync Template', logs.message)

    def test_the_skip_log_points_back_at_the_queue_line(self):
        line = self._make_line()
        self._patch_client()
        line._process_outbound()
        logs = self._logs().filtered(
            lambda log: 'Order export skipped' in (log.summary or ''))
        self.assertEqual(logs.queue_line_model, line._name)
        self.assertEqual(logs.queue_line_id, line.id)

    def test_the_same_product_twice_is_named_once(self):
        # Two lines of the same unsynced product — one name, count of two.
        self.env['sale.order.line'].create({
            'order_id': self.order.id,
            'product_id': self.product_unsynced.id,
            'product_uom_qty': 3.0,
        })
        line = self._make_line()
        self._patch_client()
        result = line._process_outbound()
        self.assertIn('2 line(s) skipped', result['summary'])
        self.assertEqual(result['summary'].count('Never Synced Widget'), 1)


@tagged('post_install', '-at_install')
class TestLuumosShopifyOrderExportDuplicateGuard(TransactionCase):
    """The export must never put the same product on the order twice.

    The first line of the report: "a new product was added, and triggered
    Shopify export order action. Instead of adding a single product in Shopify,
    it added two products."

    ``luumos_shopify_order_edit_committed`` cannot prevent that on its own. It is stamped
    the instant ``orderEditCommit`` returns, and the drain wraps each line in a
    savepoint — so a commit Shopify APPLIED but could not answer (a timeout, a
    5xx, a worker killed mid-call) raises, rolls the savepoint back, takes the
    marker with it, and the retry runs the whole edit again. The guarantee has
    to come from Shopify's own state, which is why the handler reads the order's
    line items BEFORE it edits and claims what is already there.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Duplicate Guard Shop',
            'company_id': cls.env.company.id,
            'luumos_shopify_shop_domain': 'duplicate-guard.myshopify.com',
            'state': 'active',
        })
        cls.partner = cls.env['res.partner'].create({'name': 'Guard Customer'})
        cls.product = cls.env['product.product'].create({
            'name': 'Added Widget', 'type': 'consu',
        })
        cls.order = cls.env['sale.order'].create({
            'partner_id': cls.partner.id,
            'luumos_shopify_instance_id': cls.instance.id,
            'luumos_shopify_external_id': ORDER_GID,
        })
        cls.new_line = cls.env['sale.order.line'].create({
            'order_id': cls.order.id,
            'product_id': cls.product.id,
            'product_uom_qty': 2.0,
        })
        cls.env['luumos.shopify.external.id'].sudo()._luumos_shopify_set(
            cls.instance, cls.product, 'variant', VARIANT_GID)
        cls.queue = cls.env['luumos.shopify.order.queue'].create({
            'luumos_shopify_instance_id': cls.instance.id,
        })

    def _make_line(self):
        return self.env['luumos.shopify.order.queue.line'].create({
            'luumos_shopify_queue_id': self.queue.id,
            'luumos_shopify_instance_id': self.instance.id,
            'entity_type': 'order',
            'direction': 'outbound',
            'res_model': 'sale.order',
            'res_id': self.order.id,
            'external_id': ORDER_GID,
        })

    def _patch_client(self, **kwargs):
        fake = _FakeEditClient(**kwargs)
        self.patch(type(self.instance), '_luumos_shopify_get_client', lambda inst: fake)
        return fake

    @staticmethod
    def _held(gid, quantity, variant_gid=VARIANT_GID):
        return {'id': gid, 'quantity': quantity, 'sku': 'HELD',
                'variant': {'id': variant_gid}}

    # -- the claim --------------------------------------------------------- #

    def test_a_variant_shopify_already_holds_is_linked_not_added_again(self):
        fake = self._patch_client(pre_existing=[self._held(NEW_LINE_ITEM_GID, 2)])
        result = self._make_line()._process_outbound()

        ops = [q for q, _v in fake.calls]
        self.assertFalse(any('orderEditBegin' in q for q in ops))
        self.assertFalse(any('orderEditAddVariant' in q for q in ops))
        self.assertFalse(any('orderEditCommit' in q for q in ops))
        self.assertEqual(len(fake.calls), 1)  # the look-before-you-edit read
        self.assertEqual(self.new_line.luumos_shopify_line_id, NEW_LINE_ITEM_GID)
        self.assertIn('Nothing added', result['summary'])
        self.assertIn('already on the Shopify order', result['summary'])

    def test_an_interrupted_commit_does_not_add_the_product_twice(self):
        """The whole point: Shopify applied the edit, the answer never arrived."""
        from odoo.addons.shopify_connector_by_luumos.services.graphql_client import (
            ShopifyTransientError,
        )
        fake = self._patch_client()
        fake.commit_raises = ShopifyTransientError('Shopify call timed out')
        first = self._make_line()
        with self.assertRaises(ShopifyTransientError):
            first._process_outbound()
        # The savepoint would roll this back in the real drain; do it by hand so
        # the retry starts from the state it really starts from.
        first.luumos_shopify_order_edit_committed = False
        self.new_line.luumos_shopify_line_id = False

        fake.commit_raises = None
        self._make_line()._process_outbound()

        adds = [v for q, v in fake.calls if 'orderEditAddVariant' in q]
        self.assertEqual(len(adds), 1, 'the variant was added to Shopify twice')
        self.assertEqual(self.new_line.luumos_shopify_line_id, NEW_LINE_ITEM_GID)

    # -- what must NOT be claimed ------------------------------------------ #

    def test_a_different_quantity_is_added_rather_than_claimed(self):
        """Our own abandoned edit always carries the sale line's quantity."""
        fake = self._patch_client(pre_existing=[self._held(
            'gid://shopify/LineItem/7001', 1)])
        self._make_line()._process_outbound()
        self.assertTrue(any('orderEditCommit' in q for q, _v in fake.calls))
        self.assertEqual(self.new_line.luumos_shopify_line_id, NEW_LINE_ITEM_GID)

    def test_a_line_item_another_odoo_line_already_claims_is_not_stolen(self):
        other = self.env['sale.order.line'].create({
            'order_id': self.order.id,
            'product_id': self.product.id,
            'product_uom_qty': 2.0,
            'luumos_shopify_line_id': 'gid://shopify/LineItem/7002',
        })
        fake = self._patch_client(pre_existing=[self._held(other.luumos_shopify_line_id, 2)])
        self._make_line()._process_outbound()
        self.assertTrue(any('orderEditCommit' in q for q, _v in fake.calls))
        self.assertEqual(other.luumos_shopify_line_id, 'gid://shopify/LineItem/7002')
        self.assertEqual(self.new_line.luumos_shopify_line_id, NEW_LINE_ITEM_GID)

    def test_a_failed_read_does_not_edit_blind(self):
        """Not knowing what Shopify holds is exactly when not to edit."""
        class _Blind:
            calls = []

            def execute(self, query, variables=None, **kwargs):
                _Blind.calls.append(query)
                raise ValueError('Shopify unreachable')

        _Blind.calls = []
        self.patch(type(self.instance), '_luumos_shopify_get_client', lambda inst: _Blind())
        with self.assertRaises(ValueError):
            self._make_line()._process_outbound()
        self.assertEqual(len(_Blind.calls), 1)
        self.assertFalse(self.new_line.luumos_shopify_line_id)

    # -- queueing ---------------------------------------------------------- #

    def test_a_second_export_is_refused_while_one_is_waiting(self):
        self.order.action_luumos_shopify_export_order()
        with self.assertRaises(UserError):
            self.order.action_luumos_shopify_export_order()
        self.assertEqual(self.env['luumos.shopify.order.queue.line'].search_count([
            ('res_model', '=', 'sale.order'), ('res_id', '=', self.order.id),
            ('direction', '=', 'outbound'),
        ]), 1)

    def test_a_finished_export_does_not_block_the_next_one(self):
        action = self.order.action_luumos_shopify_export_order()
        self.env['luumos.shopify.order.queue.line'].browse(action['res_id']).state = 'done'
        self.order.action_luumos_shopify_export_order()
        self.assertEqual(self.env['luumos.shopify.order.queue.line'].search_count([
            ('res_model', '=', 'sale.order'), ('res_id', '=', self.order.id),
            ('direction', '=', 'outbound'),
        ]), 2)

    def test_the_manual_wizard_skips_an_order_whose_export_is_waiting(self):
        self.order.action_luumos_shopify_export_order()
        wizard = self.env['luumos.shopify.manual.operation.wizard'].create({
            'luumos_shopify_instance_id': self.instance.id,
            'operation': 'order',
            'direction': 'outbound',
            'order_export_ids': [(6, 0, self.order.ids)],
        })
        lines, summary = wizard._luumos_shopify_wizard_order_outbound(self.instance)
        self.assertFalse(lines)
        self.assertIn('already queued', summary)
