# -*- coding: utf-8 -*-
"""Add a Store: one dialog from "I have a Shopify store" to its approval page.

The merchant pastes the store address in whatever form they have it (the
handle, a URL, the admin URL), Odoo creates the store and sends them to
Shopify to approve the app. Shopify brings them back to the store's setup
checklist.
"""
from odoo import _, api, fields, models
from odoo.exceptions import UserError

from ..models.luumos_shopify_instance import (
    LUUMOS_SHOPIFY_SHOP_DOMAIN_RE, luumos_shopify_normalize_shop_domain,
)


class LuumosShopifyStoreAddWizard(models.TransientModel):
    _name = 'luumos.shopify.store.add.wizard'
    _description = 'Add a Shopify Store'

    shop_address = fields.Char(
        string='Store Address', required=True,
        help='The address that ends in .myshopify.com. The store\'s name, a '
             'link to it or its admin link work too.')
    shop_domain = fields.Char(
        compute='_compute_shop_domain', string='Shopify Address')
    name = fields.Char(
        string='Name in Odoo',
        help='How the store is called in Odoo lists and on orders. Empty: '
             'taken from the address.')
    company_id = fields.Many2one(
        'res.company', required=True, default=lambda self: self.env.company)
    app_ready = fields.Boolean(compute='_compute_app_ready')

    @api.depends('shop_address')
    def _compute_shop_domain(self):
        for wizard in self:
            wizard.shop_domain = luumos_shopify_normalize_shop_domain(wizard.shop_address)

    @api.depends_context('uid')
    def _compute_app_ready(self):
        Param = self.env['ir.config_parameter'].sudo()
        ready = bool(Param.get_param('shopify_connector_by_luumos.oauth_client_id')
                     and Param.get_param('shopify_connector_by_luumos.oauth_client_secret'))
        for wizard in self:
            wizard.app_ready = ready

    def _create_store(self):
        self.ensure_one()
        domain = self.shop_domain
        if not domain or not LUUMOS_SHOPIFY_SHOP_DOMAIN_RE.match(domain):
            raise UserError(_(
                '"%s" is not a Shopify store address. Use the address that ends '
                'in .myshopify.com, for example my-shop.myshopify.com. Shopify '
                'shows it under Settings > Domains.') % (self.shop_address or ''))
        Store = self.env['luumos.shopify.instance']
        existing = Store.with_context(active_test=False).search([
            ('company_id', '=', self.company_id.id),
            ('luumos_shopify_shop_domain', '=', domain),
        ], limit=1)
        if existing:
            raise UserError(_(
                '%(domain)s is already added as "%(name)s". Open it from the '
                'Dashboard.') % {'domain': domain, 'name': existing.name})
        handle = domain.split('.', 1)[0]
        return Store.create({
            'name': (self.name or '').strip() or handle.replace('-', ' ').title(),
            'luumos_shopify_shop_domain': domain,
            'company_id': self.company_id.id,
        })

    def action_add_and_connect(self):
        """Create the store and go to Shopify to approve the app."""
        return self._create_store().action_luumos_shopify_open_install()

    def action_open_settings(self):
        return self.env['ir.actions.act_window']._for_xml_id(
            'shopify_connector_by_luumos.action_luumos_shopify_settings')

    def action_add_only(self):
        """Create the store without connecting it yet."""
        store = self._create_store()
        return {
            'type': 'ir.actions.act_window',
            'res_model': store._name,
            'res_id': store.id,
            'view_mode': 'form',
            'target': 'current',
        }
