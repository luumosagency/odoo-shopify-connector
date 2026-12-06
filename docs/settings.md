# Settings

Two places hold the configuration:

- **Shopify > Configuration > Settings** — the app and the switches that apply
  to every store.
- **The store's form** (Shopify > Configuration > Stores, or a card on the
  dashboard) — everything specific to one store, on its tabs.

## Shopify > Configuration > Settings

### Shopify App

| Setting | What it does |
|---|---|
| Client ID, Client Secret | The credentials of your Shopify app. The secret also verifies every webhook. |
| Access Scopes | What Odoo asks Shopify for when a store connects. After a change, click **Reconnect** on each store. |

### What to Sync

One switch per flow, for every store. Off stops new work for that flow; work
already waiting stays and resumes when you switch it on again.

| Switch | Direction | What it does |
|---|---|---|
| Orders | Shopify → Odoo | New and changed orders become sales orders. |
| Fulfillments | Odoo → Shopify | Validated deliveries become Shopify fulfillments with tracking. |
| Stock | Odoo → Shopify | Stock changes go to Shopify per mapped location. |
| Products | both | New Shopify products are imported; changes to linked products go back. |
| Customers | Shopify → Odoo | Customers and addresses, matched by email. |
| Returns | Shopify → Odoo | Returns opened in Shopify become return transfers. |
| Refunds | Shopify → Odoo | Refunds become credit notes with the refund payment. |
| Metafields | both | As set up in the store's metafield mappings. |

What Odoo sends to Shopify also needs the store's own switch on its **Syncs**
tab (see below).

### Order Changes Made in Odoo

| Switch | What it does |
|---|---|
| Cancellations | **Cancel in Shopify** on a sales order cancels, refunds and restocks the order in Shopify. |
| Item Removals | **Remove Items** also refunds the removed items in Shopify. Off: only the Odoo credit note. |
| Replacements | **Replace Items** also adds the free replacement items to the Shopify order. |
| Customer Cancel Requests | Answers cancel requests customers send from their Shopify account, after checking the warehouse. Needs Cancellations and Item Removals. |
| To-Dos For | Who gets a To-Do when a cancellation came too late. Empty: the order's salesperson. |

### Order Lines for Extra Amounts

Service products for the parts of a Shopify order that are not products:
shipping, discounts, gift cards, duties, tips and rounding. With all of them set,
the Odoo total matches Shopify to the cent. Leave one empty and that amount
becomes a note line instead. Without a discount product, discounts become a
percentage on the product lines.

### Shopify Payments Payouts

| Setting | What it does |
|---|---|
| Import Payouts | Every day, imports new Shopify Payments payouts as bank statements and matches their lines to invoices and refunds. |
| Payout Journal | The bank journal the payouts go into. |

### Safety Nets

| Setting | What it does |
|---|---|
| Repair Webhooks Daily | Re-creates webhooks that went missing in Shopify. |
| Fetch Missing Orders Daily | Looks for order numbers missing from the last three days and imports them. |

### Cleanup

Deletes finished queue lines, old logs, old API call records and old Shopify
changelog entries after the number of days you set. Failed and waiting work is
never deleted.

## The store's tabs

| Tab | What you set there |
|---|---|
| Syncs | What Odoo sends to this store: **Send Stock Levels**, **Send Product Changes**, **Send Fulfillments**, all off until you turn them on. **Email Customer on Shipment**. **Resend Missed Since**: from when the daily job may resend deliveries that never reached Shopify. Webhook buttons: **Register Webhooks**, **Repair Webhooks**, **Recreate All**. |
| Orders | Default warehouse, sales team, order number prefix, test orders (warehouse and tag), locking of cancelled and returned orders, and lock periods: date ranges whose synced orders can no longer be edited (for example after closing the books). |
| Returns | **Create Credit Lines** for imported returns. **Send Returns to Shopify**: returns raised in Odoo go to Shopify by themselves. **Email Customer on Refund**. |
| Products | **Link Existing Products** (match by SKU or barcode) and **Import Next Batch** to create the products Odoo doesn't have yet. |
| Customers | The same for customers. |
| Locations | Each Shopify location's warehouse, stock location and return location, and whether Odoo sends its stock. **Compare Stock per Location** shows differences without changing anything. |
| Payments | Each payment method's journal, and whether its orders are invoiced and their deliveries validated automatically. |
| Taxes | Fiscal positions per market and country, the fallback tax, and what to do when Shopify's tax and Odoo's differ. |
| Markets | Shopify markets with their pricelists, and discount codes. |
| Metafields | Which Odoo field fills which Shopify metafield, and in which direction. |
| Technical | Connection details, the Shopify API version and the rate limit. Only for administrators. |
