# Shopify Connector for Odoo, by Luumos

An open-source connector between **Odoo 18, 19 and 20** and **Shopify**, built on
Shopify's GraphQL Admin API and HMAC-verified webhooks.

<p><picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/banner-dark.png">
  <img src="docs/banner-light.png" alt="Shopify, connected to Odoo by Luumos" width="100%">
</picture></p>

Moving from another connector while your store keeps selling, or need it
adapted to your business? See [Work with Luumos](#work-with-luumos).

> **Status: pre-release.** The code is being prepared for its first tagged
> release. Until that tag exists, expect breaking changes and do not install it
> on a production database.

## Versions

The connector is available for Odoo 18, 19 and 20, with the same features.
Each Odoo version has its own branch. You are on the branch for **Odoo 19**.

| Odoo | Branch | Python | PostgreSQL |
|------|--------|--------|------------|
| 18.0 | [`18.0`](https://github.com/luumosagency/odoo-shopify-connector/tree/18.0) | 3.10 to 3.14 | 12 or newer |
| 19.0 | [`19.0`](https://github.com/luumosagency/odoo-shopify-connector/tree/19.0) | 3.10 to 3.14 | 13 or newer |
| 20.0 | [`20.0`](https://github.com/luumosagency/odoo-shopify-connector/tree/20.0) | 3.12 to 3.14 | 16 or newer |

Python and PostgreSQL versions are those Odoo itself requires.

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
- **Run it from one place:** a dashboard per store, one Needs Attention list
  across every queue with Retry and Dismiss, and a setup checklist that walks a
  new store from connection to go-live.
- **In your language:** English, German (also Swiss German), French and
  Italian.
- **Reliability:**
  - every sync goes through a queue with priorities, retries and a dead-letter state;
  - webhooks are verified (HMAC-SHA256) and processed exactly once;
  - the API client respects Shopify's cost-based rate limits.

## Requirements

- Odoo 19.0 (Community or Enterprise) with Sales, Inventory and Invoicing
- Python package `httpx`
- A Shopify store, and a custom app with the Admin API scopes the connector needs

## Installation

```bash
pip install httpx
# add this repository to your Odoo addons path, then:
odoo-bin -d <database> -i shopify_connector_by_luumos
```

Then, in Odoo:

1. **Shopify > Configuration > Settings:** enter your Shopify app's Client ID and
   Client Secret.
2. **Shopify > Dashboard > New:** enter the store's address (`my-shop.myshopify.com`)
   and approve the app in Shopify.
3. Back on the store, the setup checklist shows what is left: locations, payment
   methods, products, the syncs to switch on, and the webhooks that take it live.

The full guide, written for people and for AI agents, is in [docs/](docs/README.md):
[getting started](docs/getting-started.md), [daily use](docs/daily-use.md),
[settings](docs/settings.md) and [troubleshooting](docs/troubleshooting.md).
Agents can start from [llms.txt](llms.txt).

### Technical names

Every model, field and method of this module carries the `luumos_shopify`
prefix: models are `luumos.shopify.*` (tables `luumos_shopify_*`), and fields
and methods added to standard Odoo models are `luumos_shopify_*` and
`_luumos_shopify_*`. HTTP endpoints live under `/luumos_shopify/`:

- OAuth redirect (the app's *Allowed redirection URL*):
  `https://<your-odoo>/luumos_shopify/oauth/callback`
- Compliance webhooks: `https://<your-odoo>/luumos_shopify/webhook/customers/data_request`,
  `.../customers/redact` and `.../shop/redact`
- Topic webhooks are registered by the connector after the OAuth install.

None of these names clash with other Shopify connectors, so
another connector's data can stay in the database during a migration. Never
let two connectors import from the same store at the same time.

## Extending

Warehouses (3PL), carrier routing and returns apps connect through extension
points with safe defaults. See [EXTENDING.md](EXTENDING.md).

## Work with Luumos

The connector is free and stays free. When you want the people who built it at
your side, talk to us directly.

### Switching connectors in a running business

Your store keeps selling while you move. The orders, payments, deliveries and
returns already in Odoo stay consistent with Shopify, and nothing is imported
twice. We plan the switch with you, rehearse it on a copy of your database, run
the cutover and stay with you through the first weeks live.

### Customization

Bridges to your warehouse (3PL), carriers and tracking services, B2B and
wholesale flows, marketplaces, reports, or a process only your business has.
Built on the connector's extension points, so your changes survive updates.
Support retainers are available.

### Looking for a partner

Need an implementation partner for Odoo and Shopify, or are you an Odoo partner
or agency who wants to offer this connector to your clients? We work with you on
projects, as a second line behind your support team, or hand in hand on the
whole rollout.

**Contact:** Franco Steiner, [franco@luumos.ch](mailto:franco@luumos.ch),
[luumos.ch](https://luumos.ch)

## Contributing

Issues and pull requests are welcome. Please run the module's test suite before
opening a pull request.

## License

[LGPL-3.0](LICENSE). Copyright Luumos Agency by Franco Steiner.
