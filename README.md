# Shopify Connector for Odoo, by Luumos

An open-source connector between **Odoo 18** and **Shopify**, built on Shopify's
GraphQL Admin API and HMAC-verified webhooks.

> **Status: pre-release.** The code is being prepared for its first public release
> (`18.0.1.0.0`). Until that tag exists, expect breaking changes and do not install it
> on a production database.

## What it does

- **Connect a store:** OAuth install flow for a custom app, with one Odoo record per
  Shopify store (multi-store and multi-company).
- **Orders:** imports orders with lines, discounts, shipping, taxes, duties and
  gift cards. Handles edits, cancellations, removals and replacements.
- **Payments:** registers Shopify transactions as Odoo payments and matches gateways
  to journals. Payouts become bank statement lines.
- **Fulfillment:** Odoo deliveries become Shopify fulfillments, with tracking numbers
  and multi-location fulfillment orders.
- **Returns and refunds:** Shopify returns become return pickings, refunds become
  credit notes, and Odoo can send returns back to Shopify.
- **Products, stock and customers:** imports products and customers and links them to
  existing Odoo records. Exports stock per mapped location.
- **Markets and taxes:** imports markets, discounts and tax mappings, with a tax
  discovery wizard.
- **Reliability:**
  - every sync goes through a queue with priorities, retries and a dead-letter state;
  - webhooks are verified (HMAC-SHA256) and processed exactly once;
  - the API client respects Shopify's cost-based rate limits.

## Requirements

- Odoo 18.0 (Community or Enterprise)
- Python package `httpx`
- A Shopify store, and a custom app with the Admin API scopes the connector needs

## Installation

```bash
pip install httpx
# add this repository to your Odoo addons path, then:
odoo-bin -d <database> -i shopify_connector_by_luumos
```

A step-by-step setup guide follows with the first release.

## Migrating from another connector

Moving an existing Odoo database from another Shopify connector touches orders,
payments, deliveries and returns that already exist. Luumos does this as a service:
audit, data mapping, a dry run on a copy, cutover and hypercare.
See [luumos.ch](https://luumos.ch).

## Extending

Warehouses (3PL), carrier routing and returns apps connect through extension
points with safe defaults. See [EXTENDING.md](EXTENDING.md).

## Customization and support

Luumos builds bridges to 3PLs, carriers and tracking services, B2B flows and other
custom processes on top of this connector, and offers support retainers.
Contact: hello@luumos.ch

## Contributing

Issues and pull requests are welcome. Please run the module's test suite before
opening a pull request.

## License

[LGPL-3.0](LICENSE). Copyright Luumos Agency by Franco Steiner.
