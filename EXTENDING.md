# Extending the connector

The connector talks to Shopify and to standard Odoo only. Warehouses (3PL),
carrier routing and returns apps plug in through **extension points**: methods
with a safe default (no-op) that a bridge module overrides with `_inherit`.
Install the connector on its own and every method below does nothing.

All extension points start with `_luumos_shopify_`, the module's own prefix, so
a bridge never collides with methods of Odoo or of other connectors.

## External warehouse (3PL)

A delivery that is already at a warehouse must be cancelled there before Odoo
cancels or changes it. The connector calls these methods on `stock.picking`
from Cancel in Shopify, Remove Items, customer cancel requests, and Shopify
order edits (address, quantity, added lines).

| Method | Default | A bridge returns |
|---|---|---|
| `_luumos_shopify_3pl_applies()` | `False` | `True` when this delivery is at the warehouse and must be cancelled there first |
| `_luumos_shopify_3pl_cancel_blockers()` | `{}` | `{picking: 'too_late' \| 'error'}` for the deliveries it would refuse right now. Read-only, called before the first cancel |
| `_luumos_shopify_3pl_try_cancel(reason=None)` | `'skipped'` | `'cancelled'`, `'too_late'` (already picking), `'error'` (unreachable) or `'skipped'`. Never raises |
| `_luumos_shopify_3pl_resend()` | no-op | queue the deliveries to be sent again with the lines that are left |
| `_luumos_shopify_3pl_skip_cancel_context()` | `{}` | context keys that switch off the bridge's own cancel hooks while the connector drives the warehouse |
| `_luumos_shopify_3pl_blocked_message(blocked)` | generic text | one line per blocked delivery, in the warehouse's terms |

The connector guarantees:

- all deliveries are checked with `_luumos_shopify_3pl_cancel_blockers` before the first
  `_luumos_shopify_3pl_try_cancel`, so a refusal changes nothing;
- when the warehouse is too late or unreachable, an import never fails: the
  order stays as it is and the users in *Settings › Shopify › Cancel To-Dos For*
  get one To-Do;
- deliveries that carry `luumos_shopify_fulfillment_id` were fulfilled in Shopify and
  must never be sent to the warehouse.

**Edit hold.** `stock.picking._luumos_shopify_order_edit_held()` is `True` while the
Shopify order behind a delivery is younger than the edit window (system
parameter `shopify_connector_by_luumos.order_edit_hold_minutes`, default 15,
0 switches it off). A bridge should not send such a delivery yet, so the
customer can still edit the order.

**Replacements.** `stock.picking._luumos_shopify_tag_replacement_delivery(reason)` is
called on the delivery of a free replacement (Replace Items wizard) with its
`luumos.shopify.order.reason`. Use it to pass the reason on to the warehouse.

## Carrier routing

| Method | Default | Purpose |
|---|---|---|
| `luumos.shopify.order.queue.line._luumos_shopify_carrier_lock_vals()` | `{}` | extra `sale.order` values written when the customer's checkout choice is mapped to a carrier, so automatic routing leaves it alone |
| `stock.picking._luumos_shopify_delivery_address_moved()` | no-op | called after Shopify moved open deliveries to another country or zip; pick the carrier again here |

## Returns apps

| Method | Default | Purpose |
|---|---|---|
| `stock.picking._luumos_shopify_delivery_kind_domains()` | exchange and replacement lines of this module | add your own marker for exchange or replacement deliveries |
| `luumos.shopify.return.queue.line._luumos_shopify_exchange_replacement_lines(order, picking)` | lines with `luumos_shopify_exchange_return_picking_id == picking` | add exchange lines your app tagged its own way |
| `stock.picking._luumos_shopify_exchange_checkout_amounts()` | `(0.0, 0.0)` | `(paid, return_fee)` your checkout collected for this exchange; only what exceeds the fee is treated as an upgrade payment |
| `account.move._luumos_shopify_is_exchange_credit_note()` | `False` | `True` for credit notes your app creates for exchanges, so posting them does not queue a Shopify return close with refund (an exchange owes goods, not money) |

## Example

```python
from odoo import models


class StockPicking(models.Model):
    _inherit = 'stock.picking'

    def _luumos_shopify_3pl_applies(self):
        self.ensure_one()
        return bool(self.my_wms_order_id) and self.state not in ('done', 'cancel')

    def _luumos_shopify_3pl_try_cancel(self, reason=None):
        self.ensure_one()
        answer = self.env['my.wms'].cancel(self.my_wms_order_id, reason)
        return {'ok': 'cancelled', 'picking': 'too_late'}.get(answer, 'error')
```

Need a bridge for your warehouse, carrier or returns app? Luumos builds them:
hello@luumos.ch.
