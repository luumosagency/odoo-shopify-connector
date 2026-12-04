# -*- coding: utf-8 -*-
"""Shopify Payments payout queue (finance).

Payout import is fundamentally a periodic PULL that spans many orders (fetch the
last N days of payouts, then each payout's balance transactions), not a
per-webhook work unit bound to a single external id. It therefore does NOT fit
the one-entity-per-line queue model cleanly, so the real work lives on
``luumos.shopify.payout._luumos_shopify_import_payouts`` and is driven by its own
scheduled action (Settings > Import Payouts).

This queue is kept as a thin trigger seam: an inbound payment line delegates to
that import method so a payout import CAN be kicked from the queue/webhook path
too (e.g. a ``shopify_payments/payouts`` topic, if ever subscribed). The
``payload`` may carry ``{'days': N}`` to bound the import window; otherwise the
model default applies. This is why `payment` is a cron-backed sync and its queue
cannot be switched on in Settings.
"""
import json

from odoo import fields, models


class LuumosShopifyPaymentQueue(models.Model):
    _name = 'luumos.shopify.payment.queue'
    _inherit = 'luumos.shopify.queue.header.mixin'
    _description = 'Shopify Payment Queue'

    line_ids = fields.One2many('luumos.shopify.payment.queue.line', 'luumos_shopify_queue_id', string='Lines')


class LuumosShopifyPaymentQueueLine(models.Model):
    _name = 'luumos.shopify.payment.queue.line'
    _inherit = 'luumos.shopify.queue.line.mixin'
    _description = 'Shopify Payment Queue Line'

    _luumos_shopify_entity_type = 'payment'
    _luumos_shopify_header_model = 'luumos.shopify.payment.queue'
    _luumos_shopify_sync_param = 'shopify_connector_by_luumos.sync_payment'
    _luumos_shopify_purge_param = 'shopify_connector_by_luumos.shopify_payment_queue_dlt'

    luumos_shopify_queue_id = fields.Many2one(
        'luumos.shopify.payment.queue', required=True, ondelete='cascade', index=True,
    )

    def _process_inbound(self):
        """Trigger a payout import for this line's instance.

        Delegates to the cron-backed importer on ``luumos.shopify.payout``. The heavy
        lifting (GraphQL fetch, statement generation, reconciliation) lives
        there; the queue is just an optional kick. Returns the standard
        ``{'actual_cost': ...}`` shape (cost is booked per-call by the GraphQL
        client, so we report 0 here).
        """
        self.ensure_one()
        days = 30
        if self.payload:
            try:
                body = (json.loads(self.payload) or {}).get('body') or {}
                if isinstance(body, dict) and body.get('days'):
                    days = int(body['days'])
            except (ValueError, TypeError):
                days = 30
        self.env['luumos.shopify.payout']._luumos_shopify_import_payouts(
            instance=self.luumos_shopify_instance_id, days=days)
        return {'actual_cost': 0}
