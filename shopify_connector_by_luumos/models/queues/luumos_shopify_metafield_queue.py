# -*- coding: utf-8 -*-
"""Generic metafield push/pull queue.

Driven entirely by `luumos.shopify.metafield.mapping` rows (Odoo model/field ↔ Shopify
namespace/key/type, direction push/pull/both). This is a generic engine: a
lead-time, boolean-field, overselling or any other metafield sync is one active
mapping row.

    OUTBOUND (push) — Odoo → Shopify via `metafieldsSet`. The line points at
        one Odoo record (res_model/res_id). We resolve the record's Shopify
        owner GID, collect every push/both mapping for that model, read each
        Odoo field, serialise it to a metafield string, and set them in one
        atomic mutation (Shopify caps at 25 per call).

    INBOUND (pull) — Shopify → Odoo. The line points at the same Odoo record;
        for every pull/both mapping we read the metafield value off the owner
        (payload body if present, else a GraphQL read) and write it back onto
        the mapped Odoo field.
"""
import json
import logging
from datetime import datetime, timezone

from odoo import fields, models

from ...services.graphql_ops.metafield import METAFIELDS_SET, METAFIELD_READ

_logger = logging.getLogger(__name__)


# Odoo model (metafield mapping) → external.id external_type used to resolve
# the record's Shopify owner GID.
MODEL_TO_EXTERNAL_TYPE = {
    'product.template': 'product',
    'product.product': 'variant',
    'res.partner': 'customer',
    'sale.order': 'order',
}

# Shopify measurement metafield types store their value as a JSON object
# ``{"value": <number>, "unit": <ENUM>}`` — NOT a bare number. Inbound we must
# unwrap the inner ``value``; outbound we must wrap the Odoo scalar back into
# that object (Odoo scalars carry no unit, so we emit Shopify's default unit per
# family, which keeps ``metafieldsSet`` from rejecting the value).
MEASUREMENT_TYPES = {'weight', 'dimension', 'volume'}
MEASUREMENT_DEFAULT_UNIT = {
    'weight': 'KILOGRAMS',
    'dimension': 'CENTIMETERS',
    'volume': 'MILLILITERS',
}


class LuumosShopifyMetafieldQueue(models.Model):
    _name = 'luumos.shopify.metafield.queue'
    _inherit = 'luumos.shopify.queue.header.mixin'
    _description = 'Shopify Metafield Queue'

    line_ids = fields.One2many('luumos.shopify.metafield.queue.line', 'luumos_shopify_queue_id', string='Lines')


