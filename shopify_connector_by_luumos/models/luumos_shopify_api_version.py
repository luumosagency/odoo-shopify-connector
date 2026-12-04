# -*- coding: utf-8 -*-
"""Cache of the Admin API versions Shopify reports for an instance.

Populated by ``luumos.shopify.instance._luumos_shopify_fetch_api_versions`` from the
``publicApiVersions`` GraphQL query. Its only jobs are (1) to give the user a
concrete list to pick the instance's effective ``luumos_shopify_api_version`` from, and
(2) to back the constraint that rejects a version Shopify never reported — the
typo/stale-pin failure mode that silently breaks every later call, since
GraphQL fields and mutations change between versions.
"""
from odoo import api, fields, models


class ShopifyApiVersion(models.Model):
    _name = 'luumos.shopify.api.version'
    _description = 'Shopify Admin API Version'
    _order = 'handle desc'
    _rec_name = 'handle'

    luumos_shopify_instance_id = fields.Many2one(
        'luumos.shopify.instance', string='Instance', required=True,
        ondelete='cascade', index=True,
    )
    handle = fields.Char(
        string='Handle', required=True, index=True,
        help='Shopify version handle — date-based (YYYY-MM, e.g. "2026-04") '
             'or "unstable".',
    )
    # NOT labelled "Display Name": that is the label of the `display_name`
    # field every model inherits, and two fields sharing one label on the same
    # model is a load-time warning (it makes the export/import column ambiguous)
    # — it turned the odoo.sh build amber on 2026-09-24.
    version_display = fields.Char(
        string='Shopify Name',
        help='Human-readable name Shopify returns for the version.',
    )
    supported = fields.Boolean(
        string='Supported', default=True,
        help='Whether Shopify still guarantees stability for this version. '
             'Unsupported = unstable, release-candidate, or end-of-life.',
    )

    _sql_constraints = [
        ('luumos_shopify_api_version_uniq',
         'unique(luumos_shopify_instance_id, handle)',
         'This API version is already listed for the instance.'),
    ]

    @api.depends('handle', 'supported')
    def _compute_display_name(self):
        # Show e.g. "2026-04" or "2026-01 (unsupported)" wherever the record is
        # referenced (picker dropdown, breadcrumbs) without shadowing the stored
        # ``version_display`` Shopify sent.
        for rec in self:
            label = rec.handle or ''
            if rec.handle and not rec.supported:
                label = '%s (unsupported)' % rec.handle
            rec.display_name = label
