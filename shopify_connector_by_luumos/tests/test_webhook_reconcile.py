# -*- coding: utf-8 -*-
"""Webhook drift detection and rejection visibility.

An instance can stop receiving order webhooks without anybody being able to
tell: the instance form advertised "23 Active Webhooks" the whole time, and a
rejected delivery was indistinguishable from no delivery at all. Three holes,
all covered here:

* ``_luumos_shopify_reconcile_webhooks`` asked Shopify for ``callbackUrl`` and discarded
  it, so a subscription pointing at an old URL survived every reconcile.
* it never cleared ``is_active``, so a subscription Shopify had deleted still
  counted as live forever.
* the controller logged unknown-shop / HMAC rejections to the server log only,
  and stamped ``luumos_shopify_last_webhook_at`` below the sync-toggle gate.
"""
import base64
import hashlib
import hmac
import json
import types

from odoo import http
from odoo.tests import TransactionCase, tagged

from odoo.addons.shopify_connector_by_luumos.controllers import webhook as webhook_mod


SHOP = 'reconcile-test.myshopify.com'
BASE_URL = 'https://odoo-build-1.example.com'


class _EnvProxy:
    """`request.env` for the controller: a real env with a no-op cr.commit().

    The controller commits so a diagnostic survives its own 4xx response; a
    TransactionCase must not actually commit.
    """

    def __init__(self, env):
        self._env = env
        self.cr = types.SimpleNamespace(commit=lambda: None)

    def __getitem__(self, name):
        return self._env[name]


