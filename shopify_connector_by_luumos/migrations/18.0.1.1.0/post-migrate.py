# -*- coding: utf-8 -*-
"""Queue lines read "Order 1001" instead of "[order] gid://shopify/Order/1001".

The name is a stored compute, so lines queued before this version keep the
old label until they are recomputed here, in batches.
"""
from odoo import SUPERUSER_ID, api

from odoo.addons.shopify_connector_by_luumos.models.mixins.luumos_shopify_queue_constants import (
    LUUMOS_SHOPIFY_QUEUE_LINE_MODELS,
)

BATCH = 5000


def migrate(cr, version):
    if not version:
        return
    env = api.Environment(cr, SUPERUSER_ID, {})
    for model_name in LUUMOS_SHOPIFY_QUEUE_LINE_MODELS:
        if model_name not in env:
            continue
        Line = env[model_name]
        cr.execute(f'SELECT id FROM {Line._table} ORDER BY id')
        ids = [row[0] for row in cr.fetchall()]
        for start in range(0, len(ids), BATCH):
            lines = Line.browse(ids[start:start + BATCH])
            env.add_to_compute(Line._fields['name'], lines)
            lines.flush_recordset(['name'])
            env.invalidate_all()
