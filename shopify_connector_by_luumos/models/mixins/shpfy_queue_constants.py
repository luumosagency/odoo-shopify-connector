# -*- coding: utf-8 -*-
"""Shared constants for the shpfy per-entity queue subsystem."""

# Priority lanes (lower drains first).
PRIORITY_WEBHOOK = 10
PRIORITY_CRON = 50
PRIORITY_BULK = 90

# Retry / backoff.
MAX_ATTEMPTS = 8
BASE_BACKOFF_SECONDS = 30
MAX_BACKOFF_SECONDS = 60 * 60  # 1 hour cap

# Syncs whose queue handlers are implemented enough to enable safely from
# Settings. Enabling a sync NOT in this set would dead-letter its lines (the
# mixin handler still raises NotImplementedError), so the Settings UI locks the
# toggle and set_values() refuses to turn it on. Add an entity here once its
# handler is implemented.
SHPFY_READY_SYNCS = {
    'product',      # inbound catalog import
    'customer',     # inbound customer import + email dedup
    'order',        # inbound order create/update
    'fulfillment',  # outbound tracking (inbound = safe no-op for now)
    'return',       # inbound return -> picking, outbound
                    # returnProcess (+issueRefund) / returnClose / returnCancel
    'refund',       # inbound refund -> credit note
    'stock',        # inbound inventory + outbound export
    'metafield',    # push/pull metafields
    'order_removal',     # outbound refund (sale_order_removal wizard)
    'order_replacement', # outbound order edit (sale_order_replacement wizard)
    'order_cancel',      # outbound orderCancel + credit-note settlement (Cancel in Shopify wizard)
    # 'payment' stays locked: payouts run via their own (manual) finance crons,
    # not the queue toggle, and are the least-verified handler.
}

# Every concrete queue line model. Housekeeping crons (purge / dedup-GC) iterate
# this list. Keep in sync when adding a new per-entity queue.
SHPFY_QUEUE_LINE_MODELS = [
    'shpfy.order.queue.line',
    'shpfy.fulfillment.queue.line',
    'shpfy.return.queue.line',
    'shpfy.refund.queue.line',
    'shpfy.payment.queue.line',
    'shpfy.stock.queue.line',
    'shpfy.product.queue.line',
    'shpfy.customer.queue.line',
    'shpfy.metafield.queue.line',
    'shpfy.order.removal.queue.line',
    'shpfy.order.replacement.queue.line',
    'shpfy.order.cancel.queue.line',
]
