# Changelog

All notable changes to this project are documented here. Versions follow Odoo's
`<odoo series>.<major>.<minor>.<patch>` scheme.

## [Unreleased] — 18.0.1.1.0

### Added
- **Dashboard:** one card per store with its jobs that need attention, the
  jobs waiting to run, its webhooks and its setup progress.
- **Needs Attention:** one list of the jobs of every queue that keep failing
  or gave up, with the error, Retry and Dismiss. All Jobs lists every job.
- **Add a Store:** paste the store address in any form; Odoo creates the
  store and opens Shopify's approval page. Shopify brings you back to it.
- **Setup checklist** on every store: Shopify app, connection, locations,
  payment methods, products, syncs and webhooks, each ticked from the
  store's real state, with the button for the next step.
- Help text on every list that is still empty.
- **User documentation** in `docs/`: getting started, daily use, settings
  and troubleshooting, plus `llms.txt` for AI agents. Settings and the setup
  checklist link to the matching page.
- **Translations:** German, French and Italian, plus Swiss German (`ss`
  instead of `ß`).

### Changed
- Settings grouped by area; every switch says what it does, and the
  scheduled actions behind a switch follow it.
- The store form is organised by area, says "store" everywhere and drops
  switches that had no effect.
- Menus by task: Dashboard, Operations (jobs and queues), Records and
  Configuration (settings, stores, mappings, tools, technical).
- Queue jobs read "Order 1001" instead of a Shopify GID; existing jobs are
  renamed on upgrade.
- Shop domains are cleaned when saved and must be the store's
  myshopify.com address.
- Settings and the checklist say that what Odoo sends to a store (stock,
  product changes, fulfillments) also needs the store's own switch on its
  Syncs tab.
- Help texts and messages name the tabs, settings and buttons as they are
  labelled now (for example "Automatic Webhooks", "Send Returns to
  Shopify", the Locations and Payments tabs).

### Removed
- The Shopify-green button style: buttons follow Odoo's own styles.

## [18.0.1.0.0] — 2026-12-04

### Added
- First public version of the connector.
- Extension points for external warehouses (3PL), carrier routing and returns
  apps, documented in [EXTENDING.md](EXTENDING.md). The connector has no
  dependency outside Odoo Community.
- Own technical namespace: models `luumos.shopify.*`, fields
  `luumos_shopify_*`, methods and extension points `_luumos_shopify_*`, HTTP
  routes under `/luumos_shopify/` (OAuth callback and webhooks), so no model,
  field, table or route clashes with another Shopify connector.
- System parameter `shopify_connector_by_luumos.order_edit_hold_minutes`
  (default 15): how long a new Shopify order is held back from a warehouse
  bridge so the customer can still edit it.
