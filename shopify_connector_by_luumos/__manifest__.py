# -*- coding: utf-8 -*-
{
    'name': 'Shopify Connector',
    'version': '18.0.1.0.0',
    'category': 'eCommerce',
    'summary': 'Shopify connector built on the modern GraphQL Admin API and webhooks',
    'description': """
Shopify Connector
=================
Server-to-server integration between Odoo 18 and Shopify, built on the GraphQL
Admin API (current-1) and HMAC-validated webhooks.

Core capabilities:
- Custom-distribution app OAuth install flow
- Cost-aware rate-limited GraphQL client
- Polymorphic queue spine with priority lanes (webhook > cron > bulk)
- Idempotent webhook ingestion with HMAC-SHA256 verification
- Bulk Operations API for large-scale reads
- Per-instance multi-shop scoping
- Per-queue-type purge configuration
""",
    'author': 'Luumos Agency by Franco Steiner',
    'website': 'https://luumos.ch',
    'license': 'LGPL-3',
    'depends': [
        'base',
        'mail',
        'sale_management',
        'stock',
        'sale_stock',
        'account',
        'delivery',
    ],
    'external_dependencies': {
        'python': ['httpx'],
    },
    'data': [
        'security/shpfy_security.xml',
        'security/ir.model.access.csv',
        'data/ir_config_parameter_data.xml',
        'data/ir_cron_data.xml',
        'data/ir_cron_gap_watch_data.xml',
        'data/ir_cron_payout_data.xml',
        'data/res_partner_data.xml',
        'data/shpfy_order_reason_data.xml',
        'views/shpfy_instance_views.xml',
        'views/shpfy_queue_views.xml',
        'views/shpfy_external_id_views.xml',
        'views/shpfy_log_views.xml',
        'views/shpfy_location_mapping_views.xml',
        'views/shpfy_webhook_subscription_views.xml',
        'views/shpfy_market_views.xml',
        'views/shpfy_discount_views.xml',
        'views/shpfy_tax_mapping_views.xml',
        'views/shpfy_country_tax_views.xml',
        'views/shpfy_account_tax_views.xml',
        'views/shpfy_account_move_views.xml',
        'views/shpfy_order_reason_views.xml',
        'views/shpfy_changelog_views.xml',
        'views/shpfy_execution_log_views.xml',
        'views/shpfy_product_export_views.xml',
        'views/shpfy_product_views.xml',
        'views/shpfy_partner_views.xml',
        'views/shpfy_sale_order_views.xml',
        'views/shpfy_account_payment_views.xml',
        'views/shpfy_stock_picking_views.xml',
        'views/delivery_carrier_views.xml',
        'views/res_config_settings_views.xml',
        'views/shpfy_order_edit_request_views.xml',
        'wizard/shpfy_manual_operation_wizard_views.xml',
        'wizard/shpfy_customer_dedup_wizard_views.xml',
        'wizard/shpfy_order_replacement_wizard_views.xml',
        'wizard/shpfy_order_removal_wizard_views.xml',
        'wizard/shpfy_order_cancel_wizard_views.xml',
        'wizard/shpfy_tax_discovery_wizard_views.xml',
        'views/shpfy_menus.xml',
        'views/shpfy_records_menus.xml',
    ],
    'assets': {
        'web.assets_backend': [
            'shopify_connector_by_luumos/static/src/scss/shpfy_button.scss',
        ],
    },
    'installable': True,
    'application': True,
    'auto_install': False,
}
