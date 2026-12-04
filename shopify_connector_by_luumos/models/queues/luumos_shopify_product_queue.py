# -*- coding: utf-8 -*-
import base64
import json
import logging

from odoo import fields, models
from odoo.tools import BinaryValue

from ...services.graphql_ops.product import (
    PRODUCT_HYDRATE,
    PRODUCT_ONLINE_STORE_URL,
    PRODUCT_PUBLISH,
    PRODUCT_SET,
    PUBLICATIONS_QUERY,
    STAGED_UPLOADS_CREATE,
)
from ...services.graphql_client import ShopifyAPIError, ShopifyTransientError
from ...services.shopify_datetime import luumos_shopify_parse_datetime

_logger = logging.getLogger(__name__)

# Shopify ProductStatus GraphQL enum values (Odoo stores the lowercase form).
_LUUMOS_SHOPIFY_PRODUCT_STATUSES = ('active', 'draft', 'archived')
# The sales-channel we publish exported products to (best-effort, never fatal).
_LUUMOS_SHOPIFY_ONLINE_STORE = 'Online Store'
# Shopify's implicit default option for a product with no real variant axis.
# productSet (ProductSetInput) requires EVERY variant to carry optionValues that
# reference the product's productOptions — a mono-variant Odoo template (no
# variant-defining attribute lines) has no axis of its own, so we emit Shopify's
# own default: option name "Title" with value "Default Title".
_LUUMOS_SHOPIFY_DEFAULT_OPTION_NAME = 'Title'
_LUUMOS_SHOPIFY_DEFAULT_OPTION_VALUE = 'Default Title'
# Cap the images pushed per product so a huge gallery can't stall a line: each
# image is 1 stagedUploadsCreate call + 1 multipart POST.
_LUUMOS_SHOPIFY_MAX_EXPORT_IMAGES = 10


def _luumos_shopify_post_staged_upload(url, parameters, data_bytes, filename, mime):
    """HTTP POST the image bytes to a Shopify staged-upload target.

    The staged target is a GCS/S3 signed POST: the `parameters` returned by
    stagedUploadsCreate MUST be sent first as multipart form fields, and the
    binary `file` part MUST come LAST — order is load-bearing for the signature.
    We build one ordered list of parts (`(None, value)` marks a plain form
    field, no filename) so httpx preserves that ordering exactly.

    Returns True on a 2xx response, False otherwise. Module-level so tests can
    monkeypatch it without touching the network. Raises only on a missing httpx
    (caught by the caller, which then skips the image).
    """
    import httpx

    parts = [(p.get('name'), (None, p.get('value'))) for p in (parameters or [])]
    parts.append(('file', (filename, data_bytes, mime)))
    with httpx.Client(timeout=60.0) as client:
        response = client.post(url, files=parts)
    return 200 <= response.status_code < 300


class LuumosShopifyProductQueue(models.Model):
    _name = 'luumos.shopify.product.queue'
    _inherit = 'luumos.shopify.queue.header.mixin'
    _description = 'Shopify Product Queue'

    line_ids = fields.One2many('luumos.shopify.product.queue.line', 'luumos_shopify_queue_id', string='Lines')


