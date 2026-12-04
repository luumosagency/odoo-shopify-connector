# -*- coding: utf-8 -*-
"""The GraphQL client's bookkeeping cannot abort the caller's transaction.

`execute()` stamps `luumos_shopify_last_call_at` and the cost bucket on the instance
row. The stamp used to be queued outside any savepoint, and the next
`cr.savepoint()` flushed it BEFORE issuing SAVEPOINT. In production the crons update
that row all the time, so the flush failed on a concurrent update; the client
swallowed the error and every later query of the caller failed with "current
transaction is aborted".

The tests make every bookkeeping write fail in the database with a CHECK
constraint (rolled back with the test) and assert that the caller still writes.
"""
import httpx
from psycopg2 import errors as pg_errors

from odoo.tests import TransactionCase, tagged
from odoo.tools import mute_logger

from ..services.graphql_client import ShopifyGraphQLClient

QUERY = '{ shop { name } }'


class _FakeResponse:
    status_code = 200
    headers = {}
    text = ''

    def json(self):
        return {
            'data': {'shop': {'name': 'Bookkeeping Shop'}},
            'extensions': {'cost': {
                'actualQueryCost': 2,
                'throttleStatus': {
                    'maximumAvailable': 2000.0,
                    'currentlyAvailable': 1998.0,
                    'restoreRate': 100.0,
                },
            }},
        }


class _FakeHttpClient:
    def __init__(self, *args, **kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def post(self, *args, **kwargs):
        return _FakeResponse()


@tagged('post_install', '-at_install')
class TestGraphqlClientBookkeeping(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Bookkeeping Test Shop',
            'company_id': cls.env.company.id,
            'luumos_shopify_shop_domain': 'bookkeeping-test.myshopify.com',
            'luumos_shopify_currency_code': 'CHF',
        })
        cls.partner = cls.env['res.partner'].create({'name': 'Bookkeeping Caller'})

    def setUp(self):
        super().setUp()
        self.patch(httpx, 'Client', _FakeHttpClient)
        self.client = ShopifyGraphQLClient(self.instance)

    def _make_bookkeeping_fail(self):
        """Any UPDATE that sets the stamp or the cost bucket now fails in Postgres."""
        self.env.cr.execute("""
            ALTER TABLE luumos_shopify_instance
              ADD CONSTRAINT test_18825_no_stamp CHECK (luumos_shopify_last_call_at IS NULL),
              ADD CONSTRAINT test_18825_no_cost CHECK (luumos_shopify_last_throttle_at IS NULL)
        """)
        self.env.cr.execute(
            'UPDATE luumos_shopify_instance SET luumos_shopify_last_call_at = NULL, '
            'luumos_shopify_last_throttle_at = NULL WHERE id = %s', [self.instance.id])
        self.env.invalidate_all()

    def test_the_bookkeeping_lands_on_a_normal_call(self):
        data = self.client.execute(QUERY)

        self.assertEqual(data['data']['shop']['name'], 'Bookkeeping Shop')
        self.assertTrue(self.instance.luumos_shopify_last_call_at)
        self.assertTrue(self.instance.luumos_shopify_last_throttle_at)
        self.assertEqual(self.instance.luumos_shopify_currently_available, 1998.0)

    @mute_logger('odoo.sql_db', 'odoo.addons.shopify_connector_by_luumos.services.graphql_client')
    def test_the_caller_still_writes_when_the_bookkeeping_fails(self):
        self._make_bookkeeping_fail()

        data = self.client.execute(QUERY)

        self.assertEqual(data['data']['shop']['name'], 'Bookkeeping Shop',
                         "Shopify's answer is still returned")
        self.partner.write({'name': 'Written After The Call'})
        self.env.flush_all()
        self.env.cr.execute('SELECT name FROM res_partner WHERE id = %s', [self.partner.id])
        self.assertEqual(self.env.cr.fetchone()[0], 'Written After The Call')
        self.assertFalse(self.instance.luumos_shopify_last_call_at, 'only the bookkeeping is lost')

    @mute_logger('odoo.sql_db', 'odoo.addons.shopify_connector_by_luumos.services.graphql_client')
    def test_the_call_is_still_logged_when_the_bookkeeping_fails(self):
        self._make_bookkeeping_fail()
        Log = self.env['luumos.shopify.execution.log']
        before = Log.search_count([('luumos_shopify_instance_id', '=', self.instance.id)])

        self.client.execute(QUERY)

        self.assertEqual(
            Log.search_count([('luumos_shopify_instance_id', '=', self.instance.id)]), before + 1)

    @mute_logger('odoo.sql_db')
    def test_a_failing_write_of_the_caller_reaches_the_caller(self):
        """The caller's own pending write is not swallowed with the bookkeeping."""
        self.env.cr.execute(
            'ALTER TABLE res_partner ADD CONSTRAINT test_18825_caller '
            "CHECK (name <> 'Invalid Caller Write')")

        with self.assertRaises(pg_errors.CheckViolation):
            self.partner.write({'name': 'Invalid Caller Write'})
            self.client.execute(QUERY)
