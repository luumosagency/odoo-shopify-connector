# -*- coding: utf-8 -*-
"""Shopify Market mirror.

Shopify Markets group regions (countries/provinces) for tax, currency, and
pricing. We mirror them locally so:
  - Tax mappings can lookup by market (more reliable than country alone for
    multi-region markets).
  - The pricelist-mapping step attaches an Odoo product.pricelist to each
    market and pushes per-market prices to Shopify (Catalog + PriceList).
"""
import logging

from odoo import _, fields, models

from ..services.graphql_ops.pricing import (
    CATALOG_CREATE,
    MARKET_CATALOGS_READ,
    PRICE_CHUNK_SIZE,
    PRICE_LIST_CREATE,
    PRICE_LIST_FIXED_PRICES_ADD,
)

_logger = logging.getLogger(__name__)


class ShopifyMarket(models.Model):
    _name = 'luumos.shopify.market'
    _description = 'Shopify Market'
    _order = 'luumos_shopify_instance_id, sequence, id'
    _rec_name = 'name'

    luumos_shopify_instance_id = fields.Many2one(
        'luumos.shopify.instance', string='Store', required=True, ondelete='cascade', index=True,
    )
    sequence = fields.Integer(default=10)
    active = fields.Boolean(default=True)

    luumos_shopify_market_id = fields.Char(
        string='Market GID', required=True, index=True, copy=False,
        help='Shopify Market GID (gid://shopify/Market/...).',
    )
    name = fields.Char(required=True)
    handle = fields.Char()
    is_primary = fields.Boolean(string='Primary Market', copy=False)
    is_enabled = fields.Boolean(string='Enabled in Shopify', default=True, copy=False)

    region_country_ids = fields.Many2many(
        'res.country', string='Region Countries',
        help='Countries that belong to this Shopify Market region. '
             'Populated automatically by the Import Markets button.',
    )

    # Each market can map to an Odoo pricelist. Two users today:
    #   - the per-market price export pushes this pricelist's prices to Shopify
    #     scoped by the market's currency (``_luumos_shopify_export_market_prices``);
    #   - an imported order whose market resolves here is booked on this
    #     pricelist, as long as it prices in the currency the customer paid
    #     (``luumos.shopify.order.queue.line._luumos_shopify_resolve_pricelist``).
    pricelist_id = fields.Many2one(
        'product.pricelist',
        string='Mapped Pricelist',
        help='Odoo pricelist whose prices are pushed to this Shopify market '
             '(via the market Catalog + PriceList). The pricelist currency must '
             "match the market's base currency.",
    )

    # Shopify GIDs of the per-market pricing objects. Stored so the export is
    # idempotent: a re-run reuses the same Catalog + PriceList instead of
    # creating duplicates.
    luumos_shopify_catalog_id = fields.Char(
        string='Catalog GID', copy=False,
        help='Shopify MarketCatalog GID (gid://shopify/MarketCatalog/...) '
             'backing this market\'s per-market pricing.',
    )
    luumos_shopify_price_list_id = fields.Char(
        string='PriceList GID', copy=False,
        help='Shopify PriceList GID (gid://shopify/PriceList/...) attached to '
             'this market\'s catalog. Holds the fixed per-variant prices.',
    )

    _sql_constraints = [
        ('luumos_shopify_market_uniq',
         'unique(luumos_shopify_instance_id, luumos_shopify_market_id)',
         'A market with this GID already exists for this instance.'),
    ]

    # ------------------------------------------------------------------ #
    #  Per-market price export (Odoo pricelist → Shopify PriceList)       #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_export_market_prices(self):
        """Push each market's Odoo pricelist prices to Shopify as fixed prices.

        For every market in ``self`` that has a ``pricelist_id`` and a Shopify
        market GID: ensure a Catalog + PriceList exist (find-or-create, GIDs
        stored idempotently), then push a fixed price per mapped variant.

        Per-market failures are logged to ``luumos.shopify.log`` and never abort the run
        for the other markets.
        """
        Log = self.env['luumos.shopify.log']
        for market in self:
            try:
                with self.env.cr.savepoint():
                    market._luumos_shopify_export_one_market_prices()
            except Exception as exc:  # noqa: BLE001 — isolate one market's failure
                _logger.exception(
                    'shopify_connector_by_luumos: market price export failed for %s: %s',
                    market.display_name, exc,
                )
                if market.luumos_shopify_instance_id:
                    Log._luumos_shopify_log(
                        market.luumos_shopify_instance_id,
                        summary=_('Market price export failed: %s') % market.name,
                        level='error', direction='outbound', message=str(exc),
                    )
        return True

    def _luumos_shopify_export_one_market_prices(self):
        """Export one market's prices. Raises on hard errors (caller logs)."""
        self.ensure_one()
        if not self.pricelist_id:
            _logger.info(
                'shopify_connector_by_luumos: market %s has no pricelist — skipping price export.',
                self.display_name,
            )
            return {'skipped': 'no_pricelist'}
        if not self.luumos_shopify_market_id:
            _logger.info(
                'shopify_connector_by_luumos: market %s has no Shopify GID — skipping price export.',
                self.display_name,
            )
            return {'skipped': 'no_market_gid'}

        instance = self.luumos_shopify_instance_id
        client = instance._luumos_shopify_get_client()

        price_currency = self.pricelist_id.currency_id

        # Find-or-create the Catalog + PriceList, deriving the market currency.
        catalog_gid, price_list_gid, market_currency = self._luumos_shopify_ensure_catalog_pricelist(
            client, price_currency,
        )
        if not price_list_gid:
            return {'skipped': 'no_price_list'}

        # Build the fixed-price inputs from the mapped variants.
        prices = self._luumos_shopify_build_variant_prices(market_currency or price_currency.name)
        if not prices:
            _logger.info(
                'shopify_connector_by_luumos: market %s has no mapped variants to price — nothing to push.',
                self.display_name,
            )
            return {'catalog': catalog_gid, 'price_list': price_list_gid, 'pushed': 0}

        pushed = self._luumos_shopify_push_fixed_prices(client, price_list_gid, prices)
        return {'catalog': catalog_gid, 'price_list': price_list_gid, 'pushed': pushed}

    def _luumos_shopify_ensure_catalog_pricelist(self, client, price_currency):
        """Return (catalog_gid, price_list_gid, market_currency_code).

        Idempotent find-or-create:
          * Reuse stored GIDs when present.
          * Otherwise read the market's catalogs (Shopify auto-creates a
            MARKET catalog per market) and reuse one, plus any price list
            already attached to it.
          * Create only what is missing, storing the GIDs on the record.
        """
        self.ensure_one()
        catalog_gid = self.luumos_shopify_catalog_id or False
        price_list_gid = self.luumos_shopify_price_list_id or False
        market_currency = False

        # A read is needed whenever either GID is still unknown (also gives us
        # the market's base currency for the currency guard below).
        if not (catalog_gid and price_list_gid):
            data = client.execute(MARKET_CATALOGS_READ, {'id': self.luumos_shopify_market_id})
            market = ((data.get('data') or {}).get('market')) or {}
            market_currency = (
                ((market.get('currencySettings') or {}).get('baseCurrency') or {})
                .get('currencyCode')
            )
            catalog_nodes = ((market.get('catalogs') or {}).get('nodes')) or []

            if not catalog_gid and catalog_nodes:
                # Prefer a catalog that already carries a price list.
                chosen = next(
                    (n for n in catalog_nodes if (n.get('priceList') or {}).get('id')),
                    catalog_nodes[0],
                )
                catalog_gid = chosen.get('id')
                if not price_list_gid:
                    price_list_gid = (chosen.get('priceList') or {}).get('id') or False

        # Currency guard: Shopify requires the price list currency to equal the
        # market's base currency. Refuse to push a mismatched pricelist rather
        # than emit confusing per-variant currency-mismatch errors.
        if market_currency and market_currency != price_currency.name:
            raise ValueError(
                'Pricelist currency %s does not match market %s base currency %s.'
                % (price_currency.name, self.name, market_currency)
            )
        currency_code = market_currency or price_currency.name

        if not catalog_gid:
            catalog_gid = self._luumos_shopify_create_catalog(client)
        if catalog_gid != self.luumos_shopify_catalog_id:
            self.luumos_shopify_catalog_id = catalog_gid

        if not price_list_gid:
            price_list_gid = self._luumos_shopify_create_price_list(client, catalog_gid, currency_code)
        if price_list_gid and price_list_gid != self.luumos_shopify_price_list_id:
            self.luumos_shopify_price_list_id = price_list_gid

        return catalog_gid, price_list_gid, currency_code

    def _luumos_shopify_create_catalog(self, client):
        """catalogCreate a MARKET catalog bound to this market. Returns its GID."""
        self.ensure_one()
        variables = {
            'input': {
                'title': self.name or self.handle or self.luumos_shopify_market_id,
                'status': 'ACTIVE',
                'context': {'marketIds': [self.luumos_shopify_market_id]},
            },
        }
        result = client.execute(CATALOG_CREATE, variables)
        data = ((result.get('data') or {}).get('catalogCreate')) or {}
        self._luumos_shopify_raise_on_user_errors(data, 'catalogCreate')
        catalog = data.get('catalog') or {}
        gid = catalog.get('id')
        if not gid:
            raise ValueError('catalogCreate returned no catalog id.')
        return gid

    def _luumos_shopify_create_price_list(self, client, catalog_gid, currency_code):
        """priceListCreate in the market currency, attached to the catalog."""
        self.ensure_one()
        variables = {
            'input': {
                'name': _('%s prices') % (self.name or currency_code),
                'currency': currency_code,
                'catalogId': catalog_gid,
            },
        }
        result = client.execute(PRICE_LIST_CREATE, variables)
        data = ((result.get('data') or {}).get('priceListCreate')) or {}
        self._luumos_shopify_raise_on_user_errors(data, 'priceListCreate')
        price_list = data.get('priceList') or {}
        gid = price_list.get('id')
        if not gid:
            raise ValueError('priceListCreate returned no price list id.')
        return gid

    def _luumos_shopify_build_variant_prices(self, currency_code):
        """Build PriceListPriceInput dicts for every mapped variant.

        A variant is mapped when it has a ``luumos.shopify.external.id`` row of type
        ``variant`` for this market's instance. The amount is the Odoo
        pricelist price for the product (qty 1), rounded to the pricelist
        currency precision.
        """
        self.ensure_one()
        instance = self.luumos_shopify_instance_id
        pricelist = self.pricelist_id
        currency = pricelist.currency_id
        ProductProduct = self.env['product.product']

        mappings = self.env['luumos.shopify.external.id'].sudo().search([
            ('luumos_shopify_instance_id', '=', instance.id),
            ('external_type', '=', 'variant'),
            ('res_model', '=', 'product.product'),
        ])

        prices = []
        for mapping in mappings:
            variant_gid = mapping.external_id
            product = ProductProduct.browse(mapping.res_id)
            if not variant_gid or not product.exists():
                continue
            amount = pricelist._get_product_price(product, 1.0)
            amount = currency.round(amount)
            prices.append({
                'variantId': variant_gid,
                'price': {
                    'amount': '%.2f' % amount,
                    'currencyCode': currency_code,
                },
            })
        return prices

    def _luumos_shopify_push_fixed_prices(self, client, price_list_gid, prices):
        """priceListFixedPricesAdd in chunks of PRICE_CHUNK_SIZE. Returns count."""
        self.ensure_one()
        pushed = 0
        for start in range(0, len(prices), PRICE_CHUNK_SIZE):
            chunk = prices[start:start + PRICE_CHUNK_SIZE]
            result = client.execute(PRICE_LIST_FIXED_PRICES_ADD, {
                'priceListId': price_list_gid,
                'prices': chunk,
            })
            data = ((result.get('data') or {}).get('priceListFixedPricesAdd')) or {}
            self._luumos_shopify_raise_on_user_errors(data, 'priceListFixedPricesAdd')
            pushed += len(data.get('prices') or chunk)
        return pushed

    @staticmethod
    def _luumos_shopify_raise_on_user_errors(payload, mutation_name):
        """Raise ValueError when a mutation payload carries userErrors."""
        user_errors = payload.get('userErrors') or []
        if user_errors:
            raise ValueError('%s userErrors: %s' % (mutation_name, user_errors))

    def action_luumos_shopify_export_market_prices(self):
        """Manual button: export per-market prices for the selected markets."""
        self._luumos_shopify_export_market_prices()
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': _('Market Prices Exported'),
                'message': _('Per-market prices pushed to Shopify. '
                             'Check the Shopify Logs for any per-market errors.'),
                'type': 'success',
                'sticky': False,
            },
        }
