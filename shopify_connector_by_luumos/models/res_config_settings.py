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

# Housekeeping switch (a config parameter the purge reads) -> the cron(s) that
# do the purging. Without the cron the switch would do nothing.
LUUMOS_SHOPIFY_PURGE_SWITCHES = {
    'is_luumos_shopify_queue_delete': ('ir_cron_luumos_shopify_purge_done_lines',
                                       'ir_cron_luumos_shopify_gc_dedup_window'),
    'is_luumos_shopify_logs_delete': ('ir_cron_luumos_shopify_purge_logs',),
    'is_luumos_shopify_execution_log_delete': ('ir_cron_luumos_shopify_purge_execution_log',),
    'is_luumos_shopify_changelog_delete': ('ir_cron_luumos_shopify_purge_changelog',),
}

# Switches that ARE their crons: on when every listed cron is active.
LUUMOS_SHOPIFY_CRON_SWITCHES = {
    'luumos_shopify_import_payouts': ('ir_cron_luumos_shopify_payout_import',
                                      'ir_cron_luumos_shopify_payout_reconcile'),
    'luumos_shopify_reconcile_webhooks': ('ir_cron_luumos_shopify_webhook_reconcile',),
    'luumos_shopify_watch_order_gaps': ('ir_cron_luumos_shopify_order_gap_watch',),
}


