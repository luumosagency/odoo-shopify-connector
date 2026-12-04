# -*- coding: utf-8 -*-
"""Per-API-call execution log.

Mirrors the pattern in aftership_tracking_connector and jtl_ffn_connector:
every HTTP call to Shopify (GraphQL, OAuth token exchange, etc.) writes a
single row here, capturing timing, status code, and a short summary.
Inserts must never raise — logging failures can never break the actual
sync flow.

The log answers "did the last sync succeed?", "what 4xx errors are we
seeing?", "which queries are slow?" — without parsing odoo.sh logs.
Daily auto-purge keeps the table bounded.
"""
import logging
import re

from odoo import api, fields, models

_logger = logging.getLogger(__name__)

# Map top-level GraphQL field → operation bucket. Used by _operation_from_query
# to classify each call into a small set of stable categories that show up in
# the search filter "Group By: Operation".
_OPERATION_BUCKETS = {
    # Catalog
    'products': 'products', 'product': 'products',
    'productCreate': 'products', 'productUpdate': 'products',
    'productVariantsBulkCreate': 'products', 'productVariantsBulkUpdate': 'products',
    'productDelete': 'products',
    # Inventory
    'inventoryLevels': 'inventory', 'inventoryLevel': 'inventory',
    'inventoryAdjustQuantities': 'inventory', 'inventorySetQuantities': 'inventory',
    # Orders
    'orders': 'orders', 'order': 'orders',
    'orderUpdate': 'orders', 'orderEditBegin': 'orders',
    # Fulfillments
    'fulfillments': 'fulfillments', 'fulfillment': 'fulfillments',
    'fulfillmentCreateV2': 'fulfillments', 'fulfillmentCreate': 'fulfillments',
    'fulfillmentOrderMove': 'fulfillments', 'fulfillmentOrderSplit': 'fulfillments',
    # Refunds / returns
    'refundCreate': 'refunds', 'refunds': 'refunds',
    'returns': 'returns', 'return': 'returns',
    # Customers
    'customers': 'customers', 'customer': 'customers',
    'customerCreate': 'customers', 'customerUpdate': 'customers',
    # Webhooks
    'webhookSubscriptions': 'webhooks',
    'webhookSubscriptionCreate': 'webhooks', 'webhookSubscriptionDelete': 'webhooks',
    # Markets
    'markets': 'markets',
    # Metafields
    'metafieldDefinitions': 'metafields', 'metafieldsSet': 'metafields',
    'metafields': 'metafields', 'metafield': 'metafields',
    # Payouts
    'shopifyPaymentsAccount': 'payouts',
    # Locations
    'locations': 'locations', 'location': 'locations',
    # Shop info
    'shop': 'shop',
    # Bulk Ops
    'bulkOperationRunQuery': 'bulk_op', 'currentBulkOperation': 'bulk_op',
    'bulkOperationRunMutation': 'bulk_op',
}

# First identifier following `query`/`mutation` or the opening `{`.
_TOP_FIELD_RE = re.compile(
    r'(?:query|mutation)\s+[\w\d_]*\s*(?:\([^)]*\))?\s*\{\s*([\w\d_]+)|^\s*\{\s*([\w\d_]+)',
    re.MULTILINE | re.DOTALL,
)


def _operation_from_query(query):
    """Pull the first top-level GraphQL field from the query string and
    bucket it. Falls back to 'other' if the query is unparseable.
    """
    if not query:
        return 'other'
    match = _TOP_FIELD_RE.search(query)
    if not match:
        return 'other'
    field = match.group(1) or match.group(2) or ''
    return _OPERATION_BUCKETS.get(field, 'other')


def _operation_label_from_query(query):
    """Return the raw GraphQL top-level field name (or empty)."""
    if not query:
        return ''
    match = _TOP_FIELD_RE.search(query)
    if not match:
        return ''
    return (match.group(1) or match.group(2) or '')[:64]


