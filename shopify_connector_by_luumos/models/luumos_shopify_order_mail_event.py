# -*- coding: utf-8 -*-
"""luumos.shopify.order.mail.event — the emails Shopify sent the customer.

Shopify sends the order confirmation, the shipping confirmation, the refund,
cancellation and order-edit emails itself, and the only trace of them is the
order timeline in the Shopify admin. Customer care works in Odoo, so "did the
customer get the shipping mail?" meant opening Shopify.

Each such email is a ``NotificationSentEvent`` (``action: mail_sent``) on the
order. They are posted to the sale order chatter as an internal note authored
by the "Shopify" contact, at the time Shopify sent them.

Shopify has no webhook for its own emails, and polling every order on a timer
was ruled out. So the read is triggered: whenever an order, a fulfillment or a
refund syncs, the order is marked due a couple of minutes later, and one
trigger-only cron reads the events of every due order in batches. The delay
gives Shopify time to send the email the sync just caused.

One row per event, keyed on the event GID, so a second read posts nothing
twice.
"""
import logging
from datetime import timedelta

from odoo import _, api, fields, models
from odoo.service.model import PG_CONCURRENCY_EXCEPTIONS_TO_RETRY

from ..services.graphql_ops.order import ORDER_MAIL_EVENTS
from ..services.shopify_datetime import luumos_shopify_parse_datetime

_logger = logging.getLogger(__name__)

# How long after a sync the events are read. Shopify logs the email a few
# seconds after the action that sends it; two minutes leaves room.
MAIL_EVENTS_DELAY = timedelta(minutes=2)
# Orders per GraphQL call: 10 orders x 25 events stays well under the
# 1000-point single-query cost limit.
MAIL_EVENTS_BATCH = 10


class LuumosShopifyOrderMailEvent(models.Model):
    _name = 'luumos.shopify.order.mail.event'
    _description = 'Shopify Customer Email on an Order'
    _order = 'sent_at desc, id desc'

    luumos_shopify_instance_id = fields.Many2one(
        'luumos.shopify.instance', string='Store', required=True, index=True, ondelete='cascade')
    order_id = fields.Many2one(
        'sale.order', required=True, index=True, ondelete='cascade')
    event_gid = fields.Char(string='Shopify Event GID', required=True)
    sent_at = fields.Datetime(string='Sent At')
    message = fields.Char()
    mail_message_id = fields.Many2one('mail.message', ondelete='set null')

    _sql_constraints = [
        ('event_gid_instance_uniq', 'unique(luumos_shopify_instance_id, event_gid)',
         'A Shopify email event is recorded once per instance.'),
    ]


