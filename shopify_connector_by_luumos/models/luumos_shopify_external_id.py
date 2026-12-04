# -*- coding: utf-8 -*-
import logging

from odoo import _, api, fields, models
from odoo.exceptions import ValidationError

_logger = logging.getLogger(__name__)


class ShopifyExternalId(models.Model):
    _name = 'luumos.shopify.external.id'
    _description = 'Shopify External ID Mapping'
    _order = 'res_model, res_id'
    _rec_name = 'external_id'

    luumos_shopify_instance_id = fields.Many2one(
        'luumos.shopify.instance', string='Store', required=True, ondelete='cascade', index=True,
    )
    res_model = fields.Char(required=True, index=True)
    res_id = fields.Many2oneReference(model_field='res_model', required=True, index=True)
    external_id = fields.Char(
        required=True, index=True,
        help='Shopify GID (e.g. gid://shopify/Order/12345) or numeric REST id.',
    )
    external_type = fields.Selection([
        ('order', 'Order'),
        ('product', 'Product'),
        ('variant', 'Variant'),
        ('customer', 'Customer'),
        ('location', 'Location'),
        ('fulfillment', 'Fulfillment'),
        ('fulfillment_order', 'Fulfillment Order'),
        ('refund', 'Refund'),
        ('return', 'Return'),
        ('payout', 'Payout'),
        ('inventory_level', 'Inventory Level'),
        ('metafield', 'Metafield'),
        ('image', 'Image'),
    ], required=True, index=True)
    source = fields.Selection([
        ('linked', 'Linked to an Existing Record'),
        ('native', 'Native'),
    ], default='native', required=True)

    _luumos_shopify_external_id_uniq = models.Constraint(
        'unique(luumos_shopify_instance_id, external_type, external_id)',
        'External ID already mapped for this instance and type.',
    )
    _luumos_shopify_record_uniq = models.Constraint(
        'unique(luumos_shopify_instance_id, res_model, res_id, external_type)',
        'Odoo record already mapped to a Shopify object of this type for this instance.',
    )

    @api.model_create_multi
    def create(self, vals_list):
        # The queue lines' "Odoo Record" link caches the models this map holds
        # (luumos.shopify.queue.line.mixin._luumos_shopify_record_ref_selection_cached). A row
        # for a model the map has never held must refresh that cache.
        new_models = {vals.get('res_model') for vals in vals_list} - {None, False}
        unseen = set()
        for model in new_models:
            self.env.cr.execute(
                'SELECT 1 FROM luumos_shopify_external_id WHERE res_model = %s LIMIT 1', (model,))
            if not self.env.cr.fetchone():
                unseen.add(model)
        records = super().create(vals_list)
        if unseen:
            self.env.transaction.invalidate_ormcache()
        return records

    @api.constrains('res_model')
    def _luumos_shopify_check_res_model(self):
        for rec in self:
            if rec.res_model not in self.env:
                raise ValidationError(
                    _('Model %s does not exist.') % rec.res_model
                )

    @api.model
    def _luumos_shopify_lookup(self, instance, res_model, res_id, external_type):
        rec = self.search([
            ('luumos_shopify_instance_id', '=', instance.id),
            ('res_model', '=', res_model),
            ('res_id', '=', res_id),
            ('external_type', '=', external_type),
        ], limit=1)
        return rec.external_id if rec else False

    @api.model
    def _luumos_shopify_variant_gid(self, instance, product):
        """The Shopify ProductVariant GID for ``product``, or False.

        This mapper only holds variants the connector itself linked. A
        product whose GID was set some other way (e.g. imported data) keeps it
        on ``product.product.luumos_shopify_external_id`` and has NO mapper row, so a
        mapper-only lookup would call it unmapped — dead-lettering every order
        replacement for that product and silently dropping it from an order
        export. Check the mapper first, since
        it is instance-scoped and authoritative wherever it has a row, then
        fall back to the field.

        Caveat carried by the fallback: the field predates multi-instance and
        is not instance-scoped, so with two live instances it can only say
        that SOME instance knows the variant. The mapper row wins whenever one
        exists, which is what keeps that from mattering in practice.
        """
        if not product:
            return False
        return self._luumos_shopify_lookup(
            instance, 'product.product', product.id, 'variant',
        ) or product.luumos_shopify_external_id or False

    @api.model
    def _luumos_shopify_resolve(self, instance, external_type, external_id):
        rec = self.search([
            ('luumos_shopify_instance_id', '=', instance.id),
            ('external_type', '=', external_type),
            ('external_id', '=', external_id),
        ], limit=1)
        if not rec:
            return False
        record = self.env[rec.res_model].browse(rec.res_id)
        if not record.exists():
            # The mapped Odoo record was deleted (e.g. an order cancelled + then
            # deleted, then re-imported). Without this guard the caller
            # gets a dangling recordset that is truthy but raises "Record does not
            # exist" on first field access. Drop the stale mapping and report
            # UNMAPPED so the import re-creates + re-maps a fresh record.
            rec.unlink()
            return False
        return record

    @api.model
    def _luumos_shopify_clear_stale_link(self, instance, record, external_type, external_id):
        """Make room for ``external_id`` by dropping a link to a DELETED record.

        ``_luumos_shopify_resolve`` already self-heals a mapping whose Odoo record was
        deleted, but only callers that resolve first ever benefit.
        A reimport creates a fresh record and calls ``_luumos_shopify_set`` straight away
        — the fulfillment mirror on the order-import path does exactly that —
        so the dead row from the first import was still holding the GID and the
        insert died on the database constraint::

            duplicate key value violates unique constraint
            "luumos_shopify_external_id_luumos_shopify_external_id_uniq"
            Key (luumos_shopify_instance_id, external_type, external_id)=
            (1, fulfillment, gid://shopify/Fulfillment/<n>) already exists

        which aborted the whole reimport.

        A row whose record is still a LIVE claimant is a different matter: two
        live Odoo records cannot both be the same Shopify object, and quietly
        re-pointing the mapping would steal the link from whichever one is
        right. That raises, naming both sides, instead of failing later as a
        constraint. ``_luumos_shopify_link_owner_is_dead`` draws that line.
        """
        clash = self.search([
            ('luumos_shopify_instance_id', '=', instance.id),
            ('external_type', '=', external_type),
            ('external_id', '=', external_id),
        ], limit=1)
        if not clash:
            return False
        if clash.res_model == record._name and clash.res_id == record.id:
            return False
        owner = self.env[clash.res_model].browse(clash.res_id)
        if not self._luumos_shopify_link_owner_is_dead(owner, external_type):
            raise ValidationError(_(
                'Shopify %(type)s %(gid)s is already linked to %(model)s #%(owner)s '
                '— it cannot also be linked to %(new_model)s #%(new)s.'
            ) % {
                'type': external_type, 'gid': external_id,
                'model': clash.res_model, 'owner': clash.res_id,
                'new_model': record._name, 'new': record.id,
            })
        self._luumos_shopify_note_released_link(instance, clash, record)
        clash.unlink()
        return True

    # Owners that keep existing after the Shopify order they came from is gone.
    # Keyed by (model, external_type) — deliberately narrow, because releasing a
    # link is only safe where a reimport RE-CREATES the Odoo side from scratch.
    # The fulfillment links are exactly that; a 'return' link on a picking is
    # not, so it keeps the raise.
    _LUUMOS_SHOPIFY_LINK_ORPHANED = {
        # A delivery outlives the sale order: deleting the order does not take
        # its pickings with it, and a VALIDATED one cannot be deleted at all.
        ('stock.picking', 'fulfillment'): lambda picking: not picking.sale_id,
        ('stock.picking', 'fulfillment_order'): lambda picking: not picking.sale_id,
    }

    @api.model
    def _luumos_shopify_link_owner_is_dead(self, owner, external_type):
        """True when ``owner`` can no longer be the Shopify object's counterpart.

        Three shapes, all of them things a reimport legitimately walks into:

        * **Deleted** — the record is gone and the row is pure debris.
        * **Cancelled** — a cancelled order or delivery is history. It is not
          competing for the GID, and the record that is being imported now is.
        * **Orphaned** — the record outlived the Shopify order it was made for.
          E.g. a FULFILLED order cancelled in Odoo only and deleted leaves its
          delivery behind at ``done`` with an empty ``sale_id``, still holding
          the ``gid://shopify/Fulfillment/...`` GID. The picking is real, so
          the deleted-owner branch never fires.

        Anything else is a live claimant and keeps its link.
        """
        if not owner.exists():
            return True
        if 'state' in owner._fields and owner.state == 'cancel':
            return True
        orphaned = self._LUUMOS_SHOPIFY_LINK_ORPHANED.get((owner._name, external_type))
        return bool(orphaned and orphaned(owner))

    @api.model
    def _luumos_shopify_note_released_link(self, instance, clash, record):
        """Leave a trace that a GID changed hands. Never breaks the import."""
        try:
            with self.env.cr.savepoint():
                self.env['luumos.shopify.log'].sudo()._luumos_shopify_log(
                    instance,
                    'Shopify %s %s released from %s #%s' % (
                        clash.external_type, clash.external_id,
                        clash.res_model, clash.res_id,
                    ),
                    level='warning',
                    message=_(
                        'The %(model)s that held this Shopify %(type)s is gone, '
                        'cancelled or orphaned, so the link was released and given '
                        'to %(new_model)s #%(new)s.'
                    ) % {
                        'model': clash.res_model, 'type': clash.external_type,
                        'new_model': record._name, 'new': record.id,
                    },
                )
        except Exception:  # noqa: BLE001 — a note must never fail an import.
            _logger.exception(
                'shopify_connector_by_luumos: could not log the release of %s %s from %s #%s.',
                clash.external_type, clash.external_id, clash.res_model, clash.res_id,
            )
        _logger.info(
            'shopify_connector_by_luumos: Shopify %s %s released from %s #%s (dead owner) '
            'and relinked to %s #%s.',
            clash.external_type, clash.external_id, clash.res_model, clash.res_id,
            record._name, record.id,
        )

    @api.model
    def _luumos_shopify_set(self, instance, record, external_type, external_id, source=None):
        """Upsert the mapping for ``record`` ↔ ``external_id``.

        ``source`` is only applied on CREATE; an existing row keeps its
        origin, so the flag always says who first linked the pair.
        """
        if (external_type == 'customer' and record._name == 'res.partner'
                and record._luumos_shopify_is_protected_partner()):
            # Last line of defence: a customer GID mapped onto a company's own
            # partner, an internal user or an employee would rewrite it on
            # every later sync.
            record._luumos_shopify_log_protected_partner(
                instance, record, external_id, 'was not mapped to it')
            return self.browse()
        existing = self.search([
            ('luumos_shopify_instance_id', '=', instance.id),
            ('res_model', '=', record._name),
            ('res_id', '=', record.id),
            ('external_type', '=', external_type),
        ], limit=1)
        self._luumos_shopify_clear_stale_link(instance, record, external_type, external_id)
        if existing:
            if existing.external_id != external_id:
                existing.external_id = external_id
            return existing
        vals = {
            'luumos_shopify_instance_id': instance.id,
            'res_model': record._name,
            'res_id': record.id,
            'external_id': external_id,
            'external_type': external_type,
        }
        if source:
            vals['source'] = source
        return self.create(vals)
