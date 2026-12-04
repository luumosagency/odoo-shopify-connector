# -*- coding: utf-8 -*-
import hashlib
import json
import logging

from odoo import fields, models

from ...services.graphql_ops.stock import (
    INVENTORY_ACTIVATE,
    INVENTORY_ITEM_HYDRATE,
    INVENTORY_LEVEL_HYDRATE,
)

_logger = logging.getLogger(__name__)


class LuumosShopifyStockQueue(models.Model):
    _name = 'luumos.shopify.stock.queue'
    _inherit = 'luumos.shopify.queue.header.mixin'
    _description = 'Shopify Stock Queue'

    line_ids = fields.One2many('luumos.shopify.stock.queue.line', 'luumos_shopify_queue_id', string='Lines')


class LuumosShopifyStockQueueLine(models.Model):
    _name = 'luumos.shopify.stock.queue.line'
    _inherit = 'luumos.shopify.queue.line.mixin'
    _description = 'Shopify Stock Queue Line'

    _luumos_shopify_entity_type = 'stock'
    _luumos_shopify_header_model = 'luumos.shopify.stock.queue'
    _luumos_shopify_sync_param = 'shopify_connector_by_luumos.sync_stock'
    _luumos_shopify_purge_param = 'shopify_connector_by_luumos.shopify_inventory_queue_dlt'

    # Odoo is the authoritative stock master: stock only ever flows
    # Odoo -> Shopify. Inbound (Shopify -> Odoo) application is hard-disabled so
    # the storefront can never overwrite the master on-hand, no matter what a
    # location mapping's `import_inventory_levels` flag or a stray
    # `inventory_levels/*` webhook says. Flip to False only if Shopify ever
    # becomes the stock master.
    _LUUMOS_SHOPIFY_INBOUND_STOCK_DISABLED = True

    luumos_shopify_queue_id = fields.Many2one(
        'luumos.shopify.stock.queue', required=True, ondelete='cascade', index=True,
    )

    # ------------------------------------------------------------------ #
    #  Outbound handler (DO NOT change behaviour)                        #
    # ------------------------------------------------------------------ #

    def _process_outbound(self):
        """Push a stock-level change to Shopify via inventorySetQuantities."""
        self.ensure_one()
        instance = self.luumos_shopify_instance_id
        if not self.payload or not self.external_id:
            raise ValueError('Stock line missing payload or location external_id.')
        try:
            payload = json.loads(self.payload)
        except ValueError as exc:
            raise ValueError(f'Stock payload not parseable: {exc}')

        product = self.env['product.product'].sudo().browse(self.res_id)
        if not product or not product.exists():
            raise ValueError('Product no longer exists.')
        if not product.luumos_shopify_inventory_item_id:
            raise NotImplementedError(
                'Product %s has no luumos_shopify_inventory_item_id — inventory-item lookup not implemented yet.'
                % product.display_name
            )

        client = instance._luumos_shopify_get_client()
        # The `@idempotent` directive attaches to the mutation *field* and takes
        # a required `key` argument. As of Admin API 2026-01 it is optional; as
        # of 2026-04 it is mandatory and the store's effective API now rejects
        # the call without it ("The @idempotent directive is required for this
        # mutation but was not provided."). The key is passed as a String!
        # variable so a retry of the SAME queue line reuses the SAME key and
        # Shopify collapses the duplicate rather than double-applying it.
        mutation = """
            mutation invSet($input: InventorySetQuantitiesInput!, $idempotencyKey: String!) {
                inventorySetQuantities(input: $input) @idempotent(key: $idempotencyKey) {
                    inventoryAdjustmentGroup { createdAt reason }
                    userErrors { field message code }
                }
            }
        """
        inventory_item_id = product.luumos_shopify_inventory_item_id
        enqueued = int(payload.get('available_quantity') or 0)
        quantity = self._luumos_shopify_stock_target_quantity(instance, product, enqueued)
        variables = {
            'input': {
                'reason': 'correction',
                'name': 'available',
                # Unconditional "set available to N" — bypass the optimistic
                # compare-and-swap check. As of Admin API 2026-01 the top-level
                # `ignoreCompareQuantity` and per-item `compareQuantity` fields
                # are deprecated (removed in 2026-04); the connector is
                # authoritative for stock, so we opt out of the compare check by
                # passing `changeFromQuantity: null` on each quantity element.
                'quantities': [{
                    'inventoryItemId': inventory_item_id,
                    'locationId': self.external_id,
                    'quantity': quantity,
                    'changeFromQuantity': None,
                }],
            },
            'idempotencyKey': self._luumos_shopify_stock_idempotency_key(
                instance, inventory_item_id, self.external_id, quantity,
            ),
        }
        result = client.execute(mutation, variables)
        data = (result.get('data') or {}).get('inventorySetQuantities') or {}
        user_errors = data.get('userErrors') or []
        activated = False
        if user_errors:
            # There is nothing to SET until the item is stocked at the location
            #. Activate it — that creates the InventoryLevel and takes
            # the quantity in the same call — rather than failing a line whose
            # only problem is a level nobody has created yet.
            if not self._luumos_shopify_stock_not_stocked(user_errors):
                raise ValueError(f'inventorySetQuantities userErrors: {user_errors}')
            self._luumos_shopify_stock_activate(
                client, instance, inventory_item_id, quantity)
            activated = True
        summary = self._luumos_shopify_safe_summary(lambda: (
            '%s available = %d for %s at location %s%s' % (
                'Stocked and set' if activated else 'Set',
                quantity, product.default_code or inventory_item_id, self.external_id,
                '' if quantity == enqueued else ' (was %d when queued)' % enqueued)
        ))
        return {'actual_cost': 20 if activated else 10, 'summary': summary}

    # Shopify's userError code when the inventory item has no InventoryLevel at
    # the location — the item is simply not stocked there yet.
    _LUUMOS_SHOPIFY_STOCK_NOT_STOCKED = 'ITEM_NOT_STOCKED_AT_LOCATION'

    @classmethod
    def _luumos_shopify_stock_not_stocked(cls, user_errors):
        """True when the ONLY complaint is that the item isn't stocked there.

        Deliberately strict: a second, different userError alongside it means
        the call failed for a reason activating cannot fix, and that error must
        still surface instead of being papered over by a repair.
        """
        codes = {(err.get('code') or '').upper()
                 for err in user_errors if isinstance(err, dict)}
        return codes == {cls._LUUMOS_SHOPIFY_STOCK_NOT_STOCKED}

    def _luumos_shopify_stock_activate(self, client, instance, inventory_item_id, quantity):
        """Create the InventoryLevel for this item at this location.

        Only ever called for a location an active ``luumos.shopify.location.mapping``
        owns: the mapping is the statement that Odoo stock for that warehouse
        belongs at that Shopify location, and without one we would be inventing
        a stock level at a location nobody asked us to feed. A mapping deleted
        while the line waited therefore fails the line instead.
        """
        self.ensure_one()
        if not self._luumos_shopify_stock_location_mapping(instance):
            raise ValueError(
                'Inventory item %s is not stocked at location %s and no location '
                'mapping owns that location — not activating it.'
                % (inventory_item_id, self.external_id))
        result = client.execute(INVENTORY_ACTIVATE, {
            'inventoryItemId': inventory_item_id,
            'locationId': self.external_id,
            'available': quantity,
            # A DISTINCT key from the set call's: same work unit, different
            # mutation, so Shopify must not collapse the two.
            'idempotencyKey': self._luumos_shopify_stock_idempotency_key(
                instance, inventory_item_id, self.external_id,
                'activate:%d' % quantity,
            ),
        })
        data = (result.get('data') or {}).get('inventoryActivate') or {}
        user_errors = data.get('userErrors') or []
        if user_errors:
            raise ValueError(f'inventoryActivate userErrors: {user_errors}')
        level_id = (data.get('inventoryLevel') or {}).get('id')
        if not level_id:
            raise ValueError(
                'inventoryActivate returned no inventory level for %s at %s.'
                % (inventory_item_id, self.external_id))
        _logger.info(
            'luumos_shopify stock: activated inventory item %s at location %s with '
            'available=%d (level %s)',
            inventory_item_id, self.external_id, quantity, level_id)
        return level_id

    def _luumos_shopify_stock_location_mapping(self, instance):
        """The location mapping that owns this line's Shopify location, if any."""
        self.ensure_one()
        return self.env['luumos.shopify.location.mapping'].sudo().search([
            ('luumos_shopify_instance_id', '=', instance.id),
            ('luumos_shopify_location_id', '=', self.external_id),
        ], limit=1)

    def _luumos_shopify_stock_target_quantity(self, instance, product, enqueued):
        """The quantity to SET on Shopify — read NOW, not when this was queued.

        ``inventorySetQuantities`` is ABSOLUTE, and a line can sit in the queue
        while pickings move the same stock. Worse, ``_luumos_shopify_enqueue`` collapses a
        re-request onto the still-pending line for the same (variant, location)
        without touching its payload, so a second adjustment made before the
        drain would have been pushed as the FIRST one's figure. Newest-wins:
        re-read the mapping's location at process time and fall back to the
        enqueued figure only when no mapping owns this location any more
       .
        """
        self.ensure_one()
        mapping = self._luumos_shopify_stock_location_mapping(instance)
        current = mapping._luumos_shopify_export_quantity(product) if mapping else None
        return enqueued if current is None else current

    def _luumos_shopify_stock_idempotency_key(self, instance, inventory_item_id, location_id, quantity):
        """Return a STABLE idempotency key for this stock-set work unit.

        Shopify's `@idempotent(key:)` collapses duplicate mutations that carry
        the same key. We derive the key deterministically from the work unit —
        instance + inventory item + location + target quantity + this queue
        line's id — so a *retry of the same line* (network failure, requeue)
        reuses the same key and is deduplicated server-side, while a genuinely
        different stock change gets a fresh key. No random/time component is
        used, so the value is reproducible.
        """
        self.ensure_one()
        components = '|'.join(str(x or '') for x in [
            instance.id, inventory_item_id, location_id, quantity, self.id,
        ])
        return hashlib.sha256(components.encode('utf-8')).hexdigest()

    # ------------------------------------------------------------------ #
    #  Inbound handler                                                   #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_hydrate_query(self):
        """Return (query, variables) fetching one inventory item / level by GID.

        The mixin's `_luumos_shopify_hydrate()` calls this only when the webhook
        payload body is absent (cron / bulk lines). For an InventoryLevel GID
        we read that level directly; otherwise we treat `external_id` as an
        InventoryItem GID and read all its levels.
        """
        self.ensure_one()
        gid = self.external_id or ''
        if 'InventoryLevel/' in gid:
            return INVENTORY_LEVEL_HYDRATE, {'id': gid}
        return INVENTORY_ITEM_HYDRATE, {'id': gid}

    def _process_inbound(self):
        """Apply a Shopify inventory-level change to Odoo on-hand.

        Driven by `inventory_levels/update` (also connect/disconnect) webhooks.
        Those bodies are thin and REST-shaped:

            {"inventory_item_id": 46001234567890,
             "location_id": 62345678901,
             "available": 7, ...}

        Flow (idempotency + mapping first):
          1. Resolve the numeric `inventory_item_id` → InventoryItem GID →
             the Odoo product.product via external.id('inventory_level', gid)
             (the mapping the product import records).
          2. Resolve the numeric `location_id` → Location GID →
             luumos.shopify.location.mapping row (must have import_inventory_levels on).
          3. Read the `available` quantity; on a thin body missing it, fall
             back to a GraphQL re-fetch of the item's level at that location.
          4. Write Odoo on-hand for the mapping's stock.location.

        Inbound is a no-op (not an error) when the item/location isn't mapped —
        we don't own that stock. Returns actual_cost 0 for payload-driven
        lines, or the fetch cost when we had to hydrate.

        POLICY: Odoo is the authoritative stock master. Stock must only ever flow **Odoo -> Shopify**; a
        Shopify -> Odoo write would let the storefront overwrite the master
        on-hand. So inbound application is HARD-DISABLED here regardless of any
        `import_inventory_levels` flag or webhook subscription — see
        `_LUUMOS_SHOPIFY_INBOUND_STOCK_DISABLED`. We swallow the line as a logged no-op
        rather than raising, so a stray webhook doesn't wedge the queue.
        """
        self.ensure_one()
        if self._LUUMOS_SHOPIFY_INBOUND_STOCK_DISABLED:
            _logger.info(
                'shopify_connector_by_luumos: inbound stock (Shopify -> Odoo) is disabled '
                'by policy (Odoo is the stock master) — dropping inventory line %s '
                'without applying.', self.id,
            )
            return {'actual_cost': 0}
        instance = self.luumos_shopify_instance_id
        Mapper = self.env['luumos.shopify.external.id'].sudo()

        body = self._luumos_shopify_payload_body()

        # --- 1) Reverse-resolve the variant from the inventory-item GID ---
        item_gid = self._luumos_shopify_inventory_item_gid(body)
        if not item_gid:
            _logger.info(
                'shopify_connector_by_luumos: inventory webhook with no inventory_item id (line %s) — skipping.',
                self.id,
            )
            return {'actual_cost': 0}

        product = Mapper._luumos_shopify_resolve(instance, 'inventory_level', item_gid)
        if not product or not product.exists():
            _logger.info(
                'shopify_connector_by_luumos: no Odoo variant mapped for inventory item %s — '
                'stock change ignored (product not imported / not ours).', item_gid,
            )
            return {'actual_cost': 0}

        # --- 2) Resolve the Shopify location → location mapping ---
        location_gid = self._luumos_shopify_location_gid(body)
        mapping = self._luumos_shopify_find_location_mapping(instance, location_gid)
        if not mapping:
            _logger.info(
                'shopify_connector_by_luumos: inventory change for location %s not mapped '
                '(or import_inventory_levels off) — ignored.', location_gid,
            )
            return {'actual_cost': 0}

        # --- 3) Determine the `available` quantity ---
        available, cost = self._luumos_shopify_resolve_available(body, item_gid, location_gid)
        if available is None:
            _logger.info(
                'shopify_connector_by_luumos: could not determine available qty for item %s '
                'at location %s — skipping.', item_gid, location_gid,
            )
            return {'actual_cost': cost}

        # --- 4) Apply Odoo on-hand at the mapping's stock.location ---
        self._luumos_shopify_apply_on_hand(product, mapping, available)
        return {'actual_cost': cost}

    # ------------------------------------------------------------------ #
    #  Inbound helpers                                                   #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_payload_body(self):
        """Return the webhook body dict from the stored payload, or {}."""
        self.ensure_one()
        if not self.payload:
            return {}
        try:
            payload = json.loads(self.payload)
        except ValueError:
            return {}
        if not isinstance(payload, dict):
            return {}
        body = payload.get('body')
        return body if isinstance(body, dict) else {}

    def _luumos_shopify_inventory_item_gid(self, body):
        """Return the InventoryItem GID for this line.

        `inventory_levels/*` webhooks carry a numeric `inventory_item_id`; we
        normalise it to the GID the product import stored under
        external.id('inventory_level', ...). If the line's own external_id is
        already an InventoryItem GID (cron/bulk), use it. An InventoryLevel GID
        carries the item id in its `inventory_item_id` query-string component.
        """
        raw = body.get('inventory_item_id') if body else None
        if raw:
            return self._luumos_shopify_ensure_gid('InventoryItem', raw)
        gid = self.external_id or ''
        if 'InventoryItem/' in gid:
            return gid
        if 'InventoryLevel/' in gid and 'inventory_item_id=' in gid:
            item_id = gid.split('inventory_item_id=', 1)[1]
            return self._luumos_shopify_ensure_gid('InventoryItem', item_id)
        return False

    def _luumos_shopify_location_gid(self, body):
        """Return the Location GID from the webhook body (numeric) or line."""
        raw = body.get('location_id') if body else None
        if raw:
            return self._luumos_shopify_ensure_gid('Location', raw)
        gid = self.external_id or ''
        if 'Location/' in gid:
            return gid
        return False

    def _luumos_shopify_ensure_gid(self, kind, value):
        """Normalise a numeric or GID `value` to gid://shopify/<kind>/<n>."""
        text = str(value)
        if text.startswith('gid://'):
            return text
        return f'gid://shopify/{kind}/{text}'

    def _luumos_shopify_find_location_mapping(self, instance, location_gid):
        """Return the luumos.shopify.location.mapping for this Shopify location, or empty.

        Only active mappings with import_inventory_levels enabled and a usable
        warehouse are eligible (mirrors the outbound export_stock gate).
        """
        Mapping = self.env['luumos.shopify.location.mapping'].sudo()
        if not location_gid:
            return Mapping.browse()
        return Mapping.search([
            ('luumos_shopify_instance_id', '=', instance.id),
            ('luumos_shopify_location_id', '=', location_gid),
            ('import_inventory_levels', '=', True),
            ('active', '=', True),
        ], limit=1)

    def _luumos_shopify_resolve_available(self, body, item_gid, location_gid):
        """Return (available_int_or_None, cost).

        Prefer the `available` value carried in the thin webhook body (cost 0).
        If it's absent (e.g. a cron/bulk line, or connect/disconnect that omits
        it), hydrate the inventory item over GraphQL and pick the `available`
        quantity for the matching location.
        """
        if body and body.get('available') is not None:
            try:
                return int(body['available']), 0
            except (TypeError, ValueError):
                pass

        # Fall back to a live fetch of the item's levels.
        data = self._luumos_shopify_hydrate()
        cost = int(data.get('_cost') or 0) if isinstance(data, dict) else 0

        # INVENTORY_LEVEL_HYDRATE result → single level dict.
        quantities = None
        if isinstance(data, dict) and 'inventoryLevels' not in data and 'quantities' in data:
            quantities = data.get('quantities')
        else:
            edges = ((data or {}).get('inventoryLevels') or {}).get('edges') or []
            for edge in edges:
                node = edge.get('node') or {}
                if (node.get('location') or {}).get('id') == location_gid:
                    quantities = node.get('quantities')
                    break
        available = self._luumos_shopify_pick_quantity(quantities, 'available')
        if available is None:
            return None, cost
        return available, cost

    def _luumos_shopify_pick_quantity(self, quantities, name):
        """Pull one named quantity out of a Shopify `quantities` list."""
        for entry in quantities or []:
            if entry.get('name') == name:
                try:
                    return int(entry.get('quantity') or 0)
                except (TypeError, ValueError):
                    return None
        return None

    def _luumos_shopify_apply_on_hand(self, product, mapping, available):
        """Set Odoo on-hand for `product` at the mapping's stock.location.

        Uses the standard Odoo 18 inventory-adjustment path: an inventory-mode
        stock.quant carrying `inventory_quantity`, applied via
        action_apply_inventory(). The target location mirrors the outbound
        side (mapping.stock_location_id, else the warehouse lot_stock_id).

        Belt-and-suspenders: even reached directly, this refuses to write when
        inbound stock is disabled by policy (Odoo is the stock master). The
        primary guard is at the top of `_process_inbound`.
        """
        if self._LUUMOS_SHOPIFY_INBOUND_STOCK_DISABLED:
            _logger.info(
                'shopify_connector_by_luumos: refusing Shopify -> Odoo on-hand write for %s '
                '(inbound stock disabled by policy).', product.display_name,
            )
            return
        location = mapping.stock_location_id or (
            mapping.warehouse_id.lot_stock_id if mapping.warehouse_id else False
        )
        if not location:
            _logger.info(
                'shopify_connector_by_luumos: location mapping %s has no stock location — '
                'cannot apply on-hand.', mapping.display_name,
            )
            return
        # Only storable products carry tracked on-hand quantities. Odoo 18
        # marks these with is_storable (type='consu'); older lines used
        # type=='product'. Accept either so the guard is version-tolerant.
        is_storable = product.is_storable if 'is_storable' in product._fields else (
            product.type == 'product'
        )
        if not is_storable:
            _logger.info(
                'shopify_connector_by_luumos: product %s is not storable — skipping on-hand write.',
                product.display_name,
            )
            return

        Quant = self.env['stock.quant'].sudo().with_context(inventory_mode=True)
        quant = Quant.search([
            ('product_id', '=', product.id),
            ('location_id', '=', location.id),
        ], limit=1)
        if quant:
            quant.inventory_quantity = available
        else:
            quant = Quant.create({
                'product_id': product.id,
                'location_id': location.id,
                'inventory_quantity': available,
            })
        quant.action_apply_inventory()
