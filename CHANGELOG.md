# Changelog

All notable changes to this project are documented here. Versions follow Odoo's
`<odoo series>.<major>.<minor>.<patch>` scheme.

## [Unreleased]

### Added
- First public version of the connector, prepared for release `18.0.1.0.0`.
- Extension points for external warehouses (3PL), carrier routing and returns
  apps, documented in [EXTENDING.md](EXTENDING.md). The connector has no
  dependency outside Odoo Community.
- System parameter `shopify_connector_by_luumos.order_edit_hold_minutes`
  (default 15): how long a new Shopify order is held back from a warehouse
  bridge so the customer can still edit it.