@tagged('post_install', '-at_install')
class TestLuumosShopifyWebhookReconcile(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.env['ir.config_parameter'].sudo().set_param('web.base.url', BASE_URL)
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Reconcile Shop',
            'company_id': cls.env.company.id,
            'luumos_shopify_shop_domain': SHOP,
            'state': 'active',
        })

    # -- helpers ---------------------------------------------------------- #

    def _expected_url(self, topic):
        return self.instance._luumos_shopify_webhook_endpoint_url(topic)

    def _seed_sub(self, topic, gid, endpoint_url=None, is_active=True):
        return self.env['luumos.shopify.webhook.subscription'].create({
            'luumos_shopify_instance_id': self.instance.id,
            'topic': topic,
            'endpoint_url': endpoint_url or self._expected_url(topic),
            'subscription_gid': gid,
            'is_active': is_active,
        })

    def _patch_shopify(self, nodes):
        """Make the instance's GraphQL client return `nodes`, and stub the network.

        Returns a dict recording which subscriptions were subscribed and
        unsubscribed, so a test can assert a delete+recreate actually happened.
        """
        calls = {'subscribe': [], 'unsubscribe': []}

        def execute(_self, _query, _variables=None):
            return {'data': {'webhookSubscriptions': {
                'edges': [{'node': n} for n in nodes],
            }}}

        client = types.SimpleNamespace(
            execute=lambda q, v=None: execute(None, q, v))
        self.patch(type(self.instance), '_luumos_shopify_get_client', lambda _s, api_version=None: client)

        Sub = type(self.env['luumos.shopify.webhook.subscription'])

        def fake_subscribe(subs):
            for sub in subs:
                calls['subscribe'].append((sub.topic, sub.endpoint_url))
                sub.write({
                    'subscription_gid': 'gid://shopify/WebhookSubscription/NEW',
                    'is_active': True,
                    'last_verified_at': '2026-09-24 12:00:00',
                    'last_error': False,
                })

        def fake_unsubscribe(subs):
            for sub in subs:
                calls['unsubscribe'].append(sub.subscription_gid)
                sub.write({'is_active': False, 'subscription_gid': False})

        self.patch(Sub, '_luumos_shopify_subscribe', fake_subscribe)
        self.patch(Sub, '_luumos_shopify_unsubscribe', fake_unsubscribe)
        return calls

    def _node(self, topic, callback_url, gid='gid://shopify/WebhookSubscription/1'):
        return {
            'id': gid,
            'topic': topic.replace('/', '_').upper(),
            'endpoint': {'callbackUrl': callback_url},
        }

    def _logs(self):
        return self.env['luumos.shopify.log'].search([
            ('luumos_shopify_instance_id', '=', self.instance.id),
        ])

    # -- a healthy subscription is left alone ----------------------------- #

    def test_matching_callback_url_is_only_stamped_verified(self):
        sub = self._seed_sub('orders/create', 'gid://shopify/WebhookSubscription/1')
        calls = self._patch_shopify([
            self._node('orders/create', self._expected_url('orders/create')),
        ])

        self.instance._luumos_shopify_reconcile_webhooks()

        self.assertTrue(sub.is_active)
        self.assertTrue(sub.last_verified_at, 'a verified subscription is stamped')
        self.assertFalse(
            [c for c in calls['unsubscribe']],
            'a healthy subscription must not be torn down',
        )
        self.assertNotIn(
            'orders/create',
            [t for t, _u in calls['subscribe']],
            'a healthy subscription must not be re-subscribed',
        )

    # -- fix 1: a stale callbackUrl is detected and forced back ----------- #

    def test_stale_callback_url_forces_a_resubscribe(self):
        stale = 'https://odoo-build-0.example.com/luumos_shopify/webhook/orders/create'
        sub = self._seed_sub('orders/create', 'gid://shopify/WebhookSubscription/OLD')
        calls = self._patch_shopify([
            self._node('orders/create', stale,
                       gid='gid://shopify/WebhookSubscription/OLD'),
        ])

        self.instance._luumos_shopify_reconcile_webhooks()

        self.assertIn(
            'gid://shopify/WebhookSubscription/OLD', calls['unsubscribe'],
            'the subscription Shopify actually holds must be the one deleted',
        )
        self.assertIn(
            ('orders/create', self._expected_url('orders/create')),
            calls['subscribe'],
            're-subscription must carry the CURRENT callback URL',
        )
        self.assertEqual(sub.endpoint_url, self._expected_url('orders/create'))
        stale_logs = self._logs().filtered(
            lambda l: 'callback URL stale' in l.summary)
        self.assertTrue(stale_logs, 'the drift is recorded on the instance')
        self.assertIn(stale, stale_logs[0].message)

    def test_non_http_endpoint_counts_as_stale(self):
        # EventBridge/PubSub subscriptions yield no callbackUrl through the
        # WebhookHttpEndpoint fragment — ours are always HTTP, so that is drift.
        sub = self._seed_sub('orders/create', 'gid://shopify/WebhookSubscription/PUBSUB')
        calls = self._patch_shopify([
            {'id': 'gid://shopify/WebhookSubscription/PUBSUB',
             'topic': 'ORDERS_CREATE',
             'endpoint': {}},
        ])

        self.instance._luumos_shopify_reconcile_webhooks()

        self.assertIn('gid://shopify/WebhookSubscription/PUBSUB', calls['unsubscribe'])
        self.assertEqual(sub.endpoint_url, self._expected_url('orders/create'))

    # -- fix 2: a subscription Shopify dropped stops counting as active --- #

    def test_subscription_missing_on_shopify_is_deactivated_and_rebuilt(self):
        sub = self._seed_sub('orders/create', 'gid://shopify/WebhookSubscription/GONE')
        # Shopify lists a DIFFERENT topic only — orders/create is gone.
        calls = self._patch_shopify([
            self._node('products/update', self._expected_url('products/update')),
        ])

        self.instance._luumos_shopify_reconcile_webhooks()

        self.assertTrue(
            [t for t, _u in calls['subscribe'] if t == 'orders/create'],
            'register must rebuild the topic Shopify dropped',
        )
        missing_logs = self._logs().filtered(
            lambda l: 'missing on Shopify' in l.summary)
        self.assertTrue(missing_logs, 'the disappearance is recorded on the instance')
        self.assertEqual(missing_logs[0].level, 'warning')

    def test_active_count_no_longer_lies_about_a_dropped_subscription(self):
        self._seed_sub('orders/create', 'gid://shopify/WebhookSubscription/GONE')

        # Shopify holds nothing at all, and re-subscription fails (no network).
        def dead_subscribe(subs):
            for sub in subs:
                sub.write({'is_active': False, 'last_error': 'boom'})

        self._patch_shopify([])
        self.patch(type(self.env['luumos.shopify.webhook.subscription']),
                   '_luumos_shopify_subscribe', dead_subscribe)

        self.instance._luumos_shopify_reconcile_webhooks()
        self.instance.invalidate_recordset(['webhook_active_count'])

        self.assertEqual(
            self.instance.webhook_active_count, 0,
            'a subscription Shopify does not have must not be counted active',
        )