class LuumosShopifyMetafieldQueueLine(models.Model):
    _name = 'luumos.shopify.metafield.queue.line'
    _inherit = 'luumos.shopify.queue.line.mixin'
    _description = 'Shopify Metafield Queue Line'

    _luumos_shopify_entity_type = 'metafield'
    _luumos_shopify_header_model = 'luumos.shopify.metafield.queue'
    _luumos_shopify_sync_param = 'shopify_connector_by_luumos.sync_metafield'
    _luumos_shopify_purge_param = 'shopify_connector_by_luumos.shopify_metafield_queue_dlt'

    luumos_shopify_queue_id = fields.Many2one(
        'luumos.shopify.metafield.queue', required=True, ondelete='cascade', index=True,
    )

    # ------------------------------------------------------------------ #
    #  Shared resolution                                                 #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_payload_body(self):
        """Return the webhook/enqueue body dict from the stored payload, or {}."""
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

    def _luumos_shopify_target_record(self):
        """Return the Odoo record this line acts on (res_model/res_id), or empty."""
        self.ensure_one()
        if not self.res_model or not self.res_id:
            return self.env['luumos.shopify.metafield.mapping'].browse()  # empty sentinel
        if self.res_model not in self.env:
            return False
        record = self.env[self.res_model].sudo().browse(self.res_id)
        return record if record.exists() else False

    def _luumos_shopify_mappings_for(self, instance, model, directions):
        """Active metafield mappings for this instance+model in `directions`."""
        return self.env['luumos.shopify.metafield.mapping'].sudo().search([
            ('luumos_shopify_instance_id', '=', instance.id),
            ('odoo_model', '=', model),
            ('active', '=', True),
            ('direction', 'in', directions),
        ])

    def _luumos_shopify_owner_gid(self, instance, record, model):
        """Resolve the Shopify owner GID for `record` via external.id.

        Falls back to the record's own luumos_shopify_external_id marker for
        product.template / product.product when no external.id row exists yet.
        """
        external_type = MODEL_TO_EXTERNAL_TYPE.get(model)
        if not external_type:
            return False
        gid = self.env['luumos.shopify.external.id'].sudo()._luumos_shopify_lookup(
            instance, record._name, record.id, external_type,
        )
        if gid:
            return gid
        # Product models also carry the GID inline (the product import stamps it).
        if 'luumos_shopify_external_id' in record._fields and record.luumos_shopify_external_id:
            return record.luumos_shopify_external_id
        return False

    # ------------------------------------------------------------------ #
    #  Outbound — push Odoo fields → Shopify metafields                  #
    # ------------------------------------------------------------------ #

    def _process_outbound(self):
        """Push the record's mapped fields to Shopify metafields.

        Collects every push/both mapping for the record's model, serialises the
        current Odoo field value for each, and sets them in one `metafieldsSet`
        call. No push mappings, or no resolvable owner GID → no-op (not error).
        """
        self.ensure_one()
        instance = self.luumos_shopify_instance_id
        record = self._luumos_shopify_target_record()
        if not record:
            raise ValueError('Metafield line has no resolvable target record.')

        mappings = self._luumos_shopify_mappings_for(instance, record._name, ('push', 'both'))
        if not mappings:
            _logger.info(
                'shopify_connector_by_luumos: no active push metafield mappings for %s — nothing to push.',
                record._name,
            )
            return {'actual_cost': 0}

        owner_gid = self._luumos_shopify_owner_gid(instance, record, record._name)
        if not owner_gid:
            _logger.info(
                'shopify_connector_by_luumos: %s#%s has no Shopify owner GID yet — deferring metafield push.',
                record._name, record.id,
            )
            return {'actual_cost': 0}

        metafields = []
        for mapping in mappings:
            field_name = mapping.odoo_field_id.name
            if not field_name or field_name not in record._fields:
                continue
            value = self._luumos_shopify_serialise(record[field_name], mapping.metafield_type)
            if value is None:
                continue
            metafields.append({
                'ownerId': owner_gid,
                'namespace': mapping.metafield_namespace,
                'key': mapping.metafield_key,
                'type': mapping.metafield_type,
                'value': value,
            })
        if not metafields:
            return {'actual_cost': 0}

        client = instance._luumos_shopify_get_client()
        # metafieldsSet caps at 25 metafields per call.
        for chunk in [metafields[i:i + 25] for i in range(0, len(metafields), 25)]:
            result = client.execute(METAFIELDS_SET, {'metafields': chunk})
            data = (result.get('data') or {}).get('metafieldsSet') or {}
            user_errors = data.get('userErrors') or []
            if user_errors:
                raise ValueError(f'metafieldsSet userErrors: {user_errors}')
        return {'actual_cost': 10}

    # ------------------------------------------------------------------ #
    #  Inbound — pull Shopify metafields → Odoo fields                   #
    # ------------------------------------------------------------------ #

    def _process_inbound(self):
        """Pull mapped metafield values from Shopify → Odoo fields.

        For each pull/both mapping on the record's model, read the metafield
        value (from the enqueue payload body if it carried one, else a GraphQL
        read against the owner GID) and write it onto the Odoo field.
        """
        self.ensure_one()
        instance = self.luumos_shopify_instance_id
        record = self._luumos_shopify_target_record()
        if not record:
            raise ValueError('Metafield line has no resolvable target record.')

        mappings = self._luumos_shopify_mappings_for(instance, record._name, ('pull', 'both'))
        if not mappings:
            _logger.info(
                'shopify_connector_by_luumos: no active pull metafield mappings for %s — nothing to pull.',
                record._name,
            )
            return {'actual_cost': 0}

        owner_gid = self._luumos_shopify_owner_gid(instance, record, record._name)
        body = self._luumos_shopify_payload_body()
        cost = 0
        write_vals = {}
        client = None

        for mapping in mappings:
            field_name = mapping.odoo_field_id.name
            if not field_name or field_name not in record._fields:
                continue
            raw = self._luumos_shopify_read_metafield_value(body, mapping)
            if raw is None:
                # Not in the payload — read it live if we can resolve the owner.
                if not owner_gid:
                    continue
                if client is None:
                    client = instance._luumos_shopify_get_client()
                result = client.execute(METAFIELD_READ, {
                    'id': owner_gid,
                    'namespace': mapping.metafield_namespace,
                    'key': mapping.metafield_key,
                })
                cost += 1
                node = (result.get('data') or {}).get('node') or {}
                mf = node.get('metafield') or {}
                raw = mf.get('value')
            if raw is None:
                continue
            write_vals[field_name] = self._luumos_shopify_deserialise(
                raw, mapping.odoo_field_id.ttype, mapping.metafield_type,
            )

        if write_vals:
            record.sudo().write(write_vals)
        return {'actual_cost': cost}

    def _luumos_shopify_read_metafield_value(self, body, mapping):
        """Pull a value for `mapping` out of an enqueue payload body, or None.

        Supports two shapes:
          - {'metafields': [{'namespace':..,'key':..,'value':..}, ...]}
          - {'namespace':.., 'key':.., 'value':..}  (single metafield webhook)
        """
        if not body:
            return None
        ns, key = mapping.metafield_namespace, mapping.metafield_key
        candidates = body.get('metafields')
        if isinstance(candidates, list):
            for entry in candidates:
                if entry.get('namespace') == ns and entry.get('key') == key:
                    return entry.get('value')
        if body.get('namespace') == ns and body.get('key') == key:
            return body.get('value')
        return None

    # ------------------------------------------------------------------ #
    #  Value (de)serialisation                                           #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_serialise(self, value, metafield_type):
        """Odoo field value → metafield string (or None to skip).

        Shopify stores every metafield value as a string, but the STRING SHAPE
        depends on the metafield type — a bare ``str(value)`` is only correct
        for the text/number/url/color families. Booleans are the JSON literals
        'true'/'false'; measurement types (weight/volume/dimension) are a JSON
        object ``{"value":..,"unit":..}``; date_time is an ISO-8601 instant;
        json dumps the structure. Getting this wrong makes ``metafieldsSet``
        reject the value with a userError, so the outbound line dead-letters and
        the push never reflects on Shopify.
        """
        if metafield_type == 'boolean':
            return 'true' if value else 'false'
        # An empty/unset Odoo value → skip pushing rather than clearing the
        # metafield (clearing is metafieldsDelete, a separate concern).
        if value is None or value is False or value == '':
            return None
        if metafield_type in MEASUREMENT_TYPES:
            try:
                number = float(value)
            except (TypeError, ValueError):
                # Already a measurement JSON string? push it through unchanged.
                if isinstance(value, str) and value.strip().startswith('{'):
                    return value
                return None
            return json.dumps({'value': number, 'unit': MEASUREMENT_DEFAULT_UNIT[metafield_type]})
        if metafield_type == 'date_time':
            return self._luumos_shopify_to_shopify_datetime(value)
        if metafield_type == 'date':
            return str(value)[:10]
        if metafield_type == 'json':
            # A char/text field already holding JSON text is passed through; a
            # structured Odoo value (list/dict) is dumped.
            return value if isinstance(value, str) else json.dumps(value)
        return str(value)

    def _luumos_shopify_deserialise(self, raw, odoo_ttype, metafield_type):
        """Metafield string → Odoo field value for the field's Python type.

        Two-step: first reduce the Shopify value to a plain scalar (unwrapping
        measurement JSON, normalising a date_time instant), then coerce that
        scalar to the target Odoo field's Python type. This is what makes a
        weight/dimension/volume or date_time metafield actually land on a
        numeric / datetime Odoo field instead of silently becoming 0.0 or an
        unparseable string.
        """
        scalar = self._luumos_shopify_metafield_scalar(raw, metafield_type)
        if odoo_ttype == 'boolean':
            return str(scalar).strip().lower() in ('true', '1', 'yes')
        if odoo_ttype == 'integer':
            try:
                return int(float(scalar))
            except (TypeError, ValueError):
                return 0
        if odoo_ttype in ('float', 'monetary'):
            try:
                return float(scalar)
            except (TypeError, ValueError):
                return 0.0
        if odoo_ttype == 'datetime':
            return self._luumos_shopify_from_shopify_datetime(scalar)
        if odoo_ttype == 'date':
            return str(scalar)[:10] if scalar not in (None, '', False) else False
        if odoo_ttype in ('char', 'text', 'html', 'selection'):
            # Text-ish fields keep the human-readable Shopify string verbatim.
            return raw if raw is not None else False
        if metafield_type == 'json':
            try:
                return json.loads(raw)
            except (TypeError, ValueError):
                return raw
        return scalar

    def _luumos_shopify_metafield_scalar(self, raw, metafield_type):
        """Reduce a Shopify metafield value string to a plain Python scalar.

        Measurement types (weight/volume/dimension) store a JSON object whose
        meaningful payload is the inner ``value``; everything else is already a
        scalar string and is returned unchanged.
        """
        if raw is None:
            return None
        if metafield_type in MEASUREMENT_TYPES:
            try:
                obj = json.loads(raw) if isinstance(raw, str) else raw
            except (TypeError, ValueError):
                return raw
            if isinstance(obj, dict) and 'value' in obj:
                return obj['value']
            return raw
        return raw

    def _luumos_shopify_from_shopify_datetime(self, value):
        """Shopify ISO-8601 instant → Odoo naive-UTC 'YYYY-MM-DD HH:MM:SS'.

        Shopify returns date_time as e.g. '2026-07-31T10:00:00Z'; Odoo stores
        datetimes as naive UTC 'YYYY-MM-DD HH:MM:SS'. Writing the raw ISO string
        onto a Datetime field raises, so normalise it here.
        """
        if value in (None, '', False):
            return False
        text = str(value).strip()
        iso = text.replace('Z', '+00:00')
        if 'T' not in iso and len(iso) > 10:
            iso = iso.replace(' ', 'T', 1)
        try:
            parsed = datetime.fromisoformat(iso)
        except (TypeError, ValueError):
            return text
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
        return parsed.strftime('%Y-%m-%d %H:%M:%S')

    def _luumos_shopify_to_shopify_datetime(self, value):
        """Odoo datetime / string → Shopify ISO-8601 'YYYY-MM-DDTHH:MM:SSZ'."""
        if not value:
            return None
        if isinstance(value, datetime):
            parsed = value
        else:
            text = str(value).strip().replace('Z', '+00:00')
            if 'T' not in text and len(text) > 10:
                text = text.replace(' ', 'T', 1)
            try:
                parsed = datetime.fromisoformat(text)
            except (TypeError, ValueError):
                return str(value)
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
        return parsed.strftime('%Y-%m-%dT%H:%M:%SZ')
