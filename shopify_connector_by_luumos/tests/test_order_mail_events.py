# -*- coding: utf-8 -*-
"""Unit tests for Shopify's customer emails on the order chatter.

The emails Shopify sends the customer (order confirmation, shipping
confirmation, refund, cancellation, order edit) lived only on the Shopify
timeline. These tests pin how they reach the order:

* each ``mail_sent`` event is an internal note authored by "Shopify", dated
  when Shopify sent it, and a second read posts nothing twice,
* other timeline events are ignored,
* a sync marks the order due once (debounced), never for a bulk line, and not
  when the instance has the feature off,
* the cron reads due orders in one batched call, clears them, and survives a
  failed read with a log entry.
"""
import json
from datetime import datetime, timedelta

from psycopg2.errors import SerializationFailure

from odoo import fields
from odoo.tests import TransactionCase, tagged

from ..models.mixins.luumos_shopify_queue_constants import PRIORITY_BULK, PRIORITY_WEBHOOK

ORDER_GID = 'gid://shopify/Order/13000000000608'
OTHER_GID = 'gid://shopify/Order/13000000000609'
CONFIRM_GID = 'gid://shopify/NotificationSentEvent/462802441863552'
SHIP_GID = 'gid://shopify/NotificationSentEvent/462814086889856'


def _events():
    """Two order emails as Shopify reports them, plus a non-email event."""
    return [
        {'id': SHIP_GID, 'createdAt': '2026-11-04T09:25:15Z', 'action': 'mail_sent',
         'message': 'Odoo Connector sent a shipping confirmation email to Jane Doe '
                    '(jane.doe2@example.com).'},
        {'id': CONFIRM_GID, 'createdAt': '2026-11-04T07:15:48Z', 'action': 'mail_sent',
         'message': 'Order confirmation email was sent to Jane Doe '
                    '(jane.doe2@example.com).'},
        {'id': 'gid://shopify/BasicEvent/1', 'createdAt': '2026-11-04T07:15:47Z',
         'action': 'placed', 'message': 'Jane Doe placed this order.'},
    ]


class _FakeClient:
    def __init__(self, response=None, error=None):
        self.response = response
        self.error = error
        self.calls = []

    def execute(self, query, variables=None, **_kw):
        self.calls.append(variables)
        if self.error:
            raise self.error
        return self.response