@tagged('post_install', '-at_install')
class TestLuumosShopifyWebhookRejectionVisibility(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.secret = 'app-client-secret'
        cls.env['ir.config_parameter'].sudo().set_param(
            'shopify_connector_by_luumos.oauth_client_secret', cls.secret)
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Rejection Shop',
            'company_id': cls.env.company.id,
            'luumos_shopify_shop_domain': SHOP,
            'state': 'active',
        })
        cls.controller = webhook_mod.ShopifyWebhookController()

    def _post(self, body, hmac_header, shop=SHOP, topic='orders/create'):
        raw = json.dumps(body).encode('utf-8')
        stub = types.SimpleNamespace(
            env=_EnvProxy(self.env),
            httprequest=types.SimpleNamespace(
                headers={
                    'X-Shopify-Shop-Domain': shop,
                    'X-Shopify-Hmac-Sha256': hmac_header,
                    'X-Shopify-Webhook-Id': 'wh-1',
                    'X-Shopify-Topic': topic,
                },
                get_data=lambda: raw,
            ),
            # The @http.route wrapper validates the return value, so this has
            # to be a real Response, not a stand-in.
            make_response=lambda body_, status=200: http.Response(
                body_, status=status),
        )
        self.patch(webhook_mod, 'request', stub)
        family, event = topic.split('/', 1)
        return self.controller.luumos_shopify_webhook(family, event)

    def _sign(self, body):
        raw = json.dumps(body).encode('utf-8')
        return base64.b64encode(
            hmac.new(self.secret.encode('utf-8'), raw, hashlib.sha256).digest()
        ).decode('utf-8')

    def _rejection_logs(self):
        return self.env['luumos.shopify.log'].search([
            ('luumos_shopify_instance_id', '=', self.instance.id),
            ('summary', 'like', 'Webhook rejected'),
        ])

    # -- fix 3a: the shop domain match tolerates case and whitespace ------ #

    def test_shop_domain_matches_ignoring_case_and_whitespace(self):
        self.patch(webhook_mod, 'request',
                   types.SimpleNamespace(env=_EnvProxy(self.env)))
        self.assertEqual(
            self.controller._resolve_instance('  Reconcile-Test.MyShopify.com '),
            self.instance,
            'a stored domain differing only in case must not 404 into silence',
        )

    def test_genuinely_unknown_shop_still_resolves_to_nothing(self):
        self.patch(webhook_mod, 'request',
                   types.SimpleNamespace(env=_EnvProxy(self.env)))
        self.assertFalse(self.controller._resolve_instance('other.myshopify.com'))

    def test_sql_wildcards_in_the_shop_header_match_nothing(self):
        # The shop domain is an attacker-controlled header. Matching it with
        # '=ilike' would make '%' and '_' SQL LIKE wildcards, so a bare '%'
        # would resolve to an arbitrary live instance.
        self.patch(webhook_mod, 'request',
                   types.SimpleNamespace(env=_EnvProxy(self.env)))
        for probe in ('%', '%.myshopify.com', '_econcile-test.myshopify.com'):
            self.assertFalse(
                self.controller._resolve_instance(probe),
                'wildcard probe %r must not resolve to an instance' % probe,
            )

    # -- fix 3b: an HMAC rejection is visible on the instance ------------- #

    def test_hmac_failure_is_recorded_on_the_instance(self):
        response = self._post({'id': 1}, 'not-a-valid-signature')

        self.assertEqual(response.status_code, 401)
        logs = self._rejection_logs()
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs.level, 'error')
        self.assertEqual(logs.direction, 'inbound')
        self.assertIn('oauth_client_secret', logs.message)

    def test_repeated_hmac_failures_are_throttled_to_one_row(self):
        for _i in range(5):
            self._post({'id': 1}, 'not-a-valid-signature')

        self.assertEqual(
            len(self._rejection_logs()), 1,
            'a flood of rejections must not grow the log one row per POST',
        )

    def test_a_different_topic_gets_its_own_row(self):
        self._post({'id': 1}, 'bad', topic='orders/create')
        self._post({'id': 1}, 'bad', topic='refunds/create')

        self.assertEqual(len(self._rejection_logs()), 2)

    # -- fix 3c: arrival is stamped before the sync-toggle gate ----------- #

    def test_arrival_is_stamped_even_when_the_sync_toggle_is_off(self):
        self.env['ir.config_parameter'].sudo().set_param(
            'shopify_connector_by_luumos.sync_order', False)
        self.instance.luumos_shopify_last_webhook_at = False
        body = {'id': 1, 'admin_graphql_api_id': 'gid://shopify/Order/1'}

        response = self._post(body, self._sign(body))

        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            self.instance.luumos_shopify_last_webhook_at,
            'a switched-off sync must not look like a dead endpoint',
        )
        self.assertFalse(
            self.env['luumos.shopify.order.queue.line'].search([
                ('luumos_shopify_instance_id', '=', self.instance.id),
            ]),
            'the toggle still gates enqueuing',
        )

    def test_rejected_delivery_does_not_stamp_an_arrival(self):
        self.instance.luumos_shopify_last_webhook_at = False

        self._post({'id': 1}, 'not-a-valid-signature')

        self.assertFalse(
            self.instance.luumos_shopify_last_webhook_at,
            'only an AUTHENTICATED delivery counts as received',
        )
