# -*- coding: utf-8 -*-
from odoo import _, api, fields, models
from odoo.exceptions import ValidationError


class ShopifyPaymentGateway(models.Model):
    """Map a Shopify payment gateway name to an Odoo payment.method.line + workflow.

    Used by order import to route financial-status workflows by gateway.

    One gateway code can have several rows, told apart by **Order Tags**. Shopify
    reports `manual` for, say, a bank-transfer order, an event order and a
    marketing order alike — only the order's tag says which journal the money
    belongs to. A row with tags wins when
    the order carries one of them; the row without tags is the fallback for
    everything else. See `_luumos_shopify_match`.
    """
    _name = 'luumos.shopify.payment.gateway'
    _description = 'Shopify Payment Gateway Mapping'
    _order = 'luumos_shopify_instance_id, sequence, id'
    _rec_name = 'display_name'

    luumos_shopify_instance_id = fields.Many2one(
        'luumos.shopify.instance', string='Store', required=True, ondelete='cascade', index=True,
    )
    sequence = fields.Integer(default=10)
    active = fields.Boolean(default=True)

    luumos_shopify_gateway_code = fields.Char(
        required=True, index=True,
        help='Shopify payment gateway identifier (e.g. "shopify_payments", "stripe", "gift_card").',
    )
    name = fields.Char(string='Gateway Label')
    payment_method_line_id = fields.Many2one(
        'account.payment.method.line',
        help='Odoo payment method line that should receive payments from this Shopify gateway.',
    )
    journal_id = fields.Many2one(
        'account.journal',
        domain="[('type', 'in', ('bank', 'cash'))]",
    )
    luumos_shopify_order_tag_ids = fields.Many2many(
        'crm.tag', 'luumos_shopify_payment_gateway_crm_tag_rel', 'gateway_id', 'tag_id',
        string='Order Tags',
        help='Use this row only for orders carrying at least one of these Shopify '
             'tags (matched by name, case-insensitive). Leave empty for the '
             'default row of the gateway code, used when no tagged row matches.',
    )
    auto_validate_picking = fields.Boolean(
        string='Auto-validate Picking',
        help='If checked, fulfilment pickings are auto-validated when the order arrives via this gateway.',
    )
    auto_create_invoice = fields.Boolean(
        string='Auto-create Invoice', default=True,
        help='If checked, an invoice is auto-created for orders via this gateway. '
             'On by default: mapping a gateway normally means you want its paid '
             'orders invoiced. (Auto-validate Picking stays off by default because '
             'it ships inventory.)',
    )

    display_name = fields.Char(compute='_luumos_shopify_compute_display_name')

    def _luumos_shopify_compute_display_name(self):
        for rec in self:
            rec.display_name = rec.name or rec.luumos_shopify_gateway_code

    @api.constrains('luumos_shopify_instance_id', 'luumos_shopify_gateway_code', 'luumos_shopify_order_tag_ids', 'active')
    def _luumos_shopify_check_unique_route(self):
        """One default row per code, and no tag claimed by two rows of a code.

        Replaces the old unique(instance, code) constraint, which made a second
        row for the same code impossible. Two answers for one order is still a
        configuration error, so it is still refused — just on the route, not on
        the code.
        """
        for rec in self.filtered('active'):
            others = self.with_context(active_test=True).search([
                ('id', '!=', rec.id),
                ('luumos_shopify_instance_id', '=', rec.luumos_shopify_instance_id.id),
                ('luumos_shopify_gateway_code', '=', rec.luumos_shopify_gateway_code),
            ])
            if not rec.luumos_shopify_order_tag_ids:
                if others.filtered(lambda o: not o.luumos_shopify_order_tag_ids):
                    raise ValidationError(_(
                        'Gateway "%s" already has a row without order tags on this '
                        'Shopify store. Give one of them order tags.')
                        % rec.luumos_shopify_gateway_code)
                continue
            mine = {self._luumos_shopify_norm_tag(n) for n in rec.luumos_shopify_order_tag_ids.mapped('name')}
            for other in others:
                shared = mine & {self._luumos_shopify_norm_tag(n)
                                 for n in other.luumos_shopify_order_tag_ids.mapped('name')}
                if shared:
                    raise ValidationError(_(
                        'Gateway "%(code)s": tag(s) %(tags)s already route to '
                        'another row on this Shopify store.',
                        code=rec.luumos_shopify_gateway_code, tags=', '.join(sorted(shared))))

    @staticmethod
    def _luumos_shopify_norm_tag(name):
        return (name or '').strip().lower()

    @api.model
    def _luumos_shopify_match(self, instance, code, tags=None):
        """The active mapping for gateway ``code`` on an order with ``tags``.

        ``tags`` is the order's Shopify tags: a list of names or Shopify's
        comma-separated string. A row whose Order Tags meet the order's tags
        wins (lowest sequence first); otherwise the row without tags; otherwise
        nothing — a tagged row never catches an order that lacks its tag, since
        that would book the money on another channel's journal.
        """
        Gateway = self.sudo()
        if not instance or not code:
            return Gateway.browse()
        rows = Gateway.search([
            ('luumos_shopify_instance_id', '=', instance.id),
            ('luumos_shopify_gateway_code', '=', code),
            ('active', '=', True),
        ])
        if not rows:
            return rows
        if isinstance(tags, str):
            tags = tags.split(',')
        wanted = {self._luumos_shopify_norm_tag(t) for t in (tags or [])} - {''}
        if wanted:
            for row in rows:
                if wanted & {self._luumos_shopify_norm_tag(n)
                             for n in row.luumos_shopify_order_tag_ids.mapped('name')}:
                    return row
        return rows.filtered(lambda r: not r.luumos_shopify_order_tag_ids)[:1]
