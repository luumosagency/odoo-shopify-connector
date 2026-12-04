# -*- coding: utf-8 -*-
"""Compare Stock per Location — Odoo against Shopify.

Before "Sync Stock" takes over stock publishing, every mapped location is compared:
the figure Odoo would publish (``_luumos_shopify_export_quantity``, the instance's
Exported Stock Figure over the location's subtree) against what Shopify says
is available there. Each location gets its own CSV, so the warehouse can look
at one location at a time:

* ``more_in_odoo`` — both sides stock the item, Odoo has more,
* ``more_in_shopify`` — both sides stock the item, Shopify has more,
* ``only_in_odoo`` — Odoo has stock, the Shopify location does not stock the
  item at all,
* ``only_in_shopify`` — Shopify shows stock for an item no Odoo variant claims.

Matching items are counted, not written. Read-only on both sides: nothing is
written to a product or sent to Shopify. Runs through its own one-shot
scheduled action, since a big location takes many Shopify pages.
"""
import base64
import csv
import io
import logging
from collections import Counter

from markupsafe import Markup, escape

from odoo import _, api, fields, models

from ..services.graphql_ops.stock import LOCATION_INVENTORY_COMPARISON

_logger = logging.getLogger(__name__)

STOCK_COLUMNS = [
    'location', 'status', 'sku', 'product', 'odoo_figure', 'odoo_quantity',
    'shopify_available', 'shopify_on_hand', 'difference', 'variant_gid',
    'inventory_item_gid',
]

STATUS_LABELS = {
    'more_in_odoo': 'More in Odoo',
    'more_in_shopify': 'More in Shopify',
    'only_in_odoo': 'Only in Odoo',
    'only_in_shopify': 'Only in Shopify',
}

# 300 pages of 100 levels: far beyond any normal location, and a hard stop if a
# location ever explodes.
MAX_PAGES = 300


class LuumosShopifyLocationStockComparison:
    """The comparison of one location. Plain Python; ``rows`` are the items
    that differ, ``counts`` tallies every outcome including matches."""

    def __init__(self, location, figure):
        self.location = location
        self.figure = figure
        self.rows = []
        self.counts = Counter()
        self.truncated = False

    def add(self, status, sku='', product='', odoo=None, available=None,
            on_hand=None, variant_gid='', item_gid=''):
        self.counts[status] += 1
        if status not in STATUS_LABELS:
            return
        self.rows.append({
            'location': self.location,
            'status': STATUS_LABELS[status],
            'sku': sku or '',
            'product': product or '',
            'odoo_figure': self.figure,
            'odoo_quantity': '' if odoo is None else odoo,
            'shopify_available': '' if available is None else available,
            'shopify_on_hand': '' if on_hand is None else on_hand,
            'difference': (available or 0) - (odoo or 0),
            'variant_gid': variant_gid or '',
            'inventory_item_gid': item_gid or '',
        })

    @property
    def verdict(self):
        return 'DIFFERENCES' if self.rows else 'OK'

    def summary(self):
        compared = sum(self.counts[k] for k in ('match', *STATUS_LABELS))
        parts = [f'Compared: {compared}', f'Match: {self.counts["match"]}']
        parts += [f'{label}: {self.counts[key]}'
                  for key, label in STATUS_LABELS.items() if self.counts[key]]
        if self.counts['untracked']:
            parts.append(f'Not tracked on Shopify: {self.counts["untracked"]}')
        if self.truncated:
            parts.append(f'STOPPED after {MAX_PAGES} Shopify pages')
        return f'{self.verdict} — ' + ' / '.join(parts)

    def to_csv_bytes(self):
        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=STOCK_COLUMNS)
        writer.writeheader()
        for row in sorted(self.rows, key=lambda r: (-abs(r['difference']), r['sku'])):
            writer.writerow(row)
        return buf.getvalue().encode('utf-8')


