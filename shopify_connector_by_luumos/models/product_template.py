# -*- coding: utf-8 -*-
"""product.template / product.product extensions — connector fields use the luumos_shopify_* prefix."""
import logging

from markupsafe import Markup

from odoo import _, api, fields, models
from odoo.exceptions import UserError

from .mixins.luumos_shopify_queue_constants import PRIORITY_BULK, PRIORITY_CRON

_logger = logging.getLogger(__name__)

# Real-time product-export write-hook: DORMANT by default. Flip to True (in the
# same commit that has been validated against a live store) to auto-enqueue an
# outbound product line whenever an exported template is created/updated. It is
# additionally gated at runtime by the global `shopify_connector_by_luumos.sync_product`
# config param AND the instance's `luumos_shopify_auto_sync_products` flag, so flipping
# this constant alone is necessary but not sufficient. Left False because a
# noisy write-hook on product.template would enqueue on every unrelated field
# change; the manual action below is the supported entry point for now.
LUUMOS_SHOPIFY_PRODUCT_EXPORT_HOOK_ENABLED = False


class ProductTemplate(models.Model):
    _inherit = 'product.template'

    luumos_shopify_instance_id = fields.Many2one(
        'luumos.shopify.instance', string='Shopify Instance (Connector)', index=True, copy=False,
    )
    luumos_shopify_external_id = fields.Char(string='Shopify Product GID', index=True, copy=False)
    luumos_shopify_handle = fields.Char(copy=False)
    luumos_shopify_online_store_url = fields.Char(
        string='Online Store URL', readonly=True, copy=False,
        help='Storefront link of this product, as reported by Shopify. Empty '
             'while the product is not published to the Online Store.')
    luumos_shopify_tags = fields.Many2many(
        'luumos.shopify.tag', relation='product_template_luumos_shopify_tag_rel',
        column1='product_template_id', column2='luumos_shopify_tag_id',
        string='Shopify Tags', copy=False,
        help='Shopify product tags (synced both ways).')
    luumos_shopify_status = fields.Selection([
        ('active', 'Active'),
        ('draft', 'Draft'),
        ('archived', 'Archived'),
    ], copy=False)
    luumos_shopify_published_at = fields.Datetime(copy=False)
    luumos_shopify_initial_sync_date = fields.Datetime(
        string='Initial Sync', readonly=True, copy=False,
        help='When this product was first synced with Shopify (import or export).')
    luumos_shopify_last_sync_date = fields.Datetime(
        string='Last Sync', readonly=True, copy=False,
        help='Most recent successful sync of this product with Shopify.')

    def _luumos_shopify_stamp_sync(self):
        """Record the initial (first time only) + last sync timestamps."""
        now = fields.Datetime.now()
        for rec in self:
            vals = {'luumos_shopify_last_sync_date': now}
            if not rec.luumos_shopify_initial_sync_date:
                vals['luumos_shopify_initial_sync_date'] = now
            rec.write(vals)

    # ------------------------------------------------------------------ #
    #  Export (Odoo → Shopify) — manual action + dormant write-hook       #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_resolve_export_instance(self):
        """Return the luumos.shopify.instance this template should export to, or empty.

        Precedence: the template's own luumos_shopify_instance_id (when active), else the
        single active instance (unambiguous). With zero or several active
        instances and no explicit binding we return empty and let the caller
        decide (the manual action raises a helpful error)."""
        self.ensure_one()
        Instance = self.env['luumos.shopify.instance']
        if self.luumos_shopify_instance_id and self.luumos_shopify_instance_id.state == 'active':
            return self.luumos_shopify_instance_id
        active = Instance.search([('state', '=', 'active')])
        if len(active) == 1:
            return active
        return Instance.browse()

    def action_luumos_shopify_export_to_shopify(self):
        """Gear-menu action "Shopify: Sync Template" — enqueue one outbound
        product line per selected template (create-or-update via productSet).

        Idempotent: `_luumos_shopify_enqueue` dedupes an already-pending line for the
        same template and re-runs a failed one. Every queued line is announced
        on the template chatter, and — because the line is a MANUAL outbound
        request — its outcome (done / retry / dead-letter) lands there too via
        the queue mixin's chatter hook. Opens the queued line(s): one in its
        form, several in a scoped list (mirrors Sync Stock)."""
        lines = self._luumos_shopify_enqueue_template_sync()
        return self._luumos_shopify_queue_lines_action(lines, _('Shopify Product Queue'))

    def _luumos_shopify_enqueue_template_sync(self, variants=None):
        """Enqueue the manual template export for ``self``; return the lines.

        ``variants`` (optional product.product recordset) names the variants an
        operator selected in "Shopify: Sync Variant" — the export is always the
        whole template (one productSet call), so they are carried in the payload
        for the result summary and the chatter only."""
        QueueLine = self.env['luumos.shopify.product.queue.line']
        Queue = self.env['luumos.shopify.product.queue'].sudo()
        variants = variants if variants is not None else self.env['product.product']
        priority = PRIORITY_BULK if len(self) > 1 else PRIORITY_CRON
        headers = {}
        lines = QueueLine.sudo().browse()
        for template in self:
            instance = template._luumos_shopify_resolve_export_instance()
            if not instance:
                raise UserError(_(
                    'Cannot resolve a Shopify instance for "%s". Set its Shopify '
                    'Instance, or ensure exactly one active instance exists.'
                ) % template.display_name)
            header = headers.get(instance.id)
            if not header:
                header = Queue.create({
                    'luumos_shopify_instance_id': instance.id, 'trigger_source': 'manual',
                })
                headers[instance.id] = header
            own_variants = variants.filtered(lambda v: v.product_tmpl_id == template)
            payload = None
            if own_variants:
                payload = {
                    'requested_for': 'variant',
                    'variant_skus': [v.default_code or ('#%d' % v.id) for v in own_variants],
                }
            line = QueueLine._luumos_shopify_enqueue(
                instance,
                direction='outbound',
                res_model='product.template',
                res_id=template.id,
                external_id=template.luumos_shopify_external_id or None,
                payload=payload,
                priority=priority,
                trigger_source='manual',
                queue=header,
            )
            if not line:
                continue
            lines |= line
            what = (_('Shopify variant sync queued for %s') % ', '.join(payload['variant_skus'])
                    if own_variants else _('Shopify template sync queued'))
            template.message_post(message_type='comment', subtype_xmlid='mail.mt_note', body=Markup(
                "<p>%s (%s): <a href='#' data-oe-model='%s' data-oe-id='%d'>%s</a> "
                "— %s</p>") % (
                what, self.env.user.name, line._name, line.id, line.display_name,
                _('create on Shopify') if not template.luumos_shopify_external_id
                else _('update of %s') % template.luumos_shopify_external_id))
        for header in headers.values():
            if not header.line_ids:
                header.unlink()
        _logger.info('shopify_connector_by_luumos: enqueued %d product export line(s).', len(lines))
        return lines

    @api.model
    def _luumos_shopify_queue_lines_action(self, lines, name):
        """act_window on the queued line(s): one → form, several → scoped list."""
        if not lines:
            raise UserError(_(
                'Nothing was queued — the selected record(s) have no resolvable '
                'active Shopify instance.'))
        action = {
            'type': 'ir.actions.act_window',
            'name': name,
            'res_model': lines._name,
            'target': 'current',
        }
        if len(lines) == 1:
            action.update({'res_id': lines.id, 'view_mode': 'form'})
        else:
            action.update({'domain': [('id', 'in', lines.ids)], 'view_mode': 'list,form'})
        return action

    def action_luumos_shopify_sync_stock(self):
        """Gear-menu action — enqueue an outbound stock export for each variant.

        Delegates to the variant-level handler on this template's variants, so
        stock from every mapped location syncs to Shopify (mirrors the order /
        fulfillment gear-menu actions). Returns the act_window the variant
        handler builds (form for one queued line, list for many)."""
        return self.mapped('product_variant_ids').action_luumos_shopify_sync_stock()

    def action_luumos_shopify_open_in_shopify(self):
        """Gear-menu action — open this template in the Shopify admin (new tab).

        Resolves the template's Shopify instance + shop domain, extracts the
        numeric product id from the `luumos_shopify_external_id` GID
        ("gid://shopify/Product/1234567890" → "1234567890"), and returns an
        act_url to `https://<shop_domain>/admin/products/<numeric_id>`. The
        admin lives at the myshopify.com domain, so `luumos_shopify_shop_domain` (which
        is stored as my-shop.myshopify.com) is the correct host.

        Raises if the template is not yet linked (no GID) or its instance /
        shop domain cannot be resolved."""
        self.ensure_one()
        if not self.luumos_shopify_external_id:
            raise UserError(_(
                'Product "%s" is not linked to Shopify yet (no Shopify Product '
                'GID). Import or export it first.') % self.display_name)
        instance = self._luumos_shopify_resolve_export_instance()
        if not instance or not instance.luumos_shopify_shop_domain:
            raise UserError(_(
                'Cannot resolve a Shopify shop domain for "%s". Set its Shopify '
                'Instance (with a shop domain), or ensure exactly one active '
                'instance exists.') % self.display_name)
        numeric_id = self.luumos_shopify_external_id.split('/')[-1]
        url = 'https://%s/admin/products/%s' % (instance.luumos_shopify_shop_domain, numeric_id)
        return {'type': 'ir.actions.act_url', 'url': url, 'target': 'new'}

    def _luumos_shopify_enqueue_export_hook(self, sync_product=True):
        """Auto-enqueue outbound export lines from create/write. DORMANT.

        Behind `LUUMOS_SHOPIFY_PRODUCT_EXPORT_HOOK_ENABLED` (module constant, False),
        `sync_product` (the caller's opt-in, mirrors the config param), and each
        resolved instance's `luumos_shopify_auto_sync_products`. Fully guarded so it is a
        no-op until deliberately enabled — matching the dormant order-export hook
        on sale.order (`LUUMOS_SHOPIFY_ORDER_EXPORT_ENABLED`)."""
        if not LUUMOS_SHOPIFY_PRODUCT_EXPORT_HOOK_ENABLED or not sync_product:
            return
        if not self.env['ir.config_parameter'].sudo().get_param('shopify_connector_by_luumos.sync_product'):
            return
        QueueLine = self.env['luumos.shopify.product.queue.line']
        for template in self:
            instance = template._luumos_shopify_resolve_export_instance()
            if instance and instance.luumos_shopify_auto_sync_products:
                QueueLine._luumos_shopify_enqueue(
                    instance,
                    direction='outbound',
                    res_model='product.template',
                    res_id=template.id,
                    external_id=template.luumos_shopify_external_id or None,
                    priority=PRIORITY_CRON,
                    trigger_source='hook',
                )

    @api.model_create_multi
    def create(self, vals_list):
        templates = super().create(vals_list)
        # DORMANT (LUUMOS_SHOPIFY_PRODUCT_EXPORT_HOOK_ENABLED is False) — see the hook.
        templates._luumos_shopify_enqueue_export_hook()
        return templates

    def write(self, vals):
        result = super().write(vals)
        # DORMANT (LUUMOS_SHOPIFY_PRODUCT_EXPORT_HOOK_ENABLED is False) — see the hook.
        self._luumos_shopify_enqueue_export_hook()
        return result


