# -*- coding: utf-8 -*-
"""Inbound Shopify webhook controller.

Pattern:
    1. Read raw body BEFORE any JSON parse (HMAC must be computed over the
       exact bytes Shopify sent).
    2. Resolve the luumos.shopify.instance via X-Shopify-Shop-Domain.
    3. Verify HMAC-SHA256 with constant-time comparison.
    4. Dedup against the X-Shopify-Webhook-Id header.
    5. INSERT a per-entity queue line, commit, return 200.

NO business logic in the controller — the queue processor consumes the line.

GDPR topics (customers/redact, customers/data_request, shop/redact) are
processed synchronously by separate routes since Shopify expects compliance
inside 30 days; queueing them risks falling out of the window.
"""
import json
import logging
from datetime import timedelta

from odoo import fields, http
from odoo.http import request

from ..services.webhook_validator import verify_luumos_shopify_webhook
from ..models.mixins.luumos_shopify_queue_constants import PRIORITY_WEBHOOK

_logger = logging.getLogger(__name__)

# One luumos.shopify.log row per instance per rejection summary per this many minutes.
# Genuine Shopify retries are ~19 per event, so a real outage still lands in the
# log promptly; a flood cannot grow the table one row per POST.
REJECTION_LOG_THROTTLE_MINUTES = 15


# Map Shopify topic → (queue line model, direction, global-sync-toggle key).
# The target model IS the routing decision. Topics without a queue (locations)
# are acked-and-ignored (config-time re-import handles them).
TOPIC_ROUTES = {
    'orders/create':                ('luumos.shopify.order.queue.line',       'inbound', 'shopify_connector_by_luumos.sync_order'),
    'orders/updated':               ('luumos.shopify.order.queue.line',       'inbound', 'shopify_connector_by_luumos.sync_order'),
    'orders/cancelled':             ('luumos.shopify.order.queue.line',       'inbound', 'shopify_connector_by_luumos.sync_order'),
    'orders/fulfilled':             ('luumos.shopify.order.queue.line',       'inbound', 'shopify_connector_by_luumos.sync_order'),
    'orders/paid':                  ('luumos.shopify.order.queue.line',       'inbound', 'shopify_connector_by_luumos.sync_order'),
    'orders/edited':                ('luumos.shopify.order.queue.line',       'inbound', 'shopify_connector_by_luumos.sync_order'),
    'fulfillments/create':          ('luumos.shopify.fulfillment.queue.line', 'inbound', 'shopify_connector_by_luumos.sync_fulfillment'),
    'fulfillments/update':          ('luumos.shopify.fulfillment.queue.line', 'inbound', 'shopify_connector_by_luumos.sync_fulfillment'),
    'refunds/create':               ('luumos.shopify.refund.queue.line',      'inbound', 'shopify_connector_by_luumos.sync_refund'),
    # Returns → return queue (builds the inbound return picking). Shopify has NO
    # 'returns/create': an ADMIN-created return fires 'returns/approve' (OPEN); a
    # CUSTOMER-requested return fires 'returns/request' (REQUESTED); 'returns/update'
    # catches later changes. All three route here so both admin- and
    # customer-initiated returns sync; the handler is idempotent on the
    # Return GID, so overlapping topics are a no-op.
    'returns/request':              ('luumos.shopify.return.queue.line',      'inbound', 'shopify_connector_by_luumos.sync_return'),
    'returns/approve':              ('luumos.shopify.return.queue.line',      'inbound', 'shopify_connector_by_luumos.sync_return'),
    'returns/update':               ('luumos.shopify.return.queue.line',      'inbound', 'shopify_connector_by_luumos.sync_return'),
    'products/create':              ('luumos.shopify.product.queue.line',     'inbound', 'shopify_connector_by_luumos.sync_product'),
    'products/update':              ('luumos.shopify.product.queue.line',     'inbound', 'shopify_connector_by_luumos.sync_product'),
    'products/delete':              ('luumos.shopify.product.queue.line',     'inbound', 'shopify_connector_by_luumos.sync_product'),
    # inventory_levels/* (Shopify -> Odoo stock) is DELIBERATELY NOT ROUTED.
    # Odoo is the authoritative stock master; stock only ever flows
    # Odoo -> Shopify. Routing these would create an inbound luumos.shopify.stock.queue
    # line for every storefront stock change — noise/conflict with no effect,
    # since inbound application is hard-disabled (see
    # LuumosShopifyStockQueueLine._LUUMOS_SHOPIFY_INBOUND_STOCK_DISABLED). Omitting them here
    # means the webhook is acked-and-ignored: no queue line is ever created.
    'customers/create':             ('luumos.shopify.customer.queue.line',    'inbound', 'shopify_connector_by_luumos.sync_customer'),
    'customers/update':             ('luumos.shopify.customer.queue.line',    'inbound', 'shopify_connector_by_luumos.sync_customer'),
}

