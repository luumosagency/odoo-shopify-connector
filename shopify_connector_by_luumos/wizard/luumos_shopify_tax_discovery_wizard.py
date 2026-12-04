# -*- coding: utf-8 -*-
"""Discover tax mappings from recent Shopify orders.

Shopify has no "list all taxes" query — like payment gateways, tax is
order-bound: a tax line is a title, a rate, an amount and nothing else. So the
only way to learn what a shop actually charges is to look at what it charged.

This wizard samples the most recent orders, collapses them to the distinct
combinations that a ``luumos.shopify.tax.mapping`` row is keyed on — ship-to country,
tax title, rate, price-inclusion, and whether the customer is B2B — counts how
many orders sit behind each one, and proposes a fiscal position for each.

Nothing is created until somebody ticks a row and presses Create Mappings. The
proposal is a suggestion from Odoo's own auto-apply fiscal positions, not an
answer: tax is the one area where a connector guessing quietly is worse than a
connector asking.

The network call lives alone in ``_luumos_shopify_fetch_tax_samples`` so it can be
replaced wholesale in a test, and so a shop with no API access can still be
driven from a recorded sample.
"""
import logging

from odoo import _, api, fields, models
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)

RECENT_ORDERS_TAX_QUERY = """
    query recentOrderTaxes($first: Int!) {
        orders(first: $first, sortKey: CREATED_AT, reverse: true) {
            edges {
                node {
                    id
                    name
                    taxesIncluded
                    customer { id }
                    shippingAddress { countryCodeV2 }
                    billingAddress { countryCodeV2 }
                    lineItems(first: 20) {
                        nodes { taxLines { title rate } }
                    }
                }
            }
        }
    }
"""


