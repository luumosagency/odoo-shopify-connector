# -*- coding: utf-8 -*-
"""A best-effort step that fails must not poison the queue line.

The connector is full of deliberate "best-effort, never raises" steps: payment
detail stamping, refund backfill, the cancellation mirror, fulfillment-order
stamping, tax verification, result summaries, chatter, ``luumos.shopify.log`` writes.
Each is a broad ``except Exception`` that logs and carries on.

That is correct only while the swallowed exception came from Python. When it
came from the DATABASE, Postgres has already aborted the transaction, so
swallowing it without rolling back leaves the cursor dead: every later
statement on the line answers

    current transaction is aborted, commands ignored until end of transaction
    block

— including the ``luumos.shopify.log`` write in the handler's own except branch, which is
why nothing was recorded anywhere. The line then burned its first attempt on a
message that names no cause, and only the retry worked.

Two tests:

* a behavioural one — an order import whose payment-detail stamping runs a
  failing statement still completes, and the REAL error reaches ``luumos.shopify.log``;
* a code-shape one — no best-effort block that touches the database is left
  unguarded, so the next one written gets a savepoint too.
"""
import ast
import json
import os

from odoo.tests import TransactionCase, tagged

MODULE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

FIXTURE_DIR = os.path.join(os.path.dirname(__file__), 'fixtures')
ORDER_GID = 'gid://shopify/Order/5001234567890'
CUSTOMER_GID = 'gid://shopify/Customer/7001234567890'
VARIANT_GID_1 = 'gid://shopify/ProductVariant/45001234567890'
VARIANT_GID_2 = 'gid://shopify/ProductVariant/45001234567891'


def _load_order():
    with open(os.path.join(FIXTURE_DIR, 'order_with_line_items.json'), encoding='utf-8') as fh:
        return json.load(fh)['data']['order']


