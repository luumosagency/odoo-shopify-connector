# -*- coding: utf-8 -*-
"""Replace Items wizard — ship a free replacement for a Shopify order.

On confirm it:

1. adds one zero-price ``sale.order.line`` per product (flag ``is_replacement``),
   which procures a new outgoing delivery at customer value 0;
2. stamps the delivery with the order's Shopify instance (belt and braces for
   the fulfillment export), tags it ``replacement`` + the reason when the Studio
   delivery-tags field exists, and tags the sale order with the ``replacement``
   CRM tag;
3. enqueues ONE line on ``shpfy.order.replacement.queue`` whose
   ``_process_outbound`` runs orderEditBegin → addVariant → 100 % discount →
   commit and writes the new LineItem GID back onto ``shpfy_line_id``.

Only Shopify orders (``shpfy_instance_id`` set) can open the wizard; the
button on the sale order is hidden otherwise.
"""
import logging

from markupsafe import Markup

from odoo import api, fields, models, _
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)

REPLACEMENT_TAG = 'replacement'
DEFAULT_REASON_CODE = 'humanerror'
# Optional Studio delivery-tags field on stock.picking / its tag model.
# Resolved at runtime behind presence checks; never referenced from a view.
STUDIO_PICKING_TAG_FIELD = 'x_studio_delivery_tags_1'
STUDIO_TAG_MODEL = 'x_delivery_tags'


