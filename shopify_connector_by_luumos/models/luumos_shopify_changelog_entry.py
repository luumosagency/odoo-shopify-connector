# -*- coding: utf-8 -*-
"""Shopify changelog entry — local mirror of shopify.dev's changelog feed.

Not tied to any specific instance — the changelog is about the Admin API
itself, not a particular shop. Refreshed by a daily cron + manual button.

The interesting value-add over "just read shopify.dev" is the
`affects_pinned_api_version` flag: entries that mention an API version
currently pinned on any of our `luumos.shopify.instance` records bubble up as
priority items.
"""
import re

from odoo import api, fields, models


# Match Shopify version-string format (YYYY-MM, e.g. "2026-01").
_API_VERSION_RE = re.compile(r'\b(20\d\d-(?:01|04|07|10))\b')


class ShopifyChangelogEntry(models.Model):
    _name = 'luumos.shopify.changelog.entry'
    _description = 'Shopify Changelog Entry'
    _order = 'published_at desc, id desc'
    _rec_name = 'title'

    # RSS-side identity
    guid = fields.Char(
        required=True, index=True, copy=False,
        help='Stable identifier from the feed (RSS <guid> or Atom <id>). '
             'Used as the dedup key on re-fetch.',
    )
    title = fields.Char(required=True)
    url = fields.Char(help='Link back to the canonical entry on shopify.dev.')
    summary = fields.Text()
    categories = fields.Char(
        help='Comma-separated tags from the feed (e.g. "API,Breaking change").',
    )
    published_at = fields.Datetime(index=True)
    fetched_at = fields.Datetime(default=fields.Datetime.now, readonly=True)

    # Local triage state
    is_read = fields.Boolean(string='Reviewed', default=False, copy=False)
    is_starred = fields.Boolean(string='Starred', default=False, copy=False)
    notes = fields.Text(help='Internal notes — e.g. "checked, no impact", "ticket #123 created".')

    # Computed signals
    is_breaking = fields.Boolean(
        compute='_luumos_shopify_compute_signals', store=True,
        help='Heuristic: title or categories contain "breaking", "deprecat", or "sunset".',
    )
    mentioned_api_versions = fields.Char(
        compute='_luumos_shopify_compute_signals', store=True,
        help='Comma-separated YYYY-MM API versions extracted from title + summary.',
    )
    affects_pinned_api_version = fields.Boolean(
        compute='_luumos_shopify_compute_affects_pinned', store=True, index=True,
        help='True when one of the API versions mentioned matches a version '
             'pinned on any active luumos.shopify.instance.',
    )

    _sql_constraints = [
        ('luumos_shopify_changelog_guid_uniq', 'unique(guid)',
         'A changelog entry with this feed GUID already exists.'),
    ]

    @api.depends('title', 'summary', 'categories')
    def _luumos_shopify_compute_signals(self):
        for rec in self:
            blob = ' '.join(filter(None, [
                rec.title or '', rec.summary or '', rec.categories or '',
            ])).lower()
            rec.is_breaking = any(
                kw in blob for kw in ('breaking', 'deprecat', 'sunset', 'removed')
            )
            versions = sorted(set(_API_VERSION_RE.findall(rec.title or ''))
                              | set(_API_VERSION_RE.findall(rec.summary or '')))
            rec.mentioned_api_versions = ', '.join(versions) if versions else False

    @api.depends('mentioned_api_versions')
    def _luumos_shopify_compute_affects_pinned(self):
        pinned = set(
            self.env['luumos.shopify.instance'].sudo()
            .search([('state', 'in', ('active', 'paused'))])
            .mapped('luumos_shopify_api_version')
        )
        for rec in self:
            mentioned = set(
                (rec.mentioned_api_versions or '').replace(' ', '').split(',')
            ) - {''}
            rec.affects_pinned_api_version = bool(mentioned & pinned)

    def action_luumos_shopify_open_url(self):
        self.ensure_one()
        if not self.url:
            return False
        return {
            'type': 'ir.actions.act_url',
            'url': self.url,
            'target': 'new',
        }

    def action_luumos_shopify_mark_read(self):
        self.write({'is_read': True})

    def action_luumos_shopify_mark_unread(self):
        self.write({'is_read': False})

    def action_luumos_shopify_toggle_star(self):
        for rec in self:
            rec.is_starred = not rec.is_starred

    @api.model
    def _luumos_shopify_cron_fetch_changelog(self):
        from ..services.changelog_fetcher import fetch_and_store_changelog
        fetch_and_store_changelog(self.env)

    @api.model
    def _luumos_shopify_cron_purge_changelog(self):
        """Auto-delete old read entries to keep the list scannable.

        Safety rules — these are NEVER auto-deleted, no matter how old:
        - Starred entries (explicit user triage signal)
        - Unread entries (user hasn't reviewed them yet)
        - Breaking-change entries (historical record matters)
        - Entries affecting a currently-pinned API version

        Configured via ir.config_parameter:
        - shopify_connector_by_luumos.is_changelog_delete — master toggle
        - shopify_connector_by_luumos.shopify_changelog_dlt — retention days
        """
        from datetime import timedelta
        import logging
        _logger = logging.getLogger(__name__)

        Param = self.env['ir.config_parameter'].sudo()
        if not Param.get_param('shopify_connector_by_luumos.is_changelog_delete'):
            return
        try:
            days = int(Param.get_param('shopify_connector_by_luumos.shopify_changelog_dlt', default='0') or 0)
        except (TypeError, ValueError):
            days = 0
        if not days:
            return

        cutoff = fields.Datetime.now() - timedelta(days=days)
        stale = self.search([
            ('is_read', '=', True),
            ('is_starred', '=', False),
            ('is_breaking', '=', False),
            ('affects_pinned_api_version', '=', False),
            ('published_at', '<', cutoff),
        ], limit=1000, order='published_at asc')
        if stale:
            _logger.info(
                'shopify_connector_by_luumos: purging %d changelog entries older than %d days',
                len(stale), days,
            )
            stale.unlink()
