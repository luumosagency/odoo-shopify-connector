# Troubleshooting

Start with **Shopify > Operations > Jobs > Needs Attention**: almost every
problem shows up there with its error. Fix the cause, then **Retry** the job.

## An order did not arrive

1. Is **Orders** on in Settings, and is the store **Connected** (not Paused)?
2. Look for the order in **Shopify > Operations > Queues > Orders**, filtered on
   its Shopify number. If it is there and failed, the error says why.
3. Are the webhooks active? Open the store and check **Webhooks** at the top. If
   some are missing, click **Repair Webhooks** on the **Syncs** tab.
4. Still nothing: bring it in with **Import / Export** on the store, by its
   Shopify ID. **Fetch Missing Orders Daily** in Settings does this every day for
   the last three days.

## Common errors in Needs Attention

| Error says | What to do |
|---|---|
| No journal for a payment method | Store, **Payments** tab: pick a journal for that method, then Retry. |
| A location is not mapped | Store, **Locations** tab: pick the warehouse, then Retry. |
| A product or variant is not linked | Run **Link Existing Products**, or create the product, then Retry. |
| Tax mismatch | Store, **Taxes** tab: add the missing fiscal position (**Find Missing Rows** helps), then Retry. |
| Access denied / missing scope | Add the scope under **Settings > Access Scopes**, then **Reconnect** the store. |
| Order is locked | The order falls in a lock period or was already finished. Edit it by hand or remove the lock. |

## Stock in Shopify is wrong

- Is **Stock** on in Settings, **Send Stock Levels** on the store's **Syncs**
  tab, and **Export Stock** ticked on the location?
- **Compare Stock per Location** on the **Locations** tab lists every
  difference without changing anything.

## A delivery did not reach Shopify

- Are **Fulfillments** on in Settings and **Send Fulfillments** on the store's
  **Syncs** tab?
- Look in **Queues > Fulfillments**. Deliveries validated while the switch was
  off are sent by the daily job when **Resend Missed Since** is set on the
  store.

## Webhooks fail

- A wrong **Client Secret** in Settings makes every webhook fail verification.
- Odoo must be reachable over HTTPS from the internet at the address in
  **Settings > General > web.base.url**. After moving Odoo to a new address,
  click **Recreate All** on each store's **Syncs** tab.

## The store shows Uninstalled

The app was removed in Shopify. Click **Reconnect** on the store and approve it
again. Nothing in Odoo is lost.

## Getting help

- Bugs and questions: open an issue on
  [GitHub](https://github.com/luumosagency/odoo-shopify-connector/issues).
- Hands-on help, customization or a switch from another connector in a running
  business: [franco@luumos.ch](mailto:franco@luumos.ch).
