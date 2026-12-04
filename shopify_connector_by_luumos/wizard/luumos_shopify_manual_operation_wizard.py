# -*- coding: utf-8 -*-
"""Manual Import / Export wizard.

Every Shopify ↔ Odoo sync in this module normally happens through the queue
spine, fed by a webhook, a cron drain, or a bulk backfill (see
``models/mixins/luumos_shopify_queue_line_mixin.py``). This wizard is a FOURTH trigger
source — "manual" — that lets an operator drive any of those same per-entity
queues by hand from the Shopify instance form: paste a Shopify GID (or numeric
id), pick a date range, or pick Odoo records, and the wizard enqueues exactly
the same work unit a webhook would have created.

Nothing here talks to Shopify with anything but GraphQL: single-GID lookups
reuse each queue line's own hydrate query (``_luumos_shopify_hydrate_query`` /
``_process_outbound``), and the date-range search uses one small generic
GraphQL search query (``_LUUMOS_SHOPIFY_SEARCH_QUERY``) shared across orders / customers
/ products.

The wizard never talks to Shopify directly for a single-record operation — it
only creates a queue line and leaves the actual GraphQL call to that entity's
existing ``_process_inbound`` / ``_process_outbound`` handler, so behaviour
(idempotency, retries, cost accounting) stays identical to the webhook path.
"""
import logging
import re
import uuid
from datetime import timedelta

from odoo import _, api, fields, models
from odoo.exceptions import UserError
from odoo.tools import plaintext2html

from ..models.mixins.luumos_shopify_queue_constants import PRIORITY_BULK, PRIORITY_CRON

_logger = logging.getLogger(__name__)

# Shopify GID "kind" used to build gid://shopify/<Kind>/<n> from a bare numeric
# id, per operation. Keyed by the wizard's `operation` selection value.
_LUUMOS_SHOPIFY_GID_KIND = {
    'order': 'Order',
    'customer': 'Customer',
    'product': 'Product',
    'fulfillment': 'Fulfillment',
    'return': 'Return',
    'refund': 'Refund',
    'stock': 'InventoryItem',
}

# operation -> concrete queue line model.
_LUUMOS_SHOPIFY_QUEUE_LINE_MODEL = {
    'order': 'luumos.shopify.order.queue.line',
    'customer': 'luumos.shopify.customer.queue.line',
    'product': 'luumos.shopify.product.queue.line',
    'fulfillment': 'luumos.shopify.fulfillment.queue.line',
    'return': 'luumos.shopify.return.queue.line',
    'refund': 'luumos.shopify.refund.queue.line',
    'stock': 'luumos.shopify.stock.queue.line',
    'metafield': 'luumos.shopify.metafield.queue.line',
    'payment': 'luumos.shopify.payment.queue.line',
}

# operation -> concrete queue header model (used to group a batch for chatter).
_LUUMOS_SHOPIFY_QUEUE_HEADER_MODEL = {
    'order': 'luumos.shopify.order.queue',
    'customer': 'luumos.shopify.customer.queue',
    'product': 'luumos.shopify.product.queue',
    'fulfillment': 'luumos.shopify.fulfillment.queue',
    'return': 'luumos.shopify.return.queue',
    'refund': 'luumos.shopify.refund.queue',
    'stock': 'luumos.shopify.stock.queue',
    'metafield': 'luumos.shopify.metafield.queue',
    'payment': 'luumos.shopify.payment.queue',
}

# operation -> (supports inbound?, supports outbound?) — mirrors what each
# queue line model actually implements (see models/queues/*.py).
_LUUMOS_SHOPIFY_SUPPORTED_DIRECTIONS = {
    'order': ('inbound', 'outbound'),
    'customer': ('inbound', 'outbound'),
    'product': ('inbound', 'outbound'),
    'fulfillment': ('inbound', 'outbound'),
    'return': ('inbound',),
    'refund': ('inbound',),
    'stock': ('inbound', 'outbound'),
    'metafield': ('inbound', 'outbound'),
    'payment': ('inbound',),
    'migration': ('inbound',),
}

# operation -> Shopify search root + date field, for the date-range mode.
_LUUMOS_SHOPIFY_SEARCH_ROOT = {
    'order': ('orders', 'created_at'),
    'customer': ('customers', 'updated_at'),
    'product': ('products', 'updated_at'),
}

# Generic "give me the GIDs of everything matching this search query" — reused
# for every date-range operation so we don't need a bespoke query per entity.
_LUUMOS_SHOPIFY_SEARCH_QUERY = """
query luumosShopifyManualSearch($cursor: String, $query: String) {
  %(root)s(first: 100, after: $cursor, query: $query) {
    edges { node { id } }
    pageInfo { hasNextPage endCursor }
  }
}
"""

_LUUMOS_SHOPIFY_SEARCH_MAX_PAGES = 20  # 100/page → 2000 records; use Bulk Backfill beyond this.

_LUUMOS_SHOPIFY_METAFIELD_MODELS = {
    'product.template': 'metafield_product_tmpl_ids',
    'product.product': 'metafield_product_ids',
    'res.partner': 'metafield_partner_ids',
    'sale.order': 'metafield_order_ids',
}


