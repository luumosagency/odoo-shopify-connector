# -*- coding: utf-8 -*-
from odoo import Command, _, api, fields, models
from odoo.exceptions import UserError

from .mixins.luumos_shopify_queue_constants import LUUMOS_SHOPIFY_READY_SYNCS

# Ordered list of the nine per-entity syncs. The Settings toggle field is
# `luumos_shopify_sync_<entity>`; the drain cron is `ir_cron_luumos_shopify_drain_<entity>`.
LUUMOS_SHOPIFY_SYNC_ENTITIES = [
    'order', 'fulfillment', 'return', 'refund', 'payment',
    'stock', 'product', 'customer', 'metafield',
    'order_removal', 'order_replacement', 'order_cancel',
]


class ResConfigSettings(models.TransientModel):
    _inherit = 'res.config.settings'

    # OAuth app credentials (Partner Dashboard custom-distribution app).
    # System-wide; one app installs into many shops via OAuth.
    luumos_shopify_oauth_client_id = fields.Char(
        string='Shopify Client ID',
        config_parameter='shopify_connector_by_luumos.oauth_client_id',
    )
    luumos_shopify_oauth_client_secret = fields.Char(
        string='Shopify Client Secret',
        config_parameter='shopify_connector_by_luumos.oauth_client_secret',
    )
    luumos_shopify_oauth_scopes = fields.Char(
        string='Requested Scopes',
        config_parameter='shopify_connector_by_luumos.oauth_scopes',
    )

    # ---- Global sync activation toggles (one per queue) ----------------- #
    # Each gates both the enqueue hooks/webhook AND the per-entity drain cron.
    # Off by default — enable a sync explicitly before it runs. Combined with
    # the per-instance luumos_shopify_auto_sync_* flags (a sync runs only if both allow).
    luumos_shopify_sync_order = fields.Boolean(
        string='Sync Orders', config_parameter='shopify_connector_by_luumos.sync_order',
    )
    luumos_shopify_sync_fulfillment = fields.Boolean(
        string='Sync Fulfillments', config_parameter='shopify_connector_by_luumos.sync_fulfillment',
    )
    luumos_shopify_sync_return = fields.Boolean(
        string='Sync Returns', config_parameter='shopify_connector_by_luumos.sync_return',
        # The import only. The push back is gated per instance by
        # its "Send Returns to Shopify" settings and runs whatever this says,
        # so the return drain cron stays active with the toggle off.
        help='Import returns created in Shopify. Returns going to Shopify '
             'follow the shop\'s "Send Returns to Shopify" settings instead.',
    )
    luumos_shopify_sync_refund = fields.Boolean(
        string='Sync Refunds', config_parameter='shopify_connector_by_luumos.sync_refund',
    )
    luumos_shopify_sync_payment = fields.Boolean(
        string='Sync Payments', config_parameter='shopify_connector_by_luumos.sync_payment',
    )
    luumos_shopify_sync_stock = fields.Boolean(
        string='Sync Stock', config_parameter='shopify_connector_by_luumos.sync_stock',
    )
    luumos_shopify_sync_product = fields.Boolean(
        string='Sync Products', config_parameter='shopify_connector_by_luumos.sync_product',
    )
    luumos_shopify_sync_customer = fields.Boolean(
        string='Sync Customers', config_parameter='shopify_connector_by_luumos.sync_customer',
    )
    luumos_shopify_sync_metafield = fields.Boolean(
        string='Sync Metafields', config_parameter='shopify_connector_by_luumos.sync_metafield',
    )
    luumos_shopify_sync_order_removal = fields.Boolean(
        string='Sync Order Removals',
        config_parameter='shopify_connector_by_luumos.sync_order_removal',
    )
    luumos_shopify_sync_order_replacement = fields.Boolean(
        string='Sync Order Replacements',
        config_parameter='shopify_connector_by_luumos.sync_order_replacement',
    )
    luumos_shopify_sync_order_cancel = fields.Boolean(
        string='Sync Order Cancels',
        config_parameter='shopify_connector_by_luumos.sync_order_cancel',
    )
    luumos_shopify_process_cancel_requests = fields.Boolean(
        string='Process Cancel Requests',
        config_parameter='shopify_connector_by_luumos.process_cancel_requests',
        help='Customers ask to cancel an order, or to remove items, in their '
             'Shopify account. ON: Odoo checks each request (warehouse first) and '
             'cancels the order or removes the items, then marks the request '
             'resolved in Shopify. Needs Sync Order Cancels and Sync Order '
             'Removals on.',
    )
    # Several users: Many2many has no config_parameter support, so get_values /
    # set_values keep the ids comma-separated in the former one-user parameter
    # (an existing single id reads the same).
    luumos_shopify_cancel_activity_user_ids = fields.Many2many(
        'res.users', 'luumos_shopify_settings_cancel_todo_user_rel', 'config_id', 'user_id',
        string='Cancel To-Dos For',
        help='Each gets the To-Do when a cancellation or a lower quantity could not '
             'be applied because the warehouse is already picking the delivery (or '
             'could not be reached). Empty: the salesperson of the order.',
    )

    # ---- Per-sync readiness (drives the UI lock; see LUUMOS_SHOPIFY_READY_SYNCS) --- #
    # Readiness is STATIC (a code constant), so it's a `default` rather than a
    # compute: default_get populates it reliably every time the Settings form
    # opens. A context-only computed field did NOT reliably populate on the
    # transient settings record, so every toggle rendered locked as "not built".
    # A sync whose handler is not yet implemented cannot be enabled (its lines
    # would only dead-letter); the view binds each toggle's readonly state here.
    luumos_shopify_order_ready = fields.Boolean(default=lambda self: 'order' in LUUMOS_SHOPIFY_READY_SYNCS)
    luumos_shopify_fulfillment_ready = fields.Boolean(default=lambda self: 'fulfillment' in LUUMOS_SHOPIFY_READY_SYNCS)
    luumos_shopify_return_ready = fields.Boolean(default=lambda self: 'return' in LUUMOS_SHOPIFY_READY_SYNCS)
    luumos_shopify_refund_ready = fields.Boolean(default=lambda self: 'refund' in LUUMOS_SHOPIFY_READY_SYNCS)
    luumos_shopify_payment_ready = fields.Boolean(default=lambda self: 'payment' in LUUMOS_SHOPIFY_READY_SYNCS)
    luumos_shopify_stock_ready = fields.Boolean(default=lambda self: 'stock' in LUUMOS_SHOPIFY_READY_SYNCS)
    luumos_shopify_product_ready = fields.Boolean(default=lambda self: 'product' in LUUMOS_SHOPIFY_READY_SYNCS)
    luumos_shopify_customer_ready = fields.Boolean(default=lambda self: 'customer' in LUUMOS_SHOPIFY_READY_SYNCS)
    luumos_shopify_metafield_ready = fields.Boolean(default=lambda self: 'metafield' in LUUMOS_SHOPIFY_READY_SYNCS)
    luumos_shopify_order_removal_ready = fields.Boolean(default=lambda self: 'order_removal' in LUUMOS_SHOPIFY_READY_SYNCS)
    luumos_shopify_order_replacement_ready = fields.Boolean(default=lambda self: 'order_replacement' in LUUMOS_SHOPIFY_READY_SYNCS)
    luumos_shopify_order_cancel_ready = fields.Boolean(default=lambda self: 'order_cancel' in LUUMOS_SHOPIFY_READY_SYNCS)

    # ---- Order-import service products (make CREATE totals EXACT) ------- #
    # Instance-level "service" products the order-create handler uses to turn
    # Shopify shipping / gift-card / duty / tip / rounding amounts into REAL
    # sale.order.line rows. Each is optional: when unset, the handler falls back to a note
    # line so nothing crashes. Stored as an ir.config_parameter (the Many2one
    # persists the product id as a string — expected for config_parameter).
    luumos_shopify_shipping_product_id = fields.Many2one(
        'product.product',
        string='Shopify Shipping Product',
        config_parameter='shopify_connector_by_luumos.shipping_product_id',
        domain="[('type', '=', 'service')]",
        help='Service product used for Shopify shipping lines on imported '
             'orders. The shipping amount (net of tax) becomes a real order '
             'line on this product, with tax from the order fiscal position. '
             'When unset, shipping is recorded as a note line instead.',
    )
    luumos_shopify_giftcard_product_id = fields.Many2one(
        'product.product',
        string='Shopify Gift Card Product',
        config_parameter='shopify_connector_by_luumos.giftcard_product_id',
        domain="[('type', '=', 'service')]",
        help='Service product used for Shopify gift-card line items (which '
             'carry no sellable variant). The gift-card amount becomes a real '
             'order line on this product. When unset, the gift card is '
             'recorded as a note line instead.',
    )
    luumos_shopify_duty_product_id = fields.Many2one(
        'product.product',
        string='Shopify Duty Product',
        config_parameter='shopify_connector_by_luumos.duty_product_id',
        domain="[('type', '=', 'service')]",
        help='Service product used for Shopify duties on imported orders. The '
             'summed duty amount becomes a real order line on this product. '
             'When unset, duties are recorded as a note line instead.',
    )
    luumos_shopify_tip_product_id = fields.Many2one(
        'product.product',
        string='Shopify Tip Product',
        config_parameter='shopify_connector_by_luumos.tip_product_id',
        domain="[('type', '=', 'service')]",
        help='Service product used for Shopify tips on imported orders. The '
             'tip amount becomes a real order line on this product. When '
             'unset, a tip is recorded as a note line instead.',
    )
    luumos_shopify_rounding_product_id = fields.Many2one(
        'product.product',
        string='Shopify Rounding Product',
        config_parameter='shopify_connector_by_luumos.rounding_product_id',
        domain="[('type', '=', 'service')]",
        help='Tax-free service product used to absorb a whole-order rounding '
             'drift above the €0.05 tolerance, so the Odoo total matches what '
             'Shopify charged. When unset, the drift is recorded as a note '
             'line instead.',
    )
    luumos_shopify_discount_product_id = fields.Many2one(
        'product.product',
        string='Shopify Discount Product',
        config_parameter='shopify_connector_by_luumos.discount_product_id',
        domain="[('type', '=', 'service')]",
        help='Service product used to book Shopify order discounts (both '
             'per-line and order-level allocations) as a SEPARATE negative '
             'sale-order line instead of '
             'shrinking the product line unit price. The negative line carries '
             'the same taxes as the discounted product line so tax offsets '
             'exactly, and keeps discounts easy to manipulate downstream. When '
             'unset, the handler falls back to a native per-line percentage '
             'discount (the order total stays correct) and logs a warning.',
    )

    # Payout / finance. Bank journal where imported Shopify payout
    # statements are posted; the payout importer raises if it's unset.
    luumos_shopify_settlement_journal_id = fields.Many2one(
        'account.journal',
        string='Payout Settlement Journal',
        config_parameter='shopify_connector_by_luumos.settlement_journal_id',
        domain="[('type', '=', 'bank')]",
        help='Bank journal where imported Shopify Payments payout statements are '
             'posted and reconciled. Required before running the payout import.',
    )

    # Auto-purge config.
    is_luumos_shopify_queue_delete = fields.Boolean(
        string='Auto-Purge Done Queue Lines',
        config_parameter='shopify_connector_by_luumos.is_queue_delete',
    )
    luumos_shopify_product_queue_dlt = fields.Integer(
        string='Product Queue Retention (days)',
        config_parameter='shopify_connector_by_luumos.shopify_product_queue_dlt',
        default=30,
    )
    luumos_shopify_order_queue_dlt = fields.Integer(
        string='Order Queue Retention (days)',
        config_parameter='shopify_connector_by_luumos.shopify_order_queue_dlt',
        default=30,
    )
    luumos_shopify_inventory_queue_dlt = fields.Integer(
        string='Inventory Queue Retention (days)',
        config_parameter='shopify_connector_by_luumos.shopify_inventory_queue_dlt',
        default=30,
    )
    luumos_shopify_fulfillment_queue_dlt = fields.Integer(
        string='Fulfillment Queue Retention (days)',
        config_parameter='shopify_connector_by_luumos.shopify_fulfillment_queue_dlt',
        default=30,
    )
    luumos_shopify_return_queue_dlt = fields.Integer(
        string='Return Queue Retention (days)',
        config_parameter='shopify_connector_by_luumos.shopify_return_queue_dlt',
        default=30,
    )
    luumos_shopify_metafield_queue_dlt = fields.Integer(
        string='Metafield Queue Retention (days)',
        config_parameter='shopify_connector_by_luumos.shopify_metafield_queue_dlt',
        default=30,
    )
    luumos_shopify_customer_queue_dlt = fields.Integer(
        string='Customer Queue Retention (days)',
        config_parameter='shopify_connector_by_luumos.shopify_customer_queue_dlt',
        default=30,
    )
    luumos_shopify_refund_queue_dlt = fields.Integer(
        string='Refund Queue Retention (days)',
        config_parameter='shopify_connector_by_luumos.shopify_refund_queue_dlt',
        default=30,
    )
    luumos_shopify_payment_queue_dlt = fields.Integer(
        string='Payment Queue Retention (days)',
        config_parameter='shopify_connector_by_luumos.shopify_payment_queue_dlt',
        default=30,
    )

    is_luumos_shopify_logs_delete = fields.Boolean(
        string='Auto-Purge Logs',
        config_parameter='shopify_connector_by_luumos.is_logs_delete',
    )
    luumos_shopify_logs_dlt = fields.Integer(
        string='Logs Retention (days)',
        config_parameter='shopify_connector_by_luumos.shopify_logs_dlt',
        default=60,
    )

    is_luumos_shopify_changelog_delete = fields.Boolean(
        string='Auto-Purge Changelog Entries',
        config_parameter='shopify_connector_by_luumos.is_changelog_delete',
        help='When enabled, the daily purge cron deletes changelog entries '
             'older than the configured retention. Starred, unread, '
             'breaking-change, and entries affecting a pinned API version '
             'are never auto-deleted regardless of age.',
    )
    luumos_shopify_changelog_dlt = fields.Integer(
        string='Changelog Retention (days)',
        config_parameter='shopify_connector_by_luumos.shopify_changelog_dlt',
        default=90,
    )

    is_luumos_shopify_execution_log_delete = fields.Boolean(
        string='Auto-Purge Execution Log',
        config_parameter='shopify_connector_by_luumos.is_execution_log_delete',
        help='When enabled, the daily purge cron deletes execution-log entries '
             '(per-API-call records) older than the configured retention. '
             'These accumulate fast — one row per Shopify call.',
    )
    luumos_shopify_execution_log_dlt = fields.Integer(
        string='Execution Log Retention (days)',
        config_parameter='shopify_connector_by_luumos.shopify_execution_log_dlt',
        default=14,
    )

    # ------------------------------------------------------------------ #
    #  Sync activation: single switch + readiness guard                   #
    # ------------------------------------------------------------------ #

    @api.model
    def get_values(self):
        res = super().get_values()
        users = self.env['sale.order']._luumos_shopify_cancel_todo_users_setting()
        res['luumos_shopify_cancel_activity_user_ids'] = [Command.set(users.ids)]
        return res

    def set_values(self):
        """Persist settings, guard unbuilt syncs, and drive the drain crons.

        The per-entity Settings toggle is the single source of truth for that
        sync: enabling it activates the entity's drain cron, disabling it stops
        the cron. A sync whose handler is not implemented (not in
        LUUMOS_SHOPIFY_READY_SYNCS) cannot be turned on — its lines would only
        dead-letter — so we refuse it here as a backstop to the UI lock.
        """
        for entity in LUUMOS_SHOPIFY_SYNC_ENTITIES:
            if self['luumos_shopify_sync_%s' % entity] and entity not in LUUMOS_SHOPIFY_READY_SYNCS:
                raise UserError(_(
                    "The '%s' sync can't be enabled yet — its queue handler "
                    "isn't implemented, so lines would dead-letter. It unlocks "
                    "once its handler is available.", entity,
                ))
        res = super().set_values()
        self.env['ir.config_parameter'].sudo().set_param(
            self.env['sale.order']._LUUMOS_SHOPIFY_CANCEL_ACTIVITY_PARAM,
            ','.join(str(i) for i in self.luumos_shopify_cancel_activity_user_ids.ids) or False)
        for entity in LUUMOS_SHOPIFY_SYNC_ENTITIES:
            cron = self.env.ref(
                'shopify_connector_by_luumos.ir_cron_luumos_shopify_drain_%s' % entity,
                raise_if_not_found=False,
            )
            if not cron:
                continue
            desired = bool(self['luumos_shopify_sync_%s' % entity]) or bool(
                self.env[cron.model_id.model]._luumos_shopify_toggle_gates_inbound_only)
            if cron.active != desired:
                cron.sudo().write({'active': desired})
        return res
