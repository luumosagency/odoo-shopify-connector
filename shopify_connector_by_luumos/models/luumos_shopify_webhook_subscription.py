# -*- coding: utf-8 -*-
import logging

from odoo import api, fields, models
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)


# Topics we register on instance activation. Keep in sync with the routes
# defined in controllers/webhook.py — that's where they land.
SHOPIFY_MANAGED_TOPICS = [
    'orders/create',
    'orders/updated',
    'orders/cancelled',
    'orders/fulfilled',
    'orders/paid',
    'orders/edited',
    'fulfillments/create',
    'fulfillments/update',
    'refunds/create',
    # Returns: Shopify has NO 'returns/create' topic. An ADMIN-created return
    # lands OPEN and fires 'returns/approve'; a CUSTOMER-requested return lands
    # REQUESTED and fires 'returns/request' (only later approved). We subscribe
    # all three so BOTH admin- and customer-initiated returns sync; later
    # changes fire 'returns/update'. They all feed the return queue, whose handler
    # builds the inbound return picking (idempotent on the Return GID, left
    # unvalidated), so repeated/overlapping topics are a safe no-op. Requires the
    # read_returns scope on the app grant — without it Shopify delivers none of
    # these and no return queue line is ever created.
    'returns/request',
    'returns/approve',
    'returns/update',
    'products/create',
    'products/update',
    'products/delete',
    'inventory_levels/update',
    'inventory_levels/connect',
    'inventory_levels/disconnect',
    'customers/create',
    'customers/update',
    'locations/create',
    'locations/update',
    'app/uninstalled',
    # Customer cancel requests: a customer asks in their account to
    # cancel or remove items. The delivery only wakes the cancel-request cron,
    # which reads the request itself; the payload is not used.
    'requested_order_edit/created',
]

# Topics newer than the instance's API version: the topic enum only exists
# from this version on, so subscribing it (and listing it) needs at least it.
WEBHOOK_TOPIC_MIN_VERSION = {
    'requested_order_edit/created': '2026-10',
}
WEBHOOK_LIST_MIN_VERSION = max(WEBHOOK_TOPIC_MIN_VERSION.values())

# Map our topic format (slash) → Shopify GraphQL enum (underscore + uppercase).
# Example: 'orders/create' → 'ORDERS_CREATE'.
def _topic_to_enum(topic):
    return topic.replace('/', '_').upper()


class ShopifyWebhookSubscription(models.Model):
    _name = 'luumos.shopify.webhook.subscription'
    _description = 'Shopify Webhook Subscription'
    _order = 'luumos_shopify_instance_id, topic'
    _rec_name = 'topic'

    luumos_shopify_instance_id = fields.Many2one(
        'luumos.shopify.instance', string='Store', required=True, ondelete='cascade', index=True,
    )
    topic = fields.Char(required=True, index=True)
    endpoint_url = fields.Char(required=True)
    subscription_gid = fields.Char(
        string='Subscription GID', index=True, copy=False,
        help='Shopify-issued GID returned by webhookSubscriptionCreate.',
    )
    is_active = fields.Boolean(default=False, copy=False)
    last_verified_at = fields.Datetime(copy=False)
    last_error = fields.Text(copy=False)

    _sql_constraints = [
        ('luumos_shopify_topic_uniq',
         'unique(luumos_shopify_instance_id, topic)',
         'Topic already registered for this instance.'),
    ]

    def _luumos_shopify_subscribe(self):
        """Create the subscription on Shopify and store the returned GID."""
        Log = self.env['luumos.shopify.log']
        for sub in self:
            instance = sub.luumos_shopify_instance_id
            min_version = WEBHOOK_TOPIC_MIN_VERSION.get(sub.topic)
            client = (instance._luumos_shopify_get_client(api_version=min_version)
                      if min_version else instance._luumos_shopify_get_client())
            mutation = """
                mutation webhookSubscriptionCreate(
                    $topic: WebhookSubscriptionTopic!,
                    $sub: WebhookSubscriptionInput!
                ) {
                    webhookSubscriptionCreate(topic: $topic, webhookSubscription: $sub) {
                        webhookSubscription { id topic format }
                        userErrors { field message }
                    }
                }
            """
            variables = {
                'topic': _topic_to_enum(sub.topic),
                'sub': {
                    'callbackUrl': sub.endpoint_url,
                    'format': 'JSON',
                },
            }
            try:
                response = client.execute(mutation, variables)
            except Exception as exc:
                sub.write({'is_active': False, 'last_error': str(exc)})
                Log._luumos_shopify_log(
                    instance,
                    summary=f'Webhook subscribe failed: {sub.topic}',
                    level='error', direction='outbound', message=str(exc),
                )
                continue

            data = (response.get('data') or {}).get('webhookSubscriptionCreate') or {}
            user_errors = data.get('userErrors') or []
            if user_errors:
                sub.write({'is_active': False, 'last_error': str(user_errors)})
                Log._luumos_shopify_log(
                    instance,
                    summary=f'Webhook subscribe userErrors: {sub.topic}',
                    level='error', direction='outbound',
                    payload=str(user_errors),
                )
                continue

            ws = data.get('webhookSubscription') or {}
            sub.write({
                'subscription_gid': ws.get('id'),
                'is_active': True,
                'last_verified_at': fields.Datetime.now(),
                'last_error': False,
            })

    def _luumos_shopify_unsubscribe(self):
        """Delete the subscription on Shopify."""
        for sub in self:
            if not sub.subscription_gid:
                sub.write({'is_active': False})
                continue
            instance = sub.luumos_shopify_instance_id
            try:
                client = instance._luumos_shopify_get_client()
            except UserError:
                # Instance not active — best-effort cleanup, just mark inactive.
                sub.write({'is_active': False})
                continue
            mutation = """
                mutation webhookSubscriptionDelete($id: ID!) {
                    webhookSubscriptionDelete(id: $id) {
                        deletedWebhookSubscriptionId
                        userErrors { field message }
                    }
                }
            """
            try:
                client.execute(mutation, {'id': sub.subscription_gid})
            except Exception as exc:
                _logger.warning(
                    'shopify_connector_by_luumos: webhook unsubscribe failed for %s/%s: %s',
                    instance.name, sub.topic, exc,
                )
            sub.write({'is_active': False, 'subscription_gid': False})

    def action_luumos_shopify_resubscribe(self):
        for sub in self:
            sub._luumos_shopify_unsubscribe()
            sub._luumos_shopify_subscribe()

    @api.model
    def _luumos_shopify_cron_reconcile_all(self):
        # Only instances that opted into auto-subscription are reconciled — an
        # instance with Auto-subscribe Webhooks OFF is left dormant so the cron
        # never resurrects webhooks the operator has deliberately kept off
        # during the rollout phase. Deliberate re-subscription still goes through
        # the manual Reconcile/Register buttons, which are not gated.
        for instance in self.env['luumos.shopify.instance'].search([
            ('state', '=', 'active'),
            ('luumos_shopify_auto_subscribe_webhooks', '=', True),
        ]):
            try:
                with self.env.cr.savepoint():
                    instance._luumos_shopify_reconcile_webhooks()
            except Exception as exc:
                _logger.exception(
                    'shopify_connector_by_luumos: webhook reconcile failed for instance %s: %s',
                    instance.name, exc,
                )