class LuumosShopifyProductQueueLine(models.Model):
    _name = 'luumos.shopify.product.queue.line'
    _inherit = 'luumos.shopify.queue.line.mixin'
    _description = 'Shopify Product Queue Line'

    _luumos_shopify_entity_type = 'product'
    _luumos_shopify_header_model = 'luumos.shopify.product.queue'
    _luumos_shopify_sync_param = 'shopify_connector_by_luumos.sync_product'
    _luumos_shopify_purge_param = 'shopify_connector_by_luumos.shopify_product_queue_dlt'

    luumos_shopify_queue_id = fields.Many2one(
        'luumos.shopify.product.queue', required=True, ondelete='cascade', index=True,
    )

    # ------------------------------------------------------------------ #
    #  Hydrate seam                                                      #
    # ------------------------------------------------------------------ #

    # A products/* webhook body is Shopify's REST-shaped snapshot,
    # and this handler is written against the GraphQL shape. Half of it happens
    # to coincide — `title`, `handle`, `status`, `tags` — which is exactly what
    # made the mismatch hard to see. The rest does not:
    #
    #   * `media` / `images` are LISTS in the webhook body and `{nodes: [...]}`
    #     in GraphQL, so `(data.get('media') or {}).get('nodes')` raised
    #     "'list' object has no attribute 'get'" and dead-lettered the line;
    #   * `published_at` is read as `publishedAt`, so luumos_shopify_published_at was
    #     silently written False;
    #   * a variant's `inventory_item_id` is read as `inventoryItem.id`, so
    #     luumos_shopify_inventory_item_id was silently NOT stored — and that field is
    #     what the whole stock export keys on. A product imported from
    #     a webhook body could therefore never export its inventory.
    #
    # Normalising REST→GraphQL field by field would leave the same trap open
    # for the next field either side adds. Orders took the other route for this
    # very reason (see luumos.shopify.order.queue.line), so products follow it: hydrate
    # over GraphQL and read one shape only. `products/delete` is answered before
    # hydrate and is unaffected; the webhook still carries the GID, which is all
    # the fetch needs.
    _luumos_shopify_force_full_fetch = True

    def _luumos_shopify_hydrate_query(self):
        """Return (query, variables) for a full product-by-GID fetch.

        The mixin's `_luumos_shopify_hydrate()` calls this whenever the webhook
        payload is thin (only a GID is known) and it must fall back to a live
        GraphQL fetch; it then unwraps the single `product` root for us. The
        query captures `variants.nodes.inventoryItem.id` (for stock sync),
        `sku`, `barcode`, `title`, `options` and per-variant `selectedOptions`.
        """
        self.ensure_one()
        return PRODUCT_HYDRATE, {'id': self.external_id}

    def _luumos_shopify_payload_dict(self):
        """Return the stored payload as a dict (top level), or {}."""
        self.ensure_one()
        if not self.payload:
            return {}
        try:
            payload = json.loads(self.payload)
        except ValueError:
            return {}
        return payload if isinstance(payload, dict) else {}

    def _luumos_shopify_payload_body(self):
        """Return the webhook body dict from the stored payload, or {}."""
        body = self._luumos_shopify_payload_dict().get('body')
        return body if isinstance(body, dict) else {}

    def _luumos_shopify_payload_topic(self):
        """Return the webhook topic (e.g. 'products/delete') from the payload."""
        self.ensure_one()
        if not self.payload:
            return False
        try:
            payload = json.loads(self.payload)
        except ValueError:
            return False
        if not isinstance(payload, dict):
            return False
        return payload.get('topic')

    # ------------------------------------------------------------------ #
    #  Inbound handler                                                    #
    # ------------------------------------------------------------------ #

    def _process_inbound(self):
        """Import / update a Shopify product + its variants.

        Idempotency-first: resolve the template through `luumos.shopify.external.id`
        ('product'); on miss, match by SKU (→ default_code)
        then barcode — against native product.template/product.product. Every
        variant is linked via external.id ('variant') and its Shopify
        inventoryItem GID stored on product.product.luumos_shopify_inventory_item_id
        (for stock sync). `products/delete` archives the mapping, never the
        Odoo product.
        """
        self.ensure_one()
        instance = self.luumos_shopify_instance_id
        Mapper = self.env['luumos.shopify.external.id'].sudo()

        # products/delete arrives thin — handle before any hydrate/fetch.
        if self._luumos_shopify_payload_topic() == 'products/delete':
            return self._luumos_shopify_unlink_mapping(instance)

        data = self._luumos_shopify_hydrate()
        if not data:
            # With _luumos_shopify_force_full_fetch the body is never used, so an empty
            # answer means the GraphQL fetch returned nothing — the product was
            # deleted or archived between the webhook and this pass. Say that,
            # rather than blaming a payload the handler deliberately ignores.
            raise ValueError(
                'Shopify returned no product for %s — it may have been deleted '
                'since the webhook fired.' % (self.external_id or '?'))

        external_id = data.get('admin_graphql_api_id') or data.get('id') or self.external_id
        if not external_id:
            raise ValueError('Product has no external id (admin_graphql_api_id / id).')

        # --- Resolve or match the template (idempotency + SKU/barcode match) ---
        template = Mapper._luumos_shopify_resolve(instance, 'product', external_id)
        if not template:
            template = self.env['product.template'].sudo().search([
                ('luumos_shopify_instance_id', '=', instance.id),
                ('luumos_shopify_external_id', '=', external_id),
            ], limit=1)
        if not template:
            template = self._luumos_shopify_match_template_by_variant(data)

        if not template:
            # Inbound product sync is UPDATE-ONLY. Odoo is the
            # catalog master: products are authored in Odoo and exported.
            #
            # Creating a template from a webhook produced a BROKEN record every
            # time, because `_luumos_shopify_template_vals` writes no attribute lines:
            # the new template has exactly ONE default variant, so every Shopify
            # variant collapsed onto it in `_luumos_shopify_sync_variants` and each one
            # overwrote the previous variant's GID. A 2-variant Shopify product
            # landed in Odoo as a 1-variant product carrying the LAST variant's
            # GID, with the others left unmapped — silently, with a green queue
            # line. Fail loudly instead: the line dead-letters, the product is
            # visible in the queue, and a human decides whether it belongs in
            # Odoo at all.
            raise ValueError(
                'No Odoo product matches Shopify product "%s" (%s). Inbound '
                'product sync only updates products that already exist in '
                'Odoo — create it in Odoo and export it, then retry this line.'
                % (data.get('title') or '?', external_id)
            )

        # Snapshot the display values of the fields this import is about to
        # write BEFORE the write, so the result summary can spell out the actual
        # old→new field changes instead of a bland "Updated
        # product X".
        before = self._luumos_shopify_template_snapshot(template)
        template.sudo().write(self._luumos_shopify_template_vals(instance, external_id, data))
        Mapper._luumos_shopify_set(instance, template, 'product', external_id)

        # Which variants were already Shopify-linked BEFORE the variant sync, so
        # the summary can report only the NEWLY linked ones (cheap: a dict read).
        prior_variant_gids = {
            v.id: v.luumos_shopify_external_id for v in template.product_variant_ids
        }

        # --- Variants: link + store inventoryItem GID ---
        self._luumos_shopify_sync_variants(instance, template, data)

        # --- Images: attach inline (see follow-up note in module header) ---
        self._luumos_shopify_sync_images(template, data)

        # Record initial/last sync timestamps on the template + linked variants.
        template._luumos_shopify_stamp_sync()
        template.product_variant_ids.filtered('luumos_shopify_external_id')._luumos_shopify_stamp_sync()

        summary = self._luumos_shopify_safe_summary(lambda: self._luumos_shopify_product_import_summary(
            template, before, prior_variant_gids))
        return {'actual_cost': data.get('_cost') or 0, 'summary': summary}

    # Ordered {template field: human label} map driving the product-IMPORT
    # old→new diff. Order fixes the emit order (title first, per the reporter's
    # example). luumos_shopify_tags is diffed via its display string (sorted tag names).
    _LUUMOS_SHOPIFY_PRODUCT_DIFF_LABELS = {
        'name': 'title',
        'luumos_shopify_status': 'status',
        'luumos_shopify_handle': 'handle',
        'luumos_shopify_tags': 'tags',
    }

    def _luumos_shopify_template_snapshot(self, template):
        """Display-string snapshot of the import-written template fields.

        Reads ONLY the fields ``_luumos_shopify_template_vals`` writes and that the diff
        reports (title / status / handle / tags) — nothing more, so the snapshot
        stays cheap. Returns a ``{field: str}`` dict comparable across the write;
        ``luumos_shopify_tags`` (a m2m) is rendered as its sorted, comma-joined names so
        two snapshots diff as plain strings.
        """
        if not template:
            return {}
        return {
            'name': template.name or '',
            'luumos_shopify_status': template.luumos_shopify_status or '',
            'luumos_shopify_handle': template.luumos_shopify_handle or '',
            'luumos_shopify_tags': ', '.join(sorted(template.luumos_shopify_tags.mapped('name'))),
        }

    def _luumos_shopify_product_import_summary(self, template, before, prior_variant_gids):
        """Human note for a product IMPORT — field-level old→new diffs.

        The reporter's exact ask: "the product title has been updated
        from X to Y", not "Updated product X". We diff the snapshotted fields
        and list only the ones that CHANGED, e.g.::

            Updated product "Test Product BB": title "Test Product BBB" →
            "Test Product BB"; 1 new variant linked

        An unchanged re-import yields ``Updated product "<title>" — no field
        changes`` (no spurious ``→``). Uses only data already in scope — no extra
        Shopify round-trip.

        There is no "Created product" case: the import never
        creates a template (see `_process_inbound`), so every run is an update.
        """
        title = template.name or 'product'
        linked = template.product_variant_ids.filtered('luumos_shopify_external_id')
        after = self._luumos_shopify_template_snapshot(template)
        diffs = self._luumos_shopify_build_field_diffs(before, after, self._LUUMOS_SHOPIFY_PRODUCT_DIFF_LABELS)
        newly = linked.filtered(lambda v: not prior_variant_gids.get(v.id))
        if newly:
            diffs.append('%d new variant%s linked' % (
                len(newly), '' if len(newly) == 1 else 's'))
        head = 'Updated product "%s"' % title
        if diffs:
            return head + ': ' + '; '.join(diffs)
        return head + ' — no field changes'

    # ------------------------------------------------------------------ #
    #  Outbound handler (Tier 2 — product/variant/price/image EXPORT)     #
    # ------------------------------------------------------------------ #

    def _process_outbound(self):
        """Export a product.template (+ its variants/price/images) to Shopify.

        Odoo is authoritative for the conservative exported field set. The whole
        upsert is ONE `productSet` call (create when the template carries no
        Shopify Product GID, update otherwise) so it is idempotent by
        construction: re-running an unchanged template re-sends the same input
        and Shopify reconciles it to a no-op.

        Steps, mirroring the import for the mapping side:
          1. Resolve the target template from res_model/res_id.
          2. Build the ProductSetInput from name / description / vendor /
             productType / tags / status + per-variant sku / barcode / price /
             compareAtPrice / inventory tracked, and image `files` URLs.
          3. `productSet` (synchronous) → check userErrors, classify, raise.
          4. Store the returned Product GID + per-variant GIDs + inventoryItem
             GIDs + featured media GID via luumos.shopify.external.id (mirror of import).
          5. Publish to the Online Store channel — best-effort, never fatal.
          6. Stamp luumos_shopify_published_at.

        We deliberately do NOT push inventory *quantities* here — stock export
        (`luumos.shopify.stock.queue.line._process_outbound`) owns those.
        """
        self.ensure_one()
        instance = self.luumos_shopify_instance_id
        if self.res_model and self.res_model != 'product.template':
            raise ValueError(
                'Product export line is bound to %s, expected product.template.' % self.res_model
            )
        template = self.env['product.template'].sudo().browse(self.res_id)
        if not template or not template.exists():
            raise ValueError('Product export line %s: template %s no longer exists.'
                             % (self.id, self.res_id))

        Mapper = self.env['luumos.shopify.external.id'].sudo()
        # CREATE vs UPDATE: the stored Product GID (external.id first, then the
        # denormalised marker on the template) decides. Present → UPDATE.
        existing_gid = Mapper._luumos_shopify_lookup(
            instance, 'product.template', template.id, 'product',
        ) or template.luumos_shopify_external_id or False

        # Snapshot for the result summary (built after a successful upsert):
        # which variants had NO Shopify GID before this run → NEW on Shopify.
        prior_variant_gids = {
            v.id: v.luumos_shopify_external_id for v in template.product_variant_ids
        }

        product_input = self._luumos_shopify_build_product_set_input(template, existing_gid)

        client = instance._luumos_shopify_get_client()
        result = client.execute(PRODUCT_SET, {'input': product_input, 'synchronous': True})
        payload = (result.get('data') or {}).get('productSet') or {}
        self._luumos_shopify_raise_on_user_errors(payload.get('userErrors') or [], 'productSet')

        product = payload.get('product') or {}
        product_gid = product.get('id')
        if not product_gid:
            # No userErrors but no product back — treat as transient (retry).
            raise ShopifyTransientError(
                'productSet returned no product for template %s.' % template.display_name
            )

        # --- Store product + variant + inventoryItem + image GIDs ---
        template.write({
            'luumos_shopify_instance_id': instance.id,
            'luumos_shopify_external_id': product_gid,
            'luumos_shopify_handle': product.get('handle') or template.luumos_shopify_handle,
        })
        Mapper._luumos_shopify_set(instance, template, 'product', product_gid)
        self._luumos_shopify_store_exported_variants(instance, template, product)
        self._luumos_shopify_store_exported_media(instance, template, product)

        # --- Publish to Online Store (best-effort) + stamp published_at ---
        # A product is only ever published to a sales channel when it is ACTIVE:
        # per the Shopify docs, "For products to be visible in a channel, they
        # must have an active ProductStatus." Publishing a DRAFT/ARCHIVED product
        # is what kept a product the merchant had just set to draft in Odoo
        # appearing live on the storefront, so gate the publish on the
        # exported status. Prefer the status productSet actually reconciled;
        # fall back to the status we intended to send.
        created = not bool(existing_gid)
        published_at = self._luumos_shopify_parse_dt(product.get('publishedAt'))
        reconciled_status = (product.get('status') or '').lower()
        export_status = (
            reconciled_status if reconciled_status in _LUUMOS_SHOPIFY_PRODUCT_STATUSES
            else self._luumos_shopify_export_status(template)
        )
        online_store_url = product.get('onlineStoreUrl') or False
        if export_status == 'active' and (created or not template.luumos_shopify_published_at):
            if self._luumos_shopify_publish_online_store(instance, product_gid):
                published_at = published_at or fields.Datetime.now()
                online_store_url = (
                    online_store_url
                    or self._luumos_shopify_fetch_online_store_url(instance, product_gid)
                )
        if published_at and published_at != template.luumos_shopify_published_at:
            template.write({'luumos_shopify_published_at': published_at})
        if online_store_url != template.luumos_shopify_online_store_url:
            template.write({'luumos_shopify_online_store_url': online_store_url})

        # Record initial/last sync timestamps on the template + linked variants.
        template._luumos_shopify_stamp_sync()
        template.product_variant_ids.filtered('luumos_shopify_external_id')._luumos_shopify_stamp_sync()

        summary = self._luumos_shopify_safe_summary(lambda: self._luumos_shopify_product_export_summary(
            template, created, prior_variant_gids))
        return {'actual_cost': 10, 'summary': summary}

    def _luumos_shopify_product_export_summary(self, template, created, prior_variant_gids):
        """Human note for a product EXPORT — create/update + per-variant detail.

        Uses only data already in scope (no extra Shopify round-trip): the
        create/update decision, the exported title, and — per variant — whether
        it had a Shopify GID before this run (NEW when it didn't) plus the price
        we pushed. Examples:
            'Created product "Merino Wool Beanie" in Shopify (2 variants): new
             variant BEANIE-CHR created; new variant BEANIE-OAT created'
            'Updated product "Plain Tote Bag" in Shopify: variant TOTE-1 price 55.00'
        """
        title = template.name or 'product'
        head = '%s product "%s" in Shopify' % ('Created' if created else 'Updated', title)
        variants = template.product_variant_ids
        if created:
            head = '%s (%d variant%s)' % (head, len(variants),
                                          '' if len(variants) == 1 else 's')
        parts = []
        for variant in variants:
            sku = variant.default_code or ('variant %s' % variant.id)
            if not prior_variant_gids.get(variant.id):
                parts.append('new variant %s created' % sku)
            else:
                parts.append('variant %s price %s' % (sku, self._luumos_shopify_money(variant.lst_price)))
        note = head + (': ' + '; '.join(parts) if parts else '')
        requested = self._luumos_shopify_payload_dict().get('variant_skus') or []
        if requested:
            note += ' (requested for variant%s %s)' % (
                '' if len(requested) == 1 else 's', ', '.join(requested))
        return note

    # ------------------------------------------------------------------ #
    #  Outbound — input builder                                           #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _luumos_shopify_export_status(template):
        """Return the export ProductStatus in Shopify's lowercase enum form.

        Odoo stores `luumos_shopify_status` lowercase ('active'/'draft'/'archived');
        anything unset or unrecognised falls back to 'active' (Shopify's default
        for existing products). Single source of truth for BOTH the
        ProductSetInput status (→ .upper()) and the publish gate — a DRAFT or
        ARCHIVED product must never be published to a sales channel.
        """
        status = (template.luumos_shopify_status or 'active')
        if status not in _LUUMOS_SHOPIFY_PRODUCT_STATUSES:
            status = 'active'
        return status

    def _luumos_shopify_build_product_set_input(self, template, existing_gid):
        """Map a product.template → ProductSetInput (conservative field set).

        Only fields Odoo is authoritative for, and only fields that actually
        exist on the record — we never invent columns. Variant options are
        derived from the template's attribute lines; mono-variant templates
        (no variant-defining attribute) fall back to Shopify's default
        Title / Default Title axis so every variant carries the optionValues
        productSet requires (a missing optionValues fails ProductSetInput).
        """
        product_input = {
            'title': template.name or 'Odoo Product',
            'status': self._luumos_shopify_export_status(template).upper(),
        }
        if existing_gid:
            product_input['id'] = existing_gid

        description = template.description_sale or template.description
        if description:
            product_input['descriptionHtml'] = description

        vendor = self._luumos_shopify_export_vendor(template)
        if vendor:
            product_input['vendor'] = vendor

        product_type = self._luumos_shopify_export_product_type(template)
        if product_type:
            product_input['productType'] = product_type

        # tags (many2many luumos.shopify.tag) → the tag names, only when populated.
        if template.luumos_shopify_tags:
            tags = template.luumos_shopify_tags.mapped('name')
            if tags:
                product_input['tags'] = tags

        if template.luumos_shopify_handle:
            product_input['handle'] = template.luumos_shopify_handle

        # --- Options + variants ---
        # Only variant-DEFINING attributes become Shopify options; a `no_variant`
        # attribute doesn't produce variants and must not be sent as an option
        # (it would desync from the variants' optionValues).
        option_lines = template.attribute_line_ids.filtered(
            lambda l: l.attribute_id and l.value_ids
            and l.attribute_id.create_variant != 'no_variant'
        )
        # Shopify hard-caps a product at 3 options. A 4+-attribute template would
        # otherwise fail productSet with an opaque userError — refuse it clearly
        # (ShopifyAPIError → non-retryable in the drain).
        if len(option_lines) > 3:
            raise ShopifyAPIError(
                'Product "%s" has %d variant-defining attributes; Shopify allows '
                'at most 3 options per product. Reduce attributes or split the '
                'product before exporting.' % (template.display_name, len(option_lines))
            )
        if option_lines:
            product_input['productOptions'] = [
                {
                    'name': line.attribute_id.name,
                    'values': [{'name': v.name} for v in line.value_ids],
                }
                for line in option_lines
            ]
        else:
            # Mono-variant template (no variant-defining attribute): Shopify's
            # productSet still requires exactly one product option AND a matching
            # optionValue on the single variant, so emit its default Title axis.
            product_input['productOptions'] = [{
                'name': _LUUMOS_SHOPIFY_DEFAULT_OPTION_NAME,
                'values': [{'name': _LUUMOS_SHOPIFY_DEFAULT_OPTION_VALUE}],
            }]

        variant_inputs = [
            self._luumos_shopify_build_variant_set_input(variant, bool(option_lines))
            for variant in template.product_variant_ids
        ]
        product_input['variants'] = variant_inputs

        # --- Product-level image files (best-effort external URLs) ---
        # Shopify's productSet requires that EVERY file referenced by a variant
        # (ProductVariantSetInput.file) ALSO be declared in the PRODUCT-level
        # `files` array: it matches variant.file.originalSource against an entry
        # in ProductSetInput.files[].originalSource. A variant file missing from
        # product files fails the mutation with "File original source missing
        # from the product files input". So start from the template /
        # gallery files, then MERGE in each variant's own file — de-duplicated by
        # originalSource and capped — so every variants[i].file.originalSource
        # resolves.
        files = self._luumos_shopify_export_image_files(template)
        self._luumos_shopify_merge_variant_files(files, variant_inputs)
        if files:
            product_input['files'] = files

        return product_input

    def _luumos_shopify_merge_variant_files(self, files, variant_inputs):
        """Merge each variant's `file` into the product-level `files` (in place).

        productSet resolves a ProductVariantSetInput.file by matching its
        `originalSource` against an entry in the product-level
        ProductSetInput.files[].originalSource. A variant file that is referenced
        on the variant but absent from product files is an ORPHAN and fails the
        whole mutation ("File original source missing from the product files
        input"). This keeps the invariant: a variant file is referenced
        ONLY when it is also present in product files.

        - De-dupe by originalSource: a file already staged at product level (the
          template gallery) is never added twice. The SAME dict object the
          variant references is appended, so the originalSource strings are
          byte-identical and always resolve.
        - Shared image cap: _LUUMOS_SHOPIFY_MAX_EXPORT_IMAGES bounds product AND variant
          files together. If declaring a variant file at the product level would
          exceed the cap (or the file has no originalSource), DROP the variant
          reference too, so we never leave an orphan. The variant image was
          best-effort staged upstream; forgoing an over-cap attachment never
          fails the export.
        """
        seen_sources = {
            f['originalSource'] for f in files
            if isinstance(f, dict) and f.get('originalSource')
        }
        for variant_input in variant_inputs:
            variant_file = variant_input.get('file')
            if not isinstance(variant_file, dict):
                continue
            source = variant_file.get('originalSource')
            if source and source in seen_sources:
                # Already declared at product level → the variant reference
                # already resolves; nothing to add.
                continue
            if not source or len(seen_sources) >= _LUUMOS_SHOPIFY_MAX_EXPORT_IMAGES:
                # Can't declare it in product files (no source, or cap reached):
                # drop the variant reference so no orphan file[] remains.
                variant_input.pop('file', None)
                continue
            files.append(variant_file)
            seen_sources.add(source)

    def _luumos_shopify_build_variant_set_input(self, variant, has_options):
        """Map a product.product → ProductVariantSetInput.

        Price is the variant's own sale price (lst_price = template list_price +
        per-variant extra). SKU + inventory tracking live under inventoryItem per
        the schema. compareAtPrice is emitted only when a compare-price field
        exists on the record — otherwise omitted (never invented).
        """
        inventory_item = {'tracked': True}
        if variant.default_code:
            inventory_item['sku'] = variant.default_code

        variant_input = {
            'price': self._luumos_shopify_money(variant.lst_price),
            'inventoryItem': inventory_item,
        }
        if variant.barcode:
            variant_input['barcode'] = variant.barcode

        # compareAtPrice: Odoo 17/18 ships `compare_list_price` on the template
        # for strikethrough pricing. Emit it only when present + positive.
        if 'compare_list_price' in variant._fields:
            compare = variant.compare_list_price
            if compare and compare > variant.lst_price:
                variant_input['compareAtPrice'] = self._luumos_shopify_money(compare)

        # optionValues is REQUIRED on every variant by ProductSetInput and must
        # line up with the product's productOptions (Shopify matches by
        # optionName). For a template with variant-defining attributes, map each
        # axis; for a mono-variant template, mirror the default Title axis emitted
        # in _luumos_shopify_build_product_set_input. Never leave this null — an omitted
        # optionValues fails productSet ("Expected value to not be null").
        option_values = []
        if has_options:
            for ptav in variant.product_template_attribute_value_ids:
                attribute = ptav.attribute_id
                if attribute and ptav.name:
                    option_values.append({'optionName': attribute.name, 'name': ptav.name})
        variant_input['optionValues'] = option_values or [
            {'optionName': _LUUMOS_SHOPIFY_DEFAULT_OPTION_NAME, 'name': _LUUMOS_SHOPIFY_DEFAULT_OPTION_VALUE}
        ]

        # Per-variant OWN image: a variant carrying
        # its own image (image_variant_1920, distinct from the shared template
        # image) gets it staged + attached to THAT variant via
        # ProductVariantSetInput.file. The file is then also mirrored into the
        # product-level `files` by _luumos_shopify_merge_variant_files (productSet requires
        # variant.file to appear in product files), which owns the shared
        # image cap + de-dupe. Best-effort — a failed variant image never fails
        # the export.
        variant_file = self._luumos_shopify_export_variant_image_file(variant)
        if variant_file:
            variant_input['file'] = variant_file

        return variant_input

    def _luumos_shopify_export_variant_image_file(self, variant):
        """Stage a variant's OWN image → FileSetInput dict | False.

        Uses `image_variant_1920` (the variant-specific field, empty when the
        variant inherits the template image) so we never re-upload the shared
        template image. Guards with an explicit bytes-equality check against the
        template image as a belt-and-braces dedupe. Best-effort: any failure is
        logged + skipped, never raised.
        """
        raw = getattr(variant, 'image_variant_1920', False)
        if not raw:
            return False
        instance = self.luumos_shopify_instance_id
        data_bytes = self._luumos_shopify_decode_image(raw)
        if not data_bytes:
            self._luumos_shopify_log_image_skip(
                instance, 'could not decode variant %s image bytes' % variant.id)
            return False
        # Skip when identical to the template image (avoid a duplicate upload).
        template = variant.product_tmpl_id
        tmpl_bytes = self._luumos_shopify_decode_image(template.image_1920) if template.image_1920 else False
        if tmpl_bytes and tmpl_bytes == data_bytes:
            return False
        mime = self._luumos_shopify_image_mime(data_bytes)
        ext = mime.split('/')[-1]
        filename = 'variant-%s.%s' % (variant.id, ext)
        resource_url = self._luumos_shopify_stage_image_upload(instance, filename, mime, data_bytes)
        if resource_url:
            return {'originalSource': resource_url, 'contentType': 'IMAGE'}
        return False

    def _luumos_shopify_export_vendor(self, template):
        """Best vendor string without inventing a field: an explicit luumos_shopify_vendor
        column if a satellite module added one, else the first supplier's name."""
        if 'luumos_shopify_vendor' in template._fields and template.luumos_shopify_vendor:
            return template.luumos_shopify_vendor
        seller = template.seller_ids[:1]
        if seller and seller.partner_id:
            return seller.partner_id.name
        return False

    def _luumos_shopify_export_product_type(self, template):
        """productType from an explicit product_type field if present, else the
        Odoo product category name."""
        if 'product_type' in template._fields and template.product_type:
            return template.product_type
        return template.categ_id.name if template.categ_id else False

    def _luumos_shopify_export_image_files(self, template):
        """Build FileSetInput entries for the template's images via staged upload.

        FileSetInput.originalSource used to be the Odoo `/web/image/...` URL,
        which Shopify fetched server-side — that FAILS whenever the Odoo
        instance/image isn't publicly reachable (e.g. a test server). Instead we push
        each image's BYTES to Shopify (stagedUploadsCreate → multipart POST) and
        reference the Shopify-hosted `resourceUrl`, so no public Odoo URL is
        needed.

        Best-effort per image: any failure (userError, non-2xx upload,
        undecodable bytes) is logged and the image is SKIPPED — this never
        raises and never fails the product export (images are cosmetic). Returns
        the list of FileSetInput dicts (possibly empty).
        """
        instance = self.luumos_shopify_instance_id
        # Collect (odoo_model, record_id, base64_field) sources, template image
        # first, then the extra gallery images when that model is present.
        sources = []
        if template.image_1920:
            sources.append(('product.template', template.id, template.image_1920))
        for image in getattr(template, 'product_template_image_ids', template.browse()):
            if image.image_1920:
                sources.append(('product.image', image.id, image.image_1920))

        files = []
        for model, rec_id, raw in sources[:_LUUMOS_SHOPIFY_MAX_EXPORT_IMAGES]:
            data_bytes = self._luumos_shopify_decode_image(raw)
            if not data_bytes:
                self._luumos_shopify_log_image_skip(
                    instance, 'could not decode %s image %s bytes' % (model, rec_id))
                continue
            mime = self._luumos_shopify_image_mime(data_bytes)
            ext = mime.split('/')[-1]
            if model == 'product.template':
                filename = 'template-%s-1920.%s' % (rec_id, ext)
            else:
                filename = 'template-%s-image-%s.%s' % (template.id, rec_id, ext)
            resource_url = self._luumos_shopify_stage_image_upload(instance, filename, mime, data_bytes)
            if resource_url:
                files.append({'originalSource': resource_url, 'contentType': 'IMAGE'})
        return files

    def _luumos_shopify_stage_image_upload(self, instance, filename, mime, data_bytes):
        """Stage one image on Shopify and return its hosted resourceUrl | False.

        Two steps: (1) stagedUploadsCreate mints a signed upload target;
        (2) POST the raw bytes to that target. On success Shopify's
        `resourceUrl` is a stable handle usable as FileSetInput.originalSource.
        Fully best-effort — ANY failure logs + returns False, never raises, so a
        single bad image can never fail the product export.
        """
        try:
            with self.env.cr.savepoint():
                client = instance._luumos_shopify_get_client()
                result = client.execute(STAGED_UPLOADS_CREATE, {'input': [{
                    'filename': filename,
                    'mimeType': mime,
                    'resource': 'IMAGE',
                    'httpMethod': 'POST',
                }]})
                payload = (result.get('data') or {}).get('stagedUploadsCreate') or {}
                user_errors = payload.get('userErrors') or []
                if user_errors:
                    self._luumos_shopify_log_image_skip(
                        instance, 'stagedUploadsCreate userErrors for %s: %s' % (filename, user_errors))
                    return False
                targets = payload.get('stagedTargets') or []
                target = targets[0] if targets else {}
                upload_url = target.get('url')
                resource_url = target.get('resourceUrl')
                if not upload_url or not resource_url:
                    self._luumos_shopify_log_image_skip(
                        instance, 'stagedUploadsCreate returned no target for %s' % filename)
                    return False
                ok = _luumos_shopify_post_staged_upload(
                    upload_url, target.get('parameters') or [], data_bytes, filename, mime)
                if not ok:
                    self._luumos_shopify_log_image_skip(
                        instance, 'staged upload POST failed (non-2xx) for %s' % filename)
                    return False
                return resource_url
        except Exception as exc:  # noqa: BLE001 — image export is best-effort.
            self._luumos_shopify_log_image_skip(
                instance, 'staged image upload failed for %s: %s' % (filename, exc))
            return False

    @staticmethod
    def _luumos_shopify_decode_image(raw):
        """Raw bytes of an Odoo image field value. False on any failure.

        Odoo 20 reads a binary field as a ``BinaryValue`` holding the raw
        content; a base64 string or bytes value is still decoded."""
        if not raw:
            return False
        if isinstance(raw, BinaryValue):
            return raw.content or False
        try:
            return base64.b64decode(raw)
        except (ValueError, TypeError):
            return False

    @staticmethod
    def _luumos_shopify_image_mime(data_bytes):
        """Sniff the image MIME from magic bytes; default image/png."""
        if data_bytes[:8] == b'\x89PNG\r\n\x1a\n':
            return 'image/png'
        if data_bytes[:3] == b'\xff\xd8\xff':
            return 'image/jpeg'
        if data_bytes[:4] == b'RIFF' and data_bytes[8:12] == b'WEBP':
            return 'image/webp'
        return 'image/png'

    def _luumos_shopify_log_image_skip(self, instance, message):
        """Log a skipped image to _logger + best-effort luumos.shopify.log. Never raises."""
        _logger.warning('shopify_connector_by_luumos: image export skipped — %s', message)
        try:
            with self.env.cr.savepoint():
                self.env['luumos.shopify.log'].sudo()._luumos_shopify_log(
                    instance, 'Image export skipped',
                    level='warning', direction='outbound',
                    message=message, job_line=self,
                )
        except Exception:  # noqa: BLE001 — logging must never fail the export.
            _logger.debug('shopify_connector_by_luumos: could not write luumos.shopify.log image-skip entry.')

    # ------------------------------------------------------------------ #
    #  Outbound — response mapping (mirror of the import)                 #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_store_exported_variants(self, instance, template, product):
        """Mirror the productSet variant nodes back onto Odoo variants.

        Match precedence: SKU (→ default_code) → selectedOptions (attribute
        values) → the single Odoo variant for mono-variant templates. Stores the
        variant GID + inventoryItem GID + the inventory_level reverse-mapping,
        exactly like the import so stock export/inbound can resolve the variant.
        """
        Mapper = self.env['luumos.shopify.external.id'].sudo()
        odoo_variants = template.product_variant_ids
        for node in self._luumos_shopify_variant_nodes(product):
            variant_gid = node.get('id')
            if not variant_gid:
                continue
            odoo_variant = self._luumos_shopify_match_odoo_variant(node, odoo_variants)
            if not odoo_variant:
                _logger.info(
                    'shopify_connector_by_luumos: export could not map returned variant %s '
                    '(sku=%s) back to an Odoo variant on template %s.',
                    variant_gid, node.get('sku'), template.display_name,
                )
                continue
            vals = {'luumos_shopify_external_id': variant_gid}
            inv_gid = (node.get('inventoryItem') or {}).get('id')
            if inv_gid:
                vals['luumos_shopify_inventory_item_id'] = inv_gid
            odoo_variant.write(vals)
            Mapper._luumos_shopify_set(instance, odoo_variant, 'variant', variant_gid)
            if inv_gid:
                Mapper._luumos_shopify_set(instance, odoo_variant, 'inventory_level', inv_gid)

    def _luumos_shopify_match_odoo_variant(self, node, odoo_variants):
        """Resolve the Odoo product.product for one returned Shopify variant."""
        sku = node.get('sku') or (node.get('inventoryItem') or {}).get('sku')
        if sku:
            match = odoo_variants.filtered(lambda v: v.default_code == sku)
            if match:
                return match[:1]
        selected = node.get('selectedOptions') or []
        if selected:
            wanted = {(o.get('name'), o.get('value')) for o in selected}
            for variant in odoo_variants:
                have = {
                    (ptav.attribute_id.name, ptav.name)
                    for ptav in variant.product_template_attribute_value_ids
                }
                if wanted and wanted == have:
                    return variant
        if len(odoo_variants) == 1:
            return odoo_variants
        return odoo_variants.browse()

    def _luumos_shopify_store_exported_media(self, instance, template, product):
        """Store the featured product media GID + per-variant media GID.

        luumos.shopify.external.id is unique per (record, type), so a template/variant
        carries exactly one 'image' mapping — we record the first/featured media
        node, mirroring the single-image import. Additional gallery media are
        pushed but not individually mapped (the dedicated image queue is the
        follow-up)."""
        Mapper = self.env['luumos.shopify.external.id'].sudo()
        media_nodes = self._luumos_shopify_media_nodes(product)
        if media_nodes and media_nodes[0].get('id'):
            Mapper._luumos_shopify_set(instance, template, 'image', media_nodes[0]['id'])

        odoo_variants = template.product_variant_ids
        for node in self._luumos_shopify_variant_nodes(product):
            variant_media = self._luumos_shopify_media_nodes(node)
            if not variant_media or not variant_media[0].get('id'):
                continue
            odoo_variant = self._luumos_shopify_match_odoo_variant(node, odoo_variants)
            if odoo_variant:
                Mapper._luumos_shopify_set(instance, odoo_variant, 'image', variant_media[0]['id'])

    # ------------------------------------------------------------------ #
    #  Outbound — publication + error classification                     #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_publish_online_store(self, instance, product_gid):
        """Publish `product_gid` to the Online Store channel. Best-effort.

        Never raises: a publish failure must not fail (or retry) an otherwise
        successful export. Returns True on a clean publish, False otherwise.
        """
        try:
            with self.env.cr.savepoint():
                client = instance._luumos_shopify_get_client()
                pub_result = client.execute(PUBLICATIONS_QUERY)
                nodes = ((pub_result.get('data') or {}).get('publications') or {}).get('nodes') or []
                publication_gid = False
                for node in nodes:
                    title = node.get('name') or (node.get('catalog') or {}).get('title')
                    if title == _LUUMOS_SHOPIFY_ONLINE_STORE:
                        publication_gid = node.get('id')
                        break
                if not publication_gid:
                    _logger.info(
                        'shopify_connector_by_luumos: no "%s" publication on instance %s — '
                        'skipping publish for %s.', _LUUMOS_SHOPIFY_ONLINE_STORE, instance.name, product_gid,
                    )
                    return False
                result = client.execute(PRODUCT_PUBLISH, {
                    'id': product_gid,
                    'input': [{'publicationId': publication_gid}],
                })
                user_errors = ((result.get('data') or {}).get('publishablePublish') or {}).get('userErrors') or []
                if user_errors:
                    _logger.warning(
                        'shopify_connector_by_luumos: publish of %s to Online Store returned userErrors '
                        '(non-fatal): %s', product_gid, user_errors,
                    )
                    return False
                return True
        except Exception as exc:  # noqa: BLE001 — publication is best-effort.
            _logger.warning(
                'shopify_connector_by_luumos: best-effort publish of %s failed (non-fatal): %s',
                product_gid, exc,
            )
            return False

    def _luumos_shopify_fetch_online_store_url(self, instance, product_gid):
        """Storefront link of a just-published product. Best-effort.

        Never raises: a missing link must not fail an otherwise successful
        export, and the next product sync fills it in anyway.
        """
        try:
            with self.env.cr.savepoint():
                result = instance._luumos_shopify_get_client().execute(
                    PRODUCT_ONLINE_STORE_URL, {'id': product_gid})
            return ((result.get('data') or {}).get('product') or {}).get('onlineStoreUrl') or False
        except Exception as exc:  # noqa: BLE001 — the link is best-effort.
            _logger.warning(
                'shopify_connector_by_luumos: could not read the online store URL of %s (non-fatal): %s',
                product_gid, exc,
            )
            return False

    def _luumos_shopify_raise_on_user_errors(self, user_errors, operation):
        """Raise on productSet userErrors, classifying transient vs validation.

        Transient errors (throttle / temporary) raise ShopifyTransientError so
        the caller retries; everything else is a validation error and raises
        ShopifyAPIError. NOTE: the shared drain currently retries every
        non-NotImplementedError, so ShopifyAPIError still retries (bounded by
        MAX_ATTEMPTS) rather than dead-lettering immediately — flagging the
        error *type* here lets a one-line mixin change make validation errors
        genuinely non-retryable later (see REPORT).
        """
        if not user_errors:
            return
        message = '%s userErrors: %s' % (operation, user_errors)
        transient = any(
            (err.get('code') or '') in ('THROTTLED',)
            or 'try again' in (err.get('message') or '').lower()
            for err in user_errors
        )
        if transient:
            raise ShopifyTransientError(message)
        raise ShopifyAPIError(message)

    @staticmethod
    def _luumos_shopify_money(value):
        """Format an Odoo monetary value as a Shopify Money string."""
        return '%.2f' % (value or 0.0)

    # ------------------------------------------------------------------ #
    #  Template mapping                                                   #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_template_vals(self, instance, external_id, data):
        """Map a Shopify product dict → product.template write vals."""
        status = (data.get('status') or '').lower() or False
        return {
            'luumos_shopify_instance_id': instance.id,
            'luumos_shopify_external_id': external_id,
            'luumos_shopify_handle': data.get('handle'),
            'luumos_shopify_online_store_url': data.get('onlineStoreUrl') or False,
            'luumos_shopify_status': status if status in ('active', 'draft', 'archived') else False,
            'luumos_shopify_published_at': self._luumos_shopify_parse_dt(data.get('publishedAt')),
            'luumos_shopify_tags': self._luumos_shopify_import_tag_commands(data.get('tags')),
            'name': data.get('title') or 'Shopify Product',
        }

    def _luumos_shopify_import_tag_commands(self, tags):
        """Shopify product `tags` → a (6,0,ids) command mirroring them onto the
        m2m. Tags arrive as a list (GraphQL) or a comma string (some webhook
        shapes); both are normalised and resolved through
        `luumos.shopify.tag._luumos_shopify_get_or_create` so no duplicates are minted."""
        if isinstance(tags, str):
            names = [t.strip() for t in tags.split(',') if t.strip()]
        elif isinstance(tags, (list, tuple)):
            names = list(tags)
        else:
            names = []
        tag_records = self.env['luumos.shopify.tag'].sudo()._luumos_shopify_get_or_create(names)
        return [(6, 0, tag_records.ids)]

    def _luumos_shopify_match_template_by_variant(self, data):
        """Match a Shopify product to an Odoo template by SKU, then barcode.

        Exact match on default_code (SKU), then on barcode — no case/whitespace
        normalisation. We return the matched variant's product.template.
        """
        Product = self.env['product.product'].sudo()
        variants = self._luumos_shopify_variant_nodes(data)
        for variant in variants:
            sku = variant.get('sku')
            if sku:
                match = Product.search([('default_code', '=', sku)], limit=1)
                if match:
                    return match.product_tmpl_id
        for variant in variants:
            barcode = variant.get('barcode')
            if barcode:
                match = Product.search([('barcode', '=', barcode)], limit=1)
                if match:
                    return match.product_tmpl_id
        return self.env['product.template'].sudo().browse()

    # ------------------------------------------------------------------ #
    #  Variant mapping + inventoryItem GID                                #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_sync_variants(self, instance, template, data):
        """Link each Shopify variant to a product.product + store its
        inventoryItem GID. Match precedence per variant:
        external.id ('variant') → SKU (default_code) → barcode → the template's
        single variant (mono-variant products).
        """
        Mapper = self.env['luumos.shopify.external.id'].sudo()
        Product = self.env['product.product'].sudo()
        nodes = self._luumos_shopify_variant_nodes(data)
        template_variants = template.product_variant_ids

        for node in nodes:
            variant_gid = node.get('admin_graphql_api_id') or node.get('id')
            if not variant_gid:
                continue

            product = Mapper._luumos_shopify_resolve(instance, 'variant', variant_gid)
            # Was the variant already Shopify-LINKED (resolved by its GID)? If so
            # Shopify is authoritative for its SKU, so a sku that CHANGED upstream
            # is written onto default_code below. A variant matched fresh by
            # SKU/barcode keeps the conservative fill-only-when-empty rule, so the
            # value the match itself relied on is never rewritten.
            resolved_by_gid = bool(product)
            if not product:
                sku = node.get('sku')
                barcode = node.get('barcode')
                if sku:
                    product = Product.search([('default_code', '=', sku)], limit=1)
                if not product and barcode:
                    product = Product.search([('barcode', '=', barcode)], limit=1)
            if not product and len(nodes) == 1 and len(template_variants) == 1:
                # Mono-variant Shopify product ↔ single Odoo variant.
                #
                # `len(nodes) == 1` is load-bearing. Without it
                # EVERY unmatched variant of a multi-variant product would fall
                # through to the template's single variant: variant 1 bound to
                # it, variant 2 then found that same record and overwrote
                # variant 1's luumos_shopify_external_id. A 2-variant product ended up
                # as one Odoo variant carrying the LAST GID, the first variant
                # unmapped — and the line still reported success.
                product = template_variants
            if not product or not product.exists():
                # No safe Odoo variant to bind. Skip rather than mint a
                # product.product blindly (attribute-line construction for
                # brand-new multi-variant templates is a follow-up; see header).
                _logger.info(
                    'shopify_connector_by_luumos: no Odoo variant to bind for Shopify variant %s '
                    '(sku=%s barcode=%s) on template %s',
                    variant_gid, node.get('sku'), node.get('barcode'), template.display_name,
                )
                continue
            if product.luumos_shopify_external_id and product.luumos_shopify_external_id != variant_gid:
                # Never RE-POINT a variant that is already bound to a different
                # Shopify variant. The SKU/barcode fallbacks can
                # resolve to a record this very loop linked a moment ago — two
                # Shopify variants sharing one SKU is enough — and the write
                # below would silently REPLACE that mapping instead of adding
                # one, losing the first variant.
                _logger.info(
                    'shopify_connector_by_luumos: Odoo variant %s is already linked to %s — '
                    'refusing to re-point it at %s (sku=%s)',
                    product.display_name, product.luumos_shopify_external_id, variant_gid,
                    node.get('sku'),
                )
                continue

            vals = {'luumos_shopify_external_id': variant_gid}
            inv_gid = (node.get('inventoryItem') or {}).get('id')
            if inv_gid:
                vals['luumos_shopify_inventory_item_id'] = inv_gid
            # SKU sync (Shopify → Odoo): a LINKED variant's SKU is
            # owned by Shopify, so a changed sku lands on default_code. Guard `sku`
            # truthy so an empty Shopify sku never clobbers a real Odoo one, and
            # skip a no-op write when it already matches. A not-yet-linked variant
            # only fills default_code when it is empty (unchanged behaviour).
            sku = node.get('sku')
            if sku and sku != product.default_code and (
                    resolved_by_gid or not product.default_code):
                vals['default_code'] = sku
            barcode = node.get('barcode')
            if barcode and not product.barcode:
                vals['barcode'] = barcode
            # Write under luumos_shopify_skip_outbound: writing default_code here is an
            # INBOUND change, and the product.product export hook must not bounce
            # the same SKU straight back to Shopify (import→export ping-pong).
            product.with_context(luumos_shopify_skip_outbound=True).write(vals)

            Mapper._luumos_shopify_set(instance, product, 'variant', variant_gid)
            if inv_gid:
                # Also record the inventory-item mapping so stock sync can resolve
                # a variant from an inventory_levels/update webhook.
                Mapper._luumos_shopify_set(instance, product, 'inventory_level', inv_gid)

    # ------------------------------------------------------------------ #
    #  Images (inline attach)                                             #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_sync_images(self, template, data):
        """Attach the featured/first product image to the template and each
        variant's own image to product.product. Inline + best-effort: an image
        failure never fails the product import (images are cosmetic; a
        dedicated retrying image queue is the follow-up — see header note)."""
        featured = ((data.get('featuredMedia') or {}).get('image') or {}).get('url')
        if not featured:
            for media_node in self._luumos_shopify_media_nodes(data):
                url = (media_node.get('image') or {}).get('url')
                if url:
                    featured = url
                    break
        if featured and not template.image_1920:
            image_data = self._luumos_shopify_fetch_image(featured)
            if image_data:
                template.sudo().write({'image_1920': image_data})

        Mapper = self.env['luumos.shopify.external.id'].sudo()
        instance = self.luumos_shopify_instance_id
        for node in self._luumos_shopify_variant_nodes(data):
            variant_gid = node.get('admin_graphql_api_id') or node.get('id')
            if not variant_gid:
                continue
            product = Mapper._luumos_shopify_resolve(instance, 'variant', variant_gid)
            if not product or not product.exists():
                continue
            variant_media = self._luumos_shopify_media_nodes(node)
            url = (variant_media[0].get('image') or {}).get('url') if variant_media else None
            if url and not product.image_1920:
                image_data = self._luumos_shopify_fetch_image(url)
                if image_data:
                    product.sudo().write({'image_1920': image_data})

    def _luumos_shopify_fetch_image(self, url):
        """Download an image URL → a base64 string for image_1920. Returns False
        on any failure (never raises — images must not block product import)."""
        try:
            import httpx
        except ImportError:
            _logger.warning('shopify_connector_by_luumos: httpx missing — skipping image fetch %s', url)
            return False
        try:
            with httpx.Client(timeout=30.0) as client:
                response = client.get(url)
            if response.status_code != 200 or not response.content:
                _logger.info('shopify_connector_by_luumos: image fetch %s returned %s',
                             url, response.status_code)
                return False
            return base64.b64encode(response.content).decode()
        except Exception as exc:
            _logger.info('shopify_connector_by_luumos: image fetch failed %s: %s', url, exc)
            return False

    # ------------------------------------------------------------------ #
    #  products/delete                                                    #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_unlink_mapping(self, instance):
        """Handle products/delete: drop the external.id mappings for the
        product + its variants (and their inventory levels). We never archive
        or delete the Odoo product itself — it may be sold on other channels."""
        external_id = self.external_id
        if not external_id:
            body = self._luumos_shopify_payload_body()
            external_id = body.get('admin_graphql_api_id') or (
                str(body.get('id')) if body.get('id') else None
            )
        if not external_id:
            _logger.info('shopify_connector_by_luumos: products/delete with no external id — nothing to unlink.')
            return {'actual_cost': 0}

        ExternalId = self.env['luumos.shopify.external.id'].sudo()
        Mapper = ExternalId
        template = Mapper._luumos_shopify_resolve(instance, 'product', external_id)

        mappings = ExternalId.search([
            ('luumos_shopify_instance_id', '=', instance.id),
            ('external_type', '=', 'product'),
            ('external_id', '=', external_id),
        ])
        if template:
            # Also clear the variant + inventory-level mappings for this template.
            variant_ids = template.product_variant_ids.ids
            if variant_ids:
                mappings |= ExternalId.search([
                    ('luumos_shopify_instance_id', '=', instance.id),
                    ('external_type', 'in', ('variant', 'inventory_level')),
                    ('res_model', '=', 'product.product'),
                    ('res_id', 'in', variant_ids),
                ])
            # Detach the Shopify-side markers so the product no longer reports
            # as linked, without touching sellability.
            template.sudo().write({'luumos_shopify_external_id': False})
            template.product_variant_ids.sudo().write({
                'luumos_shopify_external_id': False,
                'luumos_shopify_inventory_item_id': False,
            })
        if mappings:
            mappings.unlink()
        return {'actual_cost': 0,
                'summary': 'Unlinked Shopify product mapping %s' % (external_id or '')}

    # ------------------------------------------------------------------ #
    #  Small helpers                                                      #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_variant_nodes(self, data):
        """Normalise variants to a list of dicts across GraphQL (variants.nodes)
        and REST-ish webhook (variants: [...]) shapes."""
        variants = data.get('variants')
        if isinstance(variants, dict):
            return variants.get('nodes') or []
        if isinstance(variants, list):
            return variants
        return []

    def _luumos_shopify_media_nodes(self, container, key='media'):
        """Normalise a media container to a list of dicts.

        Belt to `_luumos_shopify_force_full_fetch`'s braces. GraphQL answers
        ``{nodes: [...]}`` and the REST webhook body answers a bare list; this
        accepts either and answers ``[]`` for anything else, so an unexpected
        shape degrades to "no images" instead of raising. Images are cosmetic —
        they must never be the reason a product import dead-letters.
        """
        if not isinstance(container, dict):
            return []
        media = container.get(key)
        if isinstance(media, dict):
            return media.get('nodes') or []
        if isinstance(media, list):
            return media
        return []

    def _luumos_shopify_parse_dt(self, value):
        """Parse a Shopify ISO-8601 datetime → naive UTC for Odoo, or False.

        Delegates to the shared parser, which handles the `T` separator every
        Shopify timestamp carries.
        """
        return luumos_shopify_parse_datetime(value)
