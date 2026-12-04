# -*- coding: utf-8 -*-
"""Queue job numbers must never lock.

A "no gap" sequence row-locks until the transaction commits, so one long
header-creating transaction (the stock Full Reset) made every other header
creation fail with LockNotAvailable — and a stock hook that failed lost its
export.
"""
import importlib.util
import os

from odoo.modules.module import get_module_path
from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestLuumosShopifyJobSequence(TransactionCase):

    def test_the_job_sequence_is_standard(self):
        sequence = self.env.ref('shopify_connector_by_luumos.ir_sequence_luumos_shopify_job')
        self.assertEqual(sequence.implementation, 'standard')

    def test_the_migration_switches_a_no_gap_sequence(self):
        sequence = self.env.ref('shopify_connector_by_luumos.ir_sequence_luumos_shopify_job')
        sequence.implementation = 'no_gap'
        path = os.path.join(get_module_path('shopify_connector_by_luumos'),
                            'migrations', '18.0.2.115.3', 'post-migrate.py')
        spec = importlib.util.spec_from_file_location('luumos_shopify_mig_115_3', path)
        migration = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(migration)
        migration.migrate(self.env.cr, '18.0.2.115.2')
        sequence.invalidate_recordset()
        self.assertEqual(sequence.implementation, 'standard')
        self.assertTrue(sequence.next_by_id().startswith('SHJOB/'))