class ShopifyExecutionLog(models.Model):
    _name = 'shpfy.execution.log'
    _description = 'Shopify Execution Log'
    _order = 'id desc'
    _rec_name = 'endpoint'

    shpfy_instance_id = fields.Many2one(
        'shpfy.instance', string='Instance', ondelete='cascade', index=True,
        help='The instance the call belongs to. Empty for app-level calls '
             '(e.g. OAuth token exchange before an instance is fully linked).',
    )
    http_method = fields.Char(string='Method', readonly=True)
    endpoint = fields.Char(string='Endpoint', readonly=True, index=True)
    operation = fields.Selection([
        ('shop', 'Shop'),
        ('products', 'Products / Variants'),
        ('inventory', 'Inventory'),
        ('orders', 'Orders'),
        ('fulfillments', 'Fulfillments'),
        ('refunds', 'Refunds'),
        ('returns', 'Returns'),
        ('customers', 'Customers'),
        ('webhooks', 'Webhooks'),
        ('markets', 'Markets'),
        ('metafields', 'Metafields'),
        ('payouts', 'Payouts'),
        ('locations', 'Locations'),
        ('bulk_op', 'Bulk Operation'),
        ('oauth', 'OAuth / Auth'),
        ('rss', 'Changelog RSS'),
        ('other', 'Other'),
    ], string='Operation', readonly=True, index=True, default='other')
    operation_label = fields.Char(
        string='GraphQL Op',
        help='Raw GraphQL top-level field name (or short label for non-GraphQL calls).',
        readonly=True,
    )
    status_code = fields.Integer(string='Status', readonly=True)
    success = fields.Boolean(string='Success', readonly=True, index=True)
    duration_ms = fields.Integer(string='Duration (ms)', readonly=True)
    message = fields.Char(string='Summary', readonly=True)
    actual_cost = fields.Integer(
        string='GraphQL Cost', readonly=True,
        help='extensions.cost.actualQueryCost from the Shopify response. 0 for non-GraphQL.',
    )

    @api.model
    def _record_call(
        self, *,
        instance=None, http_method='POST', endpoint=None,
        status_code=0, duration_ms=0, message=None,
        operation=None, operation_label=None, actual_cost=0,
        query=None,
    ):
        """Create an execution log entry. Never raises.

        Args:
            instance: shpfy.instance record or False.
            http_method: HTTP verb (default 'POST' since GraphQL is always POST).
            endpoint: URL or short identifier.
            status_code: HTTP status; 0 if the call never returned.
            duration_ms: wall-clock duration of the call in ms.
            message: short summary (error text or success label); truncated to 255.
            operation: explicit operation bucket; auto-derived from `query` if omitted.
            operation_label: explicit GraphQL field name; auto-derived if omitted.
            actual_cost: GraphQL cost points; 0 for non-GraphQL.
            query: original GraphQL query string (used to auto-derive operation+label).
        """
        try:
            with self.env.cr.savepoint():
                if not operation and query:
                    operation = _operation_from_query(query)
                if not operation_label and query:
                    operation_label = _operation_label_from_query(query)
                self.sudo().create({
                    'shpfy_instance_id': instance.id if instance else False,
                    'http_method': (http_method or 'POST').upper()[:16],
                    'endpoint': (endpoint or '')[:512],
                    'operation': operation or 'other',
                    'operation_label': (operation_label or '')[:64],
                    'status_code': int(status_code or 0),
                    'success': bool(status_code and 200 <= int(status_code) < 400),
                    'duration_ms': int(duration_ms or 0),
                    'message': (message or '')[:255],
                    'actual_cost': int(actual_cost or 0),
                })
        except Exception as exc:
            # Logging must NEVER break the sync. Demote the "table missing"
            # case to DEBUG so a mid-upgrade window doesn't paint the
            # odoo.sh status red; everything else stays at WARNING.
            msg = str(exc)
            if 'has no table' in msg or 'relation "shpfy_execution_log" does not exist' in msg:
                _logger.debug(
                    'shopify_connector_by_luumos: execution log table missing — '
                    'run a module upgrade. (%s)', msg,
                )
            else:
                _logger.warning(
                    'shopify_connector_by_luumos: failed to record execution log: %s', exc,
                )

    @api.model
    def _shpfy_cron_purge_execution_log(self):
        """Auto-delete old execution log entries.

        Configured via ir.config_parameter:
        - shopify_connector_by_luumos.is_execution_log_delete — master toggle
        - shopify_connector_by_luumos.shopify_execution_log_dlt — retention days
        """
        from datetime import timedelta

        Param = self.env['ir.config_parameter'].sudo()
        if not Param.get_param('shopify_connector_by_luumos.is_execution_log_delete'):
            return
        try:
            days = int(Param.get_param('shopify_connector_by_luumos.shopify_execution_log_dlt', default='0') or 0)
        except (TypeError, ValueError):
            days = 0
        if not days:
            return

        cutoff = fields.Datetime.now() - timedelta(days=days)
        stale = self.search(
            [('create_date', '<', cutoff)],
            limit=2000, order='create_date asc',
        )
        if stale:
            _logger.info(
                'shopify_connector_by_luumos: purging %d execution-log entries older than %d days',
                len(stale), days,
            )
            stale.unlink()
