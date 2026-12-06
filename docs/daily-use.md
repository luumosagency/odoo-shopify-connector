# Daily use

Once a store is live, the connector runs by itself. This page covers the few
places where people step in.

## The dashboard

**Shopify > Dashboard** shows one card per store: whether it is connected, how
much work is waiting, and how many jobs need attention. Open a store to see the
same numbers as buttons at the top of its form: **Waiting**, **Needs Attention**
and **Webhooks**.

A store has four states:

| State | Meaning |
|---|---|
| Connected | Syncing normally. |
| Not Connected | Added, but the app was never approved. Click **Connect to Shopify**. |
| Paused | **Pause** stops every sync for this store; work waits until you click **Resume**. |
| Uninstalled | The app was removed in Shopify. Click **Reconnect** to approve it again. |

## Jobs

Every change between Odoo and Shopify is a job: an order to import, a delivery
to send, a stock level to update. Jobs run in the background within seconds to
minutes.

- **Shopify > Operations > Jobs > Needs Attention** is the only list you need to
  watch. It shows jobs that failed, with the error Shopify or Odoo returned.
- **All Jobs** shows everything, filterable by store, direction, type and state.
- **Queues** shows the same jobs grouped by type (Orders, Fulfillments, Returns
  and so on), for when you want to look at one flow.

A job that fails for a temporary reason (Shopify busy, a network error, a record
locked by another user) retries by itself with growing pauses, up to 8 attempts.
A job that fails for a reason that won't go away on its own (a missing product,
a payment method without a journal) stops at once and shows up in Needs
Attention.

What to do with a job in Needs Attention:

1. Read the error. Click **Open Details** for the full message and the data
   Shopify sent.
2. Fix the cause in Odoo: map the location, add the journal, link the product.
3. Select the job and click **Retry**.

**Dismiss** marks a job as handled without running it. Use it for work you did
by hand, or for a test order you don't want in Odoo.

## Orders

Orders arrive from Shopify as sales orders, confirmed, with the customer, the
delivery address, taxes, discounts and shipping. Depending on the payment
method's settings (**Payments** tab), Odoo also creates the invoice, registers
the payment and validates the delivery.

The **Shopify** button on a sales order opens the same order in Shopify.

### Changing an order from Odoo

Only when the matching switch is on under **Settings > Order Changes Made in
Odoo**:

- **Cancel in Shopify** cancels the order in Shopify too, refunds the customer
  and restocks the items there.
- **Remove Items** removes some lines, in Odoo and in Shopify, and refunds them
  if the setting says so.
- **Replace Items** adds free replacement items to the order, in Odoo and in
  Shopify.

### Customer cancel requests

When customers can ask to cancel from their Shopify account, the requests land
in **Shopify > Operations > Jobs > Customer Cancel Requests**. Odoo checks with
the warehouse first: if the order has not shipped, it cancels it (or removes
the items asked for) and answers the request in Shopify. If it is too late, the
request is marked **Too late** and the person set in Settings gets a To-Do.

## Deliveries

When a delivery for a Shopify order is validated, Odoo sends the fulfillment to
Shopify with the carrier and tracking number (store, **Syncs** tab: **Send
Fulfillments**). Shopify emails the customer its shipping confirmation when
**Email Customer on Shipment** is on. Orders split across several
locations are fulfilled per location.

## Returns and refunds

- A return opened in Shopify becomes a return transfer in Odoo, linked to the
  original delivery.
- A refund made in Shopify becomes a credit note with the refund payment.
- A return received in Odoo for a Shopify order can be sent to Shopify with
  **Create Return in Shopify** on the return transfer. With **Send Returns to
  Shopify** on (store, **Returns** tab) this happens by itself.
- On the credit note of such a return, **Close and Refund** refunds the customer
  in Shopify and closes the return there.

## Payouts

With **Settings > Shopify Payments Payouts** on, Odoo imports each Shopify
Payments payout as a bank statement in the payout journal and matches its lines
to the invoices and refunds they pay. Reconcile the statement against your bank
as usual.

## Products, stock and customers

- **Stock:** with **Send Stock Levels** on (store, **Syncs** tab), every stock
  change in Odoo is sent to Shopify for the mapped locations with **Export
  Stock** ticked. **Compare Stock per Location**
  (store, **Locations** tab) lists the differences without changing anything.
- **Products:** new Shopify products are imported, and changes to linked
  products in Odoo go back to Shopify when **Send Product Changes** is on
  (store, **Syncs** tab).
- **Customers:** customers are matched by email, so nobody is created twice.
  **Shopify > Configuration > Tools > Merge Duplicate Customers** cleans up
  duplicates that existed before.

## One-off imports and exports

**Import / Export** on a store runs a single sync on demand: an order, product
or customer by its Shopify ID, all orders of a date range, or one delivery.
Use it to bring in an order that was placed before the sync was switched on, or
to resend something after a fix.