class LuumosShopifyTaxDiscoveryWizard(models.TransientModel):
    _name = 'luumos.shopify.tax.discovery.wizard'
    _description = 'Discover Shopify Tax Mappings from Recent Orders'

    luumos_shopify_instance_id = fields.Many2one(
        'luumos.shopify.instance', string='Instance', required=True,
        default=lambda self: self.env['luumos.shopify.instance'].search(
            [('state', '=', 'active')], limit=1),
    )
    sample_size = fields.Integer(
        string='Orders to Sample', default=50,
        help='How many of the most recent Shopify orders to look at. '
             'Shopify caps a single page at 250.',
    )
    state = fields.Selection([
        ('setup', 'Setup'),
        ('review', 'Review'),
    ], default='setup')
    sampled_orders = fields.Integer(string='Orders Sampled', readonly=True)
    line_ids = fields.One2many(
        'luumos.shopify.tax.discovery.line', 'wizard_id', string='Discovered Combinations')

    # ------------------------------------------------------------------ #
    #  Network seam                                                       #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_fetch_tax_samples(self):
        """The order nodes to analyse. The only method that talks to Shopify."""
        self.ensure_one()
        instance = self.luumos_shopify_instance_id
        client = instance._luumos_shopify_get_client()
        result = client.execute(
            RECENT_ORDERS_TAX_QUERY,
            {'first': max(1, min(self.sample_size or 50, 250))})
        edges = (((result.get('data') or {}).get('orders') or {}).get('edges')) or []
        return [edge.get('node') or {} for edge in edges]

    # ------------------------------------------------------------------ #
    #  Analysis                                                           #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_order_country(self, node):
        """Ship-to country of a sampled order, billing as the fallback."""
        Order = self.env['luumos.shopify.order.queue.line']
        address = node.get('shippingAddress') or node.get('billingAddress') or {}
        return Order._luumos_shopify_resolve_country(
            address.get('countryCodeV2') or address.get('country'))

    def _luumos_shopify_order_has_vat(self, node):
        """True when the order's customer is known to Odoo AND carries a VAT id.

        Shopify does not put a VAT id on the order, so the only honest answer
        comes from the partner this customer already resolved to. An unmapped
        customer answers False — which is the safe side: it proposes a B2C row,
        and a B2C row matching a B2B order is a visible wrong tax, whereas the
        reverse silently zero-rates.
        """
        customer_gid = (node.get('customer') or {}).get('id')
        if not customer_gid:
            return False
        partner = self.env['luumos.shopify.external.id']._luumos_shopify_resolve(
            self.luumos_shopify_instance_id, 'customer', customer_gid)
        return bool(partner and partner.vat)

    @staticmethod
    def _luumos_shopify_node_tax_lines(node):
        lines = []
        for item in ((node.get('lineItems') or {}).get('nodes') or []):
            lines.extend(item.get('taxLines') or [])
        return lines

    def _luumos_shopify_analyse(self, nodes):
        """Collapse order nodes to {key: vals} for the discovery lines.

        The key is exactly what a mapping row is matched on plus what a tax is
        fingerprinted by, so two orders only merge when a single mapping row
        could serve both.
        """
        self.ensure_one()
        buckets = {}
        for node in nodes:
            country = self._luumos_shopify_order_country(node)
            has_vat = self._luumos_shopify_order_has_vat(node)
            included = bool(node.get('taxesIncluded'))
            tax_lines = self._luumos_shopify_node_tax_lines(node)
            if not tax_lines:
                # A tax-free order is a real combination and often the one
                # missing a mapping (exports, reverse charge) — keep it, with an
                # empty title and a zero rate.
                tax_lines = [{'title': '', 'rate': 0.0}]
            for tax_line in tax_lines:
                title = (tax_line.get('title') or '').strip()
                rate = round(float(tax_line.get('rate') or 0.0) * 100.0, 4)
                key = (country.id, title.lower(), rate, included, has_vat)
                bucket = buckets.setdefault(key, {
                    'country_id': country.id or False,
                    'tax_title': title,
                    'tax_rate': rate,
                    'taxes_included': included,
                    'customer_has_vat': has_vat,
                    'order_count': 0,
                    'orders': [],
                })
                name = node.get('name')
                if name and name not in bucket['orders']:
                    bucket['orders'].append(name)
                    bucket['order_count'] += 1
        return buckets

    def _luumos_shopify_probe_partner(self, country, has_vat):
        """An in-memory partner standing in for "a customer like this one".

        Both the suggestion and the existing-mapping lookup are questions about
        a *kind* of customer, not about one real order, and both answer them
        through code that expects a partner. A ``new()`` record is never saved.
        """
        return self.env['res.partner'].new({
            'name': 'Shopify tax discovery probe',
            'country_id': country.id or False,
            # Only the presence of a VAT id is read, never its value.
            'vat': '%s000000000' % (country.code or 'CH') if has_vat else False,
        })

    def _luumos_shopify_suggest_fiscal_position(self, country, has_vat):
        """Odoo's own answer for this country and B2B flag.

        Deliberately ``_get_fiscal_position`` and not a hand-written domain:
        the real matcher understands country GROUPS, which is exactly what an
        EU OSS position is keyed on, and a domain on ``country_id`` would miss
        every one of them.

        This is not what the connector would do today — that is the ``Existing
        Mapping`` column. It is the independent second opinion the person
        confirming the row needs.
        """
        company = self.luumos_shopify_instance_id.company_id or self.env.company
        try:
            with self.env.cr.savepoint():
                return self.env['account.fiscal.position'].with_company(
                    company)._get_fiscal_position(
                        self._luumos_shopify_probe_partner(country, has_vat))
        except Exception:  # noqa: BLE001
            # A suggestion is a convenience. Losing it must never cost the
            # discovery, which is the part that cannot be done by hand.
            _logger.exception(
                'shopify_connector_by_luumos: could not suggest a fiscal position for '
                '%s (B2B=%s).', country.display_name or '?', has_vat)
            return self.env['account.fiscal.position'].browse()

    def _luumos_shopify_existing_mapping(self, country, has_vat):
        """The mapping row that would serve this combination today, if any."""
        Mapping = self.env['luumos.shopify.tax.mapping']
        fiscal_position = Mapping._luumos_shopify_resolve(
            self.luumos_shopify_instance_id, market=None, country=country,
            partner=self._luumos_shopify_probe_partner(country, has_vat))
        if not fiscal_position:
            return Mapping.browse()
        return Mapping.search([
            ('luumos_shopify_instance_id', '=', self.luumos_shopify_instance_id.id),
            ('fiscal_position_id', '=', fiscal_position.id),
        ], limit=1)

    # ------------------------------------------------------------------ #
    #  Buttons                                                            #
    # ------------------------------------------------------------------ #

    def action_discover(self):
        self.ensure_one()
        nodes = self._luumos_shopify_fetch_tax_samples()
        buckets = self._luumos_shopify_analyse(nodes)
        self.line_ids.unlink()
        Country = self.env['res.country']
        cmds = []
        for vals in sorted(buckets.values(),
                           key=lambda v: (-v['order_count'], v['tax_rate'])):
            country = Country.browse(vals['country_id']) if vals['country_id'] else Country
            existing = self._luumos_shopify_existing_mapping(country, vals['customer_has_vat'])
            suggested = self._luumos_shopify_suggest_fiscal_position(
                country, vals['customer_has_vat'])
            cmds.append((0, 0, {
                'country_id': vals['country_id'],
                'tax_title': vals['tax_title'],
                'tax_rate': vals['tax_rate'],
                'taxes_included': vals['taxes_included'],
                'customer_has_vat': vals['customer_has_vat'],
                'order_count': vals['order_count'],
                'sample_orders': ', '.join(vals['orders'][:5]),
                'existing_mapping_id': existing.id or False,
                'fiscal_position_id': (existing.fiscal_position_id or suggested).id or False,
                # Pre-tick only what is NOT already covered: the wizard should
                # not invite you to create a duplicate of a working row.
                'selected': not existing,
            }))
        self.write({
            'line_ids': cmds,
            'sampled_orders': len(nodes),
            'state': 'review',
        })
        return {
            'type': 'ir.actions.act_window',
            'res_model': self._name,
            'res_id': self.id,
            'view_mode': 'form',
            'target': 'new',
        }

    def action_create_mappings(self):
        self.ensure_one()
        selected = self.line_ids.filtered('selected')
        if not selected:
            raise UserError(_('Tick at least one combination to create a mapping for.'))
        missing = selected.filtered(lambda l: not l.fiscal_position_id)
        if missing:
            raise UserError(_(
                'These combinations have no fiscal position: %s. Pick one on '
                'each row — the connector must never invent a tax treatment.')
                % ', '.join(missing.mapped('display_name')))
        created = self.env['luumos.shopify.tax.mapping']
        for line in selected:
            created |= self.env['luumos.shopify.tax.mapping'].create({
                'luumos_shopify_instance_id': self.luumos_shopify_instance_id.id,
                'name': line._luumos_shopify_mapping_name(),
                'country_id': line.country_id.id or False,
                'customer_has_vat': line.customer_has_vat,
                'fiscal_position_id': line.fiscal_position_id.id,
            })
        self.luumos_shopify_instance_id.message_post(
            body=_('Created %(count)d tax mapping(s) from %(orders)d sampled '
                   'Shopify orders: %(names)s.',
                   count=len(created), orders=self.sampled_orders,
                   names=', '.join(created.mapped('name'))))
        return {
            'type': 'ir.actions.act_window',
            'name': _('Tax Mappings'),
            'res_model': 'luumos.shopify.tax.mapping',
            'view_mode': 'list,form',
            'domain': [('id', 'in', created.ids)],
        }


