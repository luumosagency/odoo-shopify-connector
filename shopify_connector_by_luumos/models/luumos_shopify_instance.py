# -*- coding: utf-8 -*-
import logging
import re
import secrets
import threading
import time
from datetime import date, timedelta

from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError

from ..services.graphql_ops.discount import (
    DISCOUNT_MAX_PAGES,
    DISCOUNT_PAGE_SIZE,
    DISCOUNTS_READ,
)
from ..services.graphql_ops.order import ORDER_HYDRATE

_logger = logging.getLogger(__name__)

# Effective default for NEW instances. Keep pinned to the version the connector
# is tested against (GraphQL fields/mutations shift per version); bump only after
# validating a newer version end-to-end on a staging database. Existing instances keep
# whatever they were set to — the user re-picks via "Fetch API Versions".
SHOPIFY_DEFAULT_API_VERSION = '2026-04'
# Date-based Shopify handles are YYYY-MM; "unstable"/RC handles are not.
_LUUMOS_SHOPIFY_DATED_VERSION_RE = re.compile(r'^\d{4}-\d{2}$')
SHOPIFY_DEFAULT_MAX_COST = 1000.0
SHOPIFY_DEFAULT_RESTORE_RATE = 50.0

# Gap watcher: how many days back to scan, and the order-name pattern. The shop
# stamps sequential names like "#1042"; we tolerate any run of trailing digits
# rather than pinning a fixed length.
LUUMOS_SHOPIFY_GAP_WATCH_WINDOW_DAYS = 3
LUUMOS_SHOPIFY_ORDER_NAME_SEQ_RE = re.compile(r'(\d+)\s*$')

# A store is addressed by its permanent myshopify.com domain: OAuth and the
# Admin API only accept that one, never a custom storefront domain.
LUUMOS_SHOPIFY_SHOP_DOMAIN_RE = re.compile(r'^[a-z0-9][a-z0-9-]*\.myshopify\.com$')
_LUUMOS_SHOPIFY_ADMIN_URL_RE = re.compile(r'^admin\.shopify\.com/store/([a-z0-9][a-z0-9-]*)')

# The setup checklist on the store form, in the order a merchant does it.
LUUMOS_SHOPIFY_SETUP_STEPS = (
    'app', 'connected', 'locations', 'payments', 'products', 'syncs', 'webhooks',
)
# The Settings switches that count as "something is switched on".
LUUMOS_SHOPIFY_SETUP_SYNC_PARAMS = (
    'sync_order', 'sync_fulfillment', 'sync_stock', 'sync_product', 'sync_customer',
)


def luumos_shopify_normalize_shop_domain(value):
    """Whatever a merchant pastes, as ``my-shop.myshopify.com``.

    Accepts the bare handle (``my-shop``), a URL with protocol and path, and
    the admin URL (``admin.shopify.com/store/my-shop``). Anything else is
    returned cleaned but unchanged, for the constraint to explain.
    """
    if not value:
        return value
    value = value.strip().lower()
    value = re.sub(r'^[a-z][a-z0-9+.-]*://', '', value)
    admin = _LUUMOS_SHOPIFY_ADMIN_URL_RE.match(value)
    if admin:
        return f'{admin.group(1)}.myshopify.com'
    value = re.split(r'[/?#]', value, maxsplit=1)[0]
    if value and '.' not in value:
        value = f'{value}.myshopify.com'
    return value