class ResConfigSettings(models.TransientModel):
    _inherit = 'res.config.settings'

    # ---- Connection: the Shopify app (one app, installed into many stores) -- #
    luumos_shopify_oauth_client_id = fields.Char(
        string='Client ID',
        config_parameter='shopify_connector_by_luumos.oauth_client_id',
        help='Client ID of your Shopify app (Shopify Partner Dashboard or the store '
             'admin, under the app\'s "Client credentials").',
    )
    luumos_shopify_oauth_client_secret = fields.Char(
        string='Client Secret',
        config_parameter='shopify_connector_by_luumos.oauth_client_secret',
        help='Client secret of the same app. It also signs every webhook Shopify '
             'sends, so Odoo can verify them.',
    )
    luumos_shopify_oauth_scopes = fields.Char(
        string='Access Scopes',
        config_parameter='shopify_connector_by_luumos.oauth_scopes',
        help='Comma-separated Admin API scopes requested when a store is connected. '
             'After changing them, reconnect each store so Shopify grants the new '
             'ones.',
    )

    # ---- Syncs: one switch per data flow ---------------------------------- #
    # Each switch gates the webhooks and hooks that queue work AND the drain
    # cron that processes it (set_values turns the cron on and off). A store
    # can still opt out per flow on its own form; a flow runs only when both
    # allow it.
    luumos_shopify_sync_order = fields.Boolean(
        string='Orders', config_parameter='shopify_connector_by_luumos.sync_order',
        help='Import new and changed Shopify orders as sales orders, then confirm, '
             'invoice and register the payment as each store is configured.',
    )
    luumos_shopify_sync_fulfillment = fields.Boolean(
        string='Fulfillments',
        config_parameter='shopify_connector_by_luumos.sync_fulfillment',
        help='Send each validated delivery to Shopify with its tracking number, '
             'which marks the items fulfilled and notifies the customer if the '
             'store says so.',
    )
    luumos_shopify_sync_return = fields.Boolean(
        string='Returns', config_parameter='shopify_connector_by_luumos.sync_return',
        # The import only. The push back is gated per instance by
        # its "Send Returns to Shopify" settings and runs whatever this says,
        # so the return drain cron stays active with the toggle off.
        help='Import returns opened in Shopify as return transfers. Returns going '
             'the other way (refund and close in Shopify once the goods are back) '
             'follow each store\'s "Finish Returns in Shopify" setting instead.',
    )
    luumos_shopify_sync_refund = fields.Boolean(
        string='Refunds', config_parameter='shopify_connector_by_luumos.sync_refund',
        help='Import refunds made in Shopify as credit notes, with the refund '
             'payment registered and reconciled.',
    )
    luumos_shopify_sync_payment = fields.Boolean(
        # No switch in the view: payouts run from "Import Payouts" (a daily
        # pull), not from this queue. Kept so the queue can still be gated.
        string='Payments', config_parameter='shopify_connector_by_luumos.sync_payment',
    )
    luumos_shopify_sync_stock = fields.Boolean(
        string='Stock', config_parameter='shopify_connector_by_luumos.sync_stock',
        help='Send stock changes in Odoo to Shopify, per mapped location, so the '
             'shop never sells what the warehouse does not have.',
    )
    luumos_shopify_sync_product = fields.Boolean(
        string='Products', config_parameter='shopify_connector_by_luumos.sync_product',
        help='Import products created or changed in Shopify, and send changes to '
             'linked products (title, prices, images) back to Shopify.',
    )
    luumos_shopify_sync_customer = fields.Boolean(
        string='Customers', config_parameter='shopify_connector_by_luumos.sync_customer',
        help='Import Shopify customers and their addresses as contacts, matched by '
             'email so nobody is created twice, and send changes back.',
    )
    luumos_shopify_sync_metafield = fields.Boolean(
        string='Metafields', config_parameter='shopify_connector_by_luumos.sync_metafield',
        help='Copy metafields between Shopify and Odoo fields, as set up in each '
             'store\'s metafield mappings.',
    )
    luumos_shopify_sync_order_removal = fields.Boolean(
        string='Item Removals',
        config_parameter='shopify_connector_by_luumos.sync_order_removal',
        help='When items are removed from an order in Odoo (Remove Items), refund '
             'them in Shopify too. Off: the Odoo credit note is the only refund '
             'record and nothing is sent to Shopify.',
    )
    luumos_shopify_sync_order_replacement = fields.Boolean(
        string='Replacements',
        config_parameter='shopify_connector_by_luumos.sync_order_replacement',
        help='When free replacement items are added to an order in Odoo (Replace '
             'Items), add them to the Shopify order too, at no charge.',
    )
    luumos_shopify_sync_order_cancel = fields.Boolean(
        string='Cancellations',
        config_parameter='shopify_connector_by_luumos.sync_order_cancel',
        help='Enables "Cancel in Shopify" on orders: cancels the order in Odoo, '
             'refunds and restocks it in Shopify, and books the refund against '
             'the credit note. Off: the button refuses, and Odoo\'s own Cancel '
             'only cancels in Odoo.',
    )
    luumos_shopify_process_cancel_requests = fields.Boolean(
        string='Customer Cancel Requests',
        config_parameter='shopify_connector_by_luumos.process_cancel_requests',
        help='Customers can ask to cancel an order, or to remove items, from their '
             'Shopify account. Every 10 minutes Odoo checks each request with the '
             'warehouse first, then cancels or removes the items and closes the '
             'request in Shopify. Too late to stop the parcel: nothing changes and '
             'the users below get a To-Do. Needs Cancellations and Item Removals on.',
    )
    # Several users: Many2many has no config_parameter support, so get_values /
    # set_values keep the ids comma-separated in the former one-user parameter
    # (an existing single id reads the same).
    luumos_shopify_cancel_activity_user_ids = fields.Many2many(
        'res.users', 'luumos_shopify_settings_cancel_todo_user_rel', 'config_id', 'user_id',
        string='To-Dos For',
        help='Who gets the To-Do when a cancellation or a lower quantity could not be '
             'applied because the warehouse is already picking the delivery, or '
             'could not be reached. Empty: the salesperson of the order.',
    )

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

    # ---- Payouts ------------------------------------------------------- #
    luumos_shopify_settlement_journal_id = fields.Many2one(
        'account.journal',
        string='Payout Journal',
        config_parameter='shopify_connector_by_luumos.settlement_journal_id',
        domain="[('type', '=', 'bank')]",
        help='Bank journal that receives the Shopify Payments payouts. Each payout '
             'becomes a bank statement whose lines are matched to the order '
             'invoices and refunds.',
    )
    # Switches whose whole effect is a scheduled action: they read and write
    # the cron's ``active`` flag directly (see LUUMOS_SHOPIFY_CRON_SWITCHES), so the
    # setting can never disagree with what actually runs.
    luumos_shopify_import_payouts = fields.Boolean(
        string='Import Payouts',
        help='Every day, import the Shopify Payments payouts of the last days as '
             'bank statements in the payout journal, then match their lines to '
             'invoices and refunds. Needs the payout journal and the '
             '"read_shopify_payments_payouts" scope.',
    )

    # ---- Monitoring ---------------------------------------------------- #
    luumos_shopify_reconcile_webhooks = fields.Boolean(
        string='Repair Webhooks Daily',
        help='Once a day, compare the webhooks each store should have with the ones '
             'Shopify has, and re-create any that went missing. Only stores with '
             '"Subscribe Webhooks Automatically" on are checked.',
    )
    luumos_shopify_watch_order_gaps = fields.Boolean(
        string='Fetch Missing Orders Daily',
        help='Once a day, look for holes in the order numbers imported over the last '
             'three days and fetch each missing order again. A safety net for '
             'webhooks Shopify never delivered.',
    )

    # ---- Housekeeping -------------------------------------------------- #
    is_luumos_shopify_queue_delete = fields.Boolean(
        string='Delete Finished Queue Lines',
        config_parameter='shopify_connector_by_luumos.is_queue_delete',
        help='Every day, delete queue lines that finished successfully and are '
             'older than the retention below. Failed and waiting lines are never '
             'deleted.',
    )
    luumos_shopify_queue_retention_days = fields.Integer(
        string='Keep Queue Lines (days)',
        config_parameter='shopify_connector_by_luumos.queue_retention_days',
        default=30,
        help='Applies to every queue.',
    )
    is_luumos_shopify_logs_delete = fields.Boolean(
        string='Delete Old Logs',
        config_parameter='shopify_connector_by_luumos.is_logs_delete',
        help='Every day, delete connector log entries older than the retention below.',
    )
    luumos_shopify_logs_dlt = fields.Integer(
        string='Keep Logs (days)',
        config_parameter='shopify_connector_by_luumos.shopify_logs_dlt',
        default=60,
    )
    is_luumos_shopify_execution_log_delete = fields.Boolean(
        string='Delete Old API Call Records',
        config_parameter='shopify_connector_by_luumos.is_execution_log_delete',
        help='Every day, delete the records of individual Shopify API calls older than '
             'the retention below. They grow fast: one row per call.',
    )
    luumos_shopify_execution_log_dlt = fields.Integer(
        string='Keep API Call Records (days)',
        config_parameter='shopify_connector_by_luumos.shopify_execution_log_dlt',
        default=14,
    )
    is_luumos_shopify_changelog_delete = fields.Boolean(
        string='Delete Old Changelog Entries',
        config_parameter='shopify_connector_by_luumos.is_changelog_delete',
        help='Every day, delete Shopify developer changelog entries older than the '
             'retention below. Starred, unread and breaking-change entries, and '
             'entries about the API version a store uses, are always kept.',
    )
    luumos_shopify_changelog_dlt = fields.Integer(
        string='Keep Changelog Entries (days)',
        config_parameter='shopify_connector_by_luumos.shopify_changelog_dlt',
        default=90,
    )

    # ------------------------------------------------------------------ #
    #  Loading and saving                                                 #
    # ------------------------------------------------------------------ #

    @api.model
    def get_values(self):
        res = super().get_values()
        users = self.env['sale.order']._luumos_shopify_cancel_todo_users_setting()
        res['luumos_shopify_cancel_activity_user_ids'] = [Command.set(users.ids)]
        for fname, xmlids in LUUMOS_SHOPIFY_CRON_SWITCHES.items():
            crons = self._luumos_shopify_switch_crons(xmlids)
            res[fname] = bool(crons) and all(crons.mapped('active'))
        return res

    def set_values(self):
        """Save the settings, then make the scheduled actions follow them.

        * A sync switch turns its drain cron on or off.
        * A housekeeping switch turns its purge cron on or off.
        * A cron switch (payouts, webhook repair, missing orders) is nothing but
          its crons' ``active`` flag.

        A sync whose handler is not implemented (not in
        LUUMOS_SHOPIFY_READY_SYNCS) cannot be turned on: its lines would only
        fail.
        """
        for entity in LUUMOS_SHOPIFY_SYNC_ENTITIES:
            if self['luumos_shopify_sync_%s' % entity] and entity not in LUUMOS_SHOPIFY_READY_SYNCS:
                raise UserError(_(
                    'The "%s" sync cannot be switched on: it is not available yet.', entity))
        if self.luumos_shopify_import_payouts and not self.luumos_shopify_settlement_journal_id:
            raise UserError(_('Choose the payout journal before switching on Import Payouts.'))
        if self.luumos_shopify_queue_retention_days < 1 and self.is_luumos_shopify_queue_delete:
            raise UserError(_('Keep queue lines for at least one day.'))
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
            self._luumos_shopify_set_crons_active(cron, desired)
        for fname, xmlids in LUUMOS_SHOPIFY_PURGE_SWITCHES.items():
            self._luumos_shopify_set_crons_active(
                self._luumos_shopify_switch_crons(xmlids), bool(self[fname]))
        for fname, xmlids in LUUMOS_SHOPIFY_CRON_SWITCHES.items():
            self._luumos_shopify_set_crons_active(
                self._luumos_shopify_switch_crons(xmlids), bool(self[fname]))
        return res

    @api.model
    def _luumos_shopify_switch_crons(self, xmlids):
        crons = self.env['ir.cron']
        for xmlid in xmlids:
            crons |= self.env.ref('shopify_connector_by_luumos.%s' % xmlid,
                                  raise_if_not_found=False) or crons.browse()
        return crons.sudo().with_context(active_test=False)

    @api.model
    def _luumos_shopify_set_crons_active(self, crons, active):
        stale = crons.sudo().filtered(lambda cron: cron.active != active)
        if stale:
            stale.write({'active': active})
