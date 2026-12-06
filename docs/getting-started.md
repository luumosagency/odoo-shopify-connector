# Getting started

From an empty Odoo database to a store that syncs. Plan about an hour for the
first store.

## What you need

- Odoo 18 (Community or Enterprise) with Sales, Inventory and Invoicing.
- The Python package `httpx` on the Odoo server.
- Odoo reachable from the internet over HTTPS. Shopify sends webhooks to it and
  redirects you back to it when you connect a store.
- Owner or staff access to the Shopify store, with permission to install apps.
- An Odoo user with the access right **Shopify: Administrator** for the setup.
  **Shopify: User** sees the dashboard, queues and records only.

## 1. Create the Shopify app

Odoo talks to Shopify through an app that you own. Create it in the Shopify Dev
Dashboard (or in your Shopify Partner account).

1. Create a new app.
2. Set the **Allowed redirection URL** to
   `https://<your-odoo>/luumos_shopify/oauth/callback`.
3. Set the compliance webhooks (customer data request, customer redact, shop redact) to
   `https://<your-odoo>/luumos_shopify/webhook/customers/data_request`,
   `https://<your-odoo>/luumos_shopify/webhook/customers/redact` and
   `https://<your-odoo>/luumos_shopify/webhook/shop/redact`.
4. Copy the app's **Client ID** and **Client Secret**.

You don't need to pick scopes in Shopify: Odoo asks for them when it connects a
store. The default list is under **Settings > Shopify App > Access Scopes**.
Orders older than 60 days need the `read_all_orders` scope, which Shopify may ask
you to justify.

## 2. Install the module

```bash
pip install httpx
odoo-bin -d <database> -i shopify_connector_by_luumos
```

Or add the repository to your addons path and install **Shopify Connector by
Luumos** from the Apps menu.

## 3. Enter the app in Odoo

**Shopify > Configuration > Settings > Shopify App:** paste the Client ID and the
Client Secret, then save. The Client Secret also verifies every webhook, so a
wrong value makes webhooks fail too.

## 4. Add the store

**Shopify > Dashboard > New** (or **Add a Store** on the store list):

1. Paste the store address. `my-shop`, `my-shop.myshopify.com`, a link to the
   store and the admin link (`admin.shopify.com/store/my-shop`) all work. A
   custom domain such as `www.my-shop.com` does not: Shopify shows the
   `.myshopify.com` address under **Settings > Domains**.
2. Click **Add and Connect**. Shopify asks you to approve the app, then sends you
   back to the store in Odoo.

**Add Without Connecting** creates the store now and lets you connect it later
with **Connect to Shopify** on the store.

## 5. Work through the setup checklist

The store's form opens with a checklist. Each row turns green as soon as the
step is done, and the button on the row does the step for you.

1. **Add your Shopify app** — done in step 3.
2. **Connect this store** — done in step 4.
3. **Map your locations.** Click **Import Locations**, then pick the Odoo
   warehouse for each Shopify location on the **Locations** tab. Orders are
   delivered from that warehouse, and its stock goes back to Shopify. Untick
   **Export Stock** for a location Odoo should not update.
4. **Map your payment methods.** Click **Find Payment Methods**, then pick a
   journal for each method on the **Payments** tab. Orders paid with a method
   that has no journal wait until you add one.
5. **Link your products.** Click **Link Existing Products**. Every Shopify
   variant is matched to its Odoo product by SKU or barcode (choose which on the
   **Products** tab). Nothing is created or changed: products that don't match
   are listed in the result. To create the missing ones in Odoo, use **Import
   Next Batch** on the same tab. Customers work the same way on the
   **Customers** tab.
6. **Choose what to sync.** In Settings, switch on the flows you want: orders,
   fulfillments, stock, products, customers, returns, refunds. What Odoo sends
   to Shopify also needs the store's own switch on its **Syncs** tab: **Send
   Stock Levels**, **Send Product Changes** and **Send Fulfillments** are off
   until you turn them on, so connecting a live store changes nothing in
   Shopify by surprise.
7. **Go live.** Click **Register Webhooks**. From now on Shopify tells Odoo about
   every change as it happens.

When all seven are green, the checklist folds away, and the store's card on the
dashboard stops showing "Setup: X of 7 done".

## Before you switch on orders

- **Taxes:** check the **Taxes** tab. Each Shopify market and country needs a
  fiscal position; **Find Missing Rows** proposes them from your real orders.
- **Extra amounts:** in Settings, pick the service products for shipping,
  discounts, gift cards, duties, tips and rounding, so Odoo totals match Shopify
  to the cent.
- **Test orders:** under **Orders > Test Orders**, pick a warehouse that never
  ships (a backlog, for example). Orders tagged `testorder` in Shopify, on the
  order or on its customer, go there instead of to your real warehouse. Tag
  your test customer once and every order it places is covered.
- **Old orders:** the connector imports orders from the moment you switch the
  sync on. To bring in a specific order or a date range, use **Import / Export**
  on the store.

Already running another Shopify connector on this database? Never let two
connectors import from the same store at the same time. Luumos moves running
businesses from one connector to the other as a service:
[franco@luumos.ch](mailto:franco@luumos.ch).