@tagged('post_install', '-at_install')
class TestLuumosShopifyBestEffortSavepoint(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Best Effort Test Shop',
            'company_id': cls.env.company.id,
            'luumos_shopify_shop_domain': 'best-effort-test.myshopify.com',
            'luumos_shopify_currency_code': 'CHF',
        })
        cls.queue = cls.env['luumos.shopify.order.queue'].create({
            'luumos_shopify_instance_id': cls.instance.id,
        })
        cls.Mapper = cls.env['luumos.shopify.external.id']

        cls.partner = cls.env['res.partner'].create({
            'name': 'Claudio Jampen', 'email': 'claudio@example.ch', 'customer_rank': 1,
        })
        cls.Mapper._luumos_shopify_set(cls.instance, cls.partner, 'customer', CUSTOMER_GID)
        for gid, code in ((VARIANT_GID_1, 'BE-1'), (VARIANT_GID_2, 'BE-2')):
            product = cls.env['product.product'].create({
                'name': 'Best Effort %s' % code, 'default_code': code,
                'type': 'consu', 'invoice_policy': 'order',
                'list_price': 27.66, 'taxes_id': [(6, 0, [])],
            })
            cls.Mapper._luumos_shopify_set(cls.instance, product, 'variant', gid)

    def _make_line(self):
        line = self.env['luumos.shopify.order.queue.line'].create({
            'luumos_shopify_queue_id': self.queue.id,
            'luumos_shopify_instance_id': self.instance.id,
            'entity_type': 'order',
            'direction': 'inbound',
            'external_id': ORDER_GID,
            'payload': json.dumps({'body': {}}),
        })
        data = json.loads(json.dumps(_load_order()))
        self.patch(type(line), '_luumos_shopify_hydrate', lambda self, _d=data: _d)
        return line

    # ------------------------------------------------------------------ #
    #  The bug: a DB failure inside a best-effort step killed the line     #
    # ------------------------------------------------------------------ #

    def test_a_best_effort_step_that_fails_in_the_database_still_imports(self):
        """Payment-detail stamping runs a failing statement; the order lands."""
        line = self._make_line()

        def boom(self, instance, order, body):
            # A genuine Postgres error — this is what aborts the transaction.
            self.env.cr.execute('SELECT 1 / 0')

        self.patch(type(line), '_luumos_shopify_stamp_order_payments', boom)

        line._luumos_shopify_process()          # must not raise

        order = self.Mapper._luumos_shopify_resolve(self.instance, 'order', ORDER_GID)
        self.assertTrue(order, 'the order must still be imported and mapped')
        self.assertEqual(line.res_model, 'sale.order')
        self.assertEqual(line.res_id, order.id)

    def test_the_swallowed_database_error_is_recorded(self):
        """The handler's own log entry survives, naming the REAL cause.

        Before the savepoint the except branch wrote its `luumos.shopify.log` row on an
        already-dead cursor, so the failure left no trace at all.
        """
        line = self._make_line()

        def boom(self, instance, order, body):
            self.env.cr.execute('SELECT 1 / 0')

        self.patch(type(line), '_luumos_shopify_stamp_order_payments', boom)
        line._luumos_shopify_process()

        logs = self.env['luumos.shopify.log'].search([
            ('luumos_shopify_instance_id', '=', self.instance.id),
            ('summary', 'like', 'Could not stamp Shopify payment detail'),
        ])
        self.assertTrue(logs, 'the swallowed failure must be logged')
        self.assertIn('division by zero', (logs[0].message or '').lower(),
                      'the log must name the real error, not a secondary one')

    # ------------------------------------------------------------------ #
    #  The convention, enforced                                           #
    # ------------------------------------------------------------------ #

    # A body mentioning any of these reaches the ORM / the cursor, so a failure
    # in it can abort the transaction.
    _DB_HINTS = (
        '.write(', '.create(', '.unlink(', '.sudo()', '_luumos_shopify_log(',
        'message_post(', '.flush(', 'env.cr.execute', '_stamp', '.search(',
        'action_', '._luumos_shopify_',
    )

    @staticmethod
    def _catches_broad(handler):
        node = handler.type
        if node is None:
            return True
        parts = (node.elts if isinstance(node, ast.Tuple) else [node])
        return any(ast.unparse(p) in ('Exception', 'BaseException') for p in parts)

    @staticmethod
    def _has_savepoint(node):
        return any(
            'savepoint' in ast.unparse(item.context_expr)
            for child in ast.walk(node) if isinstance(child, ast.With)
            for item in child.items
        )

    def test_no_best_effort_block_touches_the_database_unguarded(self):
        """Every swallowing try that reaches the ORM runs inside a savepoint."""
        offenders = []
        for sub in ('models', 'controllers', 'wizard', 'services'):
            root = os.path.join(MODULE_DIR, sub)
            for dirpath, _dirs, files in os.walk(root):
                if '__pycache__' in dirpath:
                    continue
                for name in sorted(files):
                    if not name.endswith('.py'):
                        continue
                    path = os.path.join(dirpath, name)
                    with open(path, encoding='utf-8') as fh:
                        tree = ast.parse(fh.read())

                    # A compute is exempt: `cr.savepoint()` flushes, and
                    # flushing while computing is a hazard of its own.
                    exempt = set()
                    for fn in ast.walk(tree):
                        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                            continue
                        decorators = [ast.unparse(d) for d in fn.decorator_list]
                        if fn.name.startswith('_compute_') or any('depends' in d for d in decorators):
                            exempt.update(id(n) for n in ast.walk(fn)
                                          if isinstance(n, ast.Try))

                    for node in ast.walk(tree):
                        if not isinstance(node, ast.Try) or id(node) in exempt:
                            continue
                        broad = [h for h in node.handlers if self._catches_broad(h)]
                        if not broad:
                            continue
                        # A handler that re-raises does not swallow anything.
                        if all(any(isinstance(n, ast.Raise) for n in ast.walk(h))
                               for h in broad):
                            continue
                        if self._has_savepoint(node):
                            continue
                        # A handler that rolls the transaction back does not
                        # leave the cursor dead either.
                        if all('rollback(' in ast.unparse(h) for h in broad):
                            continue
                        body = '\n'.join(ast.unparse(s) for s in node.body)
                        if any(hint in body for hint in self._DB_HINTS):
                            rel = os.path.relpath(path, MODULE_DIR)
                            offenders.append('%s:%d' % (rel, node.lineno))

        self.assertEqual(
            offenders, [],
            'These try/except blocks swallow every exception while touching the '
            'database, so a DB-level failure in them aborts the transaction and '
            'everything after them fails with "current transaction is aborted" '
            '. Wrap the body in `with self.env.cr.savepoint():` — or, if '
            'the step may not fail silently at all, let it raise:\n  '
            + '\n  '.join(offenders))
