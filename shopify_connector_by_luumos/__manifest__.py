# -*- coding: utf-8 -*-
{
    'name': 'Shopify Connector',
    'version': '18.0.1.1.0',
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
        'stock_delivery',
    ],
    'external_dependencies': {
        'python': ['httpx'],
    },
    'data': [
        'security/luumos_shopify_security.xml',
        'security/ir.model.access.csv',
        'data/ir_config_parameter_data.xml',
        'data/ir_cron_data.xml',
        'data/ir_cron_gap_watch_data.xml',
        'data/ir_cron_payout_data.xml',
        'data/res_partner_data.xml',
        'data/luumos_shopify_order_reason_data.xml',
        'wizard/luumos_shopify_store_add_wizard_views.xml',
        'views/luumos_shopify_instance_views.xml',
        'views/luumos_shopify_queue_views.xml',
        'views/luumos_shopify_job_views.xml',
        'views/luumos_shopify_external_id_views.xml',
        'views/luumos_shopify_log_views.xml',
        'views/luumos_shopify_location_mapping_views.xml',
        'views/luumos_shopify_webhook_subscription_views.xml',
        'views/luumos_shopify_market_views.xml',
        'views/luumos_shopify_discount_views.xml',
        'views/luumos_shopify_tax_mapping_views.xml',
        'views/luumos_shopify_country_tax_views.xml',
        'views/luumos_shopify_account_tax_views.xml',
        'views/luumos_shopify_account_move_views.xml',
        'views/luumos_shopify_order_reason_views.xml',
        'views/luumos_shopify_changelog_views.xml',
        'views/luumos_shopify_execution_log_views.xml',
        'views/luumos_shopify_product_export_views.xml',
        'views/luumos_shopify_product_views.xml',
        'views/luumos_shopify_partner_views.xml',
        'views/luumos_shopify_sale_order_views.xml',
        'views/luumos_shopify_account_payment_views.xml',
        'views/luumos_shopify_stock_picking_views.xml',
        'views/delivery_carrier_views.xml',
        'views/res_config_settings_views.xml',
        'views/luumos_shopify_order_edit_request_views.xml',
        'wizard/luumos_shopify_manual_operation_wizard_views.xml',
        'wizard/luumos_shopify_customer_dedup_wizard_views.xml',
        'wizard/luumos_shopify_order_replacement_wizard_views.xml',
        'wizard/luumos_shopify_order_removal_wizard_views.xml',
        'wizard/luumos_shopify_order_cancel_wizard_views.xml',
        'wizard/luumos_shopify_tax_discovery_wizard_views.xml',
        'views/luumos_shopify_menus.xml',
        'views/luumos_shopify_records_menus.xml',
    ],
    'assets': {
        'web.assets_backend': [
            'shopify_connector_by_luumos/static/src/scss/luumos_shopify_button.scss',
        ],
    },
    'installable': True,
    'application': True,
    'auto_install': False,
}
