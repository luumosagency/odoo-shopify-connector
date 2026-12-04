# -*- coding: utf-8 -*-
"""A fake external warehouse (3PL) for tests.

Implements the ``stock.picking._luumos_shopify_3pl_*`` extension points the way a
warehouse bridge would, without any network. ``send(picking, status)`` puts a
delivery at the warehouse; status is ``'open'`` (can still be cancelled),
``'picking'`` (too late) or ``'down'`` (unreachable). ``later`` switches a
delivery's status between the read-only check and the cancel.
"""
from contextlib import contextmanager
from unittest.mock import patch

SKIP_KEY = 'fake_warehouse_skip'


class FakeWarehouse:

    def __init__(self):
        self.status = {}
        self.later = {}
        self.calls = []
        self.skip_contexts = []

    def send(self, picking, status='open'):
        self.status[picking.id] = status

    def at_warehouse(self, picking):
        return picking.id in self.status

    def cancels(self):
        return [c for c in self.calls if c[0] == 'cancel']

    def resends(self):
        return [c for c in self.calls if c[0] == 'resend']

    @contextmanager
    def running(self, env):
        wh = self

        def applies(rec):
            rec.ensure_one()
            return rec.id in wh.status and rec.state not in ('done', 'cancel')

        def blockers(rec):
            out = {}
            for picking in rec.filtered(lambda p: p._luumos_shopify_3pl_applies()):
                wh.calls.append(('check', picking.id))
                status = wh.status[picking.id]
                if status == 'picking':
                    out[picking] = 'too_late'
                elif status == 'down':
                    out[picking] = 'error'
            return out

        def try_cancel(rec, reason=None):
            rec.ensure_one()
            if not rec._luumos_shopify_3pl_applies():
                return 'skipped'
            wh.calls.append(('cancel', rec.id))
            status = wh.later.pop(rec.id, None) or wh.status[rec.id]
            if status == 'picking':
                return 'too_late'
            if status == 'down':
                return 'error'
            wh.status[rec.id] = 'cancelled'
            return 'cancelled'

        def resend(rec):
            for picking in rec:
                wh.calls.append(('resend', picking.id))
                wh.status.pop(picking.id, None)

        def skip_context(rec):
            wh.skip_contexts.append(rec.ids)
            return {SKIP_KEY: True}

        Picking = type(env['stock.picking'])
        with patch.multiple(
                Picking,
                _luumos_shopify_3pl_applies=applies,
                _luumos_shopify_3pl_cancel_blockers=blockers,
                _luumos_shopify_3pl_try_cancel=try_cancel,
                _luumos_shopify_3pl_resend=resend,
                _luumos_shopify_3pl_skip_cancel_context=skip_context):
            yield wh