class LuumosShopifyInstanceStockComparison(models.Model):
    _inherit = 'luumos.shopify.instance'

    luumos_shopify_last_stock_check_at = fields.Datetime(
        string='Stock Compared At', readonly=True, copy=False)
    luumos_shopify_last_stock_check_summary = fields.Char(
        string='Stock Comparison Result', readonly=True, copy=False)

    # ---- reading both sides -------------------------------------------- #

    def _luumos_shopify_stock_comparison_levels(self, mapping):
        """``({item GID: node}, truncated)`` — every level Shopify holds at
        the mapping's location."""
        client = self._luumos_shopify_get_client()
        levels, cursor = {}, None
        for _page in range(MAX_PAGES):
            result = client.execute(
                LOCATION_INVENTORY_COMPARISON,
                {'id': mapping.luumos_shopify_location_id, 'cursor': cursor})
            location = (result.get('data') or {}).get('location') or {}
            container = location.get('inventoryLevels') or {}
            for node in container.get('nodes') or []:
                item_gid = (node.get('item') or {}).get('id')
                if item_gid:
                    levels[item_gid] = node
            page_info = container.get('pageInfo') or {}
            if not page_info.get('hasNextPage'):
                return levels, False
            cursor = page_info.get('endCursor')
        return levels, True

    @staticmethod
    def _luumos_shopify_level_quantity(node, name):
        for entry in node.get('quantities') or []:
            if entry.get('name') == name:
                return int(entry.get('quantity') or 0)
        return 0

    def _luumos_shopify_compare_location(self, mapping):
        """Compare one location; returns its ``LuumosShopifyLocationStockComparison``."""
        self.ensure_one()
        figure = self.luumos_shopify_stock_field or 'free_qty'
        result = LuumosShopifyLocationStockComparison(mapping.display_name, figure)
        levels, result.truncated = self._luumos_shopify_stock_comparison_levels(mapping)
        variants = self.env['product.product'].sudo().with_context(active_test=False).search(
            [('luumos_shopify_inventory_item_id', '!=', False)])
        quantities = mapping._luumos_shopify_export_quantities(variants)
        claimed = set()
        for variant in variants:
            item_gid = variant.luumos_shopify_inventory_item_id
            claimed.add(item_gid)
            odoo = quantities.get(variant.id)
            if odoo is None:
                continue
            node = levels.get(item_gid)
            where = {'sku': variant.default_code, 'product': variant.display_name,
                     'variant_gid': variant.luumos_shopify_external_id, 'item_gid': item_gid}
            if node is None:
                result.add('only_in_odoo' if odoo > 0 else 'nothing', odoo=odoo, **where)
                continue
            if (node.get('item') or {}).get('tracked') is False:
                result.add('untracked')
                continue
            available = self._luumos_shopify_level_quantity(node, 'available')
            on_hand = self._luumos_shopify_level_quantity(node, 'on_hand')
            if available == odoo:
                result.add('match')
            else:
                result.add('more_in_odoo' if odoo > available else 'more_in_shopify',
                           odoo=odoo, available=available, on_hand=on_hand, **where)
        for item_gid, node in levels.items():
            if item_gid in claimed:
                continue
            item = node.get('item') or {}
            available = self._luumos_shopify_level_quantity(node, 'available')
            if item.get('tracked') is False or not available:
                result.add('unclaimed_empty')
                continue
            result.add('only_in_shopify', sku=item.get('sku'),
                       product=(item.get('variant') or {}).get('displayName'),
                       available=available,
                       on_hand=self._luumos_shopify_level_quantity(node, 'on_hand'),
                       variant_gid=(item.get('variant') or {}).get('id'),
                       item_gid=item_gid)
        return result

    # ---- running it ----------------------------------------------------- #

    def _luumos_shopify_stock_comparison_run(self):
        """Compare every mapped location of this instance; one CSV per
        location, posted together on the chatter. Returns the summary."""
        self.ensure_one()
        mappings = self.location_mapping_ids.filtered(
            lambda m: m.luumos_shopify_location_id and m._luumos_shopify_export_stock_location())
        if not mappings:
            summary = 'NOTHING TO CHECK — no location mapping with a stock location'
            self.write({'luumos_shopify_last_stock_check_at': fields.Datetime.now(),
                        'luumos_shopify_last_stock_check_summary': summary})
            return summary
        now = fields.Datetime.now()
        stamp = now.strftime('%Y-%m-%d_%H%M%S')
        attachments = self.env['ir.attachment'].sudo()
        lines, verdicts = [], []
        for mapping in mappings:
            try:
                result = self._luumos_shopify_compare_location(mapping)
            except Exception as exc:  # noqa: BLE001 — one location never blocks the others
                _logger.exception('Stock comparison failed for %s', mapping.display_name)
                summary = f'FAILED — {exc.__class__.__name__}: {exc}'
                verdicts.append('FAILED')
            else:
                summary = result.summary()
                verdicts.append(result.verdict)
                if result.rows:
                    slug = ''.join(c if c.isalnum() else '_'
                                   for c in mapping.display_name.lower()).strip('_')
                    attachments |= attachments.create({
                        'name': f'luumos_shopify_stock_{slug}_{stamp}.csv',
                        'type': 'binary',
                        'datas': base64.b64encode(result.to_csv_bytes()),
                        'res_model': self._name,
                        'res_id': self.id,
                        'mimetype': 'text/csv',
                    })
            mapping.write({'luumos_shopify_last_stock_check_at': now,
                           'luumos_shopify_last_stock_check_summary': summary})
            lines.append((mapping.display_name, summary))
        verdict = next((v for v in ('FAILED', 'DIFFERENCES') if v in verdicts), 'OK')
        overall = f'{verdict} — ' + ' / '.join(
            f'{name}: {summary.split(" — ")[0]}' for name, summary in lines)
        self.write({'luumos_shopify_last_stock_check_at': now,
                    'luumos_shopify_last_stock_check_summary': overall})
        self.env['luumos.shopify.log']._luumos_shopify_log(
            self, summary=f'Stock comparison: {overall}',
            level='warning' if verdict != 'OK' else 'info', direction='inbound')
        body = escape(_('Stock comparison per location (Odoo "%(figure)s" against Shopify '
                        'available) — %(overall)s', figure=self.luumos_shopify_stock_field or 'free_qty',
                        overall=overall))
        body += Markup('<ul>%s</ul>') % Markup('').join(
            Markup('<li><b>%s</b>: %s</li>') % (name, summary) for name, summary in lines)
        self.message_post(body=body, attachment_ids=attachments.ids)
        return overall

    @api.model
    def _luumos_shopify_cron_stock_comparison(self):
        """One-shot: compare every active instance, then switch off."""
        instances = self.search([('state', '=', 'active')])
        for instance in instances:
            try:
                instance._luumos_shopify_stock_comparison_run()
            except Exception as exc:  # noqa: BLE001 — one instance never blocks another
                instance._luumos_shopify_backfill_rollback()
                _logger.exception('Stock comparison failed on instance %s', instance.name)
                instance.write({
                    'luumos_shopify_last_stock_check_at': fields.Datetime.now(),
                    'luumos_shopify_last_stock_check_summary': f'FAILED — {exc.__class__.__name__}: {exc}',
                })
        self.env['ir.cron']._notify_progress(done=len(instances), remaining=0, deactivate=True)

    def action_luumos_shopify_compare_stock(self):
        """Button: hand the comparison to its scheduled action."""
        self.ensure_one()
        cron = self.env.ref('shopify_connector_by_luumos.ir_cron_luumos_shopify_stock_comparison').sudo()
        cron.write({'active': True})
        cron._trigger()
        return self._luumos_shopify_notify_and_reload(
            title=_('Stock comparison queued'),
            message=_('It runs in the background on every active store. Each '
                      'location gets its own CSV in the chatter; the result also '
                      'shows on the Health Checks tab of the store and on each location mapping.'),
            ntype='info',
        )