class SaleOrder(models.Model):
    _inherit = 'sale.order'

    luumos_shopify_mail_events_due = fields.Datetime(
        string='Shopify Emails Due', index=True, copy=False, readonly=True,
        help='When the emails Shopify sent about this order are next read '
             'into the chatter. Empty: nothing pending.')

    def _luumos_shopify_schedule_mail_events(self, delay=MAIL_EVENTS_DELAY):
        """Mark these orders due for a mail-events read, best-effort.

        Debounced: an order already due keeps its time, so a burst of webhooks
        for one order is still one read. Never raises, except on a concurrent
        update, which the caller must see to retry; otherwise a missed schedule
        costs a chatter note, never a sync.
        """
        try:
            orders = self.filtered(
                lambda o: o.luumos_shopify_instance_id.luumos_shopify_sync_mail_events
                and o.luumos_shopify_external_id and not o.luumos_shopify_mail_events_due)
            if not orders:
                return
            due = fields.Datetime.now() + delay
            with self.env.cr.savepoint():
                orders.sudo().with_context(luumos_shopify_bypass_lock=True).write(
                    {'luumos_shopify_mail_events_due': due})
            cron = self.env.ref(
                'shopify_connector_by_luumos.ir_cron_luumos_shopify_sync_mail_events',
                raise_if_not_found=False)
            if cron:
                cron.sudo()._trigger(at=due)
        except PG_CONCURRENCY_EXCEPTIONS_TO_RETRY:
            # Swallowing this would leave the caller in an aborted transaction
            # (the savepoint's flush runs outside its protection). The queue
            # drain retries the line instead.
            raise
        except Exception:  # noqa: BLE001 - a chatter note is never worth a failed sync.
            _logger.exception(
                'shopify_connector_by_luumos: could not schedule the Shopify email read '
                'for %s', self.mapped('name'))

    @api.model
    def _luumos_shopify_mail_partner(self):
        return self.env.ref('shopify_connector_by_luumos.res_partner_shopify')

    @api.model
    def _luumos_shopify_cron_sync_mail_events(self, limit=200):
        """Read the Shopify emails of every due order into its chatter."""
        orders = self.sudo().search([
            ('luumos_shopify_mail_events_due', '!=', False),
            ('luumos_shopify_mail_events_due', '<=', fields.Datetime.now()),
            ('luumos_shopify_instance_id', '!=', False),
        ], order='luumos_shopify_mail_events_due', limit=limit)
        for instance in orders.luumos_shopify_instance_id:
            batch = orders.filtered(lambda o: o.luumos_shopify_instance_id == instance)
            if instance.state != 'active' or not instance.luumos_shopify_sync_mail_events:
                batch.with_context(luumos_shopify_bypass_lock=True).write(
                    {'luumos_shopify_mail_events_due': False})
                continue
            for start in range(0, len(batch), MAIL_EVENTS_BATCH):
                chunk = batch[start:start + MAIL_EVENTS_BATCH]
                try:
                    with self.env.cr.savepoint():
                        chunk._luumos_shopify_sync_mail_events(instance)
                except Exception as exc:  # noqa: BLE001 - one batch never stops the rest.
                    _logger.exception(
                        'shopify_connector_by_luumos: Shopify email read failed for %s',
                        chunk.mapped('name'))
                    self.env['luumos.shopify.log'].sudo()._luumos_shopify_log(
                        instance,
                        _('Could not read the Shopify customer emails of %s')
                        % ', '.join(chunk.mapped('name')),
                        level='warning', direction='inbound', message=str(exc))
                # Cleared either way: a failed read waits for the next sync of
                # the order rather than retrying every run.
                chunk.with_context(luumos_shopify_bypass_lock=True).write(
                    {'luumos_shopify_mail_events_due': False})
        if len(orders) == limit:
            self.env.ref('shopify_connector_by_luumos.ir_cron_luumos_shopify_sync_mail_events')._trigger()

    def _luumos_shopify_sync_mail_events(self, instance):
        """Fetch the ``mail_sent`` events of these orders and post the new ones."""
        by_gid = {o.luumos_shopify_external_id: o for o in self}
        response = instance._luumos_shopify_get_client().execute(
            ORDER_MAIL_EVENTS, {'ids': list(by_gid)})
        for node in ((response.get('data') or {}).get('nodes') or []):
            order = by_gid.get((node or {}).get('id'))
            if order:
                events = ((node.get('events') or {}).get('nodes')) or []
                order._luumos_shopify_post_mail_events(instance, events)

    def _luumos_shopify_post_mail_events(self, instance, events):
        """Post each ``mail_sent`` event not seen before as a Shopify note.

        Returns the new ``luumos.shopify.order.mail.event`` rows.
        """
        self.ensure_one()
        Event = self.env['luumos.shopify.order.mail.event'].sudo()
        events = [e for e in events if e.get('id') and e.get('action') == 'mail_sent']
        if not events:
            return Event
        seen = set(Event.search([
            ('luumos_shopify_instance_id', '=', instance.id),
            ('event_gid', 'in', [e['id'] for e in events]),
        ]).mapped('event_gid'))
        author = self._luumos_shopify_mail_partner()
        created = Event
        for event in sorted(events, key=lambda e: e.get('createdAt') or ''):
            if event['id'] in seen:
                continue
            text = (event.get('message') or '').strip()
            if not text:
                continue
            sent_at = luumos_shopify_parse_datetime(event.get('createdAt')) or fields.Datetime.now()
            message = self.sudo().with_context(
                mail_create_nosubscribe=True, mail_notify_force_send=False,
            ).message_post(
                body=text,
                author_id=author.id,
                email_from=author.name,
                message_type='comment',
                subtype_xmlid='mail.mt_note',
                date=sent_at,
            )
            created |= Event.create({
                'luumos_shopify_instance_id': instance.id,
                'order_id': self.id,
                'event_gid': event['id'],
                'sent_at': sent_at,
                'message': text,
                'mail_message_id': message.id,
            })
            seen.add(event['id'])
        return created