# A single new Shopify order fires several webhooks in quick succession
# (orders/create + orders/updated + orders/paid + orders/fulfilled ...), each of
# which would otherwise enqueue its own inbound line — 4-5 lines per order. Only
# orders/create should import a brand-new order; these UPDATE topics must NOT
# spawn a queue line for an order that does not yet exist in Odoo (orders/create
# imports it with the current state). This collapses the burst to a single create
# line, while genuine later updates (order already in Odoo) still enqueue.
ORDER_UPDATE_TOPICS = {
    'orders/updated', 'orders/cancelled', 'orders/fulfilled',
    'orders/paid', 'orders/edited',
}


# A customer asked to cancel or remove items. No queue line: the
# delivery only runs the cancel-request cron now instead of within 10 minutes;
# the cron reads the open requests from Shopify itself, so the payload (and its
# API version) does not matter and a lost delivery is caught by the next run.
CANCEL_REQUEST_TOPIC = 'requested_order_edit/created'


class ShopifyWebhookController(http.Controller):

    def _luumos_shopify_wake_cancel_requests(self):
        ICP = request.env['ir.config_parameter'].sudo()
        if ICP.get_param('shopify_connector_by_luumos.process_cancel_requests') in ('1', 'True', 'true'):
            cron = request.env.ref(
                'shopify_connector_by_luumos.ir_cron_luumos_shopify_process_cancel_requests',
                raise_if_not_found=False)
            if cron:
                cron.sudo()._trigger()
                request.env.cr.commit()
        return self._ack()

    def _read_raw_body(self):
        """Return the raw request body as bytes."""
        return request.httprequest.get_data() or b''

    def _resolve_instance(self, shop_domain):
        """Find the instance for a shop domain, tolerating case and whitespace.

        A myshopify.com domain Shopify sends is always lower case, so a stored
        value differing only in case (or carrying pasted whitespace) is the same
        shop and must not 404 every delivery into silence.

        The case-insensitive step is a Python comparison over the handful of
        live instances, NOT an '=ilike' domain: the shop domain is an
        attacker-controlled header, and '%' or '_' in it would be SQL LIKE
        wildcards that match an arbitrary instance.
        """
        shop_domain = (shop_domain or '').strip()
        if not shop_domain:
            return False
        Instance = request.env['luumos.shopify.instance'].sudo()
        live = [('state', 'in', ['active', 'paused'])]
        exact = Instance.search(live + [('luumos_shopify_shop_domain', '=', shop_domain)], limit=1)
        if exact:
            return exact
        wanted = shop_domain.lower()
        for instance in Instance.search(live):
            if (instance.luumos_shopify_shop_domain or '').strip().lower() == wanted:
                return instance
        return False

    def _log_webhook_rejection(self, instance, summary, message=None):
        """Record a rejected delivery on the instance, not just in the log file.

        A rejected delivery used to reach `_logger.warning` only, so from the
        instance form 'Shopify never delivered anything' and 'Shopify delivered
        and we turned it away' looked identical, which makes a misconfigured webhook secret very slow
        to pin down.

        Throttled to one row per instance per summary per window: a
        misconfigured (or hostile) sender must not be able to grow luumos.shopify.log by
        one row per POST.
        """
        Log = request.env['luumos.shopify.log'].sudo()
        cutoff = fields.Datetime.now() - timedelta(minutes=REJECTION_LOG_THROTTLE_MINUTES)
        if Log.search_count([
            ('luumos_shopify_instance_id', '=', instance.id),
            ('summary', '=', summary),
            ('create_date', '>=', cutoff),
        ], limit=1):
            return
        Log._luumos_shopify_log(
            instance, summary=summary, level='error',
            direction='inbound', message=message,
        )
        # The response is a 4xx, but the diagnostic still has to survive it.
        request.env.cr.commit()

    def _ack(self, status=200, body='ok'):
        return request.make_response(body, status=status)

    def _luumos_shopify_order_exists(self, instance, external_id):
        """True if a sale.order for this Shopify order GID already exists.

        Mirrors the order queue's own idempotency lookup: the stored
        ``luumos_shopify_external_id`` on sale.order, with the ``luumos.shopify.external.id``
        ('order') mapping as a fallback for orders imported before the field was
        stamped. Used to skip update-topic queue lines for not-yet-imported orders.
        """
        if not external_id:
            return False
        Order = request.env['sale.order'].sudo()
        if Order.search_count([
            ('luumos_shopify_instance_id', '=', instance.id),
            ('luumos_shopify_external_id', '=', external_id),
        ]):
            return True
        rec = request.env['luumos.shopify.external.id'].sudo()._luumos_shopify_resolve(
            instance, 'order', external_id)
        return bool(rec and rec._name == 'sale.order')

    @http.route(
        '/luumos_shopify/webhook/<string:topic_family>/<string:topic_event>',
        type='http', auth='public', csrf=False, methods=['POST'],
    )
    def luumos_shopify_webhook(self, topic_family, topic_event, **_kwargs):
        topic = f'{topic_family}/{topic_event}'
        headers = request.httprequest.headers

        shop_domain = headers.get('X-Shopify-Shop-Domain')
        hmac_header = headers.get('X-Shopify-Hmac-Sha256')
        webhook_id = headers.get('X-Shopify-Webhook-Id')
        api_version = headers.get('X-Shopify-API-Version')
        sent_topic = headers.get('X-Shopify-Topic') or topic

        raw_body = self._read_raw_body()
        instance = self._resolve_instance(shop_domain)
        if not instance:
            _logger.warning('shopify_connector_by_luumos: webhook for unknown shop %s topic=%s', shop_domain, topic)
            return self._ack(404, 'Unknown shop')

        if not verify_luumos_shopify_webhook(raw_body, hmac_header, instance._luumos_shopify_hmac_secret()):
            _logger.warning(
                'shopify_connector_by_luumos: HMAC verification failed shop=%s topic=%s id=%s',
                shop_domain, topic, webhook_id,
            )
            self._log_webhook_rejection(
                instance,
                instance.env._('Webhook rejected: HMAC verification failed (%s)') % topic,
                message=instance.env._('Shopify signs Admin-API webhooks with the APP client '
                          'secret. Check that ir.config_parameter '
                          'shopify_connector_by_luumos.oauth_client_secret belongs to the app '
                          'that owns this shop\'s subscriptions.'),
            )
            return self._ack(401, 'HMAC verification failed')

        # Stamp the arrival HERE — an authenticated delivery has been received.
        # This used to sit below the sync-toggle gate, which meant a switched-off
        # sync left the field looking exactly like a dead endpoint.
        instance.sudo().write({'luumos_shopify_last_webhook_at': fields.Datetime.now()})

        if sent_topic == CANCEL_REQUEST_TOPIC:
            return self._luumos_shopify_wake_cancel_requests()

        if sent_topic not in TOPIC_ROUTES:
            _logger.info(
                'shopify_connector_by_luumos: unhandled topic %s (shop=%s) — acking but not enqueuing',
                sent_topic, shop_domain,
            )
            return self._ack()

        queue_model, direction, sync_param = TOPIC_ROUTES[sent_topic]

        # Global sync toggle — if this sync is off, ack so Shopify stops
        # retrying, but don't enqueue.
        if not request.env['ir.config_parameter'].sudo().get_param(sync_param):
            return self._ack()

        try:
            payload = json.loads(raw_body.decode('utf-8') or '{}')
        except (ValueError, UnicodeDecodeError) as exc:
            _logger.warning(
                'shopify_connector_by_luumos: webhook payload not parseable shop=%s topic=%s err=%s',
                shop_domain, sent_topic, exc,
            )
            payload = {}

        external_id = payload.get('admin_graphql_api_id') or str(payload.get('id') or '')

        # Order UPDATE topics: skip the queue line when the order is not yet in
        # Odoo — orders/create will import it with the current state. Prevents the
        # 4-5-lines-per-new-order burst (see ORDER_UPDATE_TOPICS).
        if sent_topic in ORDER_UPDATE_TOPICS and not self._luumos_shopify_order_exists(instance, external_id):
            _logger.info(
                'shopify_connector_by_luumos: %s for order %s not yet in Odoo — skipping '
                'update queue line (orders/create imports it).',
                sent_topic, external_id or '?',
            )
            return self._ack()

        request.env[queue_model].sudo()._luumos_shopify_enqueue(
            instance,
            direction=direction,
            external_id=external_id or False,
            payload={
                'topic': sent_topic,
                'webhook_id': webhook_id,
                'api_version': api_version,
                'body': payload,
            },
            priority=PRIORITY_WEBHOOK,
            source_event_id=webhook_id or None,
            trigger_source='webhook',
        )

        request.env.cr.commit()
        return self._ack()

    # --- GDPR: synchronous handlers (Shopify enforces 30-day SLA) ---

    @http.route('/luumos_shopify/webhook/customers/redact',
                type='http', auth='public', csrf=False, methods=['POST'])
    def luumos_shopify_webhook_customers_redact(self, **_kwargs):
        return self._handle_compliance_topic('customers/redact')

    @http.route('/luumos_shopify/webhook/customers/data_request',
                type='http', auth='public', csrf=False, methods=['POST'])
    def luumos_shopify_webhook_customers_data_request(self, **_kwargs):
        return self._handle_compliance_topic('customers/data_request')

    @http.route('/luumos_shopify/webhook/shop/redact',
                type='http', auth='public', csrf=False, methods=['POST'])
    def luumos_shopify_webhook_shop_redact(self, **_kwargs):
        return self._handle_compliance_topic('shop/redact')

    @http.route('/luumos_shopify/webhook/app/uninstalled',
                type='http', auth='public', csrf=False, methods=['POST'])
    def luumos_shopify_webhook_app_uninstalled(self, **_kwargs):
        headers = request.httprequest.headers
        shop_domain = headers.get('X-Shopify-Shop-Domain')
        hmac_header = headers.get('X-Shopify-Hmac-Sha256')
        raw_body = self._read_raw_body()
        instance = self._resolve_instance(shop_domain)
        if not instance:
            return self._ack(404, 'Unknown shop')
        if not verify_luumos_shopify_webhook(raw_body, hmac_header, instance._luumos_shopify_hmac_secret()):
            return self._ack(401, 'HMAC verification failed')
        instance.sudo().write({'state': 'uninstalled', 'luumos_shopify_access_token': False})
        instance.message_post(body=instance.env._('App uninstalled by merchant.'))
        return self._ack()

    def _handle_compliance_topic(self, topic):
        headers = request.httprequest.headers
        shop_domain = headers.get('X-Shopify-Shop-Domain')
        hmac_header = headers.get('X-Shopify-Hmac-Sha256')
        raw_body = self._read_raw_body()
        instance = self._resolve_instance(shop_domain)
        if not instance:
            return self._ack(404, 'Unknown shop')
        if not verify_luumos_shopify_webhook(raw_body, hmac_header, instance._luumos_shopify_hmac_secret()):
            return self._ack(401, 'HMAC verification failed')
        try:
            body = json.loads(raw_body.decode('utf-8') or '{}')
        except Exception:
            body = {}

        # Actually act on the request (Shopify enforces a 30-day SLA). Each
        # branch is conservative: anonymize partners rather than delete them,
        # since they may carry accounting history.
        try:
            with request.env.cr.savepoint():
                if topic == 'customers/redact':
                    summary = self._luumos_shopify_gdpr_customers_redact(instance, body)
                elif topic == 'customers/data_request':
                    summary = self._luumos_shopify_gdpr_customers_data_request(instance, body)
                elif topic == 'shop/redact':
                    summary = self._luumos_shopify_gdpr_shop_redact(instance, body)
                else:
                    summary = f'GDPR topic received (no handler): {topic}'
                level = 'info'
        except Exception as exc:  # never 5xx a compliance webhook — Shopify retries
            _logger.exception('shopify_connector_by_luumos: GDPR handler %s failed', topic)
            summary = f'GDPR topic {topic} FAILED: {exc}'
            level = 'error'

        request.env['luumos.shopify.log'].sudo()._luumos_shopify_log(
            instance,
            summary=summary,
            level=level,
            direction='inbound',
            payload=json.dumps(body)[:8000],
        )
        request.env.cr.commit()
        return self._ack()

    # --- GDPR handler bodies (real scrubbing) --------------------------- #

    # The sentinel written over redacted PII fields.
    _LUUMOS_SHOPIFY_REDACTED = '[redacted]'

    def _luumos_shopify_gdpr_resolve_partners(self, instance, body):
        """Resolve res.partner records referenced by a GDPR customer payload.

        Precedence: luumos.shopify.external.id ('customer') on the Shopify customer GID →
        email match. Returns a (possibly empty) res.partner recordset.
        """
        Partner = request.env['res.partner'].sudo()
        Mapper = request.env['luumos.shopify.external.id'].sudo()
        customer = body.get('customer') or {}
        cid = customer.get('id')
        partners = Partner.browse()

        # 1) By mapped Shopify customer GID (accept both numeric id and GID).
        for candidate in (
            customer.get('admin_graphql_api_id'),
            f'gid://shopify/Customer/{cid}' if cid else None,
            str(cid) if cid else None,
        ):
            if not candidate:
                continue
            rec = Mapper._luumos_shopify_resolve(instance, 'customer', candidate)
            if rec and rec._name == 'res.partner':
                partners |= rec

        # 2) By email (covers partners imported before a mapping existed).
        email = customer.get('email') or body.get('email')
        if email:
            partners |= Partner.search([('email', '=ilike', email)])

        # Never anonymize a company, internal user or employee contact that
        # happens to share the customer's email or mapping.
        protected_ids = Partner._luumos_shopify_protected_partner_ids()
        return partners.filtered(lambda p: p.id not in protected_ids)

    def _luumos_shopify_gdpr_anonymize_partner(self, partner):
        """Blank the PII fields on one partner (keep the record for accounting).

        Conservative: we anonymize name/email/phone/address rather than unlink,
        because the partner may be referenced by posted invoices/journal entries.
        """
        vals = {
            'name': self._LUUMOS_SHOPIFY_REDACTED,
            'email': False,
            'phone': False,
            'street': False,
            'street2': False,
            'city': False,
            'zip': False,
            'vat': False,
            'comment': False,
        }
        # Odoo 19 writes a contact child's VAT and address on to its parent
        # (the company, a dance school): a child's VAT is the parent's, so it is
        # left alone, and the blanked address stays on the child.
        if partner.commercial_partner_id != partner:
            vals.pop('vat')
        vals = partner._luumos_shopify_own_address_vals(vals)
        # active=False takes them out of day-to-day lists without deleting.
        try:
            with request.env.cr.savepoint():
                partner.sudo().write(vals)
                partner.sudo().write({'active': False})
        except Exception:
            _logger.exception('shopify_connector_by_luumos: could not anonymize partner %s', partner.id)

    def _luumos_shopify_gdpr_customers_redact(self, instance, body):
        """customers/redact — anonymize the matched partner(s) + drop mappings."""
        Mapper = request.env['luumos.shopify.external.id'].sudo()
        partners = self._luumos_shopify_gdpr_resolve_partners(instance, body)
        redacted_ids = []
        for partner in partners:
            self._luumos_shopify_gdpr_anonymize_partner(partner)
            redacted_ids.append(partner.id)
            # Purge the Shopify↔Odoo mappings pointing at this partner so no
            # external id survives the redaction.
            Mapper.search([
                ('luumos_shopify_instance_id', '=', instance.id),
                ('res_model', '=', 'res.partner'),
                ('res_id', '=', partner.id),
            ]).unlink()
        return ('customers/redact: anonymized %d partner(s) %s'
                % (len(redacted_ids), redacted_ids or 'none matched'))

    def _luumos_shopify_gdpr_customers_data_request(self, instance, body):
        """customers/data_request — assemble the customer's stored data.

        A logged export is acceptable per the brief. We gather the partner PII +
        their Shopify order references and record them in the luumos.shopify.log payload
        so the merchant can fulfil the request within the SLA.
        """
        partners = self._luumos_shopify_gdpr_resolve_partners(instance, body)
        SaleOrder = request.env['sale.order'].sudo()
        export = {'customer_gid': (body.get('customer') or {}).get('id'),
                  'orders_requested': body.get('orders_requested') or [],
                  'partners': []}
        for partner in partners:
            orders = SaleOrder.search([
                ('luumos_shopify_instance_id', '=', instance.id),
                ('partner_id', 'child_of', partner.id),
            ])
            export['partners'].append({
                'id': partner.id,
                'name': partner.name,
                'email': partner.email,
                'phone': partner.phone,
                'street': partner.street,
                'city': partner.city,
                'zip': partner.zip,
                'country': partner.country_id.name or None,
                'orders': orders.mapped('luumos_shopify_order_number'),
            })
        # Stash the assembled export on a dedicated info log line.
        request.env['luumos.shopify.log'].sudo()._luumos_shopify_log(
            instance,
            summary=instance.env._('GDPR data export assembled for %d partner(s)') % len(partners),
            level='info',
            direction='inbound',
            payload=json.dumps(export)[:8000],
        )
        return ('customers/data_request: assembled export for %d partner(s)'
                % len(partners))

    def _luumos_shopify_gdpr_shop_redact(self, instance, body):
        """shop/redact — the app was uninstalled 48h ago; purge shop data.

        Deactivate the instance and purge its stored secrets/tokens. We keep the
        instance row (audit trail) but strip everything that could be used to
        reach the shop or verify its webhooks.
        """
        instance.sudo().write({
            'state': 'uninstalled',
            'active': False,
            'luumos_shopify_access_token': False,
            'luumos_shopify_webhook_secret': False,
            'luumos_shopify_granted_scopes': False,
        })
        try:
            with request.env.cr.savepoint():
                instance.message_post(body=instance.env._('shop/redact received — instance deactivated, '
                                             'access token + webhook secret purged.'))
        except Exception:
            pass
        return 'shop/redact: instance deactivated, tokens/secret purged'
