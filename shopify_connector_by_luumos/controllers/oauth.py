# -*- coding: utf-8 -*-
"""Shopify OAuth install/callback controllers.

Flow (Partner-dashboard custom-distribution app):
    1. Admin clicks "Install" on a luumos.shopify.instance form
       → action_luumos_shopify_open_install builds an authorize URL and creates
         a luumos.shopify.oauth.flow row holding the state nonce.
    2. Shopify redirects merchant back to /luumos_shopify/oauth/callback with
       ?code=...&shop=...&state=...&hmac=...
    3. We verify the state nonce + Shopify HMAC over the query string,
       exchange the code for an access token, and store it on the instance.
"""
import hashlib
import hmac
import logging
from urllib.parse import urlencode

from odoo import fields, http
from odoo.http import request

_logger = logging.getLogger(__name__)


def _verify_oauth_hmac(query_params, secret):
    """Verify the HMAC Shopify includes on OAuth redirects.

    The HMAC is over the query string sorted alphabetically, EXCLUDING the
    hmac and signature parameters themselves.
    """
    received = query_params.get('hmac')
    if not received or not secret:
        return False
    pairs = sorted((k, v) for k, v in query_params.items() if k not in ('hmac', 'signature'))
    message = urlencode(pairs)
    expected = hmac.new(
        secret.encode('utf-8'), message.encode('utf-8'), hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(expected, received)


class ShopifyOAuthController(http.Controller):

    @http.route('/luumos_shopify/oauth/callback', type='http', auth='public', csrf=False, methods=['GET'])
    def luumos_shopify_oauth_callback(self, **params):
        Param = request.env['ir.config_parameter'].sudo()
        Flow = request.env['luumos.shopify.oauth.flow'].sudo()

        client_id = Param.get_param('shopify_connector_by_luumos.oauth_client_id')
        client_secret = Param.get_param('shopify_connector_by_luumos.oauth_client_secret')
        if not client_id or not client_secret:
            return request.make_response('OAuth app credentials not configured.', status=500)

        if not _verify_oauth_hmac(params, client_secret):
            _logger.warning('shopify_connector_by_luumos: OAuth callback HMAC mismatch params=%s', list(params.keys()))
            return request.make_response('HMAC verification failed.', status=400)

        state = params.get('state')
        code = params.get('code')
        shop = params.get('shop')
        if not state or not code or not shop:
            return request.make_response('Missing state, code, or shop parameter.', status=400)

        flow = Flow.search([('state_nonce', '=', state), ('consumed', '=', False)], limit=1)
        if not flow:
            return request.make_response('Unknown or already-consumed state nonce.', status=400)
        if flow.expires_at and flow.expires_at < fields.Datetime.now():
            return request.make_response('OAuth state expired.', status=400)

        instance = flow.luumos_shopify_instance_id
        if instance.luumos_shopify_shop_domain and instance.luumos_shopify_shop_domain != shop:
            return request.make_response(
                'Shop mismatch: instance configured for a different domain.', status=400,
            )

        # Exchange code for access token.
        try:
            import httpx
            with httpx.Client(timeout=30.0) as client:
                token_response = client.post(
                    f'https://{shop}/admin/oauth/access_token',
                    json={
                        'client_id': client_id,
                        'client_secret': client_secret,
                        'code': code,
                    },
                )
        except Exception as exc:
            _logger.exception('shopify_connector_by_luumos: token exchange failed')
            return request.make_response(f'Token exchange failed: {exc}', status=502)

        if token_response.status_code != 200:
            return request.make_response(
                f'Token exchange returned {token_response.status_code}: {token_response.text[:500]}',
                status=502,
            )

        try:
            payload = token_response.json()
        except ValueError:
            return request.make_response('Token exchange returned non-JSON body.', status=502)

        access_token = payload.get('access_token')
        granted_scope = payload.get('scope', '')
        if not access_token:
            return request.make_response('Token exchange returned no access_token.', status=502)

        instance.write({
            'luumos_shopify_shop_domain': shop,
            'luumos_shopify_access_token': access_token,
            'luumos_shopify_granted_scopes': granted_scope,
            'state': 'active',
        })
        flow.write({'consumed': True, 'consumed_at': fields.Datetime.now()})
        instance.message_post(
            body=instance.env._('OAuth install completed. Granted scopes: %s') % granted_scope,
        )

        # Post-install bootstrap: each step wrapped independently so a single
        # transient failure doesn't block the install. Daily crons retry.
        try:
            with request.env.cr.savepoint():
                instance.action_luumos_shopify_test_connection()
        except Exception as exc:
            _logger.exception('shopify_connector_by_luumos: post-install test_connection failed')
            instance.message_post(
                body=instance.env._('Test connection after install failed: %s') % exc,
            )

        # Webhooks are subscribed on install ONLY when the instance opts in.
        # Default is OFF so a freshly authenticated shop stays dormant during
        # the rollout phase (no live webhooks until deliberately enabled) —
        # the manual Register/Reconcile buttons remain available meanwhile.
        if instance.luumos_shopify_auto_subscribe_webhooks:
            try:
                with request.env.cr.savepoint():
                    instance._luumos_shopify_register_webhooks()
            except Exception as exc:
                _logger.exception('shopify_connector_by_luumos: post-install webhook registration failed')
                instance.message_post(
                    body=instance.env._('Webhook registration after install failed: %s — '
                           'will retry on the daily reconciliation cron.') % exc,
                )
        else:
            instance.message_post(
                body=instance.env._('Auto-subscribe Webhooks is off — no webhooks were '
                       'subscribed on install. Enable it, or use the Register '
                       'Webhooks button, when this shop is ready to go live.'),
            )

        try:
            with request.env.cr.savepoint():
                instance._luumos_shopify_import_locations()
        except Exception as exc:
            _logger.exception('shopify_connector_by_luumos: post-install location import failed')
            instance.message_post(
                body=instance.env._('Location import after install failed: %s — '
                       'click "Import Locations" on the store form to retry.') % exc,
            )

        # Back to the store the merchant was connecting, with its setup checklist.
        base_url = Param.get_param('web.base.url', default='').rstrip('/')
        return request.redirect(
            f'{base_url}/odoo/action-shopify_connector_by_luumos.action_luumos_shopify_dashboard'
            f'/{instance.id}')