class ShopifyInstance(models.Model):
    _name = 'luumos.shopify.instance'
    _description = 'Shopify Store'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _order = 'sequence, id'

    name = fields.Char(required=True, tracking=True)
    sequence = fields.Integer(default=10)
    active = fields.Boolean(default=True, tracking=True)
    company_id = fields.Many2one(
        'res.company', required=True,
        default=lambda self: self.env.company, tracking=True,
    )

    luumos_shopify_shop_domain = fields.Char(
        string='Shop Domain',
        help='Format: my-shop.myshopify.com — without protocol or trailing slash',
        tracking=True,
    )
    luumos_shopify_shop_id = fields.Char(string='Shop GID', readonly=True, copy=False)
    luumos_shopify_shop_email = fields.Char(string='Shop Email', readonly=True, copy=False)
    luumos_shopify_currency_code = fields.Char(string='Shop Currency', readonly=True, copy=False)
    luumos_shopify_order_currency = fields.Selection([
        ('presentment', 'As charged to the customer'),
        ('shop', 'Shop currency'),
    ], string='Import Orders In', default='presentment', required=True,
        help='Which of Shopify\'s two amounts an imported order is booked in.\n\n'
             '"As charged to the customer" uses the presentment amounts — an EUR '
             'order becomes an EUR sale order on a pricelist that prices in EUR, '
             'which is what the customer actually paid and what the invoice should '
             'say.\n\n'
             '"Shop currency" uses the amounts Shopify has already converted to '
             'this shop\'s own currency.')

    luumos_shopify_api_version = fields.Char(
        string='API Version', default=SHOPIFY_DEFAULT_API_VERSION,
        help='Effective Admin API version used to build every GraphQL endpoint '
             'URL. Set it from the fetched list (Shopify versions: YYYY-MM).',
        tracking=True,
    )
    luumos_shopify_api_version_ids = fields.One2many(
        'luumos.shopify.api.version', 'luumos_shopify_instance_id', string='Available API Versions',
        help='Versions Shopify reported for this shop. Refresh with '
             '"Fetch API Versions".',
    )
    luumos_shopify_api_version_id = fields.Many2one(
        'luumos.shopify.api.version', string='Pick API Version', copy=False,
        domain="[('luumos_shopify_instance_id', '=', id), ('supported', '=', True)]",
        help='Choosing a fetched version writes it to the effective API Version '
             'above. Only Shopify-supported versions are selectable.',
    )
    luumos_shopify_access_token = fields.Char(
        string='Access Token', copy=False,
        help='Issued by Shopify after OAuth install. Stored relying on DB-level encryption.',
    )
    luumos_shopify_webhook_secret = fields.Char(
        string='Webhook Secret', copy=False,
        help='Per-store secret for HMAC-SHA256 verification of inbound webhooks.',
    )
    luumos_shopify_granted_scopes = fields.Char(
        string='Granted Scopes', copy=False,
        help='Comma-separated scopes returned by the OAuth token exchange.',
    )

    state = fields.Selection([
        ('pending_install', 'Not Connected'),
        ('active', 'Connected'),
        ('paused', 'Paused'),
        ('uninstalled', 'Uninstalled'),
    ], default='pending_install', required=True, tracking=True, copy=False)

    warehouse_id = fields.Many2one(
        'stock.warehouse', string='Default Warehouse',
        help='Used when an order or fulfillment cannot be routed by location mapping.',
    )
    # Test mode: a test order placed on the LIVE shop must never reach
    # the fulfilment partner. An order carrying this tag, or placed by a
    # customer carrying it, ships from the test warehouse instead of the one
    # its Shopify location maps to. Empty warehouse = off. Invoice, payment,
    # returns and refunds run as usual.
    luumos_shopify_test_order_tag = fields.Char(
        string='Test Order Tag', default='testorder',
        help='Orders ship from the Test Order Warehouse when they are imported '
             'with this Shopify tag, on the order or on its customer. Tag your '
             'test customer once and every order it places, online checkout '
             'included, is a test order. An order tag must be there when the '
             'order is created (e.g. a draft order with the tag); a tag added '
             'later does not move the order, it only logs a warning.')
    luumos_shopify_test_order_warehouse_id = fields.Many2one(
        'stock.warehouse', string='Test Order Warehouse',
        help='Warehouse for orders carrying the Test Order Tag, e.g. Backlog. '
             'Empty = test mode off.')
    team_id = fields.Many2one(
        'crm.team', string='Sales Team',
        help='Sales team on every order imported from this shop. Empty leaves '
             'Odoo\'s default, which is the team of the user running the import.',
    )

    luumos_shopify_max_cost_points = fields.Float(
        string='Rate Limit Max Points', default=SHOPIFY_DEFAULT_MAX_COST,
        help='Standard plan: 1000. Shopify Plus: 2000. Updated from Shopify response extensions.',
    )
    luumos_shopify_restore_rate = fields.Float(
        string='Rate Limit Restore (points/sec)', default=SHOPIFY_DEFAULT_RESTORE_RATE,
        help='Standard plan: 50/sec. Shopify Plus: 100/sec.',
    )
    luumos_shopify_currently_available = fields.Float(
        string='Currently Available Points', default=SHOPIFY_DEFAULT_MAX_COST, copy=False,
        help='Last-known available points; reconciled with extensions.cost.throttleStatus on every call.',
    )
    luumos_shopify_last_throttle_at = fields.Datetime(string='Last Throttle Update', copy=False)

    # What Odoo sends to this store on its own. Every switch is OFF on a new
    # store: a push runs only when the Settings switch of its flow AND this
    # switch allow it, so connecting a live shop starts nothing until each
    # flow is switched on deliberately, per store. What Shopify sends to Odoo
    # is switched in Settings only.
    luumos_shopify_auto_sync_products = fields.Boolean(
        string='Send Product Changes', default=False,
        help='Product edits made in Odoo are sent to this store. Also needs '
             '"Products" on in Settings > Shopify.')
    # Order export on confirmation is dormant (LUUMOS_SHOPIFY_ORDER_EXPORT_ENABLED
    # in sale_order.py), so this switch has no effect yet and is not shown.
    luumos_shopify_auto_sync_orders = fields.Boolean(
        string='Send Orders Confirmed in Odoo', default=False)
    luumos_shopify_auto_sync_inventory = fields.Boolean(
        string='Send Stock Levels', default=False,
        help='Every stock change in a mapped location sends the new figure to '
             'this store. Also needs "Stock" on in Settings > Shopify and '
             'Export Stock ticked on the location in the Locations tab.')
    luumos_shopify_auto_sync_fulfillments = fields.Boolean(
        string='Send Fulfillments', default=False,
        help='Validating the delivery of a Shopify order fulfills it on this '
             'store, with carrier and tracking number. Also needs '
             '"Fulfillments" on in Settings > Shopify.')
    # "Shopify: Sync Missed Fulfillments" re-sends deliveries whose push was
    # missed. Without a lower bound it would sweep every historic delivery that
    # was fulfilled without leaving its id in Odoo (for example by a previous
    # integration). Empty = the sweep leaves this instance alone.
    luumos_shopify_fulfillment_sweep_since = fields.Datetime(
        string='Resend Missed Since', copy=False,
        help='"Shopify: Sync Missed Fulfillments" only picks up deliveries '
             'validated on or after this moment. Empty: the sweep does nothing '
             'for this store, and older deliveries are never resent.')
    # A return picking alone is an unfinished return: the goods are back in
    # stock but nothing credits the customer. The standing rule is negative
    # line -> credit note -> Shopify refund, so the inbound return import mints
    # the negative sale lines the credit note is raised from.
    #
    # Ships ON — it is the intended shape of a return in this module. Switch it
    # off per instance if another module already creates
    # the negative lines for that shop (a returns-app bridge may), so
    # the two never both mint them.
    luumos_shopify_return_creates_credit_lines = fields.Boolean(
        string='Create Credit Lines', default=True,
        help='Create the negative sale order lines a credit note is raised '
             'from when a Shopify return is imported. Off = the return picking '
             'is created on its own and the credit lines come from elsewhere.')
    # The OUTBOUND return leg: a return Odoo raised is created, finished and
    # closed on Shopify by `luumos.shopify.return.queue` (outbound). This gates only the
    # AUTOMATIC
    # triggers — validating a return transfer, posting a return credit note.
    # The manual buttons stay available whatever this says, the same way the
    # webhook buttons are ungated while `luumos_shopify_auto_subscribe_webhooks` gates
    # the automatic subscribe.
    #
    # Ships OFF. Turning it on for an instance where another integration also
    # pushes returns would send the same return to Shopify twice, and
    # `returnCreate` is not idempotent — the customer would be asked to send the
    # same goods back twice. Switch it on per instance once nothing else does.
    luumos_shopify_return_sync_outbound = fields.Boolean(
        string='Send Returns to Shopify', default=False,
        help='Automatically create, finish and close this shop\'s returns on '
             'Shopify when a return transfer is validated or a return credit '
             'note is posted. Off = only the manual buttons queue them.')
    # Closing a return with notifyCustomer=True makes Shopify email the shopper
    # about the refund. On by default so the shopper is told.
    luumos_shopify_refund_notify_customer = fields.Boolean(
        string='Email Customer on Refund', default=True,
        help='When a return credit note is posted and the refund goes to '
             'Shopify automatically, Shopify emails the customer about it.')
    # Fulfillments are sent with notifyCustomer=True by default, so Shopify sends
    # its shipping confirmation with the tracking number.
    luumos_shopify_notify_customer = fields.Boolean(
        string='Email Customer on Shipment', default=True,
        help='When a delivery is sent to Shopify as a fulfillment, Shopify '
             'emails the customer its shipping confirmation with the tracking '
             'number.')
    # Pay-later orders: created in Shopify with payment terms, paid by
    # bank transfer and reconciled in Odoo. Off by default: switch it on once
    # tested.
    luumos_shopify_pay_later_sync = fields.Boolean(
        string='Pay-Later Orders',
        help='An order created in Shopify with payment terms (no payment yet, no '
             'payment method) is invoiced on import. When its invoice is fully '
             'paid in Odoo, the order is marked as paid in Shopify.')
    # A refund only ever reached Odoo through the `refunds/create` webhook, so a
    # refund raised while that webhook was not delivering — an odoo.sh dev build
    # whose URL rotated, a shop connected after the fact, an outage — could never
    # be recovered: re-syncing the order did nothing, because the order import
    # never looked at `Order.refunds`. Reading the refunds off the order payload
    # on every sync heals that: the refund queue is enqueued for each refund
    # Odoo has not seen. The refund handler itself is unchanged and still dedups on the refund
    # GID, so nothing is ever credited twice.
    luumos_shopify_backfill_refunds_on_sync = fields.Boolean(
        string='Recover Missed Refunds', default=True,
        help='On (the default): every order import also checks Shopify\'s '
             'refunds on that order and queues any Odoo has never processed, so '
             're-syncing an order recovers a refund whose webhook was missed. '
             'The refund queue dedups on the Shopify refund id, so a refund '
             'already imported is never credited a second time.\n\n'
             'Off: refunds arrive only through the `refunds/create` webhook, and '
             'one that is missed stays missed. Switch it off only if historical '
             'refunds are booked another way.')
    luumos_shopify_sync_mail_events = fields.Boolean(
        string='Log Shopify Emails', default=True,
        help='On (the default): the emails Shopify sends the customer — order '
             'confirmation, shipping confirmation, refund, cancellation, order '
             'edit — are posted to the order chatter as an internal note from '
             '"Shopify", so customer care sees in Odoo what the customer got. '
             'Read once, shortly after each order, fulfillment or refund sync; '
             'Shopify has no webhook for its own emails.')
    luumos_shopify_order_name_prefix = fields.Char(
        string='Order Name Prefix',
        help='Only needed with more than one store in a company. An Odoo order '
             'that is not linked to a store yet belongs to this one when its '
             'number starts with this prefix.',
    )

    # What the exported inventory number MEANS. It defaults to Free To Use:
    # defaulting to on-hand would publish a HIGHER figure for any variant with
    # reserved stock, and oversell it.
    LUUMOS_SHOPIFY_STOCK_FIELDS = [
        ('free_qty', 'Free To Use Quantity'),
        ('qty_available', 'On Hand Quantity'),
        ('virtual_available', 'Forecasted Quantity'),
    ]
    # Figures that MOVE when stock is merely reserved, so the quant hook has to
    # watch `reserved_quantity` to publish them (see stock_quant.py).
    LUUMOS_SHOPIFY_RESERVATION_SENSITIVE_STOCK_FIELDS = ('free_qty', 'virtual_available')

    luumos_shopify_stock_field = fields.Selection(
        LUUMOS_SHOPIFY_STOCK_FIELDS,
        string='Exported Stock Figure', default='free_qty', required=True,
        help='Which quantity this shop publishes as its inventory level.\n'
             '* Free To Use — on hand minus what is already reserved for open '
             'orders. What production exports, and the safe default: units '
             'committed to an unshipped order are not offered again.\n'
             '* On Hand — everything physically in the location, reserved or '
             'not. Oversells whatever is waiting to be picked.\n'
             '* Forecasted — on hand plus incoming minus outgoing. Sells stock '
             'that has not arrived yet.')

    luumos_shopify_product_match_field = fields.Selection([
        ('default_code', 'Internal Reference (SKU)'),
        ('barcode', 'Barcode'),
    ], string='Product Match Field', default='default_code', required=True,
        help='How "Link Existing Products" finds the Odoo product of a Shopify '
             'variant. Linking never creates products: a variant with no match '
             'is only reported.',
    )

    luumos_shopify_last_product_import_at = fields.Datetime(
        string='Last Product Import', readonly=True, copy=False,
    )
    luumos_shopify_last_product_import_summary = fields.Char(
        string='Last Import Summary', readonly=True, copy=False,
    )

    luumos_shopify_customer_match_field = fields.Selection([
        ('email', 'Email'),
        ('phone', 'Phone'),
    ], string='Customer Match Field', default='email', required=True,
        help='How "Link Existing Customers" finds the Odoo contact of a Shopify '
             'customer. Linking never creates contacts: a customer with no match '
             'is only reported. "Import Customers" creates them.',
    )

    luumos_shopify_last_customer_import_at = fields.Datetime(
        string='Last Customer Import', readonly=True, copy=False,
    )
    luumos_shopify_last_customer_import_summary = fields.Char(
        string='Last Customer Import Summary', readonly=True, copy=False,
    )

    # Every bulk import stops after this many records per click and continues
    # on the next one, so no run outlives the request.
    luumos_shopify_backfill_limit = fields.Integer(
        string='Records per Run', default=500,
        help='How many records one click of "Import Products" or "Import '
             'Customers" queues. The run stops there, keeps what it did and '
             'continues from the same place on the next click.',
    )
    luumos_shopify_customer_backfill_cursor = fields.Char(
        string='Customer Import Position', readonly=True, copy=False,
        help='Where the next "Import Customers" click continues in Shopify. '
             'Cleared when a run reaches the last customer.',
    )
    luumos_shopify_product_backfill_cursor = fields.Char(
        string='Product Import Position', readonly=True, copy=False,
        help='Where the next "Import Products" click continues in Shopify. '
             'Cleared when a run reaches the last product.',
    )

    luumos_shopify_last_call_at = fields.Datetime(string='Last API Call', copy=False, readonly=True)
    luumos_shopify_last_webhook_at = fields.Datetime(
        string='Last Webhook Received', copy=False, readonly=True,
        help='When this shop last delivered a webhook that passed HMAC '
             'verification. Stamped before the per-entity sync toggles are '
             'consulted, so a stale value means nothing is ARRIVING — not '
             'merely that a sync is switched off.',
    )

    luumos_shopify_pending_jobs_count = fields.Integer(
        compute='_luumos_shopify_compute_job_counts', string='Waiting',
        help='Jobs of this store queued and not run yet, across every queue.',
    )
    luumos_shopify_attention_count = fields.Integer(
        compute='_luumos_shopify_compute_job_counts', string='Needs Attention',
        help='Jobs of this store that keep failing or gave up, across every queue.',
    )

    # Setup checklist: each step is read from the store's real state, so it
    # ticks itself off however the merchant did it.
    luumos_shopify_setup_app = fields.Boolean(
        compute='_luumos_shopify_compute_setup', string='Shopify App Added')
    luumos_shopify_setup_connected = fields.Boolean(
        compute='_luumos_shopify_compute_setup', string='Store Connected')
    luumos_shopify_setup_locations = fields.Boolean(
        compute='_luumos_shopify_compute_setup', string='Locations Mapped')
    luumos_shopify_setup_payments = fields.Boolean(
        compute='_luumos_shopify_compute_setup', string='Payment Methods Mapped')
    luumos_shopify_setup_products = fields.Boolean(
        compute='_luumos_shopify_compute_setup', string='Products Linked')
    luumos_shopify_setup_syncs = fields.Boolean(
        compute='_luumos_shopify_compute_setup', string='Syncs Switched On')
    luumos_shopify_setup_webhooks = fields.Boolean(
        compute='_luumos_shopify_compute_setup', string='Webhooks Registered')
    luumos_shopify_setup_complete = fields.Boolean(
        compute='_luumos_shopify_compute_setup', string='Setup Complete')
    luumos_shopify_setup_progress = fields.Char(
        compute='_luumos_shopify_compute_setup', string='Setup Progress')

    location_mapping_ids = fields.One2many(
        'luumos.shopify.location.mapping', 'luumos_shopify_instance_id', string='Location Mappings',
    )
    metafield_mapping_ids = fields.One2many(
        'luumos.shopify.metafield.mapping', 'luumos_shopify_instance_id', string='Metafield Mappings',
        # Imported rows default to active=False (they sync only after the user
        # picks an Odoo Field and ticks Active). Without active_test=False the
        # One2many would silently hide them and the user would think the
        # import failed.
        context={'active_test': False},
    )
    payment_gateway_ids = fields.One2many(
        'luumos.shopify.payment.gateway', 'luumos_shopify_instance_id', string='Payment Gateways',
    )
    lock_period_ids = fields.One2many(
        'luumos.shopify.lock.period', 'luumos_shopify_instance_id', string='Lock Periods',
    )
    # An order that is finished — cancelled, or every item returned
    # and credited — locks itself, on the same write gate as a lock period.
    # Ship OFF: switching one on recomputes the lock of every order of the
    # instance, and lifting a lock on a returned order is switching it off.
    luumos_shopify_lock_cancelled_orders = fields.Boolean(
        string='Lock Cancelled Orders', default=False,
        help='Lock an order of this store once it is cancelled: its lines, '
             'customer, pricelist, currency and date can no longer be edited. '
             'Set to Quotation unlocks it again.')
    luumos_shopify_lock_returned_orders = fields.Boolean(
        string='Lock Returned Orders', default=False,
        help='Lock an order of this store once every item on it is returned: '
             'each product line is fully offset by return (negative) lines and '
             'no transfer of the order is still open. Switch this off to edit '
             'such an order again.')
    webhook_subscription_ids = fields.One2many(
        'luumos.shopify.webhook.subscription', 'luumos_shopify_instance_id', string='Webhook Subscriptions',
    )
    market_ids = fields.One2many(
        'luumos.shopify.market', 'luumos_shopify_instance_id', string='Shopify Markets',
    )
    discount_ids = fields.One2many(
        'luumos.shopify.discount', 'luumos_shopify_instance_id', string='Shopify Discounts',
    )
    tax_mapping_ids = fields.One2many(
        'luumos.shopify.tax.mapping', 'luumos_shopify_instance_id', string='Tax Mappings',
    )
    luumos_shopify_country_tax_ids = fields.One2many(
        'luumos.shopify.country.tax', 'luumos_shopify_instance_id', string='Country Taxes',
    )
    luumos_shopify_fallback_tax_id = fields.Many2one(
        'account.tax', string='Fallback Tax',
        domain="[('type_tax_use', '=', 'sale')]",
        copy=False,
        help='For an order line Shopify charged no tax on, whose ship-to '
             'country has no row in Country Taxes either. This comes before the '
             'product\'s own default tax. Leave empty to fall through to the product tax.',
    )
    webhook_active_count = fields.Integer(
        compute='_luumos_shopify_compute_webhook_counts', string='Active Webhooks',
    )
    webhook_total_count = fields.Integer(
        compute='_luumos_shopify_compute_webhook_counts', string='Total Webhooks',
    )
    luumos_shopify_apply_tax_in_order = fields.Selection(
        [('create_shopify_tax', 'Use the tax Shopify charged (create if missing)'),
         ('odoo_tax', "Odoo's own tax and fiscal-position rules")],
        string='Order Tax Source',
        default='create_shopify_tax',
        copy=False,
        help='How an imported order line gets its tax.\n\n'
             '"Use the tax Shopify charged" (the default) reads the rate AND the tax-inclusion '
             'flag off the Shopify order, then finds the matching Odoo sale tax '
             '— creating one only when nothing matches. When Shopify prices are '
             'tax-inclusive this yields a price-included Odoo tax, so the gross '
             'price imports verbatim and the order total matches Shopify to the '
             'cent with no rounding drift.\n\n'
             '"Odoo\'s own tax rules" keeps the product\'s default sale taxes '
             'remapped by the fiscal position, ignoring what Shopify actually '
             'charged. Use it only when Odoo is the tax authority; expect '
             'per-unit rounding drift on tax-inclusive shops.',
    )
    luumos_shopify_hold_on_tax_mismatch = fields.Boolean(
        string='Hold Orders on Tax Mismatch',
        default=True,
        copy=False,
        help='Every imported order is checked: the tax Odoo '
             'computed is compared against the tax lines Shopify sent, per line '
             'and for the order as a whole. A difference beyond the rounding '
             'budget is always flagged on the order and written to the log.\n\n'
             'When ON (the default) a flagged order is also HELD OUT of the '
             'automatic invoice/payment workflow — it still imports and '
             'confirms, so the goods ship, but no invoice is raised from figures '
             'that do not agree with what the customer was charged. Turn it OFF '
             'to keep invoicing automatically and treat the flag as a report '
             'only.',
    )
    luumos_shopify_auto_subscribe_webhooks = fields.Boolean(
        string='Automatic Webhooks',
        default=False,
        copy=False,
        help='Off (the default): connecting the store subscribes no Shopify '
             'webhooks and the daily repair leaves it alone, so the store '
             'stays quiet until you press "Register Webhooks". On: connecting '
             'subscribes them and the daily repair keeps them in place.',
    )

    _sql_constraints = [
        ('luumos_shopify_shop_domain_uniq',
         'unique(company_id, luumos_shopify_shop_domain)',
         'This Shopify store is already added for this company.'),
    ]

    @api.constrains('luumos_shopify_shop_domain')
    def _luumos_shopify_check_shop_domain(self):
        for rec in self:
            domain = rec.luumos_shopify_shop_domain
            if domain and not LUUMOS_SHOPIFY_SHOP_DOMAIN_RE.match(domain):
                raise ValidationError(_(
                    '"%s" is not a Shopify store address. Use the address that '
                    'ends in .myshopify.com, for example my-shop.myshopify.com. '
                    'Shopify shows it under Settings > Domains.') % domain)

    @api.onchange('luumos_shopify_api_version_id')
    def _luumos_shopify_onchange_api_version_id(self):
        """Picking a fetched version writes it to the effective Char."""
        if self.luumos_shopify_api_version_id:
            self.luumos_shopify_api_version = self.luumos_shopify_api_version_id.handle

    @api.constrains('luumos_shopify_api_version')
    def _luumos_shopify_check_api_version_known(self):
        """Reject a version Shopify never reported for this instance.

        This is the whole point of the feature: a typo or a stale pin
        (e.g. an end-of-life handle) otherwise fails every later GraphQL call
        with an opaque 404/errors. We only enforce once a list has been
        fetched — a fresh instance (or a test) with no fetched rows keeps the
        pre-existing free-text behavior so install is never blocked. A
        *known-but-unsupported* handle is allowed (an admin may deliberately
        run the release candidate); only unknown handles are refused.
        """
        for rec in self:
            versions = rec.luumos_shopify_api_version_ids
            if not versions or not rec.luumos_shopify_api_version:
                continue
            known = versions.mapped('handle')
            if rec.luumos_shopify_api_version not in known:
                raise ValidationError(_(
                    'API version "%(v)s" is not one Shopify reported for %(name)s. '
                    'Fetched versions: %(list)s.'
                ) % {
                    'v': rec.luumos_shopify_api_version,
                    'name': rec.name,
                    'list': ', '.join(sorted(known)) or '—',
                })

    @api.depends('state', 'location_mapping_ids.warehouse_id',
                 'location_mapping_ids.stock_location_id',
                 'payment_gateway_ids.journal_id', 'webhook_subscription_ids.is_active')
    def _luumos_shopify_compute_setup(self):
        Param = self.env['ir.config_parameter'].sudo()
        app = bool(Param.get_param('shopify_connector_by_luumos.oauth_client_id')
                   and Param.get_param('shopify_connector_by_luumos.oauth_client_secret'))
        syncs = any(
            str(Param.get_param(f'shopify_connector_by_luumos.{key}', '')).lower()
            in ('1', 'true')
            for key in LUUMOS_SHOPIFY_SETUP_SYNC_PARAMS)
        stored = self.filtered('id')
        linked = {
            instance.id: count
            for instance, count in self.env['luumos.shopify.external.id'].sudo()._read_group(
                [('luumos_shopify_instance_id', 'in', stored.ids),
                 ('external_type', 'in', ('product', 'variant'))],
                ['luumos_shopify_instance_id'], ['__count'])
        } if stored else {}
        for rec in self:
            gateways = rec.payment_gateway_ids
            steps = {
                'app': app,
                'connected': rec.state in ('active', 'paused'),
                'locations': any(m.warehouse_id or m.stock_location_id
                                 for m in rec.location_mapping_ids),
                'payments': bool(gateways) and all(g.journal_id for g in gateways),
                'products': bool(linked.get(rec.id)),
                'syncs': syncs,
                'webhooks': any(rec.webhook_subscription_ids.mapped('is_active')),
            }
            for step, done in steps.items():
                rec[f'luumos_shopify_setup_{step}'] = done
            done = sum(steps.values())
            rec.luumos_shopify_setup_complete = done == len(LUUMOS_SHOPIFY_SETUP_STEPS)
            rec.luumos_shopify_setup_progress = _('%(done)s of %(total)s done') % {
                'done': done, 'total': len(LUUMOS_SHOPIFY_SETUP_STEPS)}

    def action_luumos_shopify_open_settings(self):
        """Shopify Settings, from a setup step."""
        return self.env['ir.actions.act_window']._for_xml_id(
            'shopify_connector_by_luumos.action_luumos_shopify_settings')

    @api.depends()
    def _luumos_shopify_compute_job_counts(self):
        stored = self.filtered('id')
        counts = self.env['luumos.shopify.job']._luumos_shopify_counts(stored)
        for rec in self:
            rec_counts = counts.get(rec.id, {})
            rec.luumos_shopify_pending_jobs_count = rec_counts.get('waiting', 0)
            rec.luumos_shopify_attention_count = rec_counts.get('attention', 0)

    @api.depends('webhook_subscription_ids.is_active')
    def _luumos_shopify_compute_webhook_counts(self):
        for rec in self:
            subs = rec.webhook_subscription_ids
            rec.webhook_total_count = len(subs)
            rec.webhook_active_count = len(subs.filtered('is_active'))

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if not vals.get('luumos_shopify_webhook_secret'):
                vals['luumos_shopify_webhook_secret'] = secrets.token_urlsafe(32)
            if vals.get('luumos_shopify_shop_domain'):
                vals['luumos_shopify_shop_domain'] = luumos_shopify_normalize_shop_domain(
                    vals['luumos_shopify_shop_domain'])
        return super().create(vals_list)

    def write(self, vals):
        if vals.get('luumos_shopify_shop_domain'):
            vals = dict(vals, luumos_shopify_shop_domain=luumos_shopify_normalize_shop_domain(
                vals['luumos_shopify_shop_domain']))
        return super().write(vals)

    def _luumos_shopify_hmac_secret(self):
        """Return the secret Shopify signs THIS shop's webhooks with.

        CRITICAL: Shopify signs webhooks registered through the Admin API
        (`webhookSubscriptionCreate`) with the APP's client secret (a.k.a. API
        secret key) — an HTTPS webhook subscription has NO field to set a custom
        HMAC key. The random per-instance `luumos_shopify_webhook_secret` (still generated
        for backward compatibility) could therefore NEVER match Shopify's signature, so
        every delivery failed HMAC and 401'd. Verify against the app client
        secret instead. All shops of one custom app share this secret.
        """
        self.ensure_one()
        return self.env['ir.config_parameter'].sudo().get_param(
            'shopify_connector_by_luumos.oauth_client_secret')

    def _luumos_shopify_resolve_endpoint(self, api_version=None):
        """``api_version`` is a minimum for operations newer than the
        instance's version (e.g. requested order edits need 2026-10); the
        instance's own version wins when it is newer."""
        self.ensure_one()
        if not self.luumos_shopify_shop_domain:
            raise UserError(_('Shop domain is not configured on store %s.') % self.name)
        if not self.luumos_shopify_api_version:
            raise UserError(_('API version is not configured on store %s.') % self.name)
        version = max(self.luumos_shopify_api_version, api_version or '')
        return f'https://{self.luumos_shopify_shop_domain}/admin/api/{version}/graphql.json'

    def _luumos_shopify_get_client(self, api_version=None):
        self.ensure_one()
        if self.state != 'active':
            raise UserError(
                _('Store %s is not active (current state: %s).') % (self.name, self.state)
            )
        if not self.luumos_shopify_access_token:
            raise UserError(_('Store %s has no access token. Run the install flow.') % self.name)
        from ..services.graphql_client import ShopifyGraphQLClient
        return ShopifyGraphQLClient(self, api_version=api_version)

    def action_luumos_shopify_open_install(self):
        self.ensure_one()
        Param = self.env['ir.config_parameter'].sudo()
        client_id = Param.get_param('shopify_connector_by_luumos.oauth_client_id')
        if not client_id or not Param.get_param('shopify_connector_by_luumos.oauth_client_secret'):
            raise UserError(_(
                'Add your Shopify app first: its Client ID and Client Secret go '
                'in Shopify > Configuration > Settings, under Shopify App.'
            ))
        if not self.luumos_shopify_shop_domain:
            raise UserError(_('Enter the store\'s myshopify.com address first.'))

        scopes = Param.get_param(
            'shopify_connector_by_luumos.oauth_scopes',
            default='read_products,write_products,write_files,read_inventory,write_inventory,'
                    'read_locations,read_markets,read_orders,write_orders,read_all_orders,'
                    'read_assigned_fulfillment_orders,write_assigned_fulfillment_orders,'
                    'read_merchant_managed_fulfillment_orders,write_merchant_managed_fulfillment_orders,'
                    'read_third_party_fulfillment_orders,write_third_party_fulfillment_orders,'
                    'read_fulfillments,write_fulfillments,'
                    'read_returns,write_returns,'
                    'read_customers,write_customers,'
                    'read_shopify_payments_payouts,'
                    'read_price_rules,read_discounts,'
                    'read_translations,write_translations,'
                    'read_publications,write_publications',
        )

        flow = self.env['luumos.shopify.oauth.flow'].create({
            'luumos_shopify_instance_id': self.id,
            'state_nonce': secrets.token_urlsafe(24),
            'requested_scopes': scopes,
            'expires_at': fields.Datetime.now() + timedelta(minutes=15),
        })

        base_url = Param.get_param('web.base.url', default='').rstrip('/')
        if not base_url:
            raise UserError(_('System parameter web.base.url is not configured.'))
        redirect_uri = f'{base_url}/luumos_shopify/oauth/callback'

        install_url = (
            f'https://{self.luumos_shopify_shop_domain}/admin/oauth/authorize'
            f'?client_id={client_id}'
            f'&scope={scopes}'
            f'&redirect_uri={redirect_uri}'
            f'&state={flow.state_nonce}'
        )
        # Same tab: Shopify asks for approval, then the callback brings the
        # merchant straight back to this store.
        return {
            'type': 'ir.actions.act_url',
            'url': install_url,
            'target': 'self',
        }

    def _luumos_shopify_notify_and_reload(self, title, message, ntype='success'):
        """Show a toast, then reload the form so newly imported data appears
        in the tabs/stat buttons without the user manually pressing F5.
        """
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': title,
                'message': message,
                'type': ntype,
                'sticky': False,
                'next': {'type': 'ir.actions.client', 'tag': 'reload'},
            },
        }

    def action_luumos_shopify_test_connection(self):
        self.ensure_one()
        client = self._luumos_shopify_get_client()
        result = client.execute('{ shop { id name email currencyCode } }')
        shop = (result.get('data') or {}).get('shop') or {}
        if not shop:
            raise UserError(_('Shop query returned no data. Verify the access token.'))
        self.write({
            'luumos_shopify_shop_id': shop.get('id'),
            'luumos_shopify_shop_email': shop.get('email'),
            'luumos_shopify_currency_code': shop.get('currencyCode'),
        })
        return self._luumos_shopify_notify_and_reload(
            title=_('Connection OK'),
            message=_('Connected to %s (%s)') % (shop.get('name'), shop.get('currencyCode')),
        )

    # ------------------------------------------------------------------ #
    #  API-version discovery                                              #
    # ------------------------------------------------------------------ #

    _LUUMOS_SHOPIFY_API_VERSIONS_QUERY = '{ publicApiVersions { handle displayName supported } }'

    def _luumos_shopify_latest_supported_version(self):
        """Newest supported *date-based* handle, or False.

        Ignores "unstable"/RC handles so the suggested default is always a
        stable YYYY-MM version.
        """
        self.ensure_one()
        dated = sorted(
            v.handle for v in self.luumos_shopify_api_version_ids
            if v.supported and _LUUMOS_SHOPIFY_DATED_VERSION_RE.match(v.handle or '')
        )
        return dated[-1] if dated else False

    def _luumos_shopify_sync_api_version_rows(self, nodes):
        """Upsert luumos.shopify.api.version rows from ``publicApiVersions`` nodes.

        Network-free (the caller fetches ``nodes``) so the parse/upsert/prune
        logic is unit-testable offline. Returns a (created, updated, removed)
        tuple. Prunes handles Shopify no longer lists and links the picker to
        the currently effective version when it is present in the fresh list.
        """
        self.ensure_one()
        Version = self.env['luumos.shopify.api.version']
        seen = set()
        created = updated = 0
        for node in nodes or []:
            handle = (node or {}).get('handle')
            if not handle:
                continue
            seen.add(handle)
            vals = {
                'version_display': node.get('displayName') or handle,
                'supported': bool(node.get('supported')),
            }
            existing = Version.search([
                ('luumos_shopify_instance_id', '=', self.id),
                ('handle', '=', handle),
            ], limit=1)
            if existing:
                existing.write(vals)
                updated += 1
            else:
                vals.update({'luumos_shopify_instance_id': self.id, 'handle': handle})
                Version.create(vals)
                created += 1

        stale = self.luumos_shopify_api_version_ids.filtered(lambda v: v.handle not in seen)
        removed = len(stale)
        stale.unlink()

        # Keep the picker pointing at the effective version if it's still listed.
        if self.luumos_shopify_api_version:
            match = self.luumos_shopify_api_version_ids.filtered(
                lambda v: v.handle == self.luumos_shopify_api_version)
            self.luumos_shopify_api_version_id = match[:1].id or False
        return created, updated, removed

    def _luumos_shopify_fetch_api_versions(self):
        """Fetch the shop's advertised Admin API versions and cache them."""
        Log = self.env['luumos.shopify.log']
        for instance in self:
            if instance.state != 'active':
                continue
            client = instance._luumos_shopify_get_client()
            try:
                result = client.execute(instance._LUUMOS_SHOPIFY_API_VERSIONS_QUERY)
            except Exception as exc:
                Log._luumos_shopify_log(
                    instance,
                    summary='API version fetch failed', level='error',
                    direction='inbound', message=str(exc),
                )
                raise
            nodes = (result.get('data') or {}).get('publicApiVersions') or []
            created, updated, removed = instance._luumos_shopify_sync_api_version_rows(nodes)
            instance.message_post(body=_(
                'Fetched Shopify API versions: %(new)d new, %(upd)d updated, '
                '%(rm)d removed. Latest supported: %(latest)s.'
            ) % {
                'new': created, 'upd': updated, 'rm': removed,
                'latest': instance._luumos_shopify_latest_supported_version() or '—',
            })

    def action_luumos_shopify_fetch_api_versions(self):
        self._luumos_shopify_fetch_api_versions()
        return self._luumos_shopify_notify_and_reload(
            title=_('API Versions Fetched'),
            message=_('Open the "API Version" tab and pick a supported version.'),
        )

    def action_luumos_shopify_open_manual_operation_wizard(self):
        """Open the Manual Import / Export wizard for this instance.

        Lets an operator drive any of the queue-backed sync operations
        (order/customer/product/fulfillment/return/refund/stock/metafield/
        payment) by hand — by Shopify GID, date range, or Odoo record —
        instead of waiting for a webhook or cron drain. Every path funnels
        through the same GraphQL-only queue line handlers webhooks use.
        """
        self.ensure_one()
        return {
            'name': _('Manual Import / Export — %s') % self.name,
            'type': 'ir.actions.act_window',
            'res_model': 'luumos.shopify.manual.operation.wizard',
            'view_mode': 'form',
            'target': 'new',
            'context': {'default_luumos_shopify_instance_id': self.id},
        }

    def _luumos_shopify_view_jobs(self, filter_name, title):
        """Open this store's jobs of every queue, with one search filter on."""
        self.ensure_one()
        action = self.env['ir.actions.act_window']._for_xml_id(
            'shopify_connector_by_luumos.action_luumos_shopify_job')
        action['name'] = action['display_name'] = title % self.name
        action['domain'] = [('luumos_shopify_instance_id', '=', self.id)]
        action['context'] = {f'search_default_{filter_name}': 1}
        return action

    def action_luumos_shopify_view_pending_jobs(self):
        return self._luumos_shopify_view_jobs('waiting', _('Waiting — %s'))

    def action_luumos_shopify_view_attention(self):
        return self._luumos_shopify_view_jobs('attention', _('Needs Attention — %s'))

    def action_luumos_shopify_pause(self):
        self.write({'state': 'paused'})
        for rec in self:
            rec.message_post(body=_('Store paused — outbound hooks and crons will skip this store.'))

    def action_luumos_shopify_resume(self):
        for rec in self:
            if rec.state != 'paused':
                continue
            rec.write({'state': 'active'})
            rec.message_post(body=_('Store resumed.'))

    # ------------------------------------------------------------------ #
    #  Webhook subscription lifecycle                                     #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_webhook_endpoint_url(self, topic):
        """Build the public URL Shopify should POST to for a given topic."""
        Param = self.env['ir.config_parameter'].sudo()
        base_url = Param.get_param('web.base.url', default='').rstrip('/')
        if not base_url:
            raise UserError(_('System parameter web.base.url is not configured.'))
        # Ensure the controller can route by family/event from the path.
        family, event = topic.split('/', 1)
        return f'{base_url}/luumos_shopify/webhook/{family}/{event}'

    def _luumos_shopify_register_webhooks(self):
        """Create luumos.shopify.webhook.subscription rows for managed topics and call Shopify."""
        from .luumos_shopify_webhook_subscription import SHOPIFY_MANAGED_TOPICS
        Sub = self.env['luumos.shopify.webhook.subscription']
        for instance in self:
            if instance.state != 'active':
                continue
            existing = {s.topic: s for s in instance.webhook_subscription_ids}
            for topic in SHOPIFY_MANAGED_TOPICS:
                endpoint_url = instance._luumos_shopify_webhook_endpoint_url(topic)
                sub = existing.get(topic)
                if sub:
                    if sub.endpoint_url != endpoint_url:
                        sub.endpoint_url = endpoint_url
                else:
                    sub = Sub.create({
                        'luumos_shopify_instance_id': instance.id,
                        'topic': topic,
                        'endpoint_url': endpoint_url,
                    })
                if not sub.is_active:
                    sub._luumos_shopify_subscribe()

    def _luumos_shopify_reconcile_webhooks(self):
        """Compare expected (managed topics) vs actual (Shopify) and reconverge.

        Called daily by cron and on demand. Shopify can drift away from what
        Odoo believes in three ways, two of which used to be invisible here and
        can silently lose orders for days:

        * the subscription is GONE. Shopify deletes a subscription after ~19
          consecutive delivery failures. Nothing in this module ever cleared
          ``is_active``, so the instance form kept advertising "N Active
          Webhooks" while the store had none. A topic Shopify no longer lists is
          now marked inactive, which makes the ``_luumos_shopify_register_webhooks`` call
          at the end re-subscribe it.
        * the subscription points SOMEWHERE ELSE. We already asked Shopify for
          ``callbackUrl`` and then discarded it, so a stale endpoint (the
          odoo.sh build URL moved, the app moved) survived every reconcile AND
          every "Register Webhooks" click — register only subscribes a topic
          that is not already active, and quietly rewrites the local
          ``endpoint_url`` column so Odoo looks right while Shopify POSTs into
          the void. A callbackUrl that is not the one we expect now forces a
          delete + recreate.
        * the subscription is fine — stamp it verified.

        Both drift cases are written to luumos.shopify.log, so the outage shows up on the
        instance instead of only in the server log.
        """
        from .luumos_shopify_webhook_subscription import (
            SHOPIFY_MANAGED_TOPICS, WEBHOOK_LIST_MIN_VERSION, _topic_to_enum)
        Log = self.env['luumos.shopify.log']
        for instance in self:
            if instance.state != 'active':
                continue
            # An older API version does not know the newer topic enums, so the
            # listing would not show (or reject) those subscriptions.
            client = instance._luumos_shopify_get_client(api_version=WEBHOOK_LIST_MIN_VERSION)
            query = """
                query {
                    webhookSubscriptions(first: 100) {
                        edges {
                            node {
                                id
                                topic
                                endpoint { ... on WebhookHttpEndpoint { callbackUrl } }
                            }
                        }
                    }
                }
            """
            result = client.execute(query)
            edges = (((result.get('data') or {}).get('webhookSubscriptions') or {}).get('edges')) or []
            actual_by_enum = {}
            for edge in edges:
                node = edge.get('node') or {}
                topic_enum = node.get('topic')
                if topic_enum:
                    actual_by_enum[topic_enum] = node

            for topic in SHOPIFY_MANAGED_TOPICS:
                sub = instance.webhook_subscription_ids.filtered(
                    lambda s, t=topic: s.topic == t)[:1]
                if not sub:
                    # No row yet — _luumos_shopify_register_webhooks creates and
                    # subscribes it below.
                    continue

                node = actual_by_enum.get(_topic_to_enum(topic))
                if not node:
                    if sub.is_active or sub.subscription_gid:
                        sub.write({
                            'is_active': False,
                            'subscription_gid': False,
                            'last_error': 'Shopify no longer lists this subscription.',
                        })
                        Log._luumos_shopify_log(
                            instance,
                            summary=_('Webhook missing on Shopify: %s — re-subscribing')
                                    % topic,
                            level='warning', direction='inbound',
                            message=_('Shopify does not list a subscription for this '
                                      'topic any more — it deletes one after roughly 19 '
                                      'consecutive delivery failures. Nothing has been '
                                      'arriving for it.'),
                        )
                    continue

                expected_url = instance._luumos_shopify_webhook_endpoint_url(topic)
                actual_url = (node.get('endpoint') or {}).get('callbackUrl') or ''
                if actual_url != expected_url:
                    # Stale build URL, another app, or a non-HTTP endpoint (the
                    # inline fragment yields no callbackUrl for EventBridge /
                    # PubSub, and ours are always HTTP). Registering would NOT
                    # fix this — it skips topics that are already active — so
                    # force the fresh URL on with a delete + recreate.
                    Log._luumos_shopify_log(
                        instance,
                        summary=_('Webhook callback URL stale: %s — resubscribing')
                                % topic,
                        level='warning', direction='inbound',
                        message=_('Shopify delivers this topic to %(actual)s, but this '
                                  'database answers on %(expected)s.') % {
                            'actual': actual_url or _('a non-HTTP endpoint'),
                            'expected': expected_url,
                        },
                    )
                    # Point the row at Shopify's actual subscription so the
                    # delete lands, and at the current URL so the recreate does.
                    sub.write({
                        'subscription_gid': node.get('id'),
                        'endpoint_url': expected_url,
                    })
                    sub.action_luumos_shopify_resubscribe()
                    continue

                sub.write({
                    'subscription_gid': node.get('id'),
                    'is_active': True,
                    'last_verified_at': fields.Datetime.now(),
                    'last_error': False,
                })

            instance._luumos_shopify_register_webhooks()

    def action_luumos_shopify_register_webhooks(self):
        self._luumos_shopify_register_webhooks()
        return self._luumos_shopify_notify_and_reload(
            title=_('Webhooks Registered'),
            message=_('%d active subscriptions on %s')
                    % (self.webhook_active_count, self.name),
        )

    def action_luumos_shopify_reconcile_webhooks(self):
        self._luumos_shopify_reconcile_webhooks()
        return self.action_luumos_shopify_register_webhooks()

    def _luumos_shopify_resubscribe_all_webhooks(self):
        """Force delete+recreate EVERY managed webhook against the current URL.

        ``_luumos_shopify_register_webhooks`` only (re)subscribes a topic that is not
        already active — so when the callback URL changes (e.g. the odoo.sh
        instance URL changes, or the app moves), an already-active subscription
        keeps its STALE ``callbackUrl`` on Shopify and every event POSTs into the
        void ("N active webhooks" but nothing arrives). This button rebuilds each
        row's endpoint from the current ``web.base.url`` and then unsubscribes +
        re-subscribes on Shopify, so the fresh callback URL actually lands.
        """
        from .luumos_shopify_webhook_subscription import SHOPIFY_MANAGED_TOPICS
        Sub = self.env['luumos.shopify.webhook.subscription']
        for instance in self:
            if instance.state != 'active':
                continue
            # Ensure one row per managed topic, each carrying the current URL.
            existing = {s.topic: s for s in instance.webhook_subscription_ids}
            for topic in SHOPIFY_MANAGED_TOPICS:
                endpoint_url = instance._luumos_shopify_webhook_endpoint_url(topic)
                sub = existing.get(topic)
                if sub:
                    if sub.endpoint_url != endpoint_url:
                        sub.endpoint_url = endpoint_url
                else:
                    Sub.create({
                        'luumos_shopify_instance_id': instance.id,
                        'topic': topic,
                        'endpoint_url': endpoint_url,
                    })
            # Force the fresh callbackUrl onto Shopify: delete + recreate each.
            instance.webhook_subscription_ids.action_luumos_shopify_resubscribe()

    def action_luumos_shopify_resubscribe_all_webhooks(self):
        self._luumos_shopify_resubscribe_all_webhooks()
        return self._luumos_shopify_notify_and_reload(
            title=_('Webhooks Resubscribed'),
            message=_('%d active subscription(s) on %s — fresh callback URLs '
                      'pushed to Shopify.') % (self.webhook_active_count, self.name),
        )

    def action_luumos_shopify_view_webhook_subscriptions(self):
        self.ensure_one()
        return {
            'name': _('Webhook Subscriptions — %s') % self.name,
            'type': 'ir.actions.act_window',
            'res_model': 'luumos.shopify.webhook.subscription',
            'view_mode': 'list,form',
            'domain': [('luumos_shopify_instance_id', '=', self.id)],
            'context': {'default_luumos_shopify_instance_id': self.id},
        }

    # ------------------------------------------------------------------ #
    #  Location import                                                    #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_import_locations(self):
        """Pull Shopify locations into luumos.shopify.location.mapping rows.

        Idempotent — existing rows are updated (name + active flag) but
        their warehouse_id assignment is preserved.
        """
        Mapping = self.env['luumos.shopify.location.mapping']
        Log = self.env['luumos.shopify.log']
        for instance in self:
            if instance.state != 'active':
                continue
            client = instance._luumos_shopify_get_client()
            query = """
                query {
                    locations(first: 100) {
                        edges {
                            node {
                                id
                                name
                                isActive
                                address {
                                    formatted
                                    city
                                    country
                                }
                            }
                        }
                    }
                }
            """
            try:
                result = client.execute(query)
            except Exception as exc:
                Log._luumos_shopify_log(
                    instance,
                    summary='Location import failed', level='error',
                    direction='inbound', message=str(exc),
                )
                raise

            edges = (((result.get('data') or {}).get('locations') or {}).get('edges')) or []
            created = 0
            updated = 0
            for edge in edges:
                node = edge.get('node') or {}
                gid = node.get('id')
                if not gid:
                    continue
                existing = Mapping.search([
                    ('luumos_shopify_instance_id', '=', instance.id),
                    ('luumos_shopify_location_id', '=', gid),
                ], limit=1)
                vals = {
                    'luumos_shopify_location_name': node.get('name') or False,
                    'active': bool(node.get('isActive')),
                }
                if existing:
                    existing.write(vals)
                    updated += 1
                else:
                    vals.update({
                        'luumos_shopify_instance_id': instance.id,
                        'luumos_shopify_location_id': gid,
                        # warehouse_id intentionally left blank — the user
                        # picks the matching Odoo warehouse on the form.
                    })
                    Mapping.create(vals)
                    created += 1

            instance.message_post(
                body=_('Imported %d new location(s), updated %d existing.') % (created, updated)
            )

    def action_luumos_shopify_import_locations(self):
        self._luumos_shopify_import_locations()
        return self._luumos_shopify_notify_and_reload(
            title=_('Locations Imported'),
            message=_('Check the Locations tab — review and reassign warehouses as needed.'),
        )

    # ------------------------------------------------------------------ #
    #  Market import                                                       #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_import_markets(self):
        """Pull Shopify Markets into luumos.shopify.market rows.

        Mirrors each market with its name, primary flag, enabled flag, and
        the list of countries assigned to its regions. The pricelist mapping
        on each market is left to the user (next-step feature).
        Idempotent: existing rows are updated (region countries refreshed),
        the user's pricelist assignment is preserved.
        """
        Market = self.env['luumos.shopify.market']
        Country = self.env['res.country']
        Log = self.env['luumos.shopify.log']

        for instance in self:
            if instance.state != 'active':
                continue
            client = instance._luumos_shopify_get_client()
            query = """
                query {
                    markets(first: 50) {
                        edges {
                            node {
                                id
                                name
                                handle
                                primary
                                enabled
                                regions(first: 50) {
                                    edges {
                                        node {
                                            __typename
                                            ... on MarketRegionCountry {
                                                code
                                            }
                                        }
                                    }
                                }
                            }
                        }
                    }
                }
            """
            try:
                result = client.execute(query)
            except Exception as exc:
                Log._luumos_shopify_log(
                    instance,
                    summary='Market import failed', level='error',
                    direction='inbound', message=str(exc),
                )
                raise

            edges = (((result.get('data') or {}).get('markets') or {}).get('edges')) or []
            created = 0
            updated = 0
            for edge in edges:
                node = edge.get('node') or {}
                gid = node.get('id')
                if not gid:
                    continue

                # Resolve countries by ISO code.
                region_codes = []
                for region_edge in (((node.get('regions') or {}).get('edges')) or []):
                    region_node = region_edge.get('node') or {}
                    if region_node.get('__typename') == 'MarketRegionCountry':
                        code = region_node.get('code')
                        if code:
                            region_codes.append(code)
                country_recs = Country.search([('code', 'in', region_codes)]) if region_codes else Country.browse()

                vals = {
                    'name': node.get('name') or 'Unnamed Market',
                    'handle': node.get('handle') or False,
                    'is_primary': bool(node.get('primary')),
                    'is_enabled': bool(node.get('enabled')),
                    'region_country_ids': [(6, 0, country_recs.ids)],
                }
                existing = Market.with_context(active_test=False).search([
                    ('luumos_shopify_instance_id', '=', instance.id),
                    ('luumos_shopify_market_id', '=', gid),
                ], limit=1)
                if existing:
                    existing.write(vals)
                    updated += 1
                else:
                    vals.update({
                        'luumos_shopify_instance_id': instance.id,
                        'luumos_shopify_market_id': gid,
                    })
                    Market.create(vals)
                    created += 1

            instance.message_post(
                body=_('Imported %d new market(s), updated %d existing.') % (created, updated)
            )

    def action_luumos_shopify_import_markets(self):
        self._luumos_shopify_import_markets()
        return self._luumos_shopify_notify_and_reload(
            title=_('Markets Imported'),
            message=_('Check the Markets tab. Pricelist assignment is the next step.'),
        )

    # ------------------------------------------------------------------ #
    #  Discount import                                                     #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_import_discounts(self):
        """Pull Shopify discounts into luumos.shopify.discount rows.

        One-way: Shopify is the master. Every discount the shop has — code and
        automatic alike — is mirrored so Records > Discounts answers "what
        discounts do we have?" without opening the Shopify admin. Nothing is
        pushed back; creating a discount from Odoo is a later step.

        Idempotent by GID: a re-run refreshes the rows it already has, adds the
        new ones, and leaves nothing behind. A discount DELETED in Shopify is
        archived here rather than unlinked, so a row another record points at
        does not vanish.
        """
        Discount = self.env['luumos.shopify.discount']
        Log = self.env['luumos.shopify.log']

        for instance in self:
            if instance.state != 'active':
                continue
            client = instance._luumos_shopify_get_client()

            nodes = []
            # NOT named `cursor`: Odoo's `_()` scans the calling frame for a
            # local called `cr` or `cursor` to find the database cursor, and a
            # Shopify cursor string there makes the first translated message in
            # this method raise (tools/translate.py:_get_cr).
            after_cursor = False
            for _page in range(DISCOUNT_MAX_PAGES):
                variables = {
                    'first': DISCOUNT_PAGE_SIZE, 'after': after_cursor or None,
                }
                try:
                    result = client.execute(DISCOUNTS_READ, variables)
                except Exception as exc:
                    Log._luumos_shopify_log(
                        instance,
                        summary='Discount import failed', level='error',
                        direction='inbound', message=str(exc),
                    )
                    raise
                connection = ((result.get('data') or {}).get('discountNodes')) or {}
                nodes.extend(connection.get('nodes') or [])
                page_info = connection.get('pageInfo') or {}
                if not page_info.get('hasNextPage'):
                    break
                after_cursor = page_info.get('endCursor')
                if not after_cursor:
                    # hasNextPage without a cursor would loop forever on page 1.
                    break
            else:
                _logger.warning(
                    'shopify_connector_by_luumos: discount import stopped at the %d-page '
                    'cap for instance %s — some discounts may be missing.',
                    DISCOUNT_MAX_PAGES, instance.display_name,
                )

            created = 0
            updated = 0
            seen = Discount.browse()
            for node in nodes:
                vals = Discount._luumos_shopify_discount_vals(node)
                if not vals:
                    continue
                gid = node.get('id')
                existing = Discount.with_context(active_test=False).search([
                    ('luumos_shopify_instance_id', '=', instance.id),
                    ('luumos_shopify_discount_id', '=', gid),
                ], limit=1)
                if existing:
                    # A discount that had been archived and is back in Shopify
                    # becomes visible again.
                    existing.write(dict(vals, active=True))
                    updated += 1
                    seen |= existing
                else:
                    vals.update({
                        'luumos_shopify_instance_id': instance.id,
                        'luumos_shopify_discount_id': gid,
                    })
                    seen |= Discount.create(vals)
                    created += 1

            # Anything Shopify no longer returns is gone from the shop.
            stale = Discount.search([
                ('luumos_shopify_instance_id', '=', instance.id),
                ('id', 'not in', seen.ids),
            ])
            if stale:
                stale.write({'active': False})

            instance.message_post(
                body=_('Imported %d new discount(s), updated %d existing, '
                       'archived %d no longer in Shopify.')
                % (created, updated, len(stale))
            )

    def action_luumos_shopify_import_discounts(self):
        self._luumos_shopify_import_discounts()
        return self._luumos_shopify_notify_and_reload(
            title=_('Discounts Imported'),
            message=_('Check the Discounts tab, or Records > Discounts.'),
        )

    # ------------------------------------------------------------------ #
    #  Metafield-definition import                                        #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_import_metafield_definitions(self):
        """Pull metafield definitions from Shopify into luumos.shopify.metafield.mapping rows.

        Definitions are fetched per ownerType (PRODUCT, PRODUCTVARIANT, CUSTOMER, ORDER).
        Imported rows are created INACTIVE — the user picks the matching Odoo Field,
        then ticks Active to enable sync.

        Idempotent: re-running adds new definitions without disturbing existing rows.
        """
        from .luumos_shopify_metafield_mapping import SHOPIFY_OWNER_TYPE_TO_MODEL, METAFIELD_TYPES
        Mapping = self.env['luumos.shopify.metafield.mapping']
        Log = self.env['luumos.shopify.log']
        valid_types = {t[0] for t in METAFIELD_TYPES}

        for instance in self:
            if instance.state != 'active':
                continue
            client = instance._luumos_shopify_get_client()
            created = 0
            updated = 0
            for owner_type, odoo_model in SHOPIFY_OWNER_TYPE_TO_MODEL.items():
                query = """
                    query getMetafieldDefinitions($ownerType: MetafieldOwnerType!) {
                        metafieldDefinitions(first: 100, ownerType: $ownerType) {
                            edges {
                                node {
                                    id namespace key name
                                    type { name }
                                    ownerType
                                }
                            }
                        }
                    }
                """
                try:
                    result = client.execute(query, {'ownerType': owner_type})
                except Exception as exc:
                    Log._luumos_shopify_log(
                        instance,
                        summary=f'Metafield-definition import failed for {owner_type}',
                        level='error', direction='inbound', message=str(exc),
                    )
                    continue

                edges = (((result.get('data') or {}).get('metafieldDefinitions') or {}).get('edges')) or []
                for edge in edges:
                    node = edge.get('node') or {}
                    ns = node.get('namespace') or 'custom'
                    key = node.get('key')
                    if not key:
                        continue
                    type_name = ((node.get('type') or {}).get('name')) or 'single_line_text_field'
                    metafield_type = type_name if type_name in valid_types else 'single_line_text_field'

                    # active_test=False so we also see rows the user (or a
                    # prior import) left inactive — otherwise the unique
                    # constraint trips on the create branch below.
                    existing = Mapping.with_context(active_test=False).search([
                        ('luumos_shopify_instance_id', '=', instance.id),
                        ('odoo_model', '=', odoo_model),
                        ('metafield_namespace', '=', ns),
                        ('metafield_key', '=', key),
                    ], limit=1)
                    vals = {
                        'name': node.get('name') or f'{ns}.{key}',
                        'metafield_type': metafield_type,
                    }
                    if existing:
                        existing.write(vals)
                        updated += 1
                    else:
                        vals.update({
                            'luumos_shopify_instance_id': instance.id,
                            'odoo_model': odoo_model,
                            'metafield_namespace': ns,
                            'metafield_key': key,
                            'direction': 'pull',
                            'active': False,
                        })
                        Mapping.create(vals)
                        created += 1

            instance.message_post(
                body=_('Imported %d new metafield definition(s), updated %d existing. '
                       'Assign Odoo Field on each row, then activate.')
                % (created, updated),
            )

    def action_luumos_shopify_import_metafield_definitions(self):
        self._luumos_shopify_import_metafield_definitions()
        return self._luumos_shopify_notify_and_reload(
            title=_('Metafield Definitions Imported'),
            message=_('Check the Metafield Mappings tab. Pick the Odoo Field and tick Active for each.'),
        )

    # ------------------------------------------------------------------ #
    #  Payment-gateway import                                             #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_import_payment_gateways(self, sample_size=50):
        """Discover payment gateways used by recent orders.

        Shopify doesn't expose a 'list all gateways' query — gateways are
        order-bound. We fetch the most recent orders' paymentGatewayNames
        arrays and dedup. Re-runnable; existing rows are not modified.
        """
        Gateway = self.env['luumos.shopify.payment.gateway']
        Log = self.env['luumos.shopify.log']

        for instance in self:
            if instance.state != 'active':
                continue
            client = instance._luumos_shopify_get_client()
            query = """
                query recentOrderGateways($first: Int!) {
                    orders(first: $first, sortKey: CREATED_AT, reverse: true) {
                        edges { node { paymentGatewayNames } }
                    }
                }
            """
            try:
                result = client.execute(query, {'first': sample_size})
            except Exception as exc:
                Log._luumos_shopify_log(
                    instance,
                    summary='Payment-gateway import failed', level='error',
                    direction='inbound', message=str(exc),
                )
                raise

            edges = (((result.get('data') or {}).get('orders') or {}).get('edges')) or []
            seen_codes = set()
            for edge in edges:
                node = edge.get('node') or {}
                for gateway in (node.get('paymentGatewayNames') or []):
                    if gateway:
                        seen_codes.add(gateway)

            existing_codes = set(
                Gateway.search([
                    ('luumos_shopify_instance_id', '=', instance.id),
                ]).mapped('luumos_shopify_gateway_code')
            )
            new_codes = seen_codes - existing_codes
            for code in sorted(new_codes):
                Gateway.create({
                    'luumos_shopify_instance_id': instance.id,
                    'luumos_shopify_gateway_code': code,
                    'name': code.replace('_', ' ').title(),
                })
            instance.message_post(
                body=_('Discovered %d new gateway(s) from %d recent orders. '
                       'Assign Payment Method Line + Journal on each row.')
                % (len(new_codes), len(edges)),
            )

    def action_luumos_shopify_discover_tax_mappings(self):
        """Open the tax-mapping discovery wizard on this instance.

        A Python action rather than an ``%(...)d`` reference in the view,
        because the wizard's window action is declared in a data file that
        loads AFTER this view — the XML reference would not resolve.
        """
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': _('Discover Tax Mappings'),
            'res_model': 'luumos.shopify.tax.discovery.wizard',
            'view_mode': 'form',
            'target': 'new',
            'context': {'default_luumos_shopify_instance_id': self.id},
        }

    def action_luumos_shopify_import_payment_gateways(self):
        self._luumos_shopify_import_payment_gateways()
        return self._luumos_shopify_notify_and_reload(
            title=_('Payment Gateways Imported'),
            message=_('Check the Payment Gateways tab. Configure each gateway\'s journal and payment method.'),
        )

    # ------------------------------------------------------------------ #
    #  Catalog migration import (Shopify → Odoo, match-only)              #
    # ------------------------------------------------------------------ #

    _SHOPIFY_PRODUCTS_QUERY = """
        query catalogPage($cursor: String, $query: String) {
            products(first: 50, after: $cursor, query: $query) {
                edges {
                    cursor
                    node {
                        id
                        title
                        handle
                        status
                        vendor
                        productType
                        tags
                        variants(first: 100) {
                            edges {
                                node {
                                    id
                                    title
                                    sku
                                    barcode
                                    price
                                    inventoryItem { id }
                                }
                            }
                        }
                    }
                }
                pageInfo {
                    hasNextPage
                    endCursor
                }
            }
        }
    """

    def _luumos_shopify_import_products(self):
        """Migration import: match Shopify variants against existing Odoo
        product.product records by the configured match field. Match-only —
        unmatched variants are NOT auto-created.

        Sets luumos_shopify_external_id (and inventory_item_id) on matched
        variants. Sets template-level luumos_shopify_external_id when all
        matched variants of a template point to the same Shopify product.
        """
        Log = self.env['luumos.shopify.log']

        for instance in self:
            if instance.state != 'active':
                continue
            client = instance._luumos_shopify_get_client()
            match_field = instance.luumos_shopify_product_match_field

            stats = {
                'luumos_shopify_products_seen': 0,
                'luumos_shopify_variants_seen': 0,
                'matched': 0,
                'already_linked': 0,
                'conflicts': 0,
                'skipped_no_key': 0,
                'skipped_no_match': 0,
            }
            template_assignments = {}  # odoo_template_id -> set(luumos_shopify_product_gids)

            cursor = None
            page = 0
            while True:
                page += 1
                try:
                    # Match ACTIVE Shopify products only (migration links live
                    # catalog to Odoo by SKU; draft/archived are excluded).
                    result = client.execute(
                        self._SHOPIFY_PRODUCTS_QUERY,
                        {'cursor': cursor, 'query': 'status:active'},
                    )
                except Exception as exc:
                    Log._luumos_shopify_log(
                        instance,
                        summary=f'Product import aborted at page {page}',
                        level='error', direction='inbound', message=str(exc),
                    )
                    raise

                products_data = (result.get('data') or {}).get('products') or {}
                edges = products_data.get('edges') or []

                for product_edge in edges:
                    product_node = product_edge.get('node') or {}
                    luumos_shopify_product_gid = product_node.get('id')
                    if not luumos_shopify_product_gid:
                        continue
                    stats['luumos_shopify_products_seen'] += 1

                    variant_edges = ((product_node.get('variants') or {}).get('edges')) or []
                    for variant_edge in variant_edges:
                        variant_node = variant_edge.get('node') or {}
                        stats['luumos_shopify_variants_seen'] += 1
                        instance._luumos_shopify_match_variant(
                            variant_node, luumos_shopify_product_gid,
                            match_field, stats, template_assignments, Log,
                        )

                page_info = products_data.get('pageInfo') or {}
                if not page_info.get('hasNextPage'):
                    break
                cursor = page_info.get('endCursor')

            instance._luumos_shopify_link_matched_templates(template_assignments, Log)

            summary = (
                f'Products seen: {stats["luumos_shopify_products_seen"]} / '
                f'Variants seen: {stats["luumos_shopify_variants_seen"]} / '
                f'Newly matched: {stats["matched"]} / '
                f'Already linked: {stats["already_linked"]} / '
                f'Conflicts: {stats["conflicts"]} / '
                f'Skipped (no {match_field}): {stats["skipped_no_key"]} / '
                f'Skipped (no Odoo match): {stats["skipped_no_match"]}'
            )
            instance.write({
                'luumos_shopify_last_product_import_at': fields.Datetime.now(),
                'luumos_shopify_last_product_import_summary': summary,
            })
            instance.message_post(body=_('Link existing products — %s') % summary)

    def _luumos_shopify_link_matched_templates(self, template_assignments, Log):
        """Template-level linking pass: if all matched variants of a template
        point to the same Shopify product, link the template too."""
        Template = self.env['product.template'].sudo()
        for template_id, gid_set in template_assignments.items():
            if len(gid_set) != 1:
                Log._luumos_shopify_log(
                    self,
                    summary=f'Template {template_id}: matched variants point to '
                            f'{len(gid_set)} different Shopify products — '
                            f'template-level link skipped',
                    level='warning', direction='inbound',
                )
                continue
            only_gid = next(iter(gid_set))
            template = Template.browse(template_id)
            if not template.exists():
                continue
            if not template.luumos_shopify_external_id:
                template.write({
                    'luumos_shopify_external_id': only_gid,
                    'luumos_shopify_instance_id': self.id,
                })
                template._luumos_shopify_stamp_sync()
            elif template.luumos_shopify_external_id != only_gid:
                Log._luumos_shopify_log(
                    self,
                    summary=f'Template {template.name} already linked to a '
                            f'different Shopify product '
                            f'({template.luumos_shopify_external_id}) — kept existing',
                    level='warning', direction='inbound',
                )
            elif not template.luumos_shopify_initial_sync_date:
                template._luumos_shopify_stamp_sync()

    def _luumos_shopify_match_variant(self, variant_node, luumos_shopify_product_gid,
                               match_field, stats, template_assignments, Log):
        """Match one Shopify variant against an existing Odoo product.product.

        Mutates `stats` and `template_assignments` in-place rather than
        returning data; called per variant by the import loop.
        """
        Variant = self.env['product.product'].sudo()
        luumos_shopify_variant_gid = variant_node.get('id')
        luumos_shopify_inventory_item_gid = ((variant_node.get('inventoryItem') or {}).get('id')) or False

        # Pull the matching key from the right Shopify field.
        if match_field == 'default_code':
            key = (variant_node.get('sku') or '').strip()
        else:
            key = (variant_node.get('barcode') or '').strip()
        if not key:
            stats['skipped_no_key'] += 1
            return

        # Lookup Odoo variants by configured field. We compare on the actual
        # Odoo field (default_code or barcode) rather than the match_field
        # variable name to keep the search domain explicit.
        domain = [(match_field, '=', key)]
        candidates = Variant.search(domain, limit=2)
        if not candidates:
            stats['skipped_no_match'] += 1
            return
        if len(candidates) > 1:
            Log._luumos_shopify_log(
                self,
                summary=f'Multiple Odoo variants with {match_field}={key!r} — '
                        f'using id={candidates[0].id}',
                level='warning', direction='inbound',
            )
        odoo_variant = candidates[0]

        # Conflict policy: never overwrite a different existing GID.
        existing_gid = odoo_variant.luumos_shopify_external_id
        if existing_gid and existing_gid != luumos_shopify_variant_gid:
            stats['conflicts'] += 1
            Log._luumos_shopify_log(
                self,
                summary=f'Conflict on {match_field}={key!r}: Odoo variant '
                        f'{odoo_variant.id} is already linked to '
                        f'{existing_gid}, Shopify says {luumos_shopify_variant_gid} — '
                        f'kept existing link',
                level='warning', direction='inbound',
            )
            return
        if existing_gid == luumos_shopify_variant_gid:
            stats['already_linked'] += 1
            # Links made before the sync stamps existed: fill them in once.
            if not odoo_variant.luumos_shopify_initial_sync_date:
                odoo_variant._luumos_shopify_stamp_sync()
        else:
            odoo_variant.write({
                'luumos_shopify_external_id': luumos_shopify_variant_gid,
                'luumos_shopify_inventory_item_id': luumos_shopify_inventory_item_gid,
            })
            odoo_variant._luumos_shopify_stamp_sync()
            stats['matched'] += 1

        # Track which Shopify product the variants resolved to, for the
        # template-link pass at the end.
        template_assignments.setdefault(
            odoo_variant.product_tmpl_id.id, set()
        ).add(luumos_shopify_product_gid)

    def action_luumos_shopify_import_products(self):
        self._luumos_shopify_import_products()
        return self._luumos_shopify_notify_and_reload(
            title=_('Products Linked'),
            message=self.luumos_shopify_last_product_import_summary or _('See chatter for details.'),
        )

    # ------------------------------------------------------------------ #
    #  Bulk backfill (Shopify → Odoo, async server-side export)           #
    # ------------------------------------------------------------------ #

    _LUUMOS_SHOPIFY_BACKFILL_PAGE_SIZE = {'customer': 100, 'product': 250}

    @api.constrains('luumos_shopify_backfill_limit')
    def _luumos_shopify_check_backfill_limit(self):
        for instance in self:
            if instance.luumos_shopify_backfill_limit < 1:
                raise ValidationError(_(
                    'Records per Run must be at least 1 (store %s).'
                ) % instance.name)

    def _luumos_shopify_backfill_limit_reached(self, count, dry_run=False):
        """True once a real run has handled the per-click record limit.

        Previews are not capped: they write nothing and stay inside the time
        budget, and the point of a preview is the whole picture.
        """
        return (not dry_run and bool(self.luumos_shopify_backfill_limit)
                and count >= self.luumos_shopify_backfill_limit)

    def _luumos_shopify_backfill_stop_note(self, started, limit_hit, remaining, unit):
        """The "stopped, run again" tail of an order-family summary."""
        if limit_hit:
            reason = f'at the limit of {self.luumos_shopify_backfill_limit} records per run'
        else:
            reason = f'after {int(time.monotonic() - started)}s'
        return (f' / STOPPED {reason} — {remaining} {unit}(s) not yet processed, '
                f'run again to continue')

    def _luumos_shopify_backfill_paged(self, kind, query, connection, cursor_field,
                              queue_model, topic, body_of, skip_linked_type=None):
        """Enqueue at most `luumos_shopify_backfill_limit` Shopify records of one kind.

        Walks the connection with cursor pagination from the cursor stored on
        the instance, creates one inbound queue line per record under a single
        `bulk` header, saves the cursor and returns the summary. The queue
        drains them like any other inbound line. A run that reaches the last
        page clears the cursor, so the next click starts over.

        ``skip_linked_type`` (e.g. 'customer'): a record whose GID is already
        linked to an active Odoo record of that mapping type is not enqueued.
        A finished line no longer deduplicates a new one, so without this a
        second pass re-imports every record of the first.
        """
        self.ensure_one()
        from .mixins.luumos_shopify_queue_constants import PRIORITY_BULK

        if self.state != 'active':
            raise UserError(
                _('Store %s is not active (state: %s) — cannot start an import.')
                % (self.name, self.state)
            )
        limit = self.luumos_shopify_backfill_limit
        page_max = self._LUUMOS_SHOPIFY_BACKFILL_PAGE_SIZE[kind]
        client = self._luumos_shopify_get_client()
        Line = self.env[queue_model + '.line'].sudo()
        queue = None
        # NOT named `cursor`: `_()` takes a frame-local `cursor` for the db cursor.
        resume_from = getattr(self, cursor_field) or None
        after = resume_from
        seen = enqueued = skipped = 0
        finished = False
        while seen < limit:
            result = client.execute(
                query, {'first': min(page_max, limit - seen), 'after': after})
            page = (result.get('data') or {}).get(connection) or {}
            edges = page.get('edges') or []
            linked = (self._luumos_shopify_linked_gids(
                skip_linked_type,
                [(e.get('node') or {}).get('id') for e in edges])
                if skip_linked_type else set())
            for edge in edges:
                node = edge.get('node') or {}
                gid = node.get('id')
                if not gid:
                    continue
                seen += 1
                if gid in linked:
                    skipped += 1
                    continue
                if queue is None:
                    queue = self.env[queue_model].sudo().create({
                        'luumos_shopify_instance_id': self.id,
                        'trigger_source': 'bulk',
                    })
                line = Line._luumos_shopify_enqueue(
                    self,
                    direction='inbound',
                    external_id=gid,
                    payload={'topic': topic, 'body': body_of(node)},
                    priority=PRIORITY_BULK,
                    trigger_source='bulk',
                    estimated_cost=1,
                    queue=queue,
                )
                if line:
                    enqueued += 1
            page_info = page.get('pageInfo') or {}
            next_after = page_info.get('endCursor')
            if not page_info.get('hasNextPage') or not next_after:
                finished = True
                break
            after = next_after
        if queue is not None and not queue.line_ids:
            queue.unlink()

        self.write({cursor_field: False if finished else after})
        summary = _('%(kind)s import: %(seen)d %(kind_l)s(s) read from Shopify, '
                    '%(enqueued)d import line(s) enqueued.',
                    kind=kind.capitalize(), kind_l=kind, seen=seen, enqueued=enqueued)
        if skip_linked_type:
            summary += ' ' + _('%d already linked to an Odoo record — skipped.') % skipped
        if resume_from:
            summary += ' ' + _('Continued from the previous run.')
        if finished:
            summary += ' ' + _('Reached the last %s — the next run starts over.') % kind
        else:
            summary += ' ' + _('Stopped at the limit of %d per run — run again to '
                               'continue.') % limit
        self.env['luumos.shopify.log']._luumos_shopify_log(
            self, summary=summary, level='info', direction='inbound',
        )
        self.message_post(body=summary)
        return summary

    def _luumos_shopify_linked_gids(self, external_type, gids):
        """Subset of ``gids`` linked on this instance to an existing, active record."""
        gids = [g for g in gids if g]
        if not gids:
            return set()
        Mapping = self.env['luumos.shopify.external.id'].sudo()
        links = Mapping.search([
            ('luumos_shopify_instance_id', '=', self.id),
            ('external_type', '=', external_type),
            ('external_id', 'in', gids),
        ])
        linked = set()
        for res_model, model_links in links.grouped('res_model').items():
            if res_model not in self.env:
                continue
            Model = self.env[res_model].sudo()
            alive = set(Model.browse(model_links.mapped('res_id')).exists().filtered(
                lambda r: r.active if 'active' in r._fields else True).ids)
            linked.update(link.external_id for link in model_links if link.res_id in alive)
        return linked

    def action_luumos_shopify_bulk_backfill_products(self):
        """Enqueue the next batch of Shopify products for import.

        One click handles at most `luumos_shopify_backfill_limit` products and resumes
        where the previous click stopped. Product lines re-fetch the product
        by GID when they drain, so only the id is enqueued.
        """
        self.ensure_one()
        from ..services.graphql_ops.bulk import PRODUCT_BACKFILL_PAGE_QUERY
        summary = self._luumos_shopify_backfill_paged(
            'product', PRODUCT_BACKFILL_PAGE_QUERY, 'products',
            'luumos_shopify_product_backfill_cursor', 'luumos.shopify.product.queue',
            'products/bulk_backfill', lambda node: {'id': node['id']})
        return self._luumos_shopify_notify_and_reload(
            title=_('Product Import'), message=summary)

    def action_luumos_shopify_reset_product_backfill_cursor(self):
        self.ensure_one()
        self.write({'luumos_shopify_product_backfill_cursor': False})

    # ------------------------------------------------------------------ #
    #  Customer migration import (match existing Odoo contacts)            #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_import_customers(self):
        """Migration import: match Shopify customers against existing Odoo
        res.partner records by the configured match field (email / phone).
        Match-only — unmatched Shopify customers are NOT auto-created.

        Sets luumos_shopify_external_id (the Customer GID) + luumos_shopify_instance_id on the
        matched partner and writes the luumos.shopify.external.id('customer') mapping so
        later syncs resolve the pair. Never overwrites a different existing GID.
        The mirror of `_luumos_shopify_import_products` for contacts.
        """
        from ..services.graphql_ops.customer import CUSTOMERS_MIGRATION_QUERY
        Log = self.env['luumos.shopify.log']

        for instance in self:
            if instance.state != 'active':
                continue
            client = instance._luumos_shopify_get_client()
            match_field = instance.luumos_shopify_customer_match_field

            stats = {
                'customers_seen': 0,
                'matched': 0,
                'already_linked': 0,
                'conflicts': 0,
                'skipped_no_key': 0,
                'skipped_no_match': 0,
                'skipped_ambiguous': 0,
            }

            cursor = None
            page = 0
            while True:
                page += 1
                try:
                    result = client.execute(
                        CUSTOMERS_MIGRATION_QUERY, {'cursor': cursor},
                    )
                except Exception as exc:
                    Log._luumos_shopify_log(
                        instance,
                        summary=f'Customer import aborted at page {page}',
                        level='error', direction='inbound', message=str(exc),
                    )
                    raise

                customers_data = (result.get('data') or {}).get('customers') or {}
                edges = customers_data.get('edges') or []
                for edge in edges:
                    node = edge.get('node') or {}
                    if not node.get('id'):
                        continue
                    stats['customers_seen'] += 1
                    instance._luumos_shopify_match_customer(node, match_field, stats, Log)

                page_info = customers_data.get('pageInfo') or {}
                if not page_info.get('hasNextPage'):
                    break
                cursor = page_info.get('endCursor')

            summary = (
                f'Customers seen: {stats["customers_seen"]} / '
                f'Newly matched: {stats["matched"]} / '
                f'Already linked: {stats["already_linked"]} / '
                f'Conflicts: {stats["conflicts"]} / '
                f'Skipped (no {match_field}): {stats["skipped_no_key"]} / '
                f'Skipped (no Odoo match): {stats["skipped_no_match"]} / '
                f'Skipped (ambiguous): {stats["skipped_ambiguous"]}'
            )
            instance.write({
                'luumos_shopify_last_customer_import_at': fields.Datetime.now(),
                'luumos_shopify_last_customer_import_summary': summary,
            })
            instance.message_post(body=_('Link existing customers — %s') % summary)

    def _luumos_shopify_match_customer(self, node, match_field, stats, Log):
        """Match one Shopify customer against an existing top-level Odoo partner.

        Mutates `stats` in-place rather than returning data; called per customer
        by the import loop. Restricted to top-level partners
        (``parent_id = False``) so an address child that inherited its parent's
        email is never mistaken for the customer. Ambiguous keys (more than one
        matching contact) are logged and skipped — never guessed.
        """
        Partner = self.env['res.partner'].sudo()
        Mapper = self.env['luumos.shopify.external.id'].sudo()
        customer_gid = node.get('id')

        # Pull the match key from the right Shopify field.
        if match_field == 'phone':
            key = (node.get('phone') or '').strip()
            domain = [('phone', '=', key), ('parent_id', '=', False)]
        else:
            key = (node.get('email') or '').strip()
            domain = [('email', '=ilike', key), ('parent_id', '=', False)]
        if not key:
            stats['skipped_no_key'] += 1
            return
        # A company's own partner, an internal user or an employee is never a
        # Shopify customer.
        domain.append(('id', 'not in', list(Partner._luumos_shopify_protected_partner_ids())))

        candidates = Partner.search(domain, limit=2)
        if not candidates:
            stats['skipped_no_match'] += 1
            return
        if len(candidates) > 1:
            # Ambiguous — more than one Odoo contact carries this key. Never
            # guess which is the customer; log and skip (safer than a mislink).
            stats['skipped_ambiguous'] += 1
            Log._luumos_shopify_log(
                self,
                summary=f'Ambiguous {match_field}={key!r}: {len(candidates)} '
                        f'Odoo contacts match — skipped (link manually)',
                level='warning', direction='inbound',
            )
            return
        partner = candidates[0]

        # Conflict policy: never overwrite a different existing GID.
        existing_gid = partner.luumos_shopify_external_id
        if existing_gid and existing_gid != customer_gid:
            stats['conflicts'] += 1
            Log._luumos_shopify_log(
                self,
                summary=f'Conflict on {match_field}={key!r}: Odoo partner '
                        f'{partner.id} is already linked to {existing_gid}, '
                        f'Shopify says {customer_gid} — kept existing link',
                level='warning', direction='inbound',
            )
            return
        if existing_gid == customer_gid:
            stats['already_linked'] += 1
            # Links made before the sync stamps existed: fill them in once.
            if not partner.luumos_shopify_initial_sync_date:
                partner._luumos_shopify_stamp_sync()
        else:
            partner.write({
                'luumos_shopify_external_id': customer_gid,
                'luumos_shopify_instance_id': self.id,
            })
            partner._luumos_shopify_stamp_sync()
            stats['matched'] += 1
        # Upsert the external-id mapping (idempotent) so the pair resolves both
        # ways even when only the denormalised marker had been set before.
        Mapper._luumos_shopify_set(self, partner, 'customer', customer_gid)

    def action_luumos_shopify_import_customers(self):
        self._luumos_shopify_import_customers()
        return self._luumos_shopify_notify_and_reload(
            title=_('Customers Linked'),
            message=self.luumos_shopify_last_customer_import_summary or _('See chatter for details.'),
        )

    def action_luumos_shopify_bulk_backfill_customers(self):
        """Enqueue the next batch of Shopify customers for import.

        One click handles at most `luumos_shopify_backfill_limit` customers and resumes
        where the previous click stopped. Each page carries the same fields the
        bulk export did, so the row IS the import body and the customer
        handler imports without a per-customer re-fetch.
        """
        self.ensure_one()
        from ..services.graphql_ops.bulk import CUSTOMER_BACKFILL_PAGE_QUERY
        summary = self._luumos_shopify_backfill_paged(
            'customer', CUSTOMER_BACKFILL_PAGE_QUERY, 'customers',
            'luumos_shopify_customer_backfill_cursor', 'luumos.shopify.customer.queue',
            'customers/bulk_backfill', dict, skip_linked_type='customer')
        return self._luumos_shopify_notify_and_reload(
            title=_('Customer Import'), message=summary)

    def action_luumos_shopify_reset_customer_backfill_cursor(self):
        self.ensure_one()
        self.write({'luumos_shopify_customer_backfill_cursor': False})

    # ------------------------------------------------------------------ #
    #  Long-running run helpers (commit per chunk, order fetch seam)      #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_backfill_start(self):
        self.ensure_one()
        if self.state != 'active':
            raise UserError(
                _('Store %s is not active (state: %s) — cannot start an import.')
                % (self.name, self.state)
            )

    def _luumos_shopify_backfill_commit_chunk(self):
        """Keep a finished chunk even if the request is killed later.

        A deliberate mid-request commit (the pass is idempotent and resumes on
        re-run). Skipped under the test runner, whose cursor forbids commits —
        the same thread flag Odoo core checks (``res.company``,
        ``ir.module.module``).
        """
        if getattr(threading.current_thread(), 'testing', False):
            return
        self.env.cr.commit()

    def _luumos_shopify_backfill_rollback(self):
        """Drop a failed run's uncommitted chunk (its committed chunks stay).
        Skipped under the test runner, like ``_luumos_shopify_backfill_commit_chunk``."""
        if getattr(threading.current_thread(), 'testing', False):
            return
        self.env.cr.rollback()

    def _luumos_shopify_backfill_fetch_order(self, gid):
        """Seam: one ``ORDER_HYDRATE`` fetch by Order GID → the order body, or
        ``None`` when Shopify has no such order. Tests patch this."""
        self.ensure_one()
        response = self._luumos_shopify_get_client().execute(ORDER_HYDRATE, {'id': gid})
        return (response.get('data') or {}).get('order') or None

    # ------------------------------------------------------------------ #
    #  Per-record migration (Manual Operations → Migration)               #
    # ------------------------------------------------------------------ #
    #
    # The Products / Customers / Migration tabs stamp the whole shop. These run
    # the same matchers and stampers on records picked by hand, so one order
    # (lines, deliveries and payments included), one product or one contact
    # can be migrated, or re-checked, on its own. Same rules: never overwrite,
    # never guess. The bulk cursors and "last run" fields are left alone.

    def _luumos_shopify_without_writes(self, run):
        """``run()``'s result with every write it made rolled back: the preview
        of the product / customer matchers, which have no dry-run mode."""
        with self.env.cr.savepoint() as savepoint:
            result = run()
            savepoint.close(rollback=True)
        return result

    @api.model
    def _luumos_shopify_search_term(self, field, value):
        """``field:"value"`` for a Shopify search query, quotes escaped."""
        value = value.replace('\\', '\\\\').replace('"', '\\"')
        return '%s:"%s"' % (field, value)

    def _luumos_shopify_migrate_customers(self, partners, dry_run=False):
        """Link hand-picked contacts to their Shopify customer: one Shopify
        search per contact by the Customer Match Field, then the Customers
        tab's matcher (``_luumos_shopify_match_customer``). One line per contact."""
        self._luumos_shopify_backfill_start()
        if dry_run:
            return 'DRY RUN (nothing written) — ' + self._luumos_shopify_without_writes(
                lambda: self._luumos_shopify_migrate_customers(partners))
        from ..services.graphql_ops.customer import CUSTOMERS_MIGRATION_QUERY
        Log = self.env['luumos.shopify.log']
        client = self._luumos_shopify_get_client()
        match_field = self.luumos_shopify_customer_match_field
        protected = self.env['res.partner']._luumos_shopify_protected_partner_ids()
        stats = {
            'matched': 0, 'already_linked': 0, 'conflicts': 0, 'skipped_no_key': 0,
            'skipped_no_match': 0, 'skipped_ambiguous': 0,
        }
        notes = []
        for partner in partners.sudo():
            label = f'{partner.display_name} (id {partner.id})'
            key = (partner[match_field] or '').strip()
            if partner.parent_id:
                notes.append(f'{label}: an address of {partner.parent_id.display_name} '
                              f'— pick the main contact')
                continue
            if partner.id in protected:
                notes.append(f'{label}: a company, internal user or employee contact '
                              f'— never a Shopify customer')
                continue
            if not key:
                notes.append(f'{label}: no {match_field}')
                continue
            result = client.execute(CUSTOMERS_MIGRATION_QUERY, {
                'cursor': None, 'query': self._luumos_shopify_search_term(match_field, key)})
            edges = ((result.get('data') or {}).get('customers') or {}).get('edges') or []
            # Shopify's search is tokenised: only the exact key counts.
            nodes = [
                edge['node'] for edge in edges
                if (edge.get('node') or {}).get('id')
                and (edge['node'].get(match_field) or '').strip().lower() == key.lower()
            ]
            if not nodes:
                notes.append(f'{label}: no Shopify customer with {match_field} {key}')
                continue
            if len(nodes) > 1:
                notes.append(f'{label}: {len(nodes)} Shopify customers share {match_field} '
                              f'{key} — link by hand')
                continue
            gid = nodes[0]['id']
            before = dict(stats)
            self._luumos_shopify_match_customer(nodes[0], match_field, stats, Log)
            outcome = next((k for k in stats if stats[k] != before[k]), None)
            notes.append(f'{label}: ' + {
                'matched': f'linked to {gid}',
                'already_linked': f'already linked to {gid}',
                'conflicts': f'carries {partner.luumos_shopify_external_id}, Shopify says {gid} '
                             f'— kept the existing link',
                'skipped_ambiguous': f'{match_field} {key} is on more than one Odoo '
                                     f'contact — link by hand',
            }.get(outcome, f'not linked ({outcome or "no match"})'))
        return (f'Customers: {len(partners)} / Newly linked: {stats["matched"]} / '
                f'Already linked: {stats["already_linked"]} / '
                f'Conflicts: {stats["conflicts"]}\n' + '\n'.join(notes))

    def _luumos_shopify_migrate_products(self, templates, dry_run=False):
        """Link hand-picked products to Shopify: one Shopify search per variant
        by the Product Match Field, then the Products tab's variant matcher and
        template pass. Unlike the tab's import, draft and archived Shopify
        products count too: the product was picked by hand."""
        self._luumos_shopify_backfill_start()
        if dry_run:
            return 'DRY RUN (nothing written) — ' + self._luumos_shopify_without_writes(
                lambda: self._luumos_shopify_migrate_products(templates))
        Variant = self.env['product.product'].sudo()
        Log = self.env['luumos.shopify.log']
        client = self._luumos_shopify_get_client()
        match_field = self.luumos_shopify_product_match_field
        node_field = 'sku' if match_field == 'default_code' else 'barcode'
        stats = {
            'luumos_shopify_products_seen': 0, 'luumos_shopify_variants_seen': 0, 'matched': 0,
            'already_linked': 0, 'conflicts': 0, 'skipped_no_key': 0,
            'skipped_no_match': 0,
        }
        template_assignments = {}
        notes = []
        templates = templates.sudo()
        for variant in templates.product_variant_ids:
            label = f'{variant.display_name} (id {variant.id})'
            key = (variant[match_field] or '').strip()
            if not key:
                notes.append(f'{label}: no {node_field}')
                continue
            if Variant.search_count([(match_field, '=', key)]) > 1:
                notes.append(f'{label}: {node_field} {key} is on more than one Odoo '
                              f'variant — link by hand')
                continue
            result = client.execute(self._SHOPIFY_PRODUCTS_QUERY, {
                'cursor': None, 'query': self._luumos_shopify_search_term(node_field, key)})
            edges = ((result.get('data') or {}).get('products') or {}).get('edges') or []
            hits = [
                ((edge.get('node') or {}).get('id'), vedge.get('node') or {})
                for edge in edges
                for vedge in (((edge.get('node') or {}).get('variants') or {})
                              .get('edges') or [])
                if ((vedge.get('node') or {}).get(node_field) or '').strip() == key
            ]
            if not hits:
                notes.append(f'{label}: no Shopify variant with {node_field} {key}')
                continue
            if len(hits) > 1:
                notes.append(f'{label}: {len(hits)} Shopify variants share {node_field} '
                              f'{key} — link by hand')
                continue
            product_gid, variant_node = hits[0]
            before = dict(stats)
            self._luumos_shopify_match_variant(variant_node, product_gid, match_field, stats,
                                      template_assignments, Log)
            outcome = next((k for k in stats if stats[k] != before[k]), None)
            gid = variant_node.get('id')
            notes.append(f'{label}: ' + {
                'matched': f'linked to {gid}',
                'already_linked': f'already linked to {gid}',
                'conflicts': f'carries {variant.luumos_shopify_external_id}, Shopify says {gid} '
                             f'— kept the existing link',
            }.get(outcome, f'not linked ({outcome or "no match"})'))
        self._luumos_shopify_link_matched_templates(template_assignments, Log)
        for template in templates:
            notes.append(f'Product {template.display_name} (id {template.id}): '
                         f'{template.luumos_shopify_external_id or "not linked"}')
        return (f'Products: {len(templates)} / Variants: {len(templates.product_variant_ids)} / '
                f'Newly linked: {stats["matched"]} / '
                f'Already linked: {stats["already_linked"]} / '
                f'Conflicts: {stats["conflicts"]}\n' + '\n'.join(notes))

    # ------------------------------------------------------------------ #
    #  Order-sequence gap watcher                                          #
    # ------------------------------------------------------------------ #

    @api.model
    def _luumos_shopify_cron_order_gap_watch(self, window_days=LUUMOS_SHOPIFY_GAP_WATCH_WINDOW_DAYS):
        """Cron entry point: run the gap watcher on every active instance.

        Scans recently imported Shopify orders for holes in the order-number
        sequence and re-enqueues an inbound order line per missing number so the
        order queue re-fetches it.
        """
        instances = self.search([('state', 'in', ['active', 'paused'])])
        total = 0
        for instance in instances:
            total += instance._luumos_shopify_order_gap_watch(window_days=window_days)
        return total

    def _luumos_shopify_order_gap_watch(self, window_days=LUUMOS_SHOPIFY_GAP_WATCH_WINDOW_DAYS):
        """Detect sequence gaps for THIS instance and enqueue re-fetches.

        Returns the count of missing sequence numbers enqueued. No network here —
        we enqueue inbound order lines; the order drain cron does the actual
        GraphQL re-fetch (``ORDER_HYDRATE`` by external id / name).
        """
        self.ensure_one()
        from .mixins.luumos_shopify_queue_constants import PRIORITY_CRON
        window_days = window_days or LUUMOS_SHOPIFY_GAP_WATCH_WINDOW_DAYS
        start_date = date.today() - timedelta(days=window_days)

        orders = self.env['sale.order'].sudo().search([
            ('luumos_shopify_instance_id', '=', self.id),
            ('date_order', '>=', fields.Datetime.to_datetime(start_date)),
            ('luumos_shopify_order_number', '!=', False),
        ], order='luumos_shopify_order_number asc')
        if not orders:
            return 0

        # Map sequence number → its order name, so an enqueued gap can carry a
        # human-readable name even though we don't (yet) have its GID.
        seq_to_name = {}
        for order in orders:
            match = LUUMOS_SHOPIFY_ORDER_NAME_SEQ_RE.search((order.luumos_shopify_order_number or '').strip())
            if match:
                seq_to_name.setdefault(int(match.group(1)), order.luumos_shopify_order_number)

        nums = sorted(seq_to_name)
        if len(nums) < 2:
            return 0

        # Preserve the leading "#" / prefix from an observed name so re-enqueued
        # gap names look native (e.g. "#1043").
        sample_name = seq_to_name[nums[0]] or ''
        prefix = sample_name[:sample_name.rfind(str(nums[0]))] if str(nums[0]) in sample_name else '#'
        # Zero-pad missing numbers to match the width of the observed names.
        pad_width = max(len(str(n)) for n in nums)

        missing = []
        gap_ranges = []
        for i in range(len(nums) - 1):
            if nums[i + 1] > nums[i] + 1:
                gap_start, gap_end = nums[i] + 1, nums[i + 1] - 1
                gap_ranges.append((gap_start, gap_end))
                missing.extend(range(gap_start, gap_end + 1))
        if not missing:
            return 0

        Log = self.env['luumos.shopify.log']
        gap_str = ', '.join(
            f'{s}…{e}' if s != e else f'{s}' for s, e in gap_ranges)
        _logger.warning(
            'shopify_connector_by_luumos: order gap watcher (%s) — missing %d number(s): %s '
            '(scanned %d..%d)',
            self.display_name, len(missing), gap_str, nums[0], nums[-1],
        )

        OrderLine = self.env['luumos.shopify.order.queue.line'].sudo()
        enqueued = 0
        for seq in missing:
            missing_name = f'{prefix}{str(seq).zfill(pad_width)}'
            # No GID is known for a missing order (that's why it's missing), so
            # key the line on the reconstructed order NAME. The order handler's
            # hydrate can resolve a name → GID re-fetch; the idempotency key is
            # derived from this external_id so a re-run inside the dedup window
            # won't pile up duplicate lines for the same gap.
            OrderLine._luumos_shopify_enqueue(
                self,
                direction='inbound',
                external_id=missing_name,
                payload={
                    'topic': 'orders/gap_refetch',
                    'gap_watch': True,
                    'order_name': missing_name,
                    'sequence': seq,
                    'body': {'name': missing_name},
                },
                priority=PRIORITY_CRON,
                trigger_source='gap_watch',
            )
            enqueued += 1

        Log._luumos_shopify_log(
            self,
            summary=_('Order gap watcher: %d missing order(s) re-enqueued') % enqueued,
            level='warning',
            direction='inbound',
            message=_('Missing sequence numbers: %s (scanned %s..%s over %d days).')
            % (gap_str, nums[0], nums[-1], window_days),
        )
        self.message_post(
            body=_('Shopify order gap watcher: detected missing sequence number(s) '
                   '%s in range %s→%s — %d re-fetch line(s) enqueued.')
            % (gap_str, nums[0], nums[-1], enqueued),
            subject=_('Shopify Order Gap Detection'),
        )
        return enqueued

    # ------------------------------------------------------------------ #
    #  Queue housekeeping (loop over every per-entity queue line model)   #
    # ------------------------------------------------------------------ #

    @api.model
    def _luumos_shopify_cron_purge_all_queues(self):
        from .mixins.luumos_shopify_queue_constants import LUUMOS_SHOPIFY_QUEUE_LINE_MODELS
        for model_name in LUUMOS_SHOPIFY_QUEUE_LINE_MODELS:
            if model_name in self.env:
                self.env[model_name]._luumos_shopify_cron_purge_done()

    @api.model
    def _luumos_shopify_cron_gc_all_dedup(self):
        from .mixins.luumos_shopify_queue_constants import LUUMOS_SHOPIFY_QUEUE_LINE_MODELS
        for model_name in LUUMOS_SHOPIFY_QUEUE_LINE_MODELS:
            if model_name in self.env:
                self.env[model_name]._luumos_shopify_cron_gc_dedup()

    def _luumos_shopify_owns_returns_of(self, order):
        """True when this shop sends the returns of ``order`` to Shopify
        ("Send Returns to Shopify")."""
        self.ensure_one()
        return bool(self.luumos_shopify_return_sync_outbound)