class ProductProduct(models.Model):
    _inherit = 'product.product'

    luumos_shopify_external_id = fields.Char(string='Shopify Variant GID', index=True, copy=False)
    luumos_shopify_inventory_item_id = fields.Char(
        string='Shopify Inventory Item GID', copy=False,
        help='Used by inventoryAdjustQuantities mutations for stock-level updates.',
    )
    luumos_shopify_variant_online_store_url = fields.Char(
        string='Variant Online Store URL', compute='_compute_luumos_shopify_variant_online_store_url',
        help='Storefront link that opens this variant. Shopify has no link per '
             'variant, so this is the product link plus ?variant=<id>.')
    luumos_shopify_initial_sync_date = fields.Datetime(
        string='Initial Sync', readonly=True, copy=False,
        help='When this variant was first synced with Shopify.')
    luumos_shopify_last_sync_date = fields.Datetime(
        string='Last Sync', readonly=True, copy=False,
        help='Most recent successful sync of this variant with Shopify.')

    def _luumos_shopify_stamp_sync(self):
        """Record the initial (first time only) + last sync timestamps."""
        now = fields.Datetime.now()
        for rec in self:
            vals = {'luumos_shopify_last_sync_date': now}
            if not rec.luumos_shopify_initial_sync_date:
                vals['luumos_shopify_initial_sync_date'] = now
            rec.write(vals)

    @api.depends('product_tmpl_id.luumos_shopify_online_store_url', 'luumos_shopify_external_id')
    def _compute_luumos_shopify_variant_online_store_url(self):
        for rec in self:
            product_url = rec.product_tmpl_id.luumos_shopify_online_store_url
            rec.luumos_shopify_variant_online_store_url = (
                '%s?variant=%s' % (product_url, rec.luumos_shopify_external_id.rsplit('/', 1)[-1])
                if product_url and rec.luumos_shopify_external_id else False
            )

    # ------------------------------------------------------------------ #
    #  SKU export write-hook (Odoo → Shopify)                             #
    # ------------------------------------------------------------------ #

    def write(self, vals):
        result = super().write(vals)
        # Real-time SKU/barcode sync: a variant's default_code (SKU) and barcode
        # are the two Odoo fields whose change must reach Shopify but had no
        # export trigger otherwise (the barcode so GTINs allocated in Odoo
        # reach Shopify). Only react when one of
        # them is actually in the write.
        if 'default_code' in vals or 'barcode' in vals:
            self._luumos_shopify_enqueue_sku_export()
        return result

    def _luumos_shopify_enqueue_sku_export(self):
        """Enqueue an outbound product export when a LINKED variant's SKU or
        barcode changes.

        Narrow by construction — unlike the dormant, noisy template-level hook
        (`LUUMOS_SHOPIFY_PRODUCT_EXPORT_HOOK_ENABLED`) this fires ONLY on a default_code
        or barcode write, and only for variants already Shopify-linked (they
        carry a Variant GID). The export re-sends the SKU through
        `_luumos_shopify_build_variant_set_input`'s `inventoryItem.sku` and the barcode
        through its `barcode`. Gated on:
          • context: skip when the write is itself an INBOUND sync
            (`luumos_shopify_skip_outbound`) — the product import writes default_code too,
            and re-exporting a SKU we just imported would ping-pong.
          • the global `shopify_connector_by_luumos.sync_product` opt-in.
          • a resolvable ACTIVE Shopify instance for the template
            (`_luumos_shopify_resolve_export_instance` returns empty otherwise).
        `_luumos_shopify_enqueue` dedups, so several variants of one template collapse onto
        a single pending product line."""
        if self.env.context.get('luumos_shopify_skip_outbound'):
            return
        if not self.env['ir.config_parameter'].sudo().get_param(
                'shopify_connector_by_luumos.sync_product'):
            return
        QueueLine = self.env['luumos.shopify.product.queue.line']
        seen_templates = self.env['product.template']
        for variant in self:
            if not variant.luumos_shopify_external_id:
                continue
            template = variant.product_tmpl_id
            if template in seen_templates:
                continue
            seen_templates |= template
            instance = template._luumos_shopify_resolve_export_instance()
            if not instance:
                continue
            QueueLine._luumos_shopify_enqueue(
                instance,
                direction='outbound',
                res_model='product.template',
                res_id=template.id,
                external_id=template.luumos_shopify_external_id or None,
                priority=PRIORITY_CRON,
                trigger_source='hook',
            )

    # ------------------------------------------------------------------ #
    #  Template export from the variant — gear-menu action               #
    # ------------------------------------------------------------------ #

    def action_luumos_shopify_sync_variant(self):
        """Gear-menu action "Shopify: Sync Variant" — export the selected
        variants' parent templates (one productSet call per template).

        Shopify has no variant-only path in this connector: a product export
        always re-sends the whole product, so several selected variants of one
        template collapse onto ONE queued line (dedup by template). The selected
        SKUs ride in the payload for the result summary, each variant gets a
        "queued" chatter note, and the outcome lands on the template chatter."""
        templates = self.mapped('product_tmpl_id')
        lines = templates._luumos_shopify_enqueue_template_sync(variants=self)
        for variant in self:
            line = lines.filtered(lambda l: l.res_id == variant.product_tmpl_id.id)[:1]
            if not line:
                continue
            variant.message_post(message_type='comment', subtype_xmlid='mail.mt_note', body=Markup(
                "<p>%s: <a href='#' data-oe-model='%s' data-oe-id='%d'>%s</a> "
                "— %s</p>") % (
                _('Shopify variant sync queued'), line._name, line.id, line.display_name,
                _('the whole product %s is exported; the result is posted on the '
                  'product template') % variant.product_tmpl_id.display_name))
        return templates._luumos_shopify_queue_lines_action(lines, _('Shopify Product Queue'))

    # ------------------------------------------------------------------ #
    #  Stock export (Odoo → Shopify) — gear-menu action                   #
    # ------------------------------------------------------------------ #

    def action_luumos_shopify_sync_stock(self):
        """Gear-menu action — enqueue an outbound stock export per variant / location.

        For each selected variant, resolve its Shopify instance, then for every
        ACTIVE location mapping of that instance with a resolvable stock location
        (mapping.stock_location_id, else the warehouse lot_stock_id), read the
        variant's on-hand at that location and enqueue ONE outbound
        luumos.shopify.stock.queue.line (the same work unit the Manual Operation wizard's
        stock export creates). All lines are grouped under one queue header per
        instance. Opens the created line(s): one in its form, several in a scoped
        list (mirrors action_luumos_shopify_sync_order)."""
        Queue = self.env['luumos.shopify.stock.queue'].sudo()
        Line = self.env['luumos.shopify.stock.queue.line'].sudo()
        Mapping = self.env['luumos.shopify.location.mapping'].sudo()
        priority = PRIORITY_BULK if len(self) > 1 else PRIORITY_CRON

        headers = {}   # instance.id -> luumos.shopify.stock.queue header (created lazily)
        lines = Line.browse()
        for variant in self:
            instance = variant.product_tmpl_id._luumos_shopify_resolve_export_instance()
            if not instance:
                continue
            mappings = Mapping.search([
                ('luumos_shopify_instance_id', '=', instance.id),
                ('active', '=', True),
            ])
            for mapping in mappings:
                if not mapping.luumos_shopify_location_id:
                    continue
                qty = mapping._luumos_shopify_export_quantity(variant)
                if qty is None:
                    # Mapping with neither stock location nor warehouse — a
                    # Shopify location the merchant does not stock from.
                    continue
                header = headers.get(instance.id)
                if not header:
                    header = Queue.create({
                        'luumos_shopify_instance_id': instance.id, 'trigger_source': 'manual',
                    })
                    headers[instance.id] = header
                line = Line._luumos_shopify_enqueue(
                    instance, direction='outbound', res_model='product.product',
                    res_id=variant.id, external_id=mapping.luumos_shopify_location_id,
                    payload={'available_quantity': qty},
                    priority=priority, trigger_source='manual', queue=header,
                )
                if line:
                    lines |= line

        # Drop any header that ended up with no lines (e.g. all dedup no-ops).
        for header in headers.values():
            if not header.line_ids:
                header.unlink()

        if not lines:
            raise UserError(_(
                'No stock to sync — the selected variant(s) have no resolvable '
                'active Shopify instance, or that instance has no active location '
                'mapping with a stock location configured.'))

        action = {
            'type': 'ir.actions.act_window',
            'name': _('Shopify Stock Queue'),
            'res_model': lines._name,
            'target': 'current',
        }
        if len(lines) == 1:
            action.update({'res_id': lines.id, 'view_mode': 'form'})
        else:
            action.update({'domain': [('id', 'in', lines.ids)], 'view_mode': 'list,form'})
        return action

    def action_luumos_shopify_open_in_shopify(self):
        """Gear-menu action — open this variant in the Shopify admin (new tab).

        If the variant itself carries a Shopify Variant GID
        ("gid://shopify/ProductVariant/222") we deep-link to the variant editor
        `.../admin/products/<product_numeric_id>/variants/<variant_numeric_id>`
        — the product numeric id comes from the parent template's
        `luumos_shopify_external_id` (Shopify's variant URL is nested under its product).
        When the variant is not individually linked we fall back to the parent
        product's admin page. The shop domain is the myshopify.com host stored on
        the instance (admin lives there), resolved via the template.

        Raises if neither the variant nor its template is linked to Shopify, or
        the instance / shop domain cannot be resolved."""
        self.ensure_one()
        template = self.product_tmpl_id
        instance = template._luumos_shopify_resolve_export_instance()
        if not instance or not instance.luumos_shopify_shop_domain:
            raise UserError(_(
                'Cannot resolve a Shopify shop domain for "%s". Set its Shopify '
                'Instance (with a shop domain), or ensure exactly one active '
                'instance exists.') % self.display_name)
        domain = instance.luumos_shopify_shop_domain
        template_gid = template.luumos_shopify_external_id
        variant_gid = self.luumos_shopify_external_id
        if variant_gid and template_gid:
            product_num = template_gid.split('/')[-1]
            variant_num = variant_gid.split('/')[-1]
            url = 'https://%s/admin/products/%s/variants/%s' % (
                domain, product_num, variant_num)
        elif template_gid:
            product_num = template_gid.split('/')[-1]
            url = 'https://%s/admin/products/%s' % (domain, product_num)
        else:
            raise UserError(_(
                'Variant "%s" is not linked to Shopify yet (no Shopify Variant '
                'or Product GID). Import or export it first.') % self.display_name)
        return {'type': 'ir.actions.act_url', 'url': url, 'target': 'new'}
