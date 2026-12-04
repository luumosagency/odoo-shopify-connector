# -*- coding: utf-8 -*-
from odoo import _, api, fields, models
from odoo.exceptions import ValidationError


METAFIELD_TYPES = [
    ('single_line_text_field', 'Single-line text'),
    ('multi_line_text_field', 'Multi-line text'),
    ('number_integer', 'Integer'),
    ('number_decimal', 'Decimal'),
    ('boolean', 'Boolean'),
    ('date', 'Date'),
    ('date_time', 'Datetime'),
    ('json', 'JSON'),
    ('url', 'URL'),
    ('color', 'Color'),
    ('weight', 'Weight'),
    ('volume', 'Volume'),
    ('dimension', 'Dimension'),
]

OWNER_RESOURCES = [
    ('product.template', 'Product Template'),
    ('product.product', 'Product Variant'),
    ('res.partner', 'Customer'),
    ('sale.order', 'Order'),
]

# Map Shopify GraphQL ownerType enum → Odoo model name.
SHOPIFY_OWNER_TYPE_TO_MODEL = {
    'PRODUCT': 'product.template',
    'PRODUCTVARIANT': 'product.product',
    'CUSTOMER': 'res.partner',
    'ORDER': 'sale.order',
}


class ShopifyMetafieldMapping(models.Model):
    """Generic Odoo field ↔ Shopify metafield mapping.

    Each row is one mapping (e.g. a lead time, an overselling flag or any
    boolean field);
    push direction means Odoo→Shopify, pull means Shopify→Odoo.
    """
    _name = 'luumos.shopify.metafield.mapping'
    _description = 'Shopify Metafield Mapping'
    _order = 'luumos_shopify_instance_id, sequence, id'
    _rec_name = 'display_name'

    luumos_shopify_instance_id = fields.Many2one(
        'luumos.shopify.instance', string='Store', required=True, ondelete='cascade', index=True,
    )
    sequence = fields.Integer(default=10)
    active = fields.Boolean(
        default=False,
        help='Mappings are inactive by default — they only sync once you set '
             'the Odoo Field and tick this checkbox.',
    )

    name = fields.Char(required=True, help='Human label for this mapping (e.g. "Product lead time").')

    odoo_model = fields.Selection(OWNER_RESOURCES, required=True, string='Odoo Model')
    odoo_field_id = fields.Many2one(
        'ir.model.fields', string='Odoo Field',
        ondelete='cascade',
        domain="[('model', '=', odoo_model), ('store', '=', True)]",
        help='Required to activate. Imported metafield definitions land here without '
             'an Odoo field assigned — pick one before activating the mapping.',
    )

    metafield_namespace = fields.Char(required=True, default='custom')
    metafield_key = fields.Char(required=True)
    metafield_type = fields.Selection(METAFIELD_TYPES, required=True, default='single_line_text_field')

    direction = fields.Selection([
        ('push', 'Odoo → Shopify (push)'),
        ('pull', 'Shopify → Odoo (pull)'),
        ('both', 'Both directions'),
    ], default='push', required=True)

    push_on_create = fields.Boolean(default=True)
    push_on_write = fields.Boolean(default=True)

    display_name = fields.Char(compute='_luumos_shopify_compute_display_name')

    _sql_constraints = [
        ('luumos_shopify_metafield_uniq',
         'unique(luumos_shopify_instance_id, odoo_model, metafield_namespace, metafield_key)',
         'A metafield mapping with these keys already exists for this instance.'),
    ]

    @api.depends('name', 'odoo_model', 'metafield_namespace', 'metafield_key')
    def _luumos_shopify_compute_display_name(self):
        for rec in self:
            rec.display_name = (
                f'{rec.name or "(unnamed)"} — '
                f'{rec.odoo_model}.{rec.odoo_field_id.name or "?"} '
                f'⇄ {rec.metafield_namespace}.{rec.metafield_key}'
            )

    @api.constrains('metafield_namespace', 'metafield_key')
    def _luumos_shopify_check_metafield_keys(self):
        for rec in self:
            for value, label in [(rec.metafield_namespace, 'namespace'), (rec.metafield_key, 'key')]:
                if not value or not value.replace('_', '').replace('-', '').isalnum():
                    raise ValidationError(
                        _('Metafield %s must be alphanumeric (underscores and dashes allowed): %r')
                        % (label, value)
                    )

    @api.constrains('active', 'odoo_field_id')
    def _luumos_shopify_check_active_requires_field(self):
        for rec in self:
            if rec.active and not rec.odoo_field_id:
                raise ValidationError(_(
                    'Metafield mapping %s cannot be activated without an Odoo Field assigned.'
                ) % (rec.name or rec.metafield_key))