@tagged('post_install', '-at_install')
class TestLuumosShopifyOrderMailEvents(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Mail Event Test Shop',
            'company_id': cls.env.company.id,
            'luumos_shopify_shop_domain': 'mail-event-test.myshopify.com',
            'luumos_shopify_currency_code': 'CHF',
            'state': 'active',
        })
        cls.partner = cls.env['res.partner'].create({'name': 'Jane Doe'})
        cls.order = cls._make_order(ORDER_GID)
        cls.Event = cls.env['luumos.shopify.order.mail.event']
        cls.shopify = cls.env.ref('shopify_connector_by_luumos.res_partner_shopify')

    @classmethod
    def _make_order(cls, gid):
        return cls.env['sale.order'].create({
            'partner_id': cls.partner.id,
            'luumos_shopify_instance_id': cls.instance.id,
            'luumos_shopify_external_id': gid,
        })

    def _notes(self, order):
        return self.env['mail.message'].search([
            ('model', '=', 'sale.order'), ('res_id', '=', order.id),
            ('author_id', '=', self.shopify.id),
        ], order='date')

    # ------------------------------------------------------------------ #
    #  Posting                                                            #
    # ------------------------------------------------------------------ #

    def test_mail_sent_events_post_as_shopify_notes_in_order(self):
        rows = self.order._luumos_shopify_post_mail_events(self.instance, _events())

        self.assertEqual(len(rows), 2, 'only the two mail_sent events are recorded')
        notes = self._notes(self.order)
        self.assertEqual(len(notes), 2)
        self.assertIn('Order confirmation email was sent', notes[0].body)
        self.assertIn('shipping confirmation email', notes[1].body)
        self.assertEqual(notes[0].date, datetime(2026, 11, 4, 7, 15, 48))
        self.assertEqual(notes[1].date, datetime(2026, 11, 4, 9, 25, 15))
        note_subtype = self.env.ref('mail.mt_note')
        for note in notes:
            self.assertEqual(note.subtype_id, note_subtype, 'internal note, not a message')
            self.assertEqual(note.author_id, self.shopify)
            self.assertFalse(note.partner_ids, 'nobody is notified')
        self.assertNotIn(self.shopify, self.order.message_partner_ids,
                         'Shopify is not made a follower')
        self.assertEqual(rows.mapped('mail_message_id'), notes.sorted('id'))

    def test_second_read_posts_nothing_twice(self):
        self.order._luumos_shopify_post_mail_events(self.instance, _events())
        again = self.order._luumos_shopify_post_mail_events(self.instance, _events())

        self.assertFalse(again)
        self.assertEqual(len(self._notes(self.order)), 2)
        self.assertEqual(self.Event.search_count([('order_id', '=', self.order.id)]), 2)

    def test_shopify_partner_is_archived(self):
        self.assertFalse(self.shopify.active, 'never offered as a contact')
        self.assertEqual(self.shopify.name, 'Shopify')

    def test_shopify_partner_carries_the_logo(self):
        partner = self.env.ref('shopify_connector_by_luumos.res_partner_shopify')
        self.assertTrue(partner.image_128, 'the Shopify logo, not a letter avatar')
        self.assertFalse(partner.active)

    # ------------------------------------------------------------------ #
    #  Scheduling                                                         #
    # ------------------------------------------------------------------ #

    def test_schedule_is_debounced(self):
        self.order._luumos_shopify_schedule_mail_events()
        due = self.order.luumos_shopify_mail_events_due
        self.assertTrue(due)
        self.assertGreater(due, fields.Datetime.now())

        self.order._luumos_shopify_schedule_mail_events(delay=timedelta(hours=1))
        self.assertEqual(self.order.luumos_shopify_mail_events_due, due,
                         'an order already due keeps its time')

    def test_schedule_passes_a_concurrent_update_on(self):
        """A conflict is not swallowed: the caller's transaction would be left
        aborted. The queue drain retries the line instead."""
        def _write(records, vals):
            raise SerializationFailure('could not serialize access due to concurrent update')
        self.patch(type(self.order), 'write', _write)
        with self.assertRaises(SerializationFailure):
            self.order._luumos_shopify_schedule_mail_events()

    def test_schedule_respects_instance_toggle(self):
        self.instance.luumos_shopify_sync_mail_events = False
        self.order._luumos_shopify_schedule_mail_events()
        self.assertFalse(self.order.luumos_shopify_mail_events_due)

    def test_schedule_skips_order_without_shopify_gid(self):
        order = self.env['sale.order'].create({
            'partner_id': self.partner.id, 'luumos_shopify_instance_id': self.instance.id})
        order._luumos_shopify_schedule_mail_events()
        self.assertFalse(order.luumos_shopify_mail_events_due)

    def test_bulk_queue_line_does_not_schedule(self):
        queue = self.env['luumos.shopify.order.queue'].create({'luumos_shopify_instance_id': self.instance.id})
        Line = self.env['luumos.shopify.order.queue.line']
        vals = {
            'luumos_shopify_queue_id': queue.id, 'luumos_shopify_instance_id': self.instance.id,
            'entity_type': 'order', 'direction': 'inbound',
            'external_id': ORDER_GID, 'payload': json.dumps({'body': {}}),
        }
        Line.create(dict(vals, priority=PRIORITY_BULK))._luumos_shopify_schedule_mail_events(self.order)
        self.assertFalse(self.order.luumos_shopify_mail_events_due, 'a backfill sends nobody mail')

        Line.create(dict(vals, priority=PRIORITY_WEBHOOK))._luumos_shopify_schedule_mail_events(self.order)
        self.assertTrue(self.order.luumos_shopify_mail_events_due)

    # ------------------------------------------------------------------ #
    #  Cron                                                               #
    # ------------------------------------------------------------------ #

    def _make_due(self, *orders):
        past = fields.Datetime.now() - timedelta(minutes=1)
        for order in orders:
            order.with_context(luumos_shopify_bypass_lock=True).write({'luumos_shopify_mail_events_due': past})

    def test_cron_reads_due_orders_in_one_call(self):
        other = self._make_order(OTHER_GID)
        self._make_due(self.order, other)
        client = _FakeClient({'data': {'nodes': [
            {'id': ORDER_GID, 'events': {'nodes': _events()}},
            None,  # an order Shopify no longer knows
        ]}})
        self.patch(type(self.instance), '_luumos_shopify_get_client', lambda _self: client)

        self.env['sale.order']._luumos_shopify_cron_sync_mail_events()

        self.assertEqual(len(client.calls), 1, 'both orders share one call')
        self.assertEqual(set(client.calls[0]['ids']), {ORDER_GID, OTHER_GID})
        self.assertEqual(len(self._notes(self.order)), 2)
        self.assertFalse(self._notes(other))
        self.assertFalse(self.order.luumos_shopify_mail_events_due)
        self.assertFalse(other.luumos_shopify_mail_events_due)

    def test_cron_leaves_orders_not_yet_due(self):
        self.order.with_context(luumos_shopify_bypass_lock=True).write(
            {'luumos_shopify_mail_events_due': fields.Datetime.now() + timedelta(minutes=5)})
        client = _FakeClient({'data': {'nodes': []}})
        self.patch(type(self.instance), '_luumos_shopify_get_client', lambda _self: client)

        self.env['sale.order']._luumos_shopify_cron_sync_mail_events()

        self.assertFalse(client.calls)
        self.assertTrue(self.order.luumos_shopify_mail_events_due)

    def test_cron_failure_is_logged_and_cleared(self):
        self._make_due(self.order)
        client = _FakeClient(error=ValueError('throttled'))
        self.patch(type(self.instance), '_luumos_shopify_get_client', lambda _self: client)

        self.env['sale.order']._luumos_shopify_cron_sync_mail_events()

        self.assertFalse(self.order.luumos_shopify_mail_events_due)
        self.assertFalse(self._notes(self.order))
        log = self.env['luumos.shopify.log'].search([
            ('luumos_shopify_instance_id', '=', self.instance.id)], order='id desc', limit=1)
        self.assertIn(self.order.name, log.summary)
        self.assertIn('throttled', log.message)

    def test_cron_clears_instance_with_feature_off(self):
        self._make_due(self.order)
        self.instance.luumos_shopify_sync_mail_events = False
        client = _FakeClient({'data': {'nodes': []}})
        self.patch(type(self.instance), '_luumos_shopify_get_client', lambda _self: client)

        self.env['sale.order']._luumos_shopify_cron_sync_mail_events()

        self.assertFalse(client.calls)
        self.assertFalse(self.order.luumos_shopify_mail_events_due)
