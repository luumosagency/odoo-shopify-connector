# -*- coding: utf-8 -*-
"""One list of every queue's jobs.

* Every queue line model shows up, one row per line, with a row id that
  points back at its line.
* The store's Waiting and Needs Attention counts come from it and cover every
  queue, not only orders.
* Retry and Dismiss act on the line behind the row.
"""
from odoo.exceptions import UserError
from odoo.tests import TransactionCase, tagged

from ..models.luumos_shopify_job import (
    LUUMOS_SHOPIFY_JOB_ID_FACTOR, LUUMOS_SHOPIFY_JOB_QUEUES,
)
from ..models.mixins.luumos_shopify_queue_constants import LUUMOS_SHOPIFY_QUEUE_LINE_MODELS


@tagged('post_install', '-at_install')
class TestLuumosShopifyJobs(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.Job = cls.env['luumos.shopify.job']
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Jobs Shop',
            'company_id': cls.env.company.id,
            'luumos_shopify_shop_domain': 'jobs-test.myshopify.com',
            'luumos_shopify_currency_code': 'CHF',
        })
        cls.other = cls.env['luumos.shopify.instance'].create({
            'name': 'Other Shop',
            'company_id': cls.env.company.id,
            'luumos_shopify_shop_domain': 'jobs-other.myshopify.com',
        })

    def _line(self, model, state, instance=None, **vals):
        instance = instance or self.instance
        queue = self.env[model.replace('.line', '')].create({
            'luumos_shopify_instance_id': instance.id, 'trigger_source': 'manual'})
        return self.env[model].create(dict({
            'luumos_shopify_queue_id': queue.id,
            'luumos_shopify_instance_id': instance.id,
            'direction': 'inbound',
            'state': state,
        }, **vals))

    def _job(self, line):
        position = LUUMOS_SHOPIFY_QUEUE_LINE_MODELS.index(line._name)
        return self.Job.browse(line.id * LUUMOS_SHOPIFY_JOB_ID_FACTOR + position)

    def test_every_queue_has_a_label(self):
        self.assertEqual(len(LUUMOS_SHOPIFY_JOB_QUEUES), len(LUUMOS_SHOPIFY_QUEUE_LINE_MODELS))
        self.assertLess(len(LUUMOS_SHOPIFY_QUEUE_LINE_MODELS), LUUMOS_SHOPIFY_JOB_ID_FACTOR)
        for model_name, (queue, _label) in zip(LUUMOS_SHOPIFY_QUEUE_LINE_MODELS,
                                               LUUMOS_SHOPIFY_JOB_QUEUES):
            self.assertEqual(self.env[model_name]._luumos_shopify_entity_type, queue)

    def test_a_line_of_every_queue_is_a_job(self):
        lines = [self._line(model, 'pending') for model in LUUMOS_SHOPIFY_QUEUE_LINE_MODELS]
        jobs = self.Job.search([('luumos_shopify_instance_id', '=', self.instance.id)])
        self.assertEqual(len(jobs), len(lines))
        for line in lines:
            job = self._job(line)
            self.assertEqual((job.line_model, job.line_id), (line._name, line.id))
            self.assertEqual(job.queue, line._luumos_shopify_entity_type)
            self.assertEqual(job.company_id, self.env.company)

    def test_counts_cover_every_queue_and_only_their_store(self):
        self._line('luumos.shopify.order.queue.line', 'dead_letter')
        self._line('luumos.shopify.stock.queue.line', 'retrying')
        self._line('luumos.shopify.fulfillment.queue.line', 'pending')
        self._line('luumos.shopify.customer.queue.line', 'claimed')
        self._line('luumos.shopify.product.queue.line', 'done')
        self._line('luumos.shopify.order.queue.line', 'dead_letter', instance=self.other)
        self.instance.invalidate_recordset()
        self.assertEqual(self.instance.luumos_shopify_attention_count, 2)
        self.assertEqual(self.instance.luumos_shopify_pending_jobs_count, 2)
        self.assertEqual(self.other.luumos_shopify_attention_count, 1)

    def test_a_new_store_counts_nothing(self):
        new = self.env['luumos.shopify.instance'].new({'name': 'Draft'})
        self.assertEqual(new.luumos_shopify_attention_count, 0)
        self.assertEqual(new.luumos_shopify_pending_jobs_count, 0)

    def test_retry_restarts_a_failed_job_and_hurries_a_retrying_one(self):
        failed = self._line('luumos.shopify.order.queue.line', 'dead_letter',
                            attempt=8, last_error='boom')
        retrying = self._line('luumos.shopify.refund.queue.line', 'retrying', attempt=3)
        (self._job(failed) | self._job(retrying)).action_luumos_shopify_retry()
        self.assertEqual(failed.state, 'pending')
        self.assertEqual(failed.attempt, 0)
        self.assertFalse(failed.last_error)
        self.assertEqual(retrying.state, 'pending')

    def test_retry_refuses_finished_jobs(self):
        done = self._line('luumos.shopify.order.queue.line', 'done')
        with self.assertRaises(UserError):
            self._job(done).action_luumos_shopify_retry()

    def test_dismiss_closes_open_jobs_and_leaves_done_ones(self):
        failed = self._line('luumos.shopify.order.queue.line', 'dead_letter')
        done = self._line('luumos.shopify.stock.queue.line', 'done')
        (self._job(failed) | self._job(done)).action_luumos_shopify_dismiss()
        self.assertEqual(failed.state, 'cancelled')
        self.assertEqual(done.state, 'done')
        self.assertFalse(self._job(failed).needs_attention)

    def test_the_store_buttons_open_its_jobs_of_every_queue(self):
        action = self.instance.action_luumos_shopify_view_attention()
        self.assertEqual(action['res_model'], 'luumos.shopify.job')
        self.assertIn(('luumos_shopify_instance_id', '=', self.instance.id), action['domain'])
        self.assertEqual(action['context'], {'search_default_attention': 1})
        self.assertIn('Jobs Shop', action['name'])

    def test_open_details_opens_the_queue_line(self):
        line = self._line('luumos.shopify.return.queue.line', 'retrying')
        action = self._job(line).action_luumos_shopify_open_line()
        self.assertEqual((action['res_model'], action['res_id']), (line._name, line.id))

    # -- names ------------------------------------------------------------ #

    def test_a_shopify_gid_reads_as_kind_and_number(self):
        order = self._line('luumos.shopify.order.queue.line', 'pending',
                           external_id='gid://shopify/Order/1001')
        fo = self._line('luumos.shopify.fulfillment.queue.line', 'pending',
                        external_id='gid://shopify/FulfillmentOrder/55?inline=1')
        self.assertEqual(order.name, 'Order 1001')
        self.assertEqual(fo.name, 'Fulfillment Order 55')
        self.assertEqual(self._job(order).name, 'Order 1001')

    def test_other_ids_are_shown_as_they_are(self):
        line = self._line('luumos.shopify.stock.queue.line', 'pending',
                          external_id='4711:loc-2')
        self.assertEqual(line.name, '4711:loc-2')

    def test_a_line_bound_to_a_record_shows_that_record(self):
        partner = self.env['res.partner'].create({'name': 'Ada Dancer'})
        line = self._line('luumos.shopify.customer.queue.line', 'pending',
                          res_model='res.partner', res_id=partner.id)
        self.assertEqual(line.name, 'Ada Dancer')
        unbound = self._line('luumos.shopify.customer.queue.line', 'pending')
        self.assertEqual(unbound.name, 'Not linked yet')