class ShpfyOrderReplacementWizard(models.TransientModel):
    _name = 'shpfy.order.replacement.wizard'
    _description = 'Shopify Replace Items Wizard'

    sale_order_id = fields.Many2one('sale.order', required=True, readonly=True)
    shpfy_instance_id = fields.Many2one(
        related='sale_order_id.shpfy_instance_id', readonly=True)
    reason_id = fields.Many2one(
        'shpfy.order.reason', string='Reason', required=True,
        domain=[('applies_to', 'in', ('replacement', 'both'))],
        help='Why the replacement is shipped. Written on the delivery together '
             'with the "replacement" tag.')
    line_ids = fields.One2many(
        'shpfy.order.replacement.wizard.line', 'wizard_id', string='Products')

    @api.model
    def default_get(self, fields_list):
        res = super().default_get(fields_list)
        order_id = self.env.context.get('active_id')
        if order_id and self.env.context.get('active_model', 'sale.order') == 'sale.order':
            res['sale_order_id'] = order_id
            # Pre-fill one row per product already on the order (qty 0, the
            # operator opts in per row) — the replacement is usually one of the
            # ordered SKUs. A different product can still be added as a new row.
            order = self.env['sale.order'].browse(order_id)
            seen = set()
            lines = []
            for sol in order.order_line:
                product = sol.product_id
                if (sol.display_type or not product or product.type != 'consu'
                        or sol.is_replacement or product.id in seen):
                    continue
                seen.add(product.id)
                lines.append((0, 0, {'product_id': product.id, 'quantity': 0.0}))
            res['line_ids'] = lines
        reason = self.env['shpfy.order.reason'].search(
            [('code', '=', DEFAULT_REASON_CODE)], limit=1)
        if reason:
            res['reason_id'] = reason.id
        return res

    # ------------------------------------------------------------------ #
    #  Confirmation                                                      #
    # ------------------------------------------------------------------ #
    def action_confirm_replacement(self):
        self.ensure_one()
        order = self.sale_order_id
        if order.state not in ('sale', 'done'):
            raise UserError(_('Replacements can only be created on confirmed orders.'))
        if not order.shpfy_instance_id:
            raise UserError(_('This is not a Shopify order.'))
        lines = self.line_ids.filtered(lambda l: l.product_id and l.quantity > 0)
        if not lines:
            raise UserError(_('Please add at least one product with a quantity.'))

        # 1. One zero-price order line per product. Creating the line on a
        #    confirmed order launches the stock rules, which procure a new
        #    outgoing delivery (or extend an open one) at customer value 0.
        new_sols = self.env['sale.order.line']
        for wline in lines:
            vals = {
                'order_id': order.id,
                'product_id': wline.product_id.id,
                'product_uom_qty': wline.quantity,
                'price_unit': 0.0,
                'discount': 0.0,
                'name': _('[Replacement] %s') % wline.product_id.display_name,
                'is_replacement': True,
            }
            taxes = self._replacement_taxes(order, wline.product_id)
            if taxes:
                vals['tax_id'] = [fields.Command.set(taxes.ids)]
            new_sols |= self.env['sale.order.line'].create(vals)

        pickings = new_sols.move_ids.picking_id.filtered(
            lambda p: p.picking_type_code == 'outgoing'
            and p.state not in ('done', 'cancel'))
        if not pickings:
            raise UserError(_(
                'No delivery was created for the replacement line(s). Check the '
                "products' routes / warehouse configuration."))

        # 2. Stamp + tag the delivery, tag the order.
        self._tag_pickings(order, pickings)
        order.write({'tag_ids': [(4, self._get_order_replacement_tag().id)]})

        # 3. Book the free lines on their own 0.00 invoice so the order does not sit at "to invoice".
        invoice = self._invoice_replacement_lines(order, new_sols)

        # 4. Enqueue the Shopify order edit (free line item on the customer's order).
        header = self._enqueue_order_edit(order, new_sols)

        body = _(
            'Replacement delivery created: %(pickings)s (products: %(products)s, '
            'reason: %(reason)s).'
        ) % {
            'pickings': ', '.join(pickings.mapped('name')),
            'products': ', '.join(new_sols.mapped('product_id.display_name')),
            'reason': self.reason_id.name,
        }
        if invoice:
            body += ' ' + _('0.00 invoice posted: %s.') % invoice.name
        else:
            body += ' ' + _('No 0.00 invoice was posted for the replacement; '
                            'use Create Invoice on the order.')
        if header:
            body += ' ' + _('Shopify order-edit sync queued: %s.') % header.name
        else:
            body += ' ' + _('Shopify order edit NOT queued: the order has no Shopify '
                            'order GID, or an identical edit is already queued.')
        order.message_post(body=Markup('<p>%s</p>') % body)
        return {'type': 'ir.actions.act_window_close'}

    # ------------------------------------------------------------------ #
    #  Helpers                                                           #
    # ------------------------------------------------------------------ #
    def _invoice_replacement_lines(self, order, new_sols):
        """Post a 0.00 customer invoice holding only the replacement lines.

        Each replacement gets its own posted 0.00 invoice (paid, since nothing
        is owed). The payment workflow only invoices paid / partially paid
        orders and bills the whole order, so without this a replacement on e.g.
        a partially refunded order would stay "to invoice". Other open lines are left alone.
        A failure never blocks the replacement: it is logged and the chatter
        says to invoice by hand. Returns the posted move, or an empty one.
        """
        Move = self.env['account.move']
        lines = new_sols.filtered(lambda l: l.qty_to_invoice > 0)
        if not lines:
            return Move.browse()
        try:
            with self.env.cr.savepoint():
                vals = order._prepare_invoice()
                vals['invoice_line_ids'] = [
                    fields.Command.create(line._prepare_invoice_line(sequence=seq))
                    for seq, line in enumerate(lines, start=1)
                ]
                move = Move.sudo().with_company(order.company_id).create(vals)
                move.action_post()
        except Exception:
            _logger.exception('Replacement 0.00 invoice failed for %s', order.name)
            return Move.browse()
        return move

    def _replacement_taxes(self, order, product):
        """Taxes for a replacement line, copied from the order's own lines.

        Imported orders carry the destination-country tax per line, so letting
        Odoo default to the product's own taxes would put e.g. CH 8.1 % on a
        DE 19 % order. Prefer the original line of the same product, then the
        first product line with taxes; empty (default compute) when none.
        """
        template = order.order_line.filtered(
            lambda l: not l.display_type and not l.is_replacement
            and l.product_id == product and l.tax_id)[:1]
        if not template:
            template = order.order_line.filtered(
                lambda l: not l.display_type and not l.is_replacement
                and l.product_id.type == 'consu' and l.tax_id)[:1]
        return template.tax_id

    def _get_order_replacement_tag(self):
        """Search-or-create the 'replacement' CRM tag for sale orders."""
        tag_obj = self.env['crm.tag'].sudo()
        tag = tag_obj.search([('name', '=ilike', REPLACEMENT_TAG)], limit=1)
        return tag or tag_obj.create({'name': REPLACEMENT_TAG})

    def _studio_delivery_tags(self, names):
        """Studio ``x_delivery_tags`` records for ``names`` (search-or-create),
        or an empty list when the Studio model is not on this database."""
        if STUDIO_TAG_MODEL not in self.env:
            return []
        Tag = self.env[STUDIO_TAG_MODEL].sudo()
        ids = []
        for name in names:
            tag = Tag.search([('x_name', '=', name)], limit=1) or Tag.create({'x_name': name})
            ids.append(tag.id)
        return ids

    def _tag_pickings(self, order, pickings):
        vals = {'shpfy_instance_id': order.shpfy_instance_id.id}
        if STUDIO_PICKING_TAG_FIELD in pickings._fields:
            tag_ids = self._studio_delivery_tags([REPLACEMENT_TAG, self.reason_id.code])
            if tag_ids:
                vals[STUDIO_PICKING_TAG_FIELD] = [(4, tid) for tid in tag_ids]
        pickings.write(vals)

    def _variant_gid(self, instance, product):
        return self.env['shpfy.external.id'].sudo()._shpfy_variant_gid(
            instance, product)

    def _enqueue_order_edit(self, order, new_sols):
        """Enqueue the replacement order-edit; returns the queue header or False.

        A missing variant mapping is left as ``variant_gid=False`` — the
        connector's outbound handler re-resolves it at run time and, if it is
        still unknown then, dead-letters the line with a clear error, so the
        gap is visible on the queue rather than dropped.
        """
        instance = order.shpfy_instance_id
        order_gid = order.shpfy_external_id
        if not order_gid:
            _logger.warning(
                'shopify_connector_by_luumos: sale order %s has a Shopify instance but no '
                'order GID; skipping the replacement order edit.', order.name)
            return False
        payload = {
            'note': _('Replacement (%s)') % (self.reason_id.code or ''),
            'lines': [{
                'sale_line_id': sol.id,
                'variant_gid': self._variant_gid(instance, sol.product_id),
                'quantity': int(sol.product_uom_qty),
            } for sol in new_sols],
        }
        header = self.env['shpfy.order.replacement.queue'].create({
            'shpfy_instance_id': instance.id,
            'trigger_source': 'manual',
        })
        # A source_event_id keyed on the new line ids keeps two separate
        # replacements on the same order from collapsing onto one deduped line,
        # while a genuine retry of the same set still dedups idempotently.
        self.env['shpfy.order.replacement.queue.line']._shpfy_enqueue(
            instance,
            direction='outbound',
            res_model='sale.order',
            res_id=order.id,
            external_id=order_gid,
            payload=payload,
            trigger_source='manual',
            queue=header,
            source_event_id='shpfy_order_replacement:%s:%s'
            % (order.id, '-'.join(str(i) for i in new_sols.ids)),
        )
        if not header.line_ids:
            header.unlink()  # deduped onto an existing entry — drop the empty header
            return False
        return header


class ShpfyOrderReplacementWizardLine(models.TransientModel):
    _name = 'shpfy.order.replacement.wizard.line'
    _description = 'Shopify Replace Items Wizard Line'

    wizard_id = fields.Many2one(
        'shpfy.order.replacement.wizard', required=True, ondelete='cascade')
    product_id = fields.Many2one(
        'product.product', string='Product', required=True,
        domain=[('type', '=', 'consu'), ('sale_ok', '=', True)],
        help='Any sellable storable product — the replacement may be a different '
             'size or variant than the original item.')
    quantity = fields.Float(
        string='Quantity', digits='Product Unit of Measure', default=1.0,
        help='Pre-filled order products start at 0 — set a quantity on the row(s) '
             'to replace. Rows you add manually default to 1.')
