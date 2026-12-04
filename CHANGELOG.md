# Changelog

All notable changes to this project are documented here. Versions follow Odoo's
`<odoo series>.<major>.<minor>.<patch>` scheme.

## [Unreleased]

### Changed
- Ported to Odoo 20.0 (`20.0.1.0.0`), on top of the 19.0 port: access rights
  and the instance multi-company rule as `ir.access` records
  (`security/ir.access.csv`), stock move and move line unit as `uom_id`,
  `PG_CONCURRENCY_EXCEPTIONS_TO_RETRY` from `odoo.sql_db`, `api.ormcache`,
  unit rounding through `uom.uom.compare`, the scrap flag `is_scrap` in the
  transfer form, and `type="bytes"` for the partner image. Odoo 20 dropped
  `res.partner.company_name`: the company line of a Shopify address is kept
  in `luumos_shopify_company_name` (shown on the contact's Shopify tab and in
  the address dialog) and sent back on export. Settings now store a
  switched-off sync as `False` instead of deleting it, so every sync switch is
  read with `ir.config_parameter.get_bool`; parameters use the typed
  `get_str`/`set_str` API. Odoo 20 only links sale-selectable routes to order
  lines, so routing a split Shopify order marks the target warehouse's
  delivery route "Selectable on Sales Order Line". Binary values go through
  `BinaryValue` and attachments through `raw`. Requires Python 3.12 to 3.14
  and PostgreSQL 16 or newer.
- Ported to Odoo 19.0 (`19.0.1.0.0`): unique constraints as `models.Constraint`
  (same database names as on 18.0), groups under a `res.groups.privilege`,
  `odoo.fields.Domain` instead of `odoo.osv.expression`, sale order line fields
  `tax_ids`, `product_uom_id` and `route_ids`, transfers linked to their order
  through `sale_id` (procurement groups are gone), the picking form's
  `move_ids` list, the renamed quotation send buttons, search view groups
  without `string`, settings action without `target="inline"`, the
  `Product Unit` precision, and no `res.partner.mobile`. Stock moves carry no
  `name`, `_apply_inventory` takes the inventory `date`, controller messages
  are translated through `instance.env._`, and the test-runner check uses
  `odoo.modules.module.current_test`.
- Odoo 19 writes the address of a `contact`-type child, and its VAT, on to the
  parent. A Shopify address that lands on such a child (a customer matched by
  email to a contact of a company or dance school) now turns the child into an
  `other` address in the same write, and GDPR redaction of a child blanks its
  own address but leaves the parent's address and VAT alone.
- Odoo 19 links a transfer to its sale order only through its moves' sale
  lines. A return imported from Shopify now puts each move on the order line it
  was sold on (`sale_line_id`), never `to_refund`, so the return shows on its
  order while `qty_delivered` and invoicing stay untouched.

### Added
- First public version of the connector, prepared for release `18.0.1.0.0`.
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
