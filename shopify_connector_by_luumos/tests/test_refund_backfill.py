# -*- coding: utf-8 -*-
"""Re-syncing an order recovers a refund whose webhook never arrived.

A refund reached Odoo through exactly one door: the ``refunds/create`` webhook.
Miss that delivery — an odoo.sh dev build whose URL rotated so the subscription
points at a dead host, a shop connected after the refund, a plain outage — and
the money was never booked, with no way back. Re-syncing the ORDER did nothing,
because the order import never looked at ``Order.refunds``, so the credit note
the portal return had already posted sat unpaid forever and parked a phantom
receivable.

Reading the refunds off the order payload on every sync makes the order heal
itself. These pin that property: the order import queues every refund Odoo has
no mapping for, and queues nothing else.

Deliberately NOT re-testing the refund handler. What the queued line then does —
adopt the existing credit note, register the refund payment, dedup on the refund
GID — is covered by ``test_refund_payment_stamp`` and ``test_refund_return``;
duplicating it here would pin the same behaviour twice.
"""
from odoo.tests import TransactionCase, tagged


ORDER_GID = 'gid://shopify/Order/8000000000338'
REFUND_GID = 'gid://shopify/Refund/1000000000122'
OTHER_REFUND_GID = 'gid://shopify/Refund/1000000000123'


def _refund(gid, total=66.0):
    return {
        'id': gid,
        'createdAt': '2026-09-24T09:12:25Z',
        'totalRefundedSet': {'shopMoney': {'amount': '%.2f' % total,
                                           'currencyCode': 'CHF'}},
    }


@tagged('post_install', '-at_install')
class TestLuumosShopifyRefundBackfill(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Refund Backfill Test Shop',
            'company_id': cls.env.company.id,
            'luumos_shopify_shop_domain': 'refund-backfill-test.myshopify.com',
            'luumos_shopify_currency_code': 'CHF',
        })
        cls.Mapper = cls.env['luumos.shopify.external.id']
        cls.order = cls.env['sale.order'].create({
            'partner_id': cls.env['res.partner'].create(
                {'name': 'Camilo Espiritu'}).id,
            'luumos_shopify_instance_id': cls.instance.id,
            'luumos_shopify_external_id': ORDER_GID,
        })
        cls.Mapper._luumos_shopify_set(cls.instance, cls.order, 'order', ORDER_GID)
        cls.queue = cls.env['luumos.shopify.order.queue'].create({
            'luumos_shopify_instance_id': cls.instance.id,
        })

    # ------------------------------------------------------------------ #
    #  Helpers                                                            #
    # ------------------------------------------------------------------ #

    def _backfill(self, body):
        """Run the real backfill and return the refund lines it left behind."""
        line = self.env['luumos.shopify.order.queue.line'].create({
            'luumos_shopify_queue_id': self.queue.id,
            'luumos_shopify_instance_id': self.instance.id,
            'entity_type': 'order',
            'direction': 'inbound',
            'external_id': ORDER_GID,
        })
        queued = line._luumos_shopify_backfill_refunds(self.instance, self.order, body)
        return queued, self.env['luumos.shopify.refund.queue.line'].search([
            ('luumos_shopify_instance_id', '=', self.instance.id),
        ])

    # ------------------------------------------------------------------ #
    #  The refund Odoo never saw                                          #
    # ------------------------------------------------------------------ #

    def test_a_refund_odoo_never_saw_is_queued(self):
        queued, lines = self._backfill({'refunds': [_refund(REFUND_GID)]})
        self.assertEqual(queued, 1)
        self.assertEqual(len(lines), 1, 'exactly one refund line, for the one refund')
        self.assertEqual(lines.external_id, REFUND_GID)
        self.assertEqual(lines.direction, 'inbound')
        self.assertFalse(lines.payload,
                         'no payload, so the line hydrates the full refund by GID '
                         'rather than trusting the thin copy on the order')

    def test_an_already_imported_refund_is_not_queued_again(self):
        """The mapping the refund handler writes is what stops the replay."""
        credit_note = self.env['account.move'].create({
            'move_type': 'out_refund',
            'partner_id': self.order.partner_id.id,
        })
        self.Mapper._luumos_shopify_set(self.instance, credit_note, 'refund', REFUND_GID)
        queued, lines = self._backfill({'refunds': [_refund(REFUND_GID)]})
        self.assertEqual(queued, 0)
        self.assertFalse(lines, 'a refund already credited is never credited twice')

    def test_only_the_unseen_refund_of_several_is_queued(self):
        credit_note = self.env['account.move'].create({
            'move_type': 'out_refund',
            'partner_id': self.order.partner_id.id,
        })
        self.Mapper._luumos_shopify_set(self.instance, credit_note, 'refund', REFUND_GID)
        queued, lines = self._backfill({'refunds': [
            _refund(REFUND_GID), _refund(OTHER_REFUND_GID, total=22.0)]})
        self.assertEqual(queued, 1)
        self.assertEqual(lines.external_id, OTHER_REFUND_GID)

    # ------------------------------------------------------------------ #
    #  Payload shapes                                                     #
    # ------------------------------------------------------------------ #

    def test_a_webhook_shaped_numeric_id_is_normalised_to_a_gid(self):
        """A REST-shaped order webhook carries the refund id as a bare number.

        The mapping table keys on the Admin GID, so a numeric id has to be
        normalised or the dedup lookup would miss and the refund be queued again
        on every single sync.
        """
        queued, lines = self._backfill({'refunds': [{'id': 1000000000122}]})
        self.assertEqual(queued, 1)
        self.assertEqual(lines.external_id, REFUND_GID)

    def test_admin_graphql_api_id_wins_over_the_numeric_id(self):
        queued, lines = self._backfill({'refunds': [{
            'id': 1000000000122, 'admin_graphql_api_id': REFUND_GID}]})
        self.assertEqual(queued, 1)
        self.assertEqual(lines.external_id, REFUND_GID)

    # ------------------------------------------------------------------ #
    #  Nothing to do                                                      #
    # ------------------------------------------------------------------ #

    def test_an_order_without_refunds_leaves_no_queue_behind(self):
        before = self.env['luumos.shopify.refund.queue'].search_count([])
        queued, lines = self._backfill({'refunds': []})
        self.assertEqual(queued, 0)
        self.assertFalse(lines)
        self.assertEqual(self.env['luumos.shopify.refund.queue'].search_count([]), before,
                         'the overwhelmingly common case must not litter the '
                         'queue list with empty headers')

    def test_a_body_with_no_refunds_key_is_fine(self):
        queued, lines = self._backfill({'name': '#TEST2200'})
        self.assertEqual(queued, 0)
        self.assertFalse(lines)

    def test_the_setting_off_queues_nothing(self):
        self.instance.luumos_shopify_backfill_refunds_on_sync = False
        queued, lines = self._backfill({'refunds': [_refund(REFUND_GID)]})
        self.assertEqual(queued, 0)
        self.assertFalse(lines, 'off means refunds arrive only by webhook')

    # ------------------------------------------------------------------ #
    #  The hydrate has to actually ASK for the refunds                     #
    # ------------------------------------------------------------------ #

    def test_the_order_hydrate_requests_the_refunds(self):
        """Without this field the backfill would never see a thing.

        The GraphQL re-fetch is what a manual "sync this order" runs, so the
        query asking for `refunds` is load-bearing, not decoration.
        """
        from ..services.graphql_ops.order import ORDER_HYDRATE
        self.assertIn('refunds(', ORDER_HYDRATE,
                      'ORDER_HYDRATE must request the order\'s refunds')