class LuumosShopifyTaxDiscoveryLine(models.TransientModel):
    _name = 'luumos.shopify.tax.discovery.line'
    _description = 'Discovered Shopify Tax Combination'
    _order = 'order_count desc, tax_rate, id'

    wizard_id = fields.Many2one(
        'luumos.shopify.tax.discovery.wizard', required=True, ondelete='cascade')
    selected = fields.Boolean(string='Create', default=True)
    country_id = fields.Many2one('res.country', string='Ship-to Country')
    tax_title = fields.Char(string='Shopify Tax Title')
    tax_rate = fields.Float(string='Rate (%)', digits=(16, 4))
    taxes_included = fields.Boolean(string='Price Includes Tax')
    customer_has_vat = fields.Boolean(string='B2B (customer has VAT ID)')
    order_count = fields.Integer(string='Orders', readonly=True)
    sample_orders = fields.Char(string='Sample Orders', readonly=True)
    existing_mapping_id = fields.Many2one(
        'luumos.shopify.tax.mapping', string='Existing Mapping', readonly=True,
        help='The mapping row that already serves this combination. When set, '
             'the row is left unticked — there is nothing to create.')
    fiscal_position_id = fields.Many2one(
        'account.fiscal.position', string='Fiscal Position',
        help='Suggested from Odoo\'s auto-apply fiscal positions for this '
             'country and B2B flag. Change it before creating the mapping if '
             'the suggestion is wrong.')

    def _luumos_shopify_mapping_name(self):
        """Human label for the mapping row this line will create."""
        self.ensure_one()
        country = self.country_id.code or self.country_id.name or _('Any country')
        segment = _('B2B') if self.customer_has_vat else _('B2C')
        rate = ('%.4f' % (self.tax_rate or 0.0)).rstrip('0').rstrip('.') or '0'
        return '%s %s — %s%%' % (country, segment, rate)

    @api.depends('country_id', 'tax_rate', 'customer_has_vat')
    def _compute_display_name(self):
        for line in self:
            line.display_name = line._luumos_shopify_mapping_name()