class LuumosShopifyManualOperationWizard(models.TransientModel):
    _name = 'luumos.shopify.manual.operation.wizard'
    _description = 'Shopify Manual Import / Export'

    luumos_shopify_instance_id = fields.Many2one(
        'luumos.shopify.instance', string='Shopify Instance', required=True,
        default=lambda self: self.env.context.get('active_id'),
    )
    instance_state = fields.Selection(related='luumos_shopify_instance_id.state', readonly=True)

    operation = fields.Selection([
        ('order', 'Order'),
        ('customer', 'Customer'),
        ('product', 'Product'),
        ('fulfillment', 'Fulfillment'),
        ('return', 'Return'),
        ('refund', 'Refund'),
        ('stock', 'Inventory / Stock'),
        ('metafield', 'Metafield'),
        ('payment', 'Payment Payout'),
        ('migration', 'Link to Shopify'),
    ], required=True, default='order')

    direction = fields.Selection([
        ('inbound', 'Import (Shopify → Odoo)'),
        ('outbound', 'Export (Odoo → Shopify)'),
    ], required=True, default='inbound')

    input_mode = fields.Selection([
        ('ids', 'By Shopify ID / GID'),
        ('date_range', 'By Date Range'),
    ], default='ids', required=True,
        help='"By Date Range" runs a live GraphQL search and queues one line '
             'per match found (capped at %d records — use Bulk Backfill Products '
             'for a full catalog export instead).' % (_LUUMOS_SHOPIFY_SEARCH_MAX_PAGES * 100))

    external_ids = fields.Text(
        string='Shopify ID(s) / GID(s)',
        help='One per line (or comma-separated). Accepts a full GID '
             '(gid://shopify/Order/123456789) or a bare numeric id — the bare id '
             'is expanded to a GID automatically for this operation. For a '
             'Customer import you can also enter an email — it is resolved to the '
             'customer\'s Shopify GID via a Shopify lookup.',
    )
    date_from = fields.Datetime(string='From')
    date_to = fields.Datetime(string='To')

    # --- Order export (push newly-added order lines to Shopify) ---
    order_export_ids = fields.Many2many(
        'sale.order', 'luumos_shopify_manual_wiz_order_export_rel', string='Orders to Export',
        domain="[('luumos_shopify_external_id', '!=', False)]",
    )

    # --- Product export ---
    product_tmpl_ids = fields.Many2many(
        'product.template', string='Products to Export',
    )

    # --- Customer export ---
    customer_partner_ids = fields.Many2many(
        'res.partner', 'luumos_shopify_manual_wiz_customer_rel', string='Customers to Export',
    )

    # --- Fulfillment export ---
    picking_ids = fields.Many2many(
        'stock.picking', string='Deliveries to Fulfill',
        domain="[('picking_type_id.code', '=', 'outgoing'), ('state', '!=', 'cancel')]",
    )

    # --- Stock export ---
    stock_product_ids = fields.Many2many(
        'product.product', string='Variants to Push',
    )
    location_mapping_id = fields.Many2one(
        'luumos.shopify.location.mapping', string='Shopify Location',
        domain="[('luumos_shopify_instance_id', '=', luumos_shopify_instance_id)]",
        help='Determines both the Shopify location (GID) the quantity is pushed to '
             'and the Odoo stock location the on-hand quantity is read from. '
             'Leave it empty in Changed Since or Full Reset to cover every '
             'location that has Export Stock on.',
    )
    stock_mode = fields.Selection([
        ('variants', 'Selected Variants'),
        ('update', 'Changed Since'),
        ('reset', 'Full Reset'),
    ], string='What to Push', default='variants', required=True,
        help='Selected Variants pushes exactly the variants listed below.\n'
             'Changed Since pushes every variant whose stock moved since a '
             'date.\n'
             'Full Reset reconciles the whole location against Shopify.',
    )
    export_stock_from = fields.Datetime(
        string='Export Stock From',
        default=lambda self: fields.Datetime.now() - timedelta(hours=24),
        help='Changed Since only. Variants whose stock moved at or after this '
             'moment are pushed. Empty falls back to the location\'s own Last '
             'Stock Export, so consecutive runs continue where the previous '
             'one stopped.',
    )
    stock_dry_run = fields.Boolean(
        string='Dry Run', default=False,
        help='Count what would be pushed and report it, without queueing '
             'anything. Reset reads Shopify either way; it just does not '
             'enqueue.',
    )

    # --- Metafield push/pull ---
    metafield_model = fields.Selection([
        ('product.template', 'Product'),
        ('product.product', 'Variant'),
        ('res.partner', 'Customer'),
        ('sale.order', 'Order'),
    ], string='Record Type')
    metafield_product_tmpl_ids = fields.Many2many(
        'product.template', 'luumos_shopify_manual_wiz_mf_tmpl_rel', string='Products',
    )
    metafield_product_ids = fields.Many2many(
        'product.product', 'luumos_shopify_manual_wiz_mf_variant_rel', string='Variants',
    )
    metafield_partner_ids = fields.Many2many(
        'res.partner', 'luumos_shopify_manual_wiz_mf_partner_rel', string='Customers',
    )
    metafield_order_ids = fields.Many2many(
        'sale.order', 'luumos_shopify_manual_wiz_mf_order_rel', string='Orders',
    )

    # --- Payment payout ---
    days = fields.Integer(string='Days Back', default=30)

    # --- Link existing Odoo records to their Shopify counterpart ---
    migration_model = fields.Selection([
        ('product.template', 'Product'),
        ('res.partner', 'Customer'),
    ], string='Link', default='product.template')
    migration_product_tmpl_ids = fields.Many2many(
        'product.template', 'luumos_shopify_manual_wiz_mig_tmpl_rel', string='Products to Link',
    )
    migration_partner_ids = fields.Many2many(
        'res.partner', 'luumos_shopify_manual_wiz_mig_partner_rel', string='Customers to Link',
    )
    migration_dry_run = fields.Boolean(
        string='Preview Only', default=True,
        help='Report what would be linked, write nothing.',
    )

    result_summary = fields.Text(readonly=True)

    # ------------------------------------------------------------------ #
    #  Onchange helpers — keep the form uncluttered                       #
    # ------------------------------------------------------------------ #

    @api.onchange('operation')
    def _onchange_operation(self):
        for wiz in self:
            supported = _LUUMOS_SHOPIFY_SUPPORTED_DIRECTIONS.get(wiz.operation, ('inbound',))
            if wiz.direction not in supported:
                wiz.direction = supported[0]
            if wiz.operation not in _LUUMOS_SHOPIFY_SEARCH_ROOT:
                wiz.input_mode = 'ids'

    @api.onchange('direction')
    def _onchange_direction(self):
        for wiz in self:
            if wiz.direction == 'outbound':
                wiz.input_mode = 'ids'

    @api.constrains('operation', 'direction')
    def _check_direction_supported(self):
        for wiz in self:
            supported = _LUUMOS_SHOPIFY_SUPPORTED_DIRECTIONS.get(wiz.operation, ())
            if wiz.direction not in supported:
                raise UserError(_(
                    '%(op)s does not support %(dir)s in this connector.'
                ) % {'op': dict(wiz._fields['operation'].selection)[wiz.operation],
                     'dir': dict(wiz._fields['direction'].selection)[wiz.direction]})

    # ------------------------------------------------------------------ #
    #  Shared helpers                                                     #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_normalize_gid(self, raw, kind):
        """Bare numeric id / already-a-GID / best-effort passthrough → GID-ish str."""
        raw = (raw or '').strip()
        if not raw:
            return False
        if raw.startswith('gid://'):
            return raw
        if re.fullmatch(r'\d+', raw):
            return 'gid://shopify/%s/%s' % (kind, raw)
        # Not a GID and not a bare number (e.g. an order name like "#1043"):
        # pass through as-is. The target hydrate query needs a real GID to
        # succeed, so this is best-effort only — surfaced in the summary.
        return raw

    def _luumos_shopify_split_ids(self):
        self.ensure_one()
        text = self.external_ids or ''
        parts = re.split(r'[\n,]+', text)
        # Dedup while preserving order.
        seen = []
        for part in parts:
            part = part.strip()
            if part and part not in seen:
                seen.append(part)
        return seen

    def _luumos_shopify_new_header(self, instance, operation):
        header_model = _LUUMOS_SHOPIFY_QUEUE_HEADER_MODEL[operation]
        return self.env[header_model].sudo().create({
            'luumos_shopify_instance_id': instance.id,
            'trigger_source': 'manual',
        })

    def _luumos_shopify_enqueue_gid_list(self, instance, operation, gids, direction='inbound'):
        """Enqueue one line per Shopify GID on `operation`'s queue.

        No payload body is attached on purpose — an empty payload forces the
        line's ``_luumos_shopify_hydrate()`` down the live-fetch path (GraphQL by GID),
        which is exactly "re-fetch / (re)import this record on demand".
        """
        Line = self.env[_LUUMOS_SHOPIFY_QUEUE_LINE_MODEL[operation]].sudo()
        if not gids:
            return Line.browse(), 0
        header = self._luumos_shopify_new_header(instance, operation)
        priority = PRIORITY_BULK if len(gids) > 1 else PRIORITY_CRON
        skipped = 0
        valid_gids = []
        for gid in gids:
            # NEW: Validate existence before enqueue (for manual ID input)
            if direction == 'inbound' and not self._luumos_shopify_validate_gid_exists(instance, operation, gid):
                skipped += 1
                _logger.info('Manual op: skipped non-existent %s GID %s', operation, gid)
                continue
            valid_gids.append(gid)

        # Collect the actual line records so the wizard can redirect to them.
        # _luumos_shopify_enqueue may reset an existing terminal line
        # in place (dead_letter/cancelled/paused) OR create a fresh line (a
        # re-request landing on a DONE line — done is immutable history),
        # so capturing the returned recordset is the only reliable way to know
        # what to open — an id-snapshot would miss both reset and new lines.
        lines = Line.browse()
        for gid in valid_gids:
            line = Line._luumos_shopify_enqueue(
                instance, direction=direction, external_id=gid,
                priority=priority, trigger_source='manual', queue=header,
            )
            if line:
                lines |= line
        if not header.line_ids:
            header.unlink()
        return lines, len(gids)  # total includes skipped for summary

    def _luumos_shopify_validate_gid_exists(self, instance, operation, gid):
        """Lightweight check if Shopify record exists by attempting hydrate.
        Returns True if exists, False otherwise. Catches non-existence gracefully.
        """
        if not gid or not gid.startswith('gid://'):
            return True  # best-effort for non-GID inputs
        try:
            with self.env.cr.savepoint():
                # Create a dummy line just for hydrate test (not persisted)
                dummy = self.env[_LUUMOS_SHOPIFY_QUEUE_LINE_MODEL[operation]].new({
                    'luumos_shopify_instance_id': instance.id,
                    'external_id': gid,
                    'direction': 'inbound',
                })
                # Force hydrate to verify
                data = dummy._luumos_shopify_hydrate()
                return bool(data and data.get('id'))
        except Exception as e:  # ShopifyAPIError for 404-like, or other
            _logger.debug('GID validation failed for %s: %s', gid, e)
            return False

    def _luumos_shopify_search_gids_by_date(self, instance, operation):
        """Live GraphQL search for `operation` between date_from/date_to.

        Returns (gids, truncated) — `truncated` is True when the result set
        was capped by `_LUUMOS_SHOPIFY_SEARCH_MAX_PAGES` (suggest Bulk Backfill instead).
        """
        self.ensure_one()
        if not self.date_from and not self.date_to:
            raise UserError(_('Set a "From" and/or "To" date for a date-range operation.'))
        root, date_field = _LUUMOS_SHOPIFY_SEARCH_ROOT[operation]
        query_parts = []
        if self.date_from:
            query_parts.append('%s:>=%s' % (date_field, fields.Datetime.to_string(self.date_from)))
        if self.date_to:
            query_parts.append('%s:<=%s' % (date_field, fields.Datetime.to_string(self.date_to)))
        search_query = ' '.join(query_parts)

        client = instance._luumos_shopify_get_client()
        gql = _LUUMOS_SHOPIFY_SEARCH_QUERY % {'root': root}
        gids, cursor, page, truncated = [], None, 0, False
        while True:
            page += 1
            result = client.execute(gql, {'cursor': cursor, 'query': search_query})
            data = (result.get('data') or {}).get(root) or {}
            for edge in (data.get('edges') or []):
                node = edge.get('node') or {}
                if node.get('id'):
                    gids.append(node['id'])
            page_info = data.get('pageInfo') or {}
            if not page_info.get('hasNextPage'):
                break
            if page >= _LUUMOS_SHOPIFY_SEARCH_MAX_PAGES:
                truncated = True
                break
            cursor = page_info.get('endCursor')
        return gids, truncated

    def _luumos_shopify_metafield_records(self):
        self.ensure_one()
        field_name = _LUUMOS_SHOPIFY_METAFIELD_MODELS.get(self.metafield_model)
        if not field_name:
            return self.env['res.partner'].browse()
        return self[field_name]

    # ------------------------------------------------------------------ #
    #  Per-operation handlers — each returns (lines, summary)             #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_run_ids_operation(self, instance, operation, kind, direction='inbound'):
        ids = self._luumos_shopify_split_ids()
        if not ids:
            raise UserError(_('Enter at least one Shopify ID or GID.'))
        gids = [self._luumos_shopify_normalize_gid(raw, kind) for raw in ids]
        lines, total = self._luumos_shopify_enqueue_gid_list(instance, operation, gids, direction)
        return lines, _('%(op)s: %(done)d of %(total)d id(s) queued for %(dir)s.') % {
            'op': operation, 'done': len(lines), 'total': total, 'dir': direction}

    def _luumos_shopify_run_date_range_operation(self, instance, operation):
        gids, truncated = self._luumos_shopify_search_gids_by_date(instance, operation)
        Line = self.env[_LUUMOS_SHOPIFY_QUEUE_LINE_MODEL[operation]].sudo()
        if not gids:
            return Line.browse(), _('%s: no Shopify records matched that date range.') % operation
        lines, total = self._luumos_shopify_enqueue_gid_list(instance, operation, gids, 'inbound')
        summary = _('%(op)s: %(done)d of %(total)d record(s) found in range queued for import.') % {
            'op': operation, 'done': len(lines), 'total': total}
        if truncated:
            summary += _(' Result set was capped at %d records — narrow the date '
                         'range or use Bulk Backfill for a full catalog export.') % (
                _LUUMOS_SHOPIFY_SEARCH_MAX_PAGES * 100)
        return lines, summary

    def _luumos_shopify_wizard_order_inbound(self, instance):
        if self.input_mode == 'date_range':
            return self._luumos_shopify_run_date_range_operation(instance, 'order')
        return self._luumos_shopify_run_ids_operation(instance, 'order', 'Order', 'inbound')

    def _luumos_shopify_wizard_order_outbound(self, instance):
        """Export newly-added order lines to Shopify.

        Enqueues one OUTBOUND ``luumos.shopify.order.queue.line`` per selected order; its
        ``_process_outbound`` pushes each product line not yet on Shopify onto the
        linked Shopify order via an order edit. A DISTINCT ``source_event_id`` per
        order means a repeat export is genuinely new work rather than a dedup no-op.
        An order with no Shopify GID is skipped (nothing to edit on Shopify), and
        so is one whose export is still WAITING — two lines queued for the same
        order both diff it from the same un-mapped state and would each add the
        same product, the same reason the order's own export action
        refuses a second press.
        """
        orders = self.order_export_ids
        if not orders:
            raise UserError(_('Select at least one order to export.'))
        Line = self.env['luumos.shopify.order.queue.line'].sudo()
        header = self._luumos_shopify_new_header(instance, 'order')
        priority = PRIORITY_BULK if len(orders) > 1 else PRIORITY_CRON
        lines = Line.browse()
        skipped = 0
        waiting = 0
        for order in orders:
            if not order.luumos_shopify_external_id:
                skipped += 1
                continue
            if Line.search_count([
                ('res_model', '=', 'sale.order'), ('res_id', '=', order.id),
                ('direction', '=', 'outbound'),
                ('state', 'in', ('pending', 'claimed', 'in_progress', 'retrying')),
            ]):
                waiting += 1
                continue
            line = Line._luumos_shopify_enqueue(
                instance, direction='outbound', res_model='sale.order',
                res_id=order.id, external_id=order.luumos_shopify_external_id,
                source_event_id='order-export:%s:%s' % (order.id, uuid.uuid4().hex),
                priority=priority, trigger_source='manual', queue=header,
            )
            if line:
                lines |= line
        if not header.line_ids:
            header.unlink()
        summary = _('Order export: %(done)d of %(total)d order(s) queued.') % {
            'done': len(lines), 'total': len(orders)}
        if skipped:
            summary += _(' %d skipped (no Shopify order GID).') % skipped
        if waiting:
            summary += _(' %d skipped (an export is already queued).') % waiting
        return lines, summary

    def _luumos_shopify_wizard_customer_inbound(self, instance):
        if self.input_mode == 'date_range':
            return self._luumos_shopify_run_date_range_operation(instance, 'customer')
        return self._luumos_shopify_run_ids_operation(instance, 'customer', 'Customer', 'inbound')

    def _luumos_shopify_wizard_customer_outbound(self, instance):
        partners = self.customer_partner_ids
        if not partners:
            raise UserError(_('Select at least one customer to export.'))
        Line = self.env['luumos.shopify.customer.queue.line'].sudo()
        header = self._luumos_shopify_new_header(instance, 'customer')
        priority = PRIORITY_BULK if len(partners) > 1 else PRIORITY_CRON
        lines = Line.browse()
        for partner in partners:
            line = Line._luumos_shopify_enqueue(
                instance, direction='outbound', res_model='res.partner',
                res_id=partner.id, external_id=partner.luumos_shopify_external_id or None,
                priority=priority, trigger_source='manual', queue=header,
            )
            if line:
                lines |= line
        if not header.line_ids:
            header.unlink()
        return lines, _('Customer export: %d of %d customer(s) queued.') % (
            len(lines), len(partners))

    def _luumos_shopify_wizard_product_inbound(self, instance):
        if self.input_mode == 'date_range':
            return self._luumos_shopify_run_date_range_operation(instance, 'product')
        return self._luumos_shopify_run_ids_operation(instance, 'product', 'Product', 'inbound')

    def _luumos_shopify_wizard_product_outbound(self, instance):
        templates = self.product_tmpl_ids
        if not templates:
            raise UserError(_('Select at least one product to export.'))
        Line = self.env['luumos.shopify.product.queue.line'].sudo()
        header = self._luumos_shopify_new_header(instance, 'product')
        priority = PRIORITY_BULK if len(templates) > 1 else PRIORITY_CRON
        lines = Line.browse()
        for template in templates:
            line = Line._luumos_shopify_enqueue(
                instance, direction='outbound', res_model='product.template',
                res_id=template.id, priority=priority,
                trigger_source='manual', queue=header,
            )
            if line:
                lines |= line
        if not header.line_ids:
            header.unlink()
        return lines, _('Product export: %d of %d product(s) queued.') % (len(lines), len(templates))

    def _luumos_shopify_wizard_fulfillment_inbound(self, instance):
        return self._luumos_shopify_run_ids_operation(instance, 'fulfillment', 'Fulfillment', 'inbound')

    def _luumos_shopify_wizard_fulfillment_outbound(self, instance):
        pickings = self.picking_ids
        if not pickings:
            raise UserError(_('Select at least one delivery to fulfil.'))
        Line = self.env['luumos.shopify.fulfillment.queue.line'].sudo()
        header = self._luumos_shopify_new_header(instance, 'fulfillment')
        priority = PRIORITY_BULK if len(pickings) > 1 else PRIORITY_CRON
        lines = Line.browse()
        for picking in pickings:
            line = Line._luumos_shopify_enqueue(
                instance, direction='outbound', res_model='stock.picking',
                res_id=picking.id, priority=priority,
                trigger_source='manual', queue=header,
            )
            if line:
                lines |= line
        if not header.line_ids:
            header.unlink()
        return lines, _('Fulfillment export: %d of %d delivery(ies) queued.') % (len(lines), len(pickings))

    def _luumos_shopify_wizard_return_inbound(self, instance):
        return self._luumos_shopify_run_ids_operation(instance, 'return', 'Return', 'inbound')

    def _luumos_shopify_wizard_refund_inbound(self, instance):
        return self._luumos_shopify_run_ids_operation(instance, 'refund', 'Refund', 'inbound')

    def _luumos_shopify_wizard_stock_inbound(self, instance):
        return self._luumos_shopify_run_ids_operation(instance, 'stock', 'InventoryItem', 'inbound')

    def _luumos_shopify_wizard_stock_outbound(self, instance):
        """Push stock to Shopify in one of three shapes.

        ``variants`` is the original behaviour: exactly the variants listed.
        ``update`` takes a from-date, picks every variant whose stock MOVED
        since then, and pushes a level per Shopify location; ``reset``
        reconciles the whole location.

        Both of those go through this module's normal stock queue, so retries,
        idempotency keys and cost accounting are identical to the webhook path.
        """
        if self.stock_mode == 'variants':
            return self._luumos_shopify_stock_push_variants(instance)
        mappings = self._luumos_shopify_stock_mappings(instance)
        if self.stock_mode == 'reset':
            return self._luumos_shopify_stock_push_reset(instance, mappings)
        return self._luumos_shopify_stock_push_changed(instance, mappings)

    def _luumos_shopify_stock_mappings(self, instance):
        """The location mappings a Changed Since / Full Reset run covers.

        The picked one, or — when empty — every
        active mapping with Export Stock on. A mapping without a usable Odoo
        stock location is dropped here rather than failing mid-run, because one
        misconfigured pop-up location should not stop the warehouse syncing.
        """
        self.ensure_one()
        if self.location_mapping_id:
            mappings = self.location_mapping_id
        else:
            mappings = self.env['luumos.shopify.location.mapping'].sudo().search([
                ('luumos_shopify_instance_id', '=', instance.id),
                ('export_stock', '=', True),
            ])
        usable = mappings.filtered(
            lambda m: m.luumos_shopify_location_id and m._luumos_shopify_export_stock_location())
        if not usable:
            raise UserError(_(
                'No usable Shopify location to push to. A location needs both a '
                'Shopify location id and an Odoo stock location or warehouse, '
                'and (when none is picked here) Export Stock switched on.'))
        return usable

    def _luumos_shopify_stock_enqueue(self, instance, mapping, variants, header, quantities=None):
        """Queue one outbound stock line per variant for one location.

        ``quantities`` lets Reset reuse the on-hand figure it already computed
        while comparing; otherwise the mapping is asked, so every caller lands
        on the same single definition of the number (``_luumos_shopify_export_quantity``).
        """
        Line = self.env['luumos.shopify.stock.queue.line'].sudo()
        priority = PRIORITY_BULK if len(variants) > 1 else PRIORITY_CRON
        lines = Line.browse()
        for variant in variants:
            if quantities is not None:
                quantity = quantities.get(variant.id)
            else:
                quantity = mapping._luumos_shopify_export_quantity(variant)
            line = Line._luumos_shopify_enqueue(
                instance, direction='outbound', res_model='product.product',
                res_id=variant.id, external_id=mapping.luumos_shopify_location_id,
                payload={'available_quantity': quantity},
                priority=priority, trigger_source='manual', queue=header,
            )
            if line:
                lines |= line
        return lines

    def _luumos_shopify_stock_push_variants(self, instance):
        variants = self.stock_product_ids
        mapping = self.location_mapping_id
        if not variants:
            raise UserError(_('Select at least one variant to push.'))
        if not mapping or not mapping.luumos_shopify_location_id:
            raise UserError(_('Select a Shopify location mapping to push stock to.'))
        location = mapping._luumos_shopify_export_stock_location()
        if not location:
            raise UserError(_(
                'Location mapping "%s" has no stock location or warehouse configured.'
            ) % mapping.display_name)

        if self.stock_dry_run:
            return self.env['luumos.shopify.stock.queue.line'].browse(), _(
                'Dry run: %(count)d variant(s) would be pushed to "%(loc)s".'
            ) % {'count': len(variants), 'loc': mapping.display_name}

        header = self._luumos_shopify_new_header(instance, 'stock')
        lines = self._luumos_shopify_stock_enqueue(instance, mapping, variants, header)
        if not header.line_ids:
            header.unlink()
        return lines, _('Stock export: %d of %d variant(s) queued to location "%s".') % (
            len(lines), len(variants), mapping.display_name)

    def _luumos_shopify_stock_since(self, mapping):
        """The moment a Changed Since run starts from, for one location.

        The date typed into the wizard wins; cleared, the location's own Last
        Stock Export takes over so consecutive runs chain. With neither, the
        run is refused rather than guessing a window: a default window would
        silently turn a routine run into a near full export.
        """
        since = self.export_stock_from or mapping.luumos_shopify_last_stock_export
        if not since:
            raise UserError(_(
                'Set "Export Stock From". Location "%s" has never run a stock '
                'export, so there is no previous run to continue from.'
            ) % mapping.display_name)
        return since

    def _luumos_shopify_stock_moved_variants(self, mapping, since):
        """Variants whose stock moved in or out of this location since ``since``.

        Reads stock MOVES, not quants: an inventory
        adjustment, a delivery and a receipt all leave a move behind, so all
        three count as a reason to re-tell Shopify. The location filter
        narrows a run to one warehouse.

        Only variants Shopify can actually receive are returned: no inventory
        item id means nothing to set a level on.
        """
        location = mapping._luumos_shopify_export_stock_location()
        moves = self.env['stock.move'].sudo().search([
            ('write_date', '>=', since),
            ('state', 'in', ('partially_available', 'assigned', 'done', 'cancel')),
            '|',
            ('location_id', 'child_of', location.id),
            ('location_dest_id', 'child_of', location.id),
        ])
        return moves.product_id.filtered(lambda v: v.luumos_shopify_inventory_item_id)

    def _luumos_shopify_stock_push_changed(self, instance, mappings):
        header = self._luumos_shopify_new_header(instance, 'stock')
        lines = self.env['luumos.shopify.stock.queue.line'].browse()
        reports, planned = [], 0
        for mapping in mappings:
            since = self._luumos_shopify_stock_since(mapping)
            variants = self._luumos_shopify_stock_moved_variants(mapping, since)
            planned += len(variants)
            if variants and not self.stock_dry_run:
                queued = self._luumos_shopify_stock_enqueue(instance, mapping, variants, header)
                lines |= queued
                mapping.luumos_shopify_last_stock_export = fields.Datetime.now()
                reports.append(_('"%(loc)s": %(done)d of %(found)d since %(since)s') % {
                    'loc': mapping.display_name, 'done': len(queued),
                    'found': len(variants), 'since': fields.Datetime.to_string(since)})
            else:
                reports.append(_('"%(loc)s": %(found)d since %(since)s') % {
                    'loc': mapping.display_name, 'found': len(variants),
                    'since': fields.Datetime.to_string(since)})
        if not header.line_ids:
            header.unlink()
        prefix = _('Dry run — changed stock') if self.stock_dry_run else _('Stock export (changed)')
        if not planned:
            return lines, _('%s: nothing moved in that window.') % prefix
        return lines, '%s: %s.' % (prefix, '; '.join(reports))

    def _luumos_shopify_stock_push_reset(self, instance, mappings):
        """Reconcile a whole location: push every figure Shopify has wrong.

        NOT "zero the location, then re-push what is in stock" — that is the
        same end state reached through a window where the storefront shows the
        catalogue sold out. This reads Shopify's levels, compares each against
        Odoo's on-hand, and queues only the differences, a zero included for
        anything Shopify still shows stock for that Odoo no longer stocks. A
        location already in agreement queues nothing at all.

        Shopify's side is read with the stock comparison's reader, so
        Full Reset and "Compare Stock per Location" always see the same thing:
        every page of the location (the old reader stopped at 5,000 levels,
        half of a large location, and took every unread level for a
        missing one), archived variants included, untracked items skipped. A
        location whose read is cut short queues nothing rather than guess.

        An inventory item Shopify holds that no Odoo variant claims is counted
        and reported, never zeroed: it is not ours to correct, and the stock
        queue has nowhere to hang a line without an Odoo product.
        """
        Variant = self.env['product.product'].sudo().with_context(active_test=False)
        header = self._luumos_shopify_new_header(instance, 'stock')
        lines = self.env['luumos.shopify.stock.queue.line'].browse()
        reports = []
        variants = Variant.search([('luumos_shopify_inventory_item_id', '!=', False)])
        by_item = {v.luumos_shopify_inventory_item_id: v for v in variants}
        for mapping in mappings:
            levels, truncated = instance._luumos_shopify_stock_comparison_levels(mapping)
            if truncated:
                reports.append(_(
                    '"%(loc)s": Shopify read cut short after %(seen)d level(s), '
                    'nothing queued') % {'loc': mapping.display_name, 'seen': len(levels)})
                continue
            targets = mapping._luumos_shopify_export_quantities(variants)
            drifted, quantities = Variant.browse(), {}
            for variant in variants:
                target = targets.get(variant.id)
                if target is None:
                    continue
                node = levels.get(variant.luumos_shopify_inventory_item_id)
                if node is None:
                    # Not stocked at this location yet: only worth activating
                    # when there is something to say. inventoryActivate creates
                    # the level on the way through.
                    if not target:
                        continue
                elif (node.get('item') or {}).get('tracked') is False:
                    continue
                elif instance._luumos_shopify_level_quantity(node, 'available') == target:
                    continue
                drifted |= variant
                quantities[variant.id] = target
            unknown = [gid for gid in levels if gid not in by_item]
            if drifted and not self.stock_dry_run:
                queued = self._luumos_shopify_stock_enqueue(
                    instance, mapping, drifted, header, quantities=quantities)
                lines |= queued
                mapping.luumos_shopify_last_stock_export = fields.Datetime.now()
            report = _('"%(loc)s": %(drift)d of %(seen)d level(s) off') % {
                'loc': mapping.display_name, 'drift': len(drifted),
                'seen': len(levels)}
            if unknown:
                report += _(', %d not known to Odoo (left alone)') % len(unknown)
            reports.append(report)
        if not header.line_ids:
            header.unlink()
        prefix = _('Dry run — full reset') if self.stock_dry_run else _('Stock export (full reset)')
        return lines, '%s: %s.' % (prefix, '; '.join(reports))

    def _luumos_shopify_wizard_metafield_inbound(self, instance):
        return self._luumos_shopify_run_metafield(instance, 'inbound')

    def _luumos_shopify_wizard_metafield_outbound(self, instance):
        return self._luumos_shopify_run_metafield(instance, 'outbound')

    def _luumos_shopify_run_metafield(self, instance, direction):
        records = self._luumos_shopify_metafield_records()
        if not self.metafield_model:
            raise UserError(_('Pick a record type (Product, Variant, Customer or Order).'))
        if not records:
            raise UserError(_('Select at least one record.'))
        Line = self.env['luumos.shopify.metafield.queue.line'].sudo()
        header = self._luumos_shopify_new_header(instance, 'metafield')
        priority = PRIORITY_BULK if len(records) > 1 else PRIORITY_CRON
        lines = Line.browse()
        for record in records:
            line = Line._luumos_shopify_enqueue(
                instance, direction=direction, res_model=record._name,
                res_id=record.id, priority=priority,
                trigger_source='manual', queue=header,
            )
            if line:
                lines |= line
        if not header.line_ids:
            header.unlink()
        return lines, _('Metafield %(dir)s: %(done)d of %(total)d record(s) queued.') % {
            'dir': direction, 'done': len(lines), 'total': len(records)}

    def _luumos_shopify_wizard_migration_inbound(self, instance):
        """Link the picked records to Shopify with the Products / Customers
        tab's matchers (see ``luumos.shopify.instance._luumos_shopify_migrate_*``). Links in
        place, queues nothing."""
        records = {
            'product.template': self.migration_product_tmpl_ids,
            'res.partner': self.migration_partner_ids,
        }.get(self.migration_model)
        if records is None:
            raise UserError(_('Pick what to link: Product or Customer.'))
        if not records:
            raise UserError(_('Select at least one record.'))
        run = {
            'product.template': instance._luumos_shopify_migrate_products,
            'res.partner': instance._luumos_shopify_migrate_customers,
        }[self.migration_model]
        return (self.env['luumos.shopify.order.queue.line'].browse(),
                run(records, dry_run=self.migration_dry_run))

    def _luumos_shopify_wizard_payment_inbound(self, instance):
        Line = self.env['luumos.shopify.payment.queue.line'].sudo()
        header = self._luumos_shopify_new_header(instance, 'payment')
        line = Line._luumos_shopify_enqueue(
            instance, direction='inbound', payload={'days': self.days or 30},
            priority=PRIORITY_CRON, trigger_source='manual', queue=header,
        )
        return (line or Line.browse()), _('Payout import triggered for the last %d day(s).') % (self.days or 30)

    # ------------------------------------------------------------------ #
    #  Entry point                                                        #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_sync_toggle_hint(self, operation, enqueued):
        """Warn when the entity's Sync toggle is OFF.

        The wizard only ENQUEUES; the per-entity drain cron does the processing,
        and that cron is inactive + gated while ``shopify_connector_by_luumos.sync_<op>``
        is off (single-switch activation). Without this hint a manual queue
        looks like it silently did nothing. Returns a suffix for the summary, or ''.
        """
        if not enqueued:
            return ''
        param = 'shopify_connector_by_luumos.sync_%s' % operation
        if self.env['ir.config_parameter'].sudo().get_param(param):
            return ''
        label = dict(self._fields['operation'].selection).get(operation, operation)
        return _(' — NOTE: "Sync %s" is OFF, so the drain will NOT process these '
                 'lines automatically. Enable it in Settings → Shopify Connector, '
                 'or open the queue and click "Process Now".') % label

    def action_execute(self):
        self.ensure_one()
        instance = self.luumos_shopify_instance_id
        if not instance:
            raise UserError(_('Select a Shopify instance.'))
        if instance.state != 'active':
            raise UserError(_('Instance %(name)s is not active (state: %(state)s).') % {
                'name': instance.name, 'state': instance.state})

        handler = getattr(self, '_luumos_shopify_wizard_%s_%s' % (self.operation, self.direction), None)
        if not handler:
            raise UserError(_(
                '%(op)s does not support %(dir)s in this connector.'
            ) % {'op': self.operation, 'dir': self.direction})

        # Handlers return the actual queue-line recordset they enqueued/reset, so
        # we can redirect the operator straight to it.
        lines, summary = handler(instance)
        if self.operation == 'migration':
            return self._luumos_shopify_migration_done(instance, summary)
        enqueued = len(lines)

        # Surface the sync-toggle-off case: lines are queued but won't drain.
        hint = self._luumos_shopify_sync_toggle_hint(self.operation, enqueued)
        if hint:
            summary += hint

        self.env['luumos.shopify.log'].sudo()._luumos_shopify_log(
            instance, summary=summary,
            level='info' if (enqueued and not hint) else 'warning',
            direction=self.direction,
        )
        instance.message_post(body=_('Manual operation — %s') % summary)
        self.write({'result_summary': summary})

        # Redirect to the queue line(s) this run touched: one → its form, several
        # → a list scoped to exactly those lines. Falls back to notify+reload when
        # nothing was queued (e.g. every id skipped as non-existent).
        if lines:
            return self._luumos_shopify_created_lines_action(lines)

        return instance._luumos_shopify_notify_and_reload(
            title=_('Manual Operation Queued') if enqueued else _('Nothing Queued'),
            message=summary,
            ntype='success' if (enqueued and not hint) else 'warning',
        )

    def _luumos_shopify_migration_done(self, instance, summary):
        """Log the migration result and keep the dialog open on it, so a
        preview can be read and followed by the real run."""
        self.env['luumos.shopify.log'].sudo()._luumos_shopify_log(
            instance, summary=summary, level='info', direction='inbound')
        instance.message_post(body=plaintext2html(_('Link to Shopify — %s') % summary))
        self.write({'result_summary': summary})
        return {
            'type': 'ir.actions.act_window',
            'name': _('Manual Import / Export'),
            'res_model': self._name,
            'res_id': self.id,
            'view_mode': 'form',
            'target': 'new',
        }

    def _luumos_shopify_created_lines_action(self, lines):
        """Redirect the operator to the queue line(s) a manual run just created.

        A single line opens directly in its form; several open in a list scoped
        to exactly those lines (`id in [...]`). The record the line will create
        (order / product / …) does not exist until the line is processed, so the
        target here is the queue line itself.
        """
        self.ensure_one()
        if len(lines) == 1:
            return {
                'type': 'ir.actions.act_window',
                'name': _('Queued Record'),
                'res_model': lines._name,
                'res_id': lines.id,
                'view_mode': 'form',
                'target': 'current',
            }
        return {
            'type': 'ir.actions.act_window',
            'name': _('Queued Records'),
            'res_model': lines._name,
            'domain': [('id', 'in', lines.ids)],
            'view_mode': 'list,form',
            'target': 'current',
        }
