# -*- coding: utf-8 -*-
"""Shopify order queue — inbound UPDATE + inbound CREATE.

A full ``sale.order`` is constructed from a Shopify order when no Odoo order is
yet mapped. The UPDATE path maps a thin webhook / re-fetch onto an
already-linked order.

Business rules:

* Idempotency-first — resolve through ``luumos.shopify.external.id`` ('order') before any
  write; re-processing a line never spawns a second sale.order.
* Partner — resolve via ``external.id`` ('customer'); fall back to the customer
  queue's email-dedup rule (``=ilike`` email, empty-parent-email promotion); create a
  minimal partner only when the order truly carries no linkable customer.
* Lines — resolve each variant via ``external.id`` ('variant') → SKU → barcode.
  An unresolved variant raises a RETRYABLE error so the line self-heals once the
  product sync catches up (see ``_luumos_shopify_resolve_variant`` for the rationale); we
  never mint a placeholder product.
* Tax — fiscal position from ``luumos.shopify.tax.mapping._luumos_shopify_resolve``; Shopify gross
  prices are pre-stripped to net at the boundary (BACKLOG "Tax inclusion"), and
  Odoo's standard exclude taxes carry the rate.
* Rounding — after building lines, compare Odoo's total to Shopify's; add one
  order-level rounding line when the drift exceeds €0.05 (BACKLOG "Rounding
  tolerance"), log-only within tolerance.
"""
import json
import logging

from markupsafe import Markup

from odoo import _, api, fields, models

from ...services.graphql_client import ShopifyAPIError
from ...services.graphql_ops.order import ORDER_HYDRATE
from ...services.graphql_ops.order_mark_paid import (
    ORDER_MARK_AS_PAID,
    ORDER_PAYMENT_STATE,
)
from ...services.graphql_ops.order_replacement import (
    ORDER_EDIT_ADD_VARIANT,
    ORDER_EDIT_BEGIN,
    ORDER_EDIT_COMMIT,
    ORDER_LINE_ITEMS,
)
from ...services.shopify_datetime import luumos_shopify_parse_datetime

_logger = logging.getLogger(__name__)

# BACKLOG "Rounding tolerance per order": accept ≤€0.01/line drift silently; add
# an order-level rounding line only when the whole-order mismatch exceeds €0.05.
ROUNDING_TOLERANCE = 0.05
# Ceiling on the quantity-scaled rounding budget (see
# ``_luumos_shopify_rounding_budget``). Above this a mismatch is no longer a per-unit
# rounding artefact — it is a missing line — and must stay visible.
MAX_ROUNDING_BUDGET = 1.00


class LuumosShopifyOrderQueue(models.Model):
    _name = 'luumos.shopify.order.queue'
    _inherit = 'luumos.shopify.queue.header.mixin'
    _description = 'Shopify Order Queue'

    line_ids = fields.One2many('luumos.shopify.order.queue.line', 'luumos_shopify_queue_id', string='Lines')


class LuumosShopifyOrderQueueLine(models.Model):
    _name = 'luumos.shopify.order.queue.line'
    _inherit = ['luumos.shopify.queue.line.mixin', 'luumos.shopify.payment.match.mixin']
    _description = 'Shopify Order Queue Line'

    _luumos_shopify_entity_type = 'order'
    _luumos_shopify_header_model = 'luumos.shopify.order.queue'
    _luumos_shopify_sync_param = 'shopify_connector_by_luumos.sync_order'
    # New orders are drained the moment they are enqueued rather than on the
    # next cron tick — a minute of lag on a fresh order is visible.
    _luumos_shopify_drain_cron = 'shopify_connector_by_luumos.ir_cron_luumos_shopify_drain_order'
    _luumos_shopify_purge_param = 'shopify_connector_by_luumos.shopify_order_queue_dlt'

    # Orders ALWAYS re-fetch via GraphQL (ignore the thin webhook body): the whole
    # CREATE path — line prices, taxes, discounts, duties, addresses, transactions
    # — is built on the GraphQL camelCase shape (ORDER_HYDRATE). A webhook delivers
    # a REST snake_case body (line_items[].price, price_set.shop_money.amount) whose
    # field names don't match, so using it verbatim imports price_unit = 0 and drops
    # tax/discount data.
    _luumos_shopify_force_full_fetch = True

    luumos_shopify_queue_id = fields.Many2one(
        'luumos.shopify.order.queue', required=True, ondelete='cascade', index=True,
    )
    luumos_shopify_order_edit_committed = fields.Boolean(
        string='Order Edit Committed', copy=False,
        help='Set (and durably committed) right after the OUTBOUND order-export '
             'orderEditCommit succeeds. A retry of this line then skips the edit '
             'mutations and only redoes the line-item write-back, so the Shopify '
             'order is never edited twice.',
    )

    # ------------------------------------------------------------------ #
    #  Hydrate seam                                                       #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_hydrate_query(self):
        """Return ``(query, variables)`` for a full order-by-GID fetch.

        The mixin's ``_luumos_shopify_hydrate()`` calls this whenever the webhook
        payload is thin; it unwraps the single ``order`` root for us. The query
        (``services/graphql_ops/order.py:ORDER_HYDRATE``) captures everything the
        CREATE path needs: line items (variant GID + qty + price + tax +
        discount allocations + duties), shipping lines, order-level discount
        applications, billing/shipping address, transactions (gateway) and the
        header totals used for the rounding reconciliation.
        """
        self.ensure_one()
        return ORDER_HYDRATE, {'id': self.external_id}

    # ------------------------------------------------------------------ #
    #  Inbound handler                                                    #
    # ------------------------------------------------------------------ #

    def _process_inbound(self):
        """Import / update a Shopify order.

        Idempotency-first: resolve the order through ``luumos.shopify.external.id``
        ('order'). If it EXISTS → the UPDATE path (write the header
        status/tags fields). If it does NOT → build a fresh
        ``sale.order`` (CREATE path).

        Both paths return ``res_model``/``res_id`` alongside the cost, so the
        line ends up LINKED to the order it imported — the mixin's
        ``_luumos_shopify_stamp_linked_record`` only fills a link a handler hands it.
        """
        self.ensure_one()
        instance = self.luumos_shopify_instance_id
        Mapper = self.env['luumos.shopify.external.id'].sudo()

        # --- Hydrate (webhook body or GraphQL re-fetch) ---
        # The historic UPDATE path parsed the payload inline; route both paths
        # through the shared hydrate seam so a thin (GID-only) webhook triggers a
        # full ORDER_HYDRATE fetch and the CREATE path always sees complete data.
        body = self._luumos_shopify_hydrate()
        if not body:
            raise ValueError('Order line has neither payload body nor external_id to fetch from.')

        external_id = (body.get('admin_graphql_api_id') or body.get('id')
                       or self.external_id)
        if not external_id:
            raise ValueError('Order has no external id (admin_graphql_api_id / id).')

        # --- Idempotency: already mapped / already an Odoo order? ---
        order_record = Mapper._luumos_shopify_resolve(instance, 'order', external_id)
        if not order_record:
            order_record = self.env['sale.order'].sudo().search([
                ('luumos_shopify_instance_id', '=', instance.id),
                ('luumos_shopify_external_id', '=', external_id),
            ], limit=1)

        if order_record and order_record.locked:
            # A LOCKED order (cancelled and locked, or done) is finished in Odoo.
            # Order-locking modules may raise on any write to it, so the line
            # would only burn its retries into a dead letter. Skip it — no write,
            # no workflow.
            _logger.info(
                'shopify_connector_by_luumos: order %s is locked in Odoo — Shopify update '
                'skipped.', order_record.name)
            return {'actual_cost': self._luumos_shopify_hydrate_cost(body),
                    'summary': 'Order %s is locked in Odoo — update skipped' % order_record.name,
                    'res_model': 'sale.order', 'res_id': order_record.id}

        if order_record:
            # UPDATE path — write the header fields, then RE-RUN the payment
            # workflow. This is what makes a `pending` → `paid` transition (the
            # orders/paid webhook) actually produce the invoice + payment: on
            # CREATE an unpaid order is only confirmed, so without this the money
            # arriving later would never be booked. The workflow is idempotent
            # (skips already-confirmed / already-invoiced / already-paid), so a
            # repeat update that changes nothing is a cheap no-op.
            header_vals = self._luumos_shopify_order_header_vals(
                instance, external_id, body, order=order_record)
            gateway = self._luumos_shopify_apply_payment_gateway(instance, body, header_vals)
            # Snapshot the header fields this UPDATE writes BEFORE the write, so
            # the result summary can spell out the actual old→new changes
            # — e.g. financial status "pending" → "paid" — instead of a
            # bland "Updated order X".
            before = self._luumos_shopify_order_snapshot(order_record)
            customer_lang = self._luumos_shopify_order_customer_lang(body)
            if (customer_lang and 'lang' in order_record._fields
                    and not order_record.lang):
                header_vals['lang'] = customer_lang
            order_record.with_context(luumos_shopify_bypass_lock=True).write(header_vals)
            self._luumos_shopify_warn_late_test_tag(
                instance, order_record, before.get('luumos_shopify_tags'), body)
            Mapper._luumos_shopify_set(instance, order_record, 'order', external_id)
            # Order edits: a delivery address the customer changed in Shopify
            # moves the open deliveries (resent to the warehouse when already there).
            self._luumos_shopify_sync_shipping_address(order_record, body)
            # While the order is still UN-invoiced, correct the
            # SO line quantities from the edited Shopify body BEFORE the payment
            # workflow runs, so the invoice books the adjusted amount. A quantity
            # delta AFTER the invoice exists is the credit-note / refund path's
            # job — this no-ops there.
            self._luumos_shopify_sync_order_line_quantities(order_record, body)
            # A product ADDED to the order in Shopify (order edit) arrives as a
            # line item with no matching SO line — append it so the order + its
            # invoice reflect the addition. Runs before the workflow so
            # the new (un-invoiced) line gets booked.
            self._luumos_shopify_add_new_order_lines(instance, order_record, body)
            # RISK GATE: a risky order
            # is still confirmed but HELD OUT of the auto invoice/payment workflow
            # for manual review. Non-risky orders run the workflow exactly as
            # before — this also lets a later update whose risk clears to `accept`
            # finally book the payment.
            # TAX GATE: an order the CREATE path held for a tax mismatch stays
            # held — an update (paid, fulfilled) must not invoice it.
            if order_record._luumos_shopify_is_risky():
                order_record._luumos_shopify_hold_risky_for_review()
            elif order_record._luumos_shopify_is_tax_held():
                order_record._luumos_shopify_keep_tax_hold()
            else:
                order_record._luumos_shopify_apply_payment_workflow(
                    gateway,
                    body.get('displayFinancialStatus') or body.get('financial_status'),
                    transactions=self._luumos_shopify_transaction_nodes(body),
                )
            # Stamp the Shopify transaction detail onto the registered payment(s)
            # (best-effort; runs AFTER the workflow so the payment exists).
            self._luumos_shopify_apply_payment_details(instance, order_record, body)
            self._luumos_shopify_record_order_mirrors(instance, order_record, body)
            self._luumos_shopify_maybe_cancel(order_record, body)
            self._luumos_shopify_schedule_mail_events(order_record)
            # Queue any refund on the Shopify order that Odoo never saw.
            # This is what makes a re-sync RECOVER a refund whose webhook was
            # missed.
            self._luumos_shopify_backfill_refunds(instance, order_record, body)
            order_record._luumos_shopify_stamp_sync()
            summary = self._luumos_shopify_safe_summary(
                lambda: self._luumos_shopify_order_update_summary(order_record, before))
            return {'actual_cost': self._luumos_shopify_hydrate_cost(body), 'summary': summary,
                    'res_model': 'sale.order', 'res_id': order_record.id}

        # CREATE path.
        order_record = self._luumos_shopify_create_order(instance, external_id, body)
        Mapper._luumos_shopify_set(instance, order_record, 'order', external_id)
        # The address the order was placed with: a later Shopify change of it
        # is an order edit (see _luumos_shopify_sync_shipping_address).
        order_record.with_context(luumos_shopify_bypass_lock=True).luumos_shopify_shipping_address_key = (
            self._luumos_shopify_shipping_address_key(order_record.partner_id, body))
        # Stamp the Shopify transaction detail onto the registered payment(s)
        # (best-effort; _luumos_shopify_create_order already ran the payment workflow).
        self._luumos_shopify_apply_payment_details(instance, order_record, body)
        self._luumos_shopify_record_order_mirrors(instance, order_record, body)
        self._luumos_shopify_maybe_cancel(order_record, body)
        self._luumos_shopify_schedule_mail_events(order_record)
        # An order imported for the FIRST time can already carry refunds — a
        # backfilled order, or one refunded before the shop was connected.
        self._luumos_shopify_backfill_refunds(instance, order_record, body)
        order_record._luumos_shopify_stamp_sync()
        summary = self._luumos_shopify_safe_summary(lambda: 'Created order %s' % order_record.name)
        return {'actual_cost': self._luumos_shopify_hydrate_cost(body), 'summary': summary,
                'res_model': 'sale.order', 'res_id': order_record.id}

    # ------------------------------------------------------------------ #
    #  Missed-refund backfill                                     #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _luumos_shopify_refund_nodes(body):
        """Normalise ``Order.refunds`` across the GraphQL and webhook shapes.

        GraphQL returns a plain LIST of ``Refund`` (not a connection), each with
        an ``id`` that is already a GID. A REST-shaped webhook body carries the
        same array with a numeric ``id`` plus ``admin_graphql_api_id``.
        """
        refunds = (body or {}).get('refunds')
        if isinstance(refunds, dict):          # defensive: connection shape
            refunds = refunds.get('nodes') or []
        return [r for r in (refunds or []) if isinstance(r, dict)]

    @staticmethod
    def _luumos_shopify_refund_gid(node):
        """The refund's GID, whichever spelling the payload used."""
        gid = node.get('admin_graphql_api_id') or node.get('id')
        if not gid:
            return False
        gid = str(gid)
        if gid.startswith('gid://'):
            return gid
        return 'gid://shopify/Refund/%s' % gid

    def _luumos_shopify_backfill_refunds(self, instance, order, body):
        """Queue any refund on this Shopify order that Odoo never processed.

        A refund reached Odoo through exactly one door: the ``refunds/create``
        webhook. Miss that delivery — an odoo.sh dev build whose URL rotated
        (so the subscription points at a dead host), a shop connected after the
        refund, a plain outage — and the money was never booked, with no way back:
        re-syncing the ORDER did nothing, because the order import never looked at
        ``Order.refunds``. The credit note sat unpaid forever and parked a phantom
        receivable.

        Reading the refunds off the order payload on every sync heals that,
        without duplicating one line of refund logic: for each refund Odoo has no
        ``luumos.shopify.external.id`` ('refund') mapping for, enqueue the REFUND queue and
        let the existing handler do the work. That handler already dedups on the
        refund GID, is invoice-gated, and registers the refund payment — so a
        refund already imported is skipped here AND there, and nothing can be
        credited twice.

        Fully self-guarded: a backfill failure must never dead-letter an order
        that imported correctly.
        """
        try:
            with self.env.cr.savepoint():
                if not instance.luumos_shopify_backfill_refunds_on_sync:
                    return 0
                nodes = self._luumos_shopify_refund_nodes(body)
                if not nodes:
                    return 0
                Mapper = self.env['luumos.shopify.external.id'].sudo()
                Line = self.env['luumos.shopify.refund.queue.line'].sudo()
                missing = []
                for node in nodes:
                    gid = self._luumos_shopify_refund_gid(node)
                    if gid and not Mapper._luumos_shopify_resolve(instance, 'refund', gid):
                        missing.append((gid, node))
                if not missing:
                    return 0
                # One header for the batch, mirroring the manual wizard: the lines
                # are the work units and the header is only their container.
                queue = self.env['luumos.shopify.refund.queue'].sudo().create({
                    'luumos_shopify_instance_id': instance.id,
                })
                queued = 0
                for gid, node in missing:
                    # No payload on purpose — an empty body sends the line down the
                    # live-fetch path, so it hydrates the full refund by GID rather
                    # than trusting the thin copy embedded in the order.
                    line = Line._luumos_shopify_enqueue(
                        instance, direction='inbound', external_id=gid,
                        trigger_source='cron', queue=queue,
                    )
                    if not line:
                        continue
                    queued += 1
                    _logger.info(
                        'shopify_connector_by_luumos: order %s carries refund %s that Odoo has '
                        'never processed (%s, %s) — queued for import.',
                        order.name, gid, node.get('createdAt') or node.get('created_at'),
                        self._luumos_shopify_amount(node.get('totalRefundedSet')) or '?',
                    )
                if not queue.line_ids:
                    queue.unlink()
                    return 0
                if queued:
                    order._luumos_shopify_workflow_log(
                        _('%(count)s refund(s) on this Shopify order had never been '
                          'imported — queued now. A refund whose webhook was missed '
                          'is recovered by re-syncing the order.',
                          count=queued),
                        level='info')
                return queued
        except Exception:
            _logger.exception(
                'shopify_connector_by_luumos: refund backfill failed for order %s — the '
                'order import is unaffected.', order.name)
            return 0

    def _luumos_shopify_maybe_cancel(self, order, body):
        """Mirror a Shopify cancellation into Odoo (auto-reverse policy).

        Fires `sale.order._luumos_shopify_cancel_to_credit_note()` when the hydrated order
        carries a cancellation timestamp — `cancelledAt` (GraphQL, in
        ORDER_HYDRATE) or `cancelled_at` (webhook body). That cancels the Odoo
        order, cancels draft invoices and reverses posted ones into posted credit
        notes.

        Two layers of safety, because this touches accounting:
        * an order already in state `cancel` is skipped outright, so a repeated
          orders/cancelled delivery is a no-op here;
        * the reversal itself skips any invoice that already has a reversal, so
          even a racing retry can't mint a duplicate credit note;
        * the method itself refuses (returns False) when a delivery is already
          `done` — shipped goods are not silently reversed.

        Never raises: a cancellation failure must not dead-letter the order line.
        """
        if not (body.get('cancelledAt') or body.get('cancelled_at')):
            return False
        # Shopify says the order is cancelled, so record that fact FIRST —
        # before the already-cancelled shortcut below. An order staff cancelled
        # in Odoo and then in Shopify would otherwise never get the flag, and
        # the "Cancel in Shopify" button would keep offering a cancel for
        # an order that is already cancelled on both sides.
        order._luumos_shopify_mark_cancelled_in_shopify()
        if order.state == 'cancel':
            return False
        if not order.picking_ids.filtered(lambda p: p.state == 'done'):
            # Deliveries at a warehouse first, outside the savepoint below: a status
            # change mid-way leaves deliveries cancelled that must stay so.
            # Shopify is cancelled already, so a refusal means the warehouse
            # ships an order the customer no longer pays for: CC has to act.
            status, blocked = order._luumos_shopify_cancel_deliveries_first()
            if status != 'ok':
                order._luumos_shopify_report_3pl_block(
                    blocked, cancelling=True,
                    summary=_('Cancelled in Shopify but not at the warehouse: check the delivery'),
                    detail=_('The order is cancelled in Shopify, but Odoo kept it '
                             'open because the warehouse could not cancel a delivery.'))
                return False
        try:
            with self.env.cr.savepoint():
                applied = order._luumos_shopify_cancel_to_credit_note()
                _logger.info(
                    'shopify_connector_by_luumos: Shopify cancellation mirrored for order %s '
                    '(applied=%s).', order.name, applied,
                )
                return applied
        except Exception as exc:
            _logger.exception(
                'shopify_connector_by_luumos: failed to mirror Shopify cancellation for '
                'order %s: %s', order.name, exc,
            )
            return False

    # ------------------------------------------------------------------ #
    #  Outbound handler — ORDER EXPORT (Odoo → Shopify order edit)        #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_outbound_operation(self):
        """The ``operation`` an outbound line carries in its payload, if any."""
        try:
            payload = json.loads(self.payload or '{}') or {}
        except (TypeError, ValueError):
            return False
        return payload.get('operation') if isinstance(payload, dict) else False

    def _luumos_shopify_mark_order_paid(self, instance, order, order_gid):
        """Mark a pay-later order paid in Shopify once Odoo has the money.

        The customer paid by bank transfer and the transfer was reconciled with
        the invoice in Odoo. Shopify only records that the balance is settled,
        so its order stops showing as due.

        Re-checks both sides first: nothing is sent when Shopify already shows
        the order paid or cancelled, or when the invoice is no longer settled.
        The balance Shopify expects must match what Odoo invoiced, otherwise a
        person decides (no retry).
        """
        client = instance._luumos_shopify_get_client()
        state = (client.execute(ORDER_PAYMENT_STATE, {'id': order_gid})
                 .get('data') or {}).get('order')
        if not state:
            raise ShopifyAPIError('Order %s not found in Shopify.' % order_gid)
        status = (state.get('displayFinancialStatus') or '').upper()
        if state.get('cancelledAt'):
            return {'actual_cost': 1,
                    'summary': 'Skipped: order %s is cancelled in Shopify.' % order.name}
        if status == 'PAID':
            order.with_context(luumos_shopify_bypass_lock=True).write(
                {'luumos_shopify_financial_status': state.get('displayFinancialStatus')})
            return {'actual_cost': 1,
                    'summary': 'Skipped: order %s is already paid in Shopify.' % order.name}
        invoices = order.invoice_ids.filtered(
            lambda m: m.move_type == 'out_invoice' and m.state == 'posted')
        if not invoices or any(m.payment_state not in ('paid', 'in_payment')
                               for m in invoices):
            return {'actual_cost': 1,
                    'summary': 'Skipped: the invoice of %s is not fully paid in Odoo.'
                               % order.name}
        outstanding_set = state.get('totalOutstandingSet')
        outstanding = self._luumos_shopify_amount(outstanding_set) if outstanding_set else None
        invoiced = sum(invoices.mapped('amount_total')) - sum(
            order.invoice_ids.filtered(
                lambda m: m.move_type == 'out_refund' and m.state == 'posted'
            ).mapped('amount_total'))
        if outstanding is not None and abs(outstanding - invoiced) > 0.05:
            raise ShopifyAPIError(
                'Shopify still expects %.2f on %s, Odoo invoiced %.2f. Not marked '
                'as paid; mark it in Shopify by hand once the amounts agree.'
                % (outstanding, order.name, invoiced))

        result = (client.execute(ORDER_MARK_AS_PAID, {'input': {'id': order_gid}})
                  .get('data') or {}).get('orderMarkAsPaid') or {}
        errors = result.get('userErrors') or []
        if errors:
            raise ShopifyAPIError('; '.join(
                e.get('message') or str(e) for e in errors))
        paid = result.get('order') or {}
        order.with_context(luumos_shopify_bypass_lock=True).write({
            'luumos_shopify_financial_status': paid.get('displayFinancialStatus') or 'PAID',
        })
        rows = self._luumos_shopify_sync_order_transactions(
            instance, order, {'transactions': paid.get('transactions') or []})
        new_rows = rows.filtered(
            lambda r: (r.luumos_shopify_gateway or '').lower() == 'manual')
        gids = ', '.join(new_rows.mapped('luumos_shopify_external_id')) or '-'
        order.message_post(body=_(
            'Marked as paid in Shopify: the invoice is paid in Odoo. '
            'Shopify transaction: %s', gids))
        return {'actual_cost': 10,
                'summary': 'Marked %s as paid in Shopify (%s).' % (order.name, gids)}


    def _process_outbound(self):
        """Push newly-added Odoo order lines onto the Shopify order.

        A product added to a Shopify-linked Odoo order does not reach Shopify on
        its own. This handler diffs the order's lines against Shopify and mirrors
        each NOT-YET-EXPORTED product line onto the linked Shopify order via an
        *order edit*: orderEditBegin → per line orderEditAddVariant → orderEditCommit.

        DIFFERENCE from the free-replacement flow
        (``luumos.shopify.order.replacement.queue.line``): the added product is CHARGED, so
        we do NOT apply the 100% line-item discount the replacement flow uses.

        Un-exported line = a ``sale.order.line`` with a product, no ``display_type``
        (section / note), no ``luumos_shopify_line_id`` yet, and a product that resolves to a
        Shopify variant GID (via ``luumos.shopify.external.id`` 'variant'). Lines with no
        variant mapping — shipping / discount service products, gift cards not
        synced as variants — are skipped (they have no Shopify variant to add).

        RE-ENTRANCY (mirrors the replacement queue exactly):
        ``luumos_shopify_order_edit_committed`` is stamped — and durably committed — right
        after ``orderEditCommit`` succeeds. A retry of a line that failed AFTER the
        commit (e.g. during write-back) SKIPS the edit mutations and only redoes the
        idempotent write-back, so the Shopify order is never edited twice. The
        write-back itself is idempotent: an already-mapped sale line
        (``luumos_shopify_line_id`` set) is skipped.

        Returns ``{'actual_cost': 10, 'summary': 'Exported N line(s) …'}``. When
        there are no un-exported lines it is a clean no-op (no Shopify call).
        """
        self.ensure_one()
        instance = self.luumos_shopify_instance_id
        if not self.external_id:
            raise ValueError('Order-export line missing order external_id (Order GID).')

        order = self.env['sale.order'].sudo().browse(self.res_id)
        if not order.exists():
            raise ValueError('Order-export order %s no longer exists.' % self.res_id)

        order_gid = self._luumos_shopify_as_gid(self.external_id, 'Order')
        if self._luumos_shopify_outbound_operation() == 'mark_paid':
            return self._luumos_shopify_mark_order_paid(instance, order, order_gid)
        Mapper = self.env['luumos.shopify.external.id'].sudo()

        # Diff the order against Shopify: product lines not yet exported, resolvable
        # to a Shopify variant GID. Recomputed deterministically each pass from the
        # UN-mapped state, so a retry after the commit yields the same set (until
        # the write-back maps them) — which is what makes the re-entrancy safe.
        to_export = []
        skipped = []
        for sol in order.order_line:
            if sol.display_type or not sol.product_id or sol.luumos_shopify_line_id:
                continue
            variant_gid = Mapper._luumos_shopify_variant_gid(instance, sol.product_id)
            if not variant_gid:
                # Shopify knows no variant for this product anywhere — shipping
                # / discount / genuinely unsynced. Nothing to add to the Shopify
                # order for this line. (Reading the mapper alone would silently
                # drop a product linked by another integration — GID on the field, no mapper row —
                # from the export.)
                skipped.append(sol.product_id)
                continue
            to_export.append((sol, variant_gid))

        if skipped:
            # Say WHICH products were left behind and why. A bare "No new
            # line(s) to export" summary reads like "there was nothing to do" when the truth is "there
            # was something to do and I could not do it".
            self._luumos_shopify_note_export_skips(instance, order, skipped)

        if not to_export:
            summary = self._luumos_shopify_safe_summary(
                lambda: self._luumos_shopify_export_nothing_summary(order, skipped))
            return {'actual_cost': 10, 'summary': summary}

        note = 'Odoo order export — %s' % order.name
        client = instance._luumos_shopify_get_client()

        # Before editing: claim any line item the Shopify order ALREADY has for a
        # variant we are about to add. This is what makes the export
        # idempotent against a previous attempt that died AFTER Shopify applied
        # the edit but BEFORE the marker could persist — the drain's per-line
        # savepoint rolls `luumos_shopify_order_edit_committed` back in that case, so the
        # marker alone cannot carry the guarantee.
        claimed = 0
        if not self.luumos_shopify_order_edit_committed:
            claimed = self._luumos_shopify_export_claim_existing(
                client, order, order_gid, to_export)
            to_export = [(sol, gid) for sol, gid in to_export if not sol.luumos_shopify_line_id]

        if not to_export:
            summary = self._luumos_shopify_safe_summary(
                lambda: self._luumos_shopify_export_claimed_summary(order, claimed, skipped))
            return {'actual_cost': 10, 'summary': summary}

        # Edit the Shopify order once — a retry after the commit skips this and
        # only redoes the (idempotent) write-back below.
        if not self.luumos_shopify_order_edit_committed:
            self._luumos_shopify_export_run_edit(client, order_gid, to_export, note)

        # Write-back is BEST-EFFORT and must never raise: once the order edit is
        # committed on Shopify, a local write-back failure must not roll back the
        # per-line savepoint (that would clear luumos_shopify_order_edit_committed and
        # re-edit the order on retry). A failure here is logged; a later re-process
        # re-reads and completes the mapping (write-back is idempotent).
        written = 0
        try:
            with self.env.cr.savepoint():
                written = self._luumos_shopify_export_write_back(client, order, order_gid, to_export)
        except Exception:  # noqa: BLE001 — best-effort; never re-edit on a write-back error.
            _logger.exception(
                'shopify_connector_by_luumos: order-export write-back failed for order %s '
                '(edit already committed on Shopify) — leaving luumos_shopify_line_id unmapped.',
                order.name,
            )

        _logger.info(
            'shopify_connector_by_luumos: exported %d line(s) to Shopify order %s '
            '(%d written back)', len(to_export), order.name, written,
        )
        summary = self._luumos_shopify_safe_summary(
            lambda: 'Exported %d line(s) to Shopify order %s%s%s'
            % (len(to_export), order.name,
               self._luumos_shopify_export_claim_suffix(claimed),
               self._luumos_shopify_export_skip_suffix(skipped)))
        return {'actual_cost': 10, 'summary': summary}

    # ------------------------------------------------------------------ #
    #  Order export — reporting the lines that could NOT be exported      #
    # ------------------------------------------------------------------ #

    _LUUMOS_SHOPIFY_EXPORT_NO_VARIANT = (
        'These product(s) have no Shopify variant, so there is nothing to add '
        'to the Shopify order for them. Either they are service lines that do '
        'not exist as Shopify variants (shipping, a discount product, a manual '
        'fee) — in which case this is correct and expected — or they are real '
        'products that were never synced. Use Shopify: Sync Template / Sync '
        'Variant on the product, then export the order again.'
    )

    @staticmethod
    def _luumos_shopify_export_skip_names(products):
        """Display names of the skipped products, de-duplicated, order kept."""
        names = []
        for product in products:
            name = product.display_name
            if name not in names:
                names.append(name)
        return names

    def _luumos_shopify_export_skip_suffix(self, skipped):
        """The trailing "N line(s) skipped" clause of a partial-export summary."""
        if not skipped:
            return ''
        names = self._luumos_shopify_export_skip_names(skipped)
        return ' — %d line(s) skipped, no Shopify variant: %s' % (
            len(skipped), ', '.join(names))

    def _luumos_shopify_export_nothing_summary(self, order, skipped):
        """Summary for a pass that exported nothing.

        Two very different outcomes used to share one sentence. Keep them apart:
        every line already on Shopify is a clean no-op, while a line held back
        for want of a variant is a configuration problem the reader has to act
        on — and naming the product is what turns the summary into an
        instruction instead of a shrug.
        """
        if not skipped:
            return ('No new line(s) to export to Shopify order %s — every line '
                    'is already on Shopify.' % order.name)
        names = self._luumos_shopify_export_skip_names(skipped)
        return ('Nothing exported to Shopify order %s — %d line(s) have no '
                'Shopify variant: %s. Sync the product(s) to Shopify, then '
                'export again.' % (order.name, len(skipped), ', '.join(names)))

    def _luumos_shopify_note_export_skips(self, instance, order, skipped):
        """One Shopify log entry naming every product held back this pass.

        ``warning``, not ``error``: the export itself did not fail, it just
        left work undone. Never raises — reporting a skip must not be able to
        dead-letter a line that is otherwise fine.
        """
        names = self._luumos_shopify_export_skip_names(skipped)
        _logger.info(
            'shopify_connector_by_luumos: order export skipped %d line(s) on %s with no '
            'Shopify variant: %s', len(skipped), order.name, ', '.join(names),
        )
        if not instance:
            return
        try:
            with self.env.cr.savepoint():
                self.env['luumos.shopify.log'].sudo()._luumos_shopify_log(
                    instance,
                    _('Order export skipped %(count)s line(s) on %(order)s') % {
                        'count': len(skipped), 'order': order.name},
                    level='warning', direction='outbound', job_line=self,
                    message=_('%(explanation)s\n\nProduct(s): %(products)s') % {
                        'explanation': self._LUUMOS_SHOPIFY_EXPORT_NO_VARIANT,
                        'products': ', '.join(names)},
                )
        except Exception:  # noqa: BLE001 — reporting must never break the export.
            _logger.exception(
                'shopify_connector_by_luumos: could not log the order-export skips for %s.',
                order.name,
            )

    # ------------------------------------------------------------------ #
    #  Order export — claim what Shopify already has, instead of adding   #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_export_claim_existing(self, client, order, order_gid, to_export):
        """Map a line onto a Shopify line item the order ALREADY carries.

        Run BEFORE the order edit, so a variant Shopify is already holding is
        claimed rather than added a second time (otherwise the order edit puts
        the same product on the Shopify order twice).

        ``luumos_shopify_order_edit_committed`` cannot carry that guarantee on its own.
        It is stamped the instant ``orderEditCommit`` returns, and the drain
        gives each line a savepoint — so an ``orderEditCommit`` that Shopify
        APPLIED but answered with a timeout, a 5xx or a dropped connection
        raises, rolls the savepoint back, takes the marker with it, and the
        retry re-runs the whole edit. Shopify is then holding the product twice
        and the customer is charged twice. Reading the order's line items first
        closes that window without a mid-drain ``cr.commit()`` (which the drain
        forbids — see ``_luumos_shopify_run_edit_mutations`` on the replacement queue).

        It is also the right answer for the simpler case behind the same report:
        a product added by hand in Odoo that the Shopify order already has. The
        two orders are already in agreement; the only thing missing is the link.

        MATCH: same ProductVariant GID AND same quantity, against line items no
        Odoo line on this order maps to. Both halves matter — the quantity is
        what makes an abandoned edit of ours recognisable (we always add with
        the sale line's own quantity), and restricting to unmapped line items is
        what stops a second Odoo line stealing the first one's link.

        DELIBERATELY BIASED towards claiming. A genuine "same variant, same
        quantity, deliberately a second line" is indistinguishable from our own
        abandoned edit, and the two mistakes are not equal: a claim that should
        have been an add leaves a line item unexported and is undone by clearing
        ``luumos_shopify_line_id``, while an add that should have been a claim bills the
        customer for a product they did not order.

        Returns the number of sale lines linked this pass. Lets a failed read
        propagate on purpose: not knowing what Shopify holds is exactly when we
        must not edit.
        """
        res = self._luumos_shopify_export_execute_query(
            client, ORDER_LINE_ITEMS, {'id': order_gid})
        nodes = ((res.get('lineItems') or {}).get('nodes')) or []
        known = set(order.order_line.mapped('luumos_shopify_line_id')) - {False}

        # (ProductVariant GID, quantity) → [LineItem GIDs no Odoo line claims].
        pool = {}
        for node in nodes:
            gid = node.get('id')
            if not gid or gid in known:
                continue
            variant_gid = (node.get('variant') or {}).get('id')
            if not variant_gid:
                continue
            try:
                qty = int(node.get('quantity') or 0)
            except (TypeError, ValueError):
                continue
            pool.setdefault((variant_gid, qty), []).append(gid)

        claimed = 0
        for sol, variant_gid in to_export:
            bucket = pool.get((variant_gid, int(sol.product_uom_qty or 1)))
            if not bucket:
                continue
            line_gid = bucket.pop(0)
            sol.write({'luumos_shopify_line_id': line_gid})
            claimed += 1
            _logger.info(
                'shopify_connector_by_luumos: order export linked %s on %s to the Shopify '
                'line item %s the order already had, instead of adding it again.',
                sol.product_id.display_name, order.name, line_gid,
            )
        return claimed

    @staticmethod
    def _luumos_shopify_export_claim_suffix(claimed):
        """The trailing "N line(s) already on Shopify" clause of a summary."""
        if not claimed:
            return ''
        return (' — %d line(s) linked to a line item the Shopify order already '
                'had, not added again' % claimed)

    def _luumos_shopify_export_claimed_summary(self, order, claimed, skipped):
        """Summary for a pass where every exportable line was already there.

        A third outcome next to "clean no-op" and "held back for want of a
        variant": the lines WERE missing their link and now have it, and no
        order edit was needed. Saying so is the difference between a reader
        believing nothing happened and knowing the order is now in agreement.
        """
        if not claimed:
            return self._luumos_shopify_export_nothing_summary(order, skipped)
        return ('Nothing added to Shopify order %s — %d line(s) were already on '
                'the Shopify order and have been linked to it%s.'
                % (order.name, claimed, self._luumos_shopify_export_skip_suffix(skipped)))

    def _luumos_shopify_export_run_edit(self, client, order_gid, to_export, note):
        """orderEditBegin → per line addVariant (CHARGED, no discount) → commit.

        Mirrors ``luumos.shopify.order.replacement.queue.line._luumos_shopify_run_edit_mutations``
        but WITHOUT the 100% line-item discount — an exported product is charged
        to the customer. The commit is non-idempotent, so it must never repeat:
        ``luumos_shopify_order_edit_committed`` is stamped the instant ``orderEditCommit``
        succeeds and NOTHING that can raise runs after it (the caller's write-back
        is best-effort), so the per-line savepoint is never rolled back once the
        edit is committed and the marker persists with the normal mark-done.
        """
        begin = self._luumos_shopify_export_execute(client, ORDER_EDIT_BEGIN, {'id': order_gid},
                                           'orderEditBegin')
        calc_order_gid = (begin.get('calculatedOrder') or {}).get('id')
        if not calc_order_gid:
            raise ShopifyAPIError('orderEditBegin returned no calculatedOrder id.')

        for sol, variant_gid in to_export:
            add = self._luumos_shopify_export_execute(client, ORDER_EDIT_ADD_VARIANT, {
                'id': calc_order_gid,
                'variantId': variant_gid,
                'quantity': int(sol.product_uom_qty or 1),
            }, 'orderEditAddVariant')
            calc_line_gid = (add.get('calculatedLineItem') or {}).get('id')
            if not calc_line_gid:
                raise ShopifyAPIError('orderEditAddVariant returned no calculatedLineItem id.')
            # NO orderEditAddLineItemDiscount here — the added product is CHARGED.

        self._luumos_shopify_export_execute(client, ORDER_EDIT_COMMIT, {
            'id': calc_order_gid,
            'notifyCustomer': False,
            'staffNote': note,
        }, 'orderEditCommit')

        # Stamp the commit marker immediately (see the replacement queue for the
        # savepoint reasoning — nothing that can raise runs after this point).
        self.luumos_shopify_order_edit_committed = True

    def _luumos_shopify_export_execute(self, client, query, variables, op_name):
        """Run one order-edit operation; raise on userErrors; return its payload."""
        response = client.execute(query, variables)
        data = (response or {}).get('data') or {}
        result = next(iter(data.values()), None) if data else None
        if not isinstance(result, dict):
            raise ShopifyAPIError('%s returned no data.' % op_name)
        user_errors = result.get('userErrors') or []
        if user_errors:
            raise ShopifyAPIError('%s userErrors: %s' % (op_name, user_errors))
        return result

    def _luumos_shopify_export_write_back(self, client, order, order_gid, to_export):
        """Map each committed Shopify line item back onto its Odoo sale line.

        Re-reads the order's line items (the ``CalculatedLineItem`` ids never
        survive the commit), then for each exported line not yet mapped assigns a
        new ``LineItem`` GID matched by ProductVariant GID and writes it to
        ``sale.order.line.luumos_shopify_line_id``. Idempotent: an already-mapped sale line
        is skipped, so a retry only fills the gaps. Returns the number of sale
        lines written this pass.

        QUANTITY FIRST, variant alone as the fallback. The order can hold more
        than one unmapped line item for a variant — a second line of the same
        product, one left by an interrupted earlier attempt — and variant alone
        picks whichever Shopify listed first, which is the OLDEST. We add with
        the sale line's own quantity, so an exact (variant, quantity) match
        identifies the line we just created; the loose match stays as the
        fallback because Shopify may adjust a quantity on commit, and a line
        mapped to the wrong line item of the right variant is still better than
        one left unmapped.
        """
        pending = [(sol, variant_gid) for sol, variant_gid in to_export
                   if not sol.luumos_shopify_line_id]
        if not pending:
            return 0

        res = self._luumos_shopify_export_execute_query(client, ORDER_LINE_ITEMS, {'id': order_gid})
        nodes = ((res.get('lineItems') or {}).get('nodes')) or []
        known = set(order.order_line.mapped('luumos_shopify_line_id')) - {False}

        # ProductVariant GID → [(LineItem GID, quantity)] not yet mapped in Odoo.
        candidates = {}
        for node in nodes:
            gid = node.get('id')
            if not gid or gid in known:
                continue
            variant_gid = (node.get('variant') or {}).get('id')
            if not variant_gid:
                continue
            try:
                qty = int(node.get('quantity') or 0)
            except (TypeError, ValueError):
                qty = None
            candidates.setdefault(variant_gid, []).append((gid, qty))

        written = 0
        missing = []
        for sol, variant_gid in pending:
            pool = candidates.get(variant_gid) or []
            if pool:
                want = int(sol.product_uom_qty or 1)
                index = next((i for i, (_g, qty) in enumerate(pool) if qty == want), 0)
                gid, _qty = pool.pop(index)
                sol.write({'luumos_shopify_line_id': gid})
                written += 1
            else:
                missing.append(variant_gid)
        if missing:
            raise ValueError(
                'Order edit committed, but no new Shopify line item was found for '
                'variant(s): %s — retrying the write-back only.'
                % ', '.join(str(m) for m in missing))
        return written

    def _luumos_shopify_export_execute_query(self, client, query, variables):
        """Run the post-commit re-read query and return the ``order`` object."""
        response = client.execute(query, variables)
        data = (response or {}).get('data') or {}
        order = data.get('order')
        if not isinstance(order, dict):
            raise ShopifyAPIError('order line-items re-read returned no order.')
        return order

    # ------------------------------------------------------------------ #
    #  Payment detail stamping                                            #
    # ------------------------------------------------------------------ #
    #
    # The matcher itself lives in ``luumos.shopify.payment.match.mixin`` (shared with the
    # payment backfill); this is the live-import wrapper that
    # adds the "never break the import" contract.

    def _luumos_shopify_apply_payment_details(self, instance, order, body):
        """Stamp the Shopify transaction detail onto the order's inbound payment(s).

        Surfaces the Shopify payment identifiers on ``account.payment``
        (Payment ID / Gateway Payment ID / Authorization Key / Initial Payment ID
        / Order Number). We read the hydrated ``Order.transactions`` list, match each unstamped
        inbound payment to its own successful money-in transaction
        (``_luumos_shopify_stamp_order_payments`` on the shared mixin — amount match,
        fallback to the next unclaimed transaction) and write its
        identifiers onto the ``account.payment`` the payment workflow registered.

        Best-effort by contract: any failure is logged (``luumos.shopify.log`` warning +
        ``_logger``) and swallowed — stamping audit metadata must NEVER dead-letter
        an order that otherwise imported and paid cleanly.
        """
        try:
            with self.env.cr.savepoint():
                self._luumos_shopify_stamp_order_payments(instance, order, body)
        except Exception as exc:  # noqa: BLE001 — audit stamping must never break import.
            _logger.exception(
                'shopify_connector_by_luumos: failed to stamp Shopify payment detail on '
                'order %s: %s', order.name, exc,
            )
            try:
                with self.env.cr.savepoint():
                    self.env['luumos.shopify.log'].sudo()._luumos_shopify_log(
                        instance,
                        _('Could not stamp Shopify payment detail on order %s') % order.name,
                        level='warning', direction='inbound', message=str(exc),
                    )
            except Exception:  # noqa: BLE001 — logging must never break the flow.
                _logger.exception('shopify_connector_by_luumos: could not write luumos.shopify.log entry.')

    # ------------------------------------------------------------------ #
    #  Shopify transactions -> the order's Payments list                  #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_record_order_mirrors(self, instance, order, body):
        """Mirror what Shopify itself says about the order: money, then operations.

        Three lists, one contract: each is a record of someone
        else's truth, and none of them is worth failing an import over. Each
        runs under its own guard, so a payload that breaks the fulfillments
        still gets its payments and its returns.
        """
        self._luumos_shopify_record_order_transactions(instance, order, body)
        self._luumos_shopify_record_mirror(
            instance, order, body, self._luumos_shopify_sync_order_fulfillment_orders,
            'fulfillmentOrders',
            _('Could not record the Shopify deliveries on order %s'))
        self._luumos_shopify_record_mirror(
            instance, order, body, self._luumos_shopify_sync_order_fulfillments,
            'fulfillments', _('Could not record the Shopify shipments on order %s'))
        self._luumos_shopify_record_mirror(
            instance, order, body, self._luumos_shopify_sync_order_returns,
            'returns', _('Could not record the Shopify returns on order %s'))

    def _luumos_shopify_record_order_transactions(self, instance, order, body):
        """Mirror Shopify's own transactions onto the order, best-effort."""
        self._luumos_shopify_record_mirror(
            instance, order, body, self._luumos_shopify_sync_order_transactions,
            'transactions', _('Could not record the Shopify payments on order %s'))

    def _luumos_shopify_record_mirror(self, instance, order, body, sync, what, message):
        """Run one mirror sync best-effort, and say so in the log if it fails.

        Same contract as the payment stamping these follow: an audit trail must
        never dead-letter an order that otherwise imported and paid cleanly. The
        savepoint is what keeps a failed write from aborting the transaction and
        taking the import down with it.
        """
        try:
            with self.env.cr.savepoint():
                sync(instance, order, body)
        except Exception as exc:  # noqa: BLE001 - the audit trail must never break import.
            _logger.exception(
                'shopify_connector_by_luumos: failed to record Shopify %s on order %s: %s',
                what, order.name, exc,
            )
            try:
                with self.env.cr.savepoint():
                    self.env['luumos.shopify.log'].sudo()._luumos_shopify_log(
                        instance, message % order.name,
                        level='warning', direction='inbound', message=str(exc),
                    )
            except Exception:  # noqa: BLE001 - logging must never break the flow.
                _logger.exception('shopify_connector_by_luumos: could not write luumos.shopify.log entry.')

    def _luumos_shopify_sync_order_transactions(self, instance, order, body):
        """Upsert one ``luumos.shopify.order.transaction`` per hydrated transaction.

        Keyed on the transaction GID, so a re-import UPDATES the row Shopify
        changed - a refund going from ``pending`` to ``success`` is the whole
        point of the list - rather than adding a second one.

        A body with no ``transactions`` key is a thin webhook, not Shopify
        saying the order has none, so the rows are left alone; the same rule the
        tags follow. ``payment_id`` is only ever filled, never cleared: the
        payment stamping runs first, and a later body that happens not to match
        must not erase a link we already proved.

        Returns the rows it wrote.
        """
        Txn = self.env['luumos.shopify.order.transaction'].sudo()
        if 'transactions' not in body:
            return Txn.browse()
        kinds = dict(Txn._fields['kind'].selection)
        statuses = dict(Txn._fields['status'].selection)
        existing = {row.luumos_shopify_external_id: row
                    for row in Txn.search([('order_id', '=', order.id)])}
        payments = order.invoice_ids.matched_payment_ids.filtered('luumos_shopify_payment_id')
        payment_by_txn = {p.luumos_shopify_payment_id: p for p in payments}
        touched = Txn.browse()
        for txn in self._luumos_shopify_transaction_nodes(body):
            gid = txn.get('id')
            if not gid:
                continue
            amount, code = self._luumos_shopify_txn_money(txn)
            currency = self._luumos_shopify_currency_by_code(code)
            vals = {
                'luumos_shopify_instance_id': instance.id,
                'luumos_shopify_payment_name': txn.get('paymentId') or txn.get('payment_id') or False,
                'luumos_shopify_gateway': txn.get('gateway') or False,
                'luumos_shopify_gateway_payment_id': self._luumos_shopify_receipt_charge_id(txn),
                'kind': Txn._luumos_shopify_enum(txn.get('kind'), kinds),
                'status': Txn._luumos_shopify_enum(txn.get('status'), statuses),
                'luumos_shopify_created_at': self._luumos_shopify_parse_dt(
                    txn.get('createdAt') or txn.get('created_at')),
                'luumos_shopify_processed_at': self._luumos_shopify_parse_dt(
                    txn.get('processedAt') or txn.get('processed_at')),
            }
            if amount is not None:
                vals['amount'] = amount
            if currency:
                vals['currency_id'] = currency.id
            payment = payment_by_txn.get(gid)
            if payment:
                vals['payment_id'] = payment.id
            row = existing.get(gid)
            if row:
                row.write(vals)
            else:
                row = Txn.create(dict(vals, order_id=order.id,
                                      luumos_shopify_external_id=gid))
            touched |= row
        return touched

    @staticmethod
    def _luumos_shopify_txn_money(txn):
        """``(amount, currency code)`` for one transaction, or ``(None, None)``.

        Presentment first: that is what the customer was actually charged and
        what the Shopify admin shows. ``shopMoney`` is Shopify's own conversion
        and only a fallback. The flat ``amount`` / ``currency`` pair is the
        webhook shape.
        """
        amount_set = txn.get('amountSet') or {}
        for key in ('presentmentMoney', 'shopMoney'):
            money = amount_set.get(key) or {}
            if money.get('amount') is None:
                continue
            try:
                return float(money['amount']), money.get('currencyCode')
            except (TypeError, ValueError):
                continue
        if txn.get('amount') is not None:
            try:
                return float(txn['amount']), txn.get('currency')
            except (TypeError, ValueError):
                pass
        return None, None

    def _luumos_shopify_currency_by_code(self, code):
        """The ``res.currency`` for an ISO code, active or not, or an empty set."""
        if not code:
            return self.env['res.currency'].browse()
        return self.env['res.currency'].sudo().with_context(active_test=False).search(
            [('name', '=', code)], limit=1)

    # ------------------------------------------------------------------ #
    #  Shopify fulfillments + returns -> the order's operations lists     #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_sync_order_fulfillment_orders(self, instance, order, body):
        """Upsert one ``luumos.shopify.order.fulfillment.order`` per hydrated operation.

        This is the list that is never empty: Shopify creates a fulfillment
        order the moment the order is placed, one per location, and it is what
        the connector already splits the delivery on. The shipments
        below only appear once something leaves.

        Returns the rows it wrote; a body without the key leaves them alone.
        """
        Op = self.env['luumos.shopify.order.fulfillment.order'].sudo()
        nodes = Op._luumos_shopify_nodes(body)
        if nodes is None:
            return Op.browse()
        by_gid = self._luumos_shopify_pickings_by_shopify_id(
            order, 'luumos_shopify_fulfillment_order_id')
        touched = Op.browse()
        for node in nodes:
            gid = node.get('id') or node.get('admin_graphql_api_id')
            touched |= Op._luumos_shopify_upsert(instance, order, node, picking=by_gid.get(gid))
        return touched

    def _luumos_shopify_sync_order_fulfillments(self, instance, order, body):
        """Upsert one ``luumos.shopify.order.fulfillment`` per hydrated fulfillment.

        A body with no ``fulfillments`` key is a thin webhook, not Shopify
        saying the order has shipped nothing, so the rows are left alone — the
        same rule the tags and the transactions follow.

        Returns the rows it wrote.
        """
        Ful = self.env['luumos.shopify.order.fulfillment'].sudo()
        nodes = Ful._luumos_shopify_nodes(body)
        if nodes is None:
            return Ful.browse()
        by_gid = self._luumos_shopify_pickings_by_shopify_id(order, 'luumos_shopify_fulfillment_id')
        touched = Ful.browse()
        for node in nodes:
            gid = node.get('id') or node.get('admin_graphql_api_id')
            touched |= Ful._luumos_shopify_upsert(instance, order, node, picking=by_gid.get(gid))
        return touched

    def _luumos_shopify_sync_order_returns(self, instance, order, body):
        """Upsert one ``luumos.shopify.order.return`` per hydrated return.

        Returns the rows it wrote; a body without the key leaves them alone.
        """
        Ret = self.env['luumos.shopify.order.return'].sudo()
        nodes = Ret._luumos_shopify_nodes(body)
        if nodes is None:
            return Ret.browse()
        by_gid = self._luumos_shopify_pickings_by_shopify_id(order, 'luumos_shopify_return_id')
        touched = Ret.browse()
        for node in nodes:
            gid = node.get('id') or node.get('admin_graphql_api_id')
            touched |= Ret._luumos_shopify_upsert(instance, order, node, picking=by_gid.get(gid))
        return touched

    @staticmethod
    def _luumos_shopify_pickings_by_shopify_id(order, field):
        """``{shopify gid: picking}`` over the order's own transfers.

        A cancelled picking is skipped: it is the one a Shopify fulfillment was
        moved OFF, and linking the row to it would point the reader at the
        delivery that did not happen.
        """
        pickings = order.picking_ids.filtered(
            lambda p: p.state != 'cancel' and p[field])
        return {picking[field]: picking for picking in pickings}

    # ------------------------------------------------------------------ #
    #  Header field mapping (shared by UPDATE + CREATE)                   #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_order_header_vals(self, instance, external_id, body, order=None):
        """Map a Shopify order dict → the sale.order Shopify-header vals.

        Shared by UPDATE and CREATE so both write the identical set. Tolerates GraphQL (camelCase)
        and webhook (snake_case) key shapes.

        ``order`` is the existing sale order on the UPDATE path and empty on
        CREATE; the tag mirror needs it to know which tags Shopify used to have.
        """
        vals = {
            'luumos_shopify_instance_id': instance.id,
            'luumos_shopify_external_id': external_id,
            'luumos_shopify_order_number': body.get('name'),
            'luumos_shopify_financial_status': (body.get('displayFinancialStatus')
                                       or body.get('financial_status')),
            'luumos_shopify_fulfillment_status': (body.get('displayFulfillmentStatus')
                                         or body.get('fulfillment_status')),
        }
        # PAY LATER — only ever set, never cleared: once Shopify
        # records the bank transfer the order has a gateway and transactions,
        # and it must still be known as a pay-later order.
        if self._luumos_shopify_is_pay_later_body(body):
            vals['luumos_shopify_pay_later'] = True
        # TAGS — only when the body actually carries them, the same rule the
        # risk block below follows. `tags` is absent from a thin update, and
        # writing it anyway cleared the stored tags and reported a phantom
        # `"amazon, channable" → ""` in the update diff.
        if 'tags' in body:
            vals['luumos_shopify_tags'] = self._luumos_shopify_tags_str(body.get('tags'))
            vals['tag_ids'] = self._luumos_shopify_order_tag_command(
                vals['luumos_shopify_tags'], order=order)
        # Risk / fraud assessment — written on BOTH the CREATE and UPDATE paths
        # (this helper is shared). Only overwrite when the body actually carries a
        # risk block, so a thin update that omits it never clears a prior value.
        if 'risk' in body or 'risks' in body:
            level, recommendation = self._luumos_shopify_parse_risk(body)
            vals['luumos_shopify_risk_level'] = level
            vals['luumos_shopify_risk_recommendation'] = recommendation
        return vals

    def _luumos_shopify_is_pay_later_body(self, body):
        """True for an order created with payment terms and nothing paid yet.

        Shopify shows it as PENDING with no payment method and no transaction.
        A thin body without transactions or gateway names cannot tell, so it
        says no.
        """
        status = (body.get('displayFinancialStatus')
                  or body.get('financial_status') or '').strip().lower()
        if status != 'pending':
            return False
        if 'transactions' in body:
            if self._luumos_shopify_transaction_nodes(body):
                return False
        elif 'payment_gateway_names' not in body:
            return False
        return not self._luumos_shopify_order_gateway_code(body)

    # Ordered {sale.order field: human label} map driving the order-UPDATE
    # old→new diff. Exactly the header fields the UPDATE path writes and that a
    # merchant edits in Shopify (financial / fulfillment status, tags).
    _LUUMOS_SHOPIFY_ORDER_DIFF_LABELS = {
        'luumos_shopify_financial_status': 'financial status',
        'luumos_shopify_fulfillment_status': 'fulfillment status',
        'luumos_shopify_tags': 'tags',
    }

    def _luumos_shopify_order_snapshot(self, order):
        """Display-string snapshot of the UPDATE-written order header fields.

        Reads ONLY the fields the diff reports (financial / fulfillment status,
        tags) so the snapshot stays cheap and diffs as plain strings across the
        write.
        """
        if not order:
            return {}
        return {
            'luumos_shopify_financial_status': order.luumos_shopify_financial_status or '',
            'luumos_shopify_fulfillment_status': order.luumos_shopify_fulfillment_status or '',
            'luumos_shopify_tags': order.luumos_shopify_tags or '',
        }

    def _luumos_shopify_order_update_summary(self, order, before):
        """Human note for an order UPDATE — field-level old→new diffs.

        Diffs the header fields the UPDATE wrote against their pre-write snapshot
        and lists only the ones that CHANGED, e.g.::

            Updated order #1042: financial status "pending" → "paid"

        A repeat update that changed no header field yields ``Updated order
        #1042 — no field changes`` (no spurious ``→``). Uses only data already in
        scope — no extra Shopify round-trip.
        """
        after = self._luumos_shopify_order_snapshot(order)
        diffs = self._luumos_shopify_build_field_diffs(before, after, self._LUUMOS_SHOPIFY_ORDER_DIFF_LABELS)
        head = 'Updated order %s' % order.name
        if diffs:
            return head + ': ' + '; '.join(diffs)
        return head + ' — no field changes'

    def _luumos_shopify_parse_risk(self, body):
        """Extract ``(risk_level, recommendation)`` from a hydrated order body.

        GraphQL (2024-04+, in ORDER_HYDRATE): ``order.risk`` is an
        ``OrderRiskSummary`` — ``{recommendation, assessments:[{riskLevel, ...}]}``.
        Webhook / older-API fallback: ``order.risks`` is a list of ``{recommendation}``
        rows (the deprecated REST shape). Both are normalised to a lowercase
        recommendation and the most-severe risk level bucket (none/low/medium/high).
        """
        risk = body.get('risk')
        if isinstance(risk, dict):
            recommendation = self._luumos_shopify_norm_lower(risk.get('recommendation'))
            level = self._luumos_shopify_max_risk_level(
                self._luumos_shopify_norm_lower(a.get('riskLevel'))
                for a in (risk.get('assessments') or [])
            )
            return level, recommendation
        # Webhook / older-API `risks` list: the first non-accept
        # recommendation flags the order, else the first recommendation.
        risks = body.get('risks')
        if isinstance(risks, (list, tuple)) and risks:
            recs = [self._luumos_shopify_norm_lower(r.get('recommendation')) for r in risks]
            recommendation = next(
                (r for r in recs if r and r != 'accept'),
                next((r for r in recs if r), False),
            )
            level = self._luumos_shopify_max_risk_level(
                self._luumos_shopify_norm_lower(r.get('risk_level') or r.get('riskLevel'))
                for r in risks
            )
            return level, recommendation
        return False, False

    @staticmethod
    def _luumos_shopify_norm_lower(value):
        """Lowercase/strip a Shopify enum string, or False when absent."""
        return (value or '').strip().lower() or False

    @staticmethod
    def _luumos_shopify_max_risk_level(levels):
        """Return the most-severe recognised risk-level bucket, or False.

        Unrecognised enum values (e.g. ``PENDING``) are ignored so an unexpected
        level never crashes the Selection write.
        """
        from ..sale_order import LUUMOS_SHOPIFY_RISK_RANK
        best, best_rank = False, -1
        for level in levels:
            rank = LUUMOS_SHOPIFY_RISK_RANK.get(level, -1)
            if rank > best_rank:
                best, best_rank = level, rank
        return best

    # ------------------------------------------------------------------ #
    #  Shopify order tags → Odoo order tags                               #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _luumos_shopify_tag_names(tags_str):
        """Shopify's tag string → trimmed names, de-duplicated, order kept.

        Shopify writes its tags back as ``"amazon, channable"``, with the space
        after the comma. Splitting on the comma and keeping it would create a
        `crm.tag` called `" channable"` sitting next to the real one.
        """
        names = []
        seen = set()
        for raw in (tags_str or '').split(','):
            name = raw.strip()
            if not name or name.lower() in seen:
                continue
            seen.add(name.lower())
            names.append(name)
        return names

    def _luumos_shopify_resolve_order_tags(self, names):
        """The ``crm.tag`` records for these names, creating what is missing.

        Matched case-insensitively, so a Shopify ``Amazon`` reuses the ``amazon``
        the shop already has instead of adding a near-duplicate to a list people
        pick from by hand.
        """
        Tag = self.env['crm.tag'].sudo()
        tags = Tag.browse()
        for name in names:
            tag = Tag.search([('name', '=ilike', name)], limit=1)
            if not tag:
                tag = Tag.create({'name': name})
            tags |= tag
        return tags

    def _luumos_shopify_order_tag_command(self, tags_str, order=None):
        """x2m command mirroring Shopify's tags onto ``sale.order.tag_ids``.

        The tags string on `luumos_shopify_tags` alone cannot be filtered, grouped or
        reported on the way Odoo tags can, so they are mirrored as `crm.tag`.

        CREATE writes exactly what Shopify has. UPDATE **adds** what Shopify has
        now and **removes only what Shopify used to have and no longer does** —
        read from the `luumos_shopify_tags` string still on the record, which has not
        been overwritten yet at this point. A tag somebody added in Odoo by hand
        is not Shopify's to delete, and that is the difference between a mirror
        and a clobber.
        """
        wanted = self._luumos_shopify_resolve_order_tags(self._luumos_shopify_tag_names(tags_str))
        if not order:
            return [(6, 0, wanted.ids)]
        current = {(t.name or '').strip().lower() for t in wanted}
        dropped = {name.lower()
                   for name in self._luumos_shopify_tag_names(order.luumos_shopify_tags)
                   if name.lower() not in current}
        cmds = [(4, tag.id) for tag in wanted]
        cmds += [(3, tag.id) for tag in order.tag_ids
                 if (tag.name or '').strip().lower() in dropped]
        return cmds

    @api.model
    def _luumos_shopify_backfill_order_tags(self, orders=None):
        """Mirror the stored ``luumos_shopify_tags`` onto ``tag_ids`` where it is missing.

        The mirror arrived in 18.0.2.76.0 and runs on import, so every
        order imported BEFORE it keeps its tags in the technical string and has
        nothing in the field people filter, group and report by. Nobody is going
        to re-import a year of orders to fix that, so the string already on the
        record is read once and the tags built from it.

        **Adds only.** Tags a human curated in Odoo are not a backfill's to
        prune, and without a record of what Shopify used to have, "remove what
        Shopify dropped" would be a guess. Idempotent: an order that already
        carries its tags is not written at all. Returns the orders it changed.
        """
        SaleOrder = self.env['sale.order'].sudo()
        if orders is None:
            orders = SaleOrder.with_context(active_test=False).search(
                [('luumos_shopify_tags', '!=', False)])
        changed = SaleOrder.browse()
        for order in orders:
            wanted = self._luumos_shopify_resolve_order_tags(
                self._luumos_shopify_tag_names(order.luumos_shopify_tags))
            missing = wanted - order.tag_ids
            if not missing:
                continue
            order.sudo().write({'tag_ids': [(4, tag.id) for tag in missing]})
            changed |= order
        return changed

    @staticmethod
    def _luumos_shopify_tags_str(tags):
        """Shopify tags arrive as a list (GraphQL) or a CSV string (webhook)."""
        if isinstance(tags, (list, tuple)):
            return ', '.join(str(t) for t in tags)
        return tags or False

    # ------------------------------------------------------------------ #
    #  CREATE path                                                        #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_create_order(self, instance, external_id, body):
        """Build a new sale.order from a Shopify order dict."""
        SaleOrder = self.env['sale.order'].sudo()

        # 1) Partner (resolve customer → email dedup → minimal create).
        partner = self._luumos_shopify_resolve_order_partner(instance, body)
        # The language the customer shopped in becomes the customer's language,
        # so a returning customer's mails follow their latest order.
        customer_lang = self._luumos_shopify_order_customer_lang(body)
        self._luumos_shopify_apply_partner_lang(partner, customer_lang)

        # 2) Fiscal position (tax mapping), applied to the order + used per line.
        ship_country = self._luumos_shopify_resolve_country(
            (body.get('shippingAddress') or body.get('billingAddress') or {}).get('countryCodeV2')
            or (body.get('shippingAddress') or body.get('billingAddress') or {}).get('country')
        )
        market = self._luumos_shopify_resolve_market(instance, ship_country)
        fiscal_position = self.env['luumos.shopify.tax.mapping'].sudo()._luumos_shopify_resolve(
            instance, market=market, country=ship_country, partner=partner,
        )

        # 3) Header vals + line commands.
        currency = self._luumos_shopify_resolve_currency(instance, body)
        order_vals = self._luumos_shopify_order_header_vals(instance, external_id, body)
        order_vals.update({
            'partner_id': partner.id,
            'company_id': instance.company_id.id or self.env.company.id,
            'origin': body.get('name'),
            'client_order_ref': body.get('name'),
            'date_order': self._luumos_shopify_parse_dt(body.get('createdAt')) or fields.Datetime.now(),
        })
        # The order's language, when the order has one (another module adds
        # it), drives customer mails and documents.
        if customer_lang and 'lang' in SaleOrder._fields:
            order_vals['lang'] = customer_lang
        if currency:
            order_vals['currency_id'] = currency.id
            pricelist = self._luumos_shopify_resolve_pricelist(
                instance, partner, currency, market=market)
            if pricelist:
                order_vals['pricelist_id'] = pricelist.id
        # Route the partner's fiscal position so Odoo's tax engine picks the
        # correct exclude taxes when the lines below don't force a tax_ids.
        if fiscal_position:
            order_vals['fiscal_position_id'] = fiscal_position.id

        # Invoice / shipping child addresses (parent→child contact model).
        invoice_partner, shipping_partner = self._luumos_shopify_order_addresses(partner, body)
        if invoice_partner:
            order_vals['partner_invoice_id'] = invoice_partner.id
        if shipping_partner:
            order_vals['partner_shipping_id'] = shipping_partner.id

        # Warehouse + sales team. Without them the order took the defaults of
        # the user running the import (OdooBot: the company's first warehouse,
        # no team), so an order for a fulfillment warehouse was picked in the
        # main one.
        warehouse = self._luumos_shopify_order_warehouse(instance, body)
        if warehouse:
            order_vals['warehouse_id'] = warehouse.id
        if instance.team_id:
            order_vals['team_id'] = instance.team_id.id

        # 4) Payment gateway routing (journal + workflow flags on the order).
        gateway = self._luumos_shopify_apply_payment_gateway(instance, body, order_vals)

        line_cmds = []
        line_cmds += self._luumos_shopify_build_product_lines(instance, body, fiscal_position)
        line_cmds += self._luumos_shopify_build_shipping_lines(body, fiscal_position)
        line_cmds += self._luumos_shopify_build_extra_lines(instance, body, fiscal_position)

        order_vals['order_line'] = line_cmds
        # Preserve a customer-chosen shipping variant that is mapped to an operational
        # carrier: write that carrier onto the order and pin it so automatic carrier
        # routing does not overwrite the explicit choice. No-op for every unmapped choice.
        self._luumos_shopify_apply_carrier_choice(instance, body, order_vals)
        # Use the Shopify order name (e.g. "#1042") as the Odoo order reference,
        # not Odoo's default SO sequence — the store's number is what staff expect.
        if body.get('name'):
            order_vals['name'] = body['name']

        # `luumos_shopify_bypass_lock` so the create isn't blocked by a lock period, and
        # `mail_create_nosubscribe` to avoid noisy follower churn on import.
        order = SaleOrder.with_context(
            luumos_shopify_bypass_lock=True, mail_create_nosubscribe=True,
        ).create(order_vals)
        if self._luumos_shopify_test_order_warehouse(instance, body):
            order.message_post(
                body=_('Test order: the order or its customer is tagged '
                       '"%(tag)s" in Shopify, so it ships from %(warehouse)s '
                       'and never reaches the fulfilment partner.') % {
                    'tag': instance.luumos_shopify_test_order_tag,
                    'warehouse': order.warehouse_id.display_name},
                subtype_xmlid='mail.mt_note')

        # 4b) Multi-location routing. Shopify splits an order whose
        # items sit at different locations into one fulfillment order per
        # location; Odoo would otherwise ship all of it from the order's single
        # warehouse. Runs BEFORE the confirm inside the payment workflow, because
        # that is what creates the pickings.
        self._luumos_shopify_route_lines_by_location(instance, order, body)

        # 5) Rounding reconciliation (add a rounding line if drift > €0.05).
        self._luumos_shopify_reconcile_rounding(order, body)

        # 6) Payment posting / auto-workflow — confirm, optionally
        # validate the picking, invoice and register the payment according to the
        # gateway mapping + Shopify's financial status. The method is
        # self-guarded (savepoint + swallow), so an accounting failure can never
        # roll back or dead-letter this successfully imported order. The one
        # exception is a Postgres concurrency error (serialization failure,
        # deadlock): it re-raises, so this line rolls the import back and
        # retries it in a fresh transaction rather than leaving a silent draft.
        # With no gateway mapping it logs and returns without
        # touching the order.
        financial_status = (body.get('displayFinancialStatus')
                            or body.get('financial_status'))
        # RISK GATE: a risky order is
        # still created + confirmed (risk fields already set via the header vals),
        # but HELD OUT of the auto invoice/payment workflow for manual review.
        # Non-risky orders run the workflow exactly as before.
        # TAX GATE: compare what Odoo computed against what Shopify
        # charged BEFORE anything is invoiced. Runs after the rounding
        # reconciliation so it judges the final totals, and is self-guarded, so
        # a verification failure can never dead-letter an imported order.
        tax_held = self._luumos_shopify_check_order_tax(instance, order, body)
        if order._luumos_shopify_is_risky():
            order._luumos_shopify_hold_risky_for_review()
        elif tax_held:
            order._luumos_shopify_hold_tax_mismatch_for_review()
        else:
            order._luumos_shopify_apply_payment_workflow(
                gateway, financial_status,
                transactions=self._luumos_shopify_transaction_nodes(body),
            )

        # 7) Already-fulfilled mirror — when the Shopify order arrives
        # ALREADY FULFILLED / PARTIALLY_FULFILLED, the goods have shipped, so the
        # outgoing delivery the confirm just created must land at `done` for the
        # fulfilled quantities (a backorder holds any unfulfilled remainder) —
        # otherwise the picking strands in draft and Odoo stock never moves. Runs
        # AFTER confirm (which creates the picking) and is fully self-guarded, so a
        # delivery-validation hiccup never rolls back or dead-letters the imported
        # order.
        # 7a) Stamp the OPEN fulfillment orders onto the order's deliveries. Must
        # run BEFORE the fulfilled mirror (which can validate + backorder them) so
        # the split/move mirrors have their FO GID from the first moment — see
        # _luumos_shopify_stamp_fulfillment_orders.
        self._luumos_shopify_stamp_fulfillment_orders(instance, order, body)

        self._luumos_shopify_mirror_fulfillment(instance, order, body)

        _logger.info(
            'shopify_connector_by_luumos: created sale.order %s from Shopify order %s '
            '(partner=%s, %d lines, gateway=%s)',
            order.name, body.get('name'), partner.display_name,
            len(order.order_line), gateway.luumos_shopify_gateway_code if gateway else 'unmapped',
        )
        return order

    # ------------------------------------------------------------------ #
    #  Multi-location routing                                    #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _luumos_shopify_fulfillment_order_line_gids(node):
        """The Shopify ORDER line GIDs a fulfillment order still has to ship."""
        items = node.get('lineItems') or {}
        nodes = items.get('nodes') if isinstance(items, dict) else items
        gids = []
        for item in nodes or []:
            if item.get('remainingQuantity') == 0:
                continue
            gid = (item.get('lineItem') or {}).get('id')
            if gid:
                gids.append(gid)
        return gids

    def _luumos_shopify_order_warehouse(self, instance, body):
        """The warehouse the order ships from, read from Shopify's assignment.

        Shopify assigns every fulfillment order to a location; the location
        mapping turns that into an Odoo warehouse. An order
        split across several locations takes the warehouse of the first mapped
        one, and ``_luumos_shopify_route_lines_by_location`` then moves the other lines.
        No mapped location falls back to the instance's Default Warehouse, and
        without that to Odoo's own default.
        """
        test_warehouse = self._luumos_shopify_test_order_warehouse(instance, body)
        if test_warehouse:
            return test_warehouse
        Mapping = self.env['luumos.shopify.location.mapping'].sudo()
        for node in self._luumos_shopify_fulfillment_order_nodes(body):
            if (node.get('status') or '').upper() in ('CLOSED', 'CANCELLED', 'INCOMPLETE'):
                continue
            gid = (((node.get('assignedLocation') or {}).get('location') or {})
                   .get('id'))
            if not gid:
                continue
            mapping = Mapping.search([
                ('luumos_shopify_instance_id', '=', instance.id),
                ('luumos_shopify_location_id', '=', gid),
            ], limit=1)
            if mapping.warehouse_id:
                return mapping.warehouse_id
        return instance.warehouse_id

    # ------------------------------------------------------------------ #
    #  Test mode                                                 #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_has_test_tag(self, instance, tags):
        """Does this tag string or list carry the instance's Test Order Tag?"""
        wanted = (instance.luumos_shopify_test_order_tag or '').strip().lower()
        if not wanted:
            return False
        names = self._luumos_shopify_tag_names(self._luumos_shopify_tags_str(tags))
        return wanted in {name.lower() for name in names}

    def _luumos_shopify_test_order_warehouse(self, instance, body):
        """The test warehouse when ``body`` is a test order, else empty.

        A test order carries the Test Order Tag itself, or its customer does.
        The customer tag is set once on the account used for testing, so an
        online checkout counts too: no tag has to race the import, and no
        discount code is used up.
        """
        warehouse = instance.luumos_shopify_test_order_warehouse_id
        if not warehouse:
            return self.env['stock.warehouse']
        customer = body.get('customer') or {}
        if (self._luumos_shopify_has_test_tag(instance, body.get('tags'))
                or (isinstance(customer, dict)
                    and self._luumos_shopify_has_test_tag(instance, customer.get('tags')))):
            return warehouse
        return self.env['stock.warehouse']

    def _luumos_shopify_warn_late_test_tag(self, instance, order, tags_before, body):
        """Log a tag added AFTER the import; the order is never moved.

        By then the delivery may already be with the fulfilment partner, so
        moving the order here could not stop the parcel and would only make
        Odoo disagree with the warehouse. A person decides instead.
        """
        warehouse = instance.luumos_shopify_test_order_warehouse_id
        if (not warehouse or 'tags' not in body
                or order.warehouse_id == warehouse
                or self._luumos_shopify_has_test_tag(instance, tags_before)
                or not self._luumos_shopify_has_test_tag(instance, body.get('tags'))):
            return
        self.env['luumos.shopify.log'].sudo()._luumos_shopify_log(
            instance,
            'Order %s was tagged "%s" after it was imported' % (
                order.name, instance.luumos_shopify_test_order_tag),
            level='warning',
            message=_(
                '%(order)s ships from %(current)s, not from the test warehouse '
                '%(test)s: the tag arrived after the import, and the order is '
                'not moved automatically. Check whether its delivery already '
                'went to the fulfilment partner, and cancel it there if needed. '
                'Next time put the tag on the draft order before it is created.'
            ) % {'order': order.name,
                 'current': order.warehouse_id.display_name,
                 'test': warehouse.display_name},
        )

    def _luumos_shopify_route_lines_by_location(self, instance, order, body):
        """Send each order line to the warehouse Shopify will ship it from.

        An order whose items sit at two locations is split by Shopify into one
        fulfillment order per location. Odoo knew nothing about that: every line
        went through the order's single warehouse, so two Shopify fulfillment
        orders arrived as one delivery and the second location's picking never
        existed.

        Each FO's ``assignedLocation`` resolves to an Odoo warehouse through
        ``luumos.shopify.location.mapping``; the lines that FO covers get that warehouse's
        delivery route, which is the supported way to move a sale order line to
        another warehouse (``sale.order.line._compute_warehouse_id`` reads the
        route's rules). Confirming the order then produces one delivery per
        warehouse, and ``_luumos_shopify_stamp_fulfillment_orders`` pairs them back up
        with their FOs by location.

        Deliberately conservative — it changes nothing unless Shopify really did
        split the order across two MAPPED warehouses:

        * one fulfillment order, or one warehouse, leaves the order untouched;
        * a location with no mapping (or a warehouse with no delivery route)
          leaves its lines on the order's own warehouse and says so in the log,
          rather than guessing;
        * lines already on the target warehouse are not rewritten.

        Fully self-guarded: a routing failure must never dead-letter an
        otherwise good order import.
        """
        if self._luumos_shopify_test_order_warehouse(instance, body):
            # A test order stays whole on the test warehouse.
            return
        try:
            with self.env.cr.savepoint():
                nodes = [
                    fo for fo in self._luumos_shopify_fulfillment_order_nodes(body)
                    if fo.get('id')
                    and (fo.get('status') or '').upper() not in ('CLOSED', 'CANCELLED', 'INCOMPLETE')
                ]
                if len(nodes) < 2:
                    return
                Mapping = self.env['luumos.shopify.location.mapping'].sudo()
                wanted = {}   # order line GID -> stock.warehouse
                unmapped = set()
                for node in nodes:
                    gid = (((node.get('assignedLocation') or {}).get('location') or {})
                           .get('id'))
                    mapping = Mapping.search([
                        ('luumos_shopify_instance_id', '=', instance.id),
                        ('luumos_shopify_location_id', '=', gid),
                    ], limit=1) if gid else Mapping.browse()
                    warehouse = mapping.warehouse_id
                    if not warehouse:
                        unmapped.add(gid or '?')
                        continue
                    for line_gid in self._luumos_shopify_fulfillment_order_line_gids(node):
                        wanted[line_gid] = warehouse
                if len(set(wanted.values())) < 2:
                    # Everything Shopify split still comes out of one Odoo warehouse
                    # (or only one side is mapped) — a single delivery is correct.
                    if unmapped:
                        self._luumos_shopify_log_unroutable(instance, order, unmapped)
                    return
                if unmapped:
                    self._luumos_shopify_log_unroutable(instance, order, unmapped)
                moved = 0
                for line in order.order_line:
                    warehouse = wanted.get(line.luumos_shopify_line_id)
                    if not warehouse or warehouse == line.warehouse_id:
                        continue
                    route = warehouse.delivery_route_id
                    if not route:
                        _logger.warning(
                            'shopify_connector_by_luumos: warehouse %s has no delivery route, so '
                            'line %s of order %s stays on %s.',
                            warehouse.display_name, line.luumos_shopify_line_id, order.name,
                            line.warehouse_id.display_name,
                        )
                        continue
                    if not route.sale_selectable:
                        # Odoo 20 only links routes that are "Selectable on Sales
                        # Order Line"; a warehouse's delivery route is not by default.
                        route.sudo().sale_selectable = True
                        _logger.info(
                            'shopify_connector_by_luumos: made the delivery route %s of '
                            'warehouse %s selectable on sales order lines, so Shopify '
                            'split orders can be routed to it.',
                            route.display_name, warehouse.display_name,
                        )
                    line.write({'route_ids': [(6, 0, route.ids)]})
                    moved += 1
                if moved:
                    _logger.info(
                        'shopify_connector_by_luumos: order %s is split across %d Shopify '
                        'locations — %d line(s) routed to another warehouse, so the '
                        'confirm creates one delivery per location.',
                        order.name, len(set(wanted.values())), moved,
                    )
        except Exception as exc:  # noqa: BLE001 — never dead-letter a good import.
            _logger.exception(
                'shopify_connector_by_luumos: could not route the lines of order %s by '
                'Shopify location (order kept imported, single delivery): %s',
                order.name, exc,
            )

    def _luumos_shopify_log_unroutable(self, instance, order, unmapped):
        """Say which Shopify location an order was split to but Odoo cannot ship from."""
        self.env['luumos.shopify.log'].sudo()._luumos_shopify_log(
            instance,
            'Order %s is split across locations Odoo cannot ship from' % order.name,
            level='warning',
            message=_(
                'Shopify split %(order)s across several fulfillment locations, but '
                '%(locations)s has no active warehouse mapping, so its lines ship '
                'from %(fallback)s instead. Map it under Shopify → Configuration '
                '→ Mappings → Locations.'
            ) % {
                'order': order.name,
                'locations': ', '.join(sorted(unmapped)),
                'fallback': order.warehouse_id.display_name,
            },
        )

    # ------------------------------------------------------------------ #
    #  Fulfillment-order stamp                                            #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _luumos_shopify_fulfillment_order_nodes(body):
        """Normalise ``Order.fulfillmentOrders`` across GraphQL + webhook."""
        fos = body.get('fulfillmentOrders')
        if isinstance(fos, dict):
            return fos.get('nodes') or []
        if isinstance(fos, list):
            return fos
        return body.get('fulfillment_orders') or []

    def _luumos_shopify_stamp_fulfillment_orders(self, instance, order, body):
        """Write each OPEN Shopify fulfillment order's GID on the delivery it feeds.

        A fulfillment order is the atomic unit Shopify lets you split
        (``fulfillmentOrderSplit``) or reassign to another location
        (``fulfillmentOrderMove``). Both connector mirrors are gated on the
        picking carrying ``luumos_shopify_fulfillment_order_id`` — but nothing wrote it
        until the delivery was VALIDATED and pushed, so up to that point splitting
        a delivery or switching its operation type mirrored nothing at all and
        failed silently. The GID is known at import: stamp it
        here.

        Matching: Shopify's assigned location → the Odoo location it maps to. With
        a single open FO and a single delivery (the overwhelmingly common case)
        the mapping is not consulted at all. A delivery that already carries a GID
        is never re-stamped — a split may have given it a more specific one.

        Fully self-guarded: a stamping failure must never dead-letter an otherwise
        good order import.
        """
        try:
            with self.env.cr.savepoint():
                nodes = [
                    fo for fo in self._luumos_shopify_fulfillment_order_nodes(body)
                    if fo.get('id')
                    and (fo.get('status') or '').upper() not in ('CLOSED', 'CANCELLED', 'INCOMPLETE')
                ]
                if not nodes:
                    return
                pickings = order.picking_ids.filtered(
                    lambda p: p.picking_type_code == 'outgoing'
                    and p.state not in ('done', 'cancel')
                    and not p.luumos_shopify_fulfillment_order_id
                )
                if not pickings:
                    return
                if len(nodes) == 1 and len(pickings) == 1:
                    pairs = [(pickings, nodes[0]['id'])]
                else:
                    pairs = self.env['luumos.shopify.location.mapping'].sudo(
                        )._luumos_shopify_match_fulfillment_orders(instance, pickings, nodes)
                for picking, gid in pairs:
                    picking.sudo().write({'luumos_shopify_fulfillment_order_id': gid})
                    self.env['luumos.shopify.external.id'].sudo()._luumos_shopify_set(
                        instance, picking, 'fulfillment_order', gid)
                    # Odoo and Shopify now agree which fulfillment order this
                    # delivery is — that IS the transfer's first sync, and it is
                    # the only one an UNFULFILLED order gets. Without this stamp
                    # the Shopify tab showed a delivery with a fulfillment order
                    # but no Initial/Last Sync at all.
                    picking.sudo()._luumos_shopify_stamp_sync()
                    _logger.info(
                        'shopify_connector_by_luumos: delivery %s now carries Shopify fulfillment '
                        'order %s (order %s).', picking.name, gid, order.name)
        except Exception as exc:  # noqa: BLE001 — never dead-letter a good import.
            _logger.exception(
                'shopify_connector_by_luumos: could not stamp the fulfillment order(s) on the '
                'deliveries of order %s (order kept imported): %s', order.name, exc)

    # ------------------------------------------------------------------ #
    #  Already-fulfilled mirror                                  #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_mirror_fulfillment(self, instance, order, body):
        """Validate the order's delivery to ``done`` for its Shopify-fulfilled qty.

        Only fires for an order imported with ``displayFulfillmentStatus`` in
        ``FULFILLED`` / ``PARTIALLY_FULFILLED`` — goods already shipped on Shopify
        must move Odoo stock too; confirming the order alone leaves the picking in
        draft/assigned, so Odoo stock would never move. Rather
        than post raw stock moves we drive the STANDARD outgoing picking to done
        for exactly the fulfilled quantities (per-line, matched by
        ``luumos_shopify_line_id``), leaving a backorder for any unfulfilled remainder. This
        keeps the delivery record intact (tracking, returns linkage, the
        per-picking fulfillment sync all key off the picking) and keeps inventory
        valuation correct via the normal move validation.

        Isolation contract (mirrors ``_luumos_shopify_apply_payment_workflow``): the whole
        attempt runs in a savepoint and NEVER raises — a validation failure is
        logged to ``luumos.shopify.log`` + ``_logger`` and the order is left imported. It is
        also idempotent: a re-import whose picking is already ``done`` (or that has
        no open outgoing picking) is a clean no-op.

        The picking is validated under ``luumos_shopify_skip_fulfillment_enqueue`` so the
        OUTBOUND fulfillment push does NOT fire — this order is ALREADY fulfilled on
        Shopify, and pushing a fulfillment back would duplicate it. The mirrored
        Shopify fulfillment GID is stamped on the picking (idempotent) so returns /
        tracking resolve and a later ``fulfillments/create`` echo is recognised.
        """
        status = (body.get('displayFulfillmentStatus')
                  or body.get('fulfillment_status') or '').strip().upper()
        if status not in ('FULFILLED', 'PARTIALLY_FULFILLED', 'PARTIAL'):
            return False
        # Flag the open outgoing picking(s) as fulfilled-on-Shopify in the OUTER
        # transaction — BEFORE the savepoint-isolated (and possibly failing)
        # validation below. The stamp is what tells a warehouse bridge never to
        # send goods that already shipped on Shopify. Doing it here, not only
        # inside the validation, means the guard survives even if the validation
        # hiccups and leaves the picking open. It is authoritative regardless of Odoo's picking state (the
        # order IS fulfilled on Shopify) and idempotent on replay.
        self._luumos_shopify_flag_fulfilled_pickings(instance, order, body)
        try:
            with self.env.cr.savepoint():
                return self._luumos_shopify_validate_fulfilled_picking(instance, order, body)
        except Exception as exc:  # noqa: BLE001 — never dead-letter the imported order.
            _logger.exception(
                'shopify_connector_by_luumos: could not mirror Shopify fulfillment onto the '
                'delivery for order %s (order kept imported): %s', order.name, exc,
            )
            try:
                with self.env.cr.savepoint():
                    self.env['luumos.shopify.log'].sudo()._luumos_shopify_log(
                        instance,
                        _('Could not validate the delivery for already-fulfilled order '
                          '%s — order imported, delivery left for manual follow-up.')
                        % order.name,
                        level='error', direction='inbound', message=str(exc),
                    )
            except Exception:  # noqa: BLE001 — logging must never break the flow.
                _logger.exception('shopify_connector_by_luumos: could not write luumos.shopify.log entry.')
            return False

    def _luumos_shopify_flag_fulfilled_pickings(self, instance, order, body):
        """Stamp the Shopify fulfillment link on the order's open outgoing
        picking(s) so an already-fulfilled order is permanently marked as
        fulfilled-on-Shopify (warehouse guard).

        Runs in the OUTER transaction, before ``_luumos_shopify_validate_fulfilled_picking``
        drives the delivery to ``done`` in its own savepoint. The point is
        durability: a warehouse bridge that sends open deliveries must skip the
        ones that carry ``luumos_shopify_fulfillment_id``. Stamping here — not only after a
        successful validation — means that even if the validation fails and
        leaves the picking open, goods that already shipped on Shopify are not
        sent to the warehouse.

        A delivery is stamped only with the fulfillment that shipped one of its
        own lines (``_luumos_shopify_fulfillment_for_picking``): an insurance-only
        fulfillment marks nothing, and one fulfillment marks one delivery.

        Only the current picking is stamped; a backorder spawned by a PARTIAL
        validation is the genuinely unfulfilled remainder and is deliberately left
        unstamped so it can still go to the warehouse. Idempotent: pickings that already
        carry a fulfillment id are skipped.
        """
        if not self._luumos_shopify_first_fulfillment_gid(body):
            return
        outgoing = order.picking_ids.filtered(
            lambda p: p.picking_type_code == 'outgoing' and p.state != 'cancel')
        taken = set(outgoing.mapped('luumos_shopify_fulfillment_id')) - {False}
        for picking in outgoing.filtered(lambda p: not p.luumos_shopify_fulfillment_id):
            # Only the fulfillment that shipped THIS delivery's goods marks it as
            # fulfilled-on-Shopify. An insurance-only fulfillment (Shopify fulfils
            # the shipping-insurance line seconds after checkout) covers no goods,
            # so it must not stop the warehouse from shipping the delivery.
            fulfillment_gid = self._luumos_shopify_fulfillment_for_picking(picking, body, taken)
            if not fulfillment_gid:
                continue
            taken.add(fulfillment_gid)
            picking.sudo().write({
                'luumos_shopify_instance_id': picking.luumos_shopify_instance_id.id or instance.id,
                'luumos_shopify_fulfillment_id': fulfillment_gid,
                'luumos_shopify_last_status': 'success',
                'luumos_shopify_last_status_at': fields.Datetime.now(),
                'luumos_shopify_last_error': False,
            })
            self.env['luumos.shopify.external.id'].sudo()._luumos_shopify_set(
                instance, picking, 'fulfillment', fulfillment_gid)
            picking._luumos_shopify_stamp_sync()

    def _luumos_shopify_validate_fulfilled_picking(self, instance, order, body, picking=None):
        """Set fulfilled move quantities + validate the delivery to ``done``.

        Returns True iff a picking was driven to ``done``. Guards: skip when there
        is no open outgoing picking (already done / cancelled / none) and when no
        move matches a fulfilled Shopify line item. ``picking`` names the delivery
        to validate (the hourly retry); by default the order's first open one.
        """
        fulfilled_by_gid = self._luumos_shopify_fulfilled_qty_by_line(body)
        if not fulfilled_by_gid:
            return False

        candidates = picking if picking is not None else order.picking_ids
        picking = candidates.filtered(
            lambda p: p.picking_type_code == 'outgoing'
            and p.state not in ('done', 'cancel')
        )[:1]
        if not picking:
            # No open outgoing picking — already done (idempotent replay) or the
            # order has no delivery to move. Nothing to mirror.
            return False

        picking.action_assign()
        any_fulfilled = False
        for move in picking.move_ids:
            if move.state in ('done', 'cancel'):
                continue
            gid = move.sale_line_id.luumos_shopify_line_id if move.sale_line_id else False
            fulfilled = fulfilled_by_gid.get(gid, 0) if gid else 0
            # Cap at the move's own demand — never move more than was ordered.
            target = min(int(fulfilled), int(move.product_uom_qty or 0))
            if 'quantity' in move._fields:
                move.quantity = target
            if 'picked' in move._fields:
                move.picked = bool(target)
            if target:
                any_fulfilled = True
        if not any_fulfilled:
            # The picking's moves matched no fulfilled Shopify line — leave it open
            # (e.g. a service-only picking, or variants that don't line up).
            return False

        # Validate under `luumos_shopify_skip_fulfillment_enqueue` so the OUTBOUND push does
        # NOT fire (the order is already fulfilled on Shopify), and handle the
        # backorder / immediate-transfer wizard non-interactively so a partial ship
        # spawns its backorder and the transfer actually lands.
        result = picking.with_context(
            skip_sms=True, luumos_shopify_skip_fulfillment_enqueue=True, luumos_shopify_bypass_lock=True,
        ).button_validate()
        if isinstance(result, dict) and result.get('res_model'):
            wizard = self.env[result['res_model']].with_context(
                **(result.get('context') or {})
            ).create({})
            if hasattr(wizard, 'process'):
                wizard.process()
        if picking.state != 'done':
            return False

        # Stamp the mirrored Shopify fulfillment link (idempotent) so returns /
        # tracking resolve and a later `fulfillments/create` echo hits the echo
        # guard — WITHOUT enqueuing an outbound fulfillment.
        taken = set((order.picking_ids - picking).mapped('luumos_shopify_fulfillment_id')) - {False}
        fulfillment_gid = self._luumos_shopify_fulfillment_for_picking(picking, body, taken)
        if fulfillment_gid and not picking.luumos_shopify_fulfillment_id:
            picking.sudo().write({
                'luumos_shopify_instance_id': picking.luumos_shopify_instance_id.id or instance.id,
                'luumos_shopify_fulfillment_id': fulfillment_gid,
                'luumos_shopify_last_status': 'success',
                'luumos_shopify_last_status_at': fields.Datetime.now(),
                'luumos_shopify_last_error': False,
            })
            self.env['luumos.shopify.external.id'].sudo()._luumos_shopify_set(
                instance, picking, 'fulfillment', fulfillment_gid)
            picking._luumos_shopify_stamp_sync()

        _logger.info(
            'shopify_connector_by_luumos: mirrored Shopify fulfillment onto delivery %s for '
            'order %s (status=%s, fulfillment=%s) — delivery validated to done%s.',
            picking.name, order.name,
            (body.get('displayFulfillmentStatus') or '').upper(),
            fulfillment_gid or '-',
            ' with backorder' if picking.backorder_ids else '',
        )
        return True

    def _luumos_shopify_fulfillment_nodes(self, body):
        """Normalise ``Order.fulfillments`` across GraphQL (list) + webhook.

        ``Order.fulfillments(first:)`` returns a plain LIST of ``Fulfillment`` in
        the Admin GraphQL schema (not a connection), so ORDER_HYDRATE yields a list
        directly. Tolerate a ``{nodes: [...]}`` wrapper and the snake_case webhook
        key defensively.
        """
        fulfillments = body.get('fulfillments')
        if isinstance(fulfillments, dict):
            return fulfillments.get('nodes') or []
        if isinstance(fulfillments, list):
            return fulfillments
        return []

    def _luumos_shopify_fulfillment_line_nodes(self, fulfillment):
        """Normalise a fulfillment's line items (GraphQL connection or webhook list)."""
        items = fulfillment.get('fulfillmentLineItems') or fulfillment.get('line_items')
        if isinstance(items, dict):
            return items.get('nodes') or []
        if isinstance(items, list):
            return items
        return []

    def _luumos_shopify_fulfilled_qty_by_line(self, body):
        """Sum fulfilled quantity per order LineItem GID across all fulfillments.

        Keyed by the underlying order line item GID (``fulfillmentLineItem.lineItem
        .id``) so it matches the ``luumos_shopify_line_id`` stamped on each ``sale.order
        .line`` at import. Cancelled fulfillments are ignored. Tolerates the
        webhook shape (``line_items[].id`` / ``quantity``).
        """
        result = {}
        for fulfillment in self._luumos_shopify_fulfillment_nodes(body):
            if (fulfillment.get('status') or '').strip().lower() == 'cancelled':
                continue
            for fli in self._luumos_shopify_fulfillment_line_nodes(fulfillment):
                line_item = fli.get('lineItem') or {}
                gid = (line_item.get('id') or line_item.get('admin_graphql_api_id')
                       or fli.get('line_item_id') or fli.get('id'))
                try:
                    qty = int(fli.get('quantity') or 0)
                except (TypeError, ValueError):
                    qty = 0
                if gid and qty:
                    result[gid] = result.get(gid, 0) + qty
        return result

    @staticmethod
    def _luumos_shopify_gid_tail(gid):
        """Numeric tail of a GID, so a GraphQL GID and a webhook id compare equal."""
        return str(gid).rsplit('/', 1)[-1] if gid else ''

    def _luumos_shopify_fulfillment_line_gids(self, fulfillment):
        """Order line item ids (numeric tails) a fulfillment covers."""
        tails = set()
        for fli in self._luumos_shopify_fulfillment_line_nodes(fulfillment):
            line_item = fli.get('lineItem') or {}
            gid = (line_item.get('id') or line_item.get('admin_graphql_api_id')
                   or fli.get('line_item_id') or fli.get('id'))
            if gid:
                tails.add(self._luumos_shopify_gid_tail(gid))
        return tails

    def _luumos_shopify_fulfillment_for_picking(self, picking, body, taken=()):
        """The non-cancelled fulfillment that shipped goods of ``picking``.

        A fulfillment counts only when one of its line items is a line this
        delivery moves. An insurance-only fulfillment, or one that shipped another
        location's goods, never matches, so it neither blocks the warehouse on this delivery
        nor collides with the delivery it really belongs to. A fulfillment that
        carries no line items at all (an incomplete payload) keeps the old
        behaviour and matches. ``taken`` holds GIDs already on another delivery:
        a fulfillment is linked to one delivery only.
        """
        picking_lines = {
            self._luumos_shopify_gid_tail(move.sale_line_id.luumos_shopify_line_id)
            for move in picking.move_ids
            if move.state != 'cancel' and move.sale_line_id.luumos_shopify_line_id
        }
        for fulfillment in self._luumos_shopify_fulfillment_nodes(body):
            if (fulfillment.get('status') or '').strip().lower() == 'cancelled':
                continue
            gid = fulfillment.get('id') or fulfillment.get('admin_graphql_api_id')
            if not gid or gid in taken:
                continue
            lines = self._luumos_shopify_fulfillment_line_gids(fulfillment)
            if not lines or lines & picking_lines:
                return gid
        return False

    def _luumos_shopify_first_fulfillment_gid(self, body):
        """First non-cancelled fulfillment GID (the one stamped on the picking)."""
        for fulfillment in self._luumos_shopify_fulfillment_nodes(body):
            if (fulfillment.get('status') or '').strip().lower() == 'cancelled':
                continue
            gid = fulfillment.get('id') or fulfillment.get('admin_graphql_api_id')
            if gid:
                return gid
        return False

    # ------------------------------------------------------------------ #
    #  Partner resolution (same rule as the customer queue)               #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_resolve_order_partner(self, instance, body):
        """Resolve (or create) the sale.order partner.

        1. ``external.id`` ('customer') on the order's customer GID.
        2. Email dedup — ``=ilike`` on the order/customer email, with the
           customer queue's empty-parent-email promotion rule. Never a company's own partner.
        3. Minimal partner create only when neither yields a match (guest order
           with no reusable email).
        """
        Mapper = self.env['luumos.shopify.external.id'].sudo()
        Partner = self.env['res.partner'].sudo()

        customer = body.get('customer') or {}
        customer_gid = customer.get('id') or customer.get('admin_graphql_api_id')
        email = (customer.get('email') or body.get('email')
                 or (customer.get('defaultEmailAddress') or {}).get('emailAddress'))

        # 1) Idempotency (mapping) + 2) email-primary dedup (customer-queue rule).
        #    Never a company's own partner.
        partner = Partner._luumos_shopify_find_customer_partner(
            instance, customer_gid, email, job_line=self)
        # Record the mapping so subsequent order/customer lines converge
        # (an upsert: a no-op when the mapping resolved the partner).
        if partner and customer_gid:
            Mapper._luumos_shopify_set(instance, partner, 'customer', customer_gid)

        # 3) Minimal create — a guest order that carries no reusable customer.
        if not partner:
            addr = body.get('billingAddress') or body.get('shippingAddress') or {}
            name = (('%s %s' % (addr.get('firstName') or '', addr.get('lastName') or '')).strip()
                    or email or body.get('name') or 'Shopify Guest')
            partner_vals = {
                'name': name,
                'email': email or False,
                'phone': body.get('phone') or addr.get('phone') or False,
                'is_company': False,
                'customer_rank': 1,
                'company_id': instance.company_id.id or False,
            }
            partner_vals.update(self._luumos_shopify_address_vals(addr))
            lang = self._luumos_shopify_locale_lang(
                body.get('customerLocale') or body.get('customer_locale'))
            if lang:
                partner_vals['lang'] = lang
            partner = Partner.create(partner_vals)
            if customer_gid:
                Mapper._luumos_shopify_set(instance, partner, 'customer', customer_gid)

        # The customer's Shopify tags as badges, only when the body
        # carries the customer and its tags.
        if (partner and customer_gid and isinstance(customer, dict)
                and 'tags' in customer):
            partner._luumos_shopify_apply_shopify_tags(customer.get('tags'))
        return partner

    def _luumos_shopify_order_customer_lang(self, body):
        """The order's ``customerLocale`` as an active Odoo language, or False."""
        return self._luumos_shopify_locale_lang(
            body.get('customerLocale') or body.get('customer_locale'))

    def _luumos_shopify_apply_partner_lang(self, partner, lang):
        """Set ``lang`` on the order's customer when it differs.

        Never on a company or staff partner: their language is theirs.
        """
        if not lang or not partner or partner.lang == lang:
            return
        if partner._luumos_shopify_is_protected_partner():
            return
        partner.sudo().write({'lang': lang})

    def _luumos_shopify_locale_lang(self, locale):
        """Shopify's customer locale (``de-CH``) as an active Odoo language code.

        The exact code first (``de_CH``), then any active language of the same
        family (``de`` → ``de_CH``). False when nothing matches, so the partner
        keeps Odoo's default.
        """
        if not locale:
            return False
        code = locale.replace('-', '_')
        active = [c for c, _name in self.env['res.lang'].get_installed()]
        if code in active:
            return code
        family = code.split('_')[0]
        if family in active:
            return family
        return next((c for c in active if c.split('_')[0] == family), False)

    def _luumos_shopify_order_addresses(self, partner, body):
        """Return (invoice_partner, shipping_partner) as child contacts.

        Each address resolves to the customer itself when it is the customer's
        own address, else to an existing child with the same address, else to
        a new ``invoice`` / ``delivery`` child.
        """
        billing = body.get('billingAddress') or {}
        shipping = body.get('shippingAddress') or {}
        invoice_partner = (self._luumos_shopify_upsert_child_address(partner, billing, 'invoice')
                           if billing else partner)
        shipping_partner = (self._luumos_shopify_upsert_child_address(partner, shipping, 'delivery')
                            if shipping else partner)
        return invoice_partner or partner, shipping_partner or partner

    # ------------------------------------------------------------------ #
    #  Delivery address changed in Shopify (order edits)                  #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _luumos_shopify_body_shipping_address(body):
        return body.get('shippingAddress') or body.get('shipping_address') or {}

    def _luumos_shopify_shipping_address_key(self, partner, body):
        """The delivery address in ``body`` in comparable form, or False.

        Same comparison as the address contacts (res.partner
        ``_luumos_shopify_address_key_of``): name, street, street2, zip or city,
        country. A phone or company change alone is not an address change.
        """
        addr = self._luumos_shopify_body_shipping_address(body)
        if not addr:
            return False
        vals = self._luumos_shopify_address_vals(addr)
        first = addr.get('firstName') or addr.get('first_name') or ''
        last = addr.get('lastName') or addr.get('last_name') or ''
        vals['name'] = ('%s %s' % (first, last)).strip() or partner.name
        key = self.env['res.partner']._luumos_shopify_address_key_of(vals)
        return repr(key) if key else False

    def _luumos_shopify_sync_shipping_address(self, order, body):
        """Move the open deliveries to the address the customer changed in Shopify.

        Only a change Shopify made counts: the address Shopify last sent is
        kept on the order (``luumos_shopify_shipping_address_key``). An address that
        customer care corrected in Odoo is never reverted by a later update,
        and an order imported before this existed only gets its key stored.

        Deliveries already at a warehouse are cancelled there and sent again
        with the new address. Warehouse already picking, or unreachable: that delivery
        keeps the old address and CC gets a To-Do. The carrier is allocated
        again when country or zip changed, unless the customer chose it in
        Shopify. Fiscal position and taxes stay as they were.

        Returns True when the order was moved to the new address.
        """
        key = self._luumos_shopify_shipping_address_key(order.partner_id, body)
        stored = order.luumos_shopify_shipping_address_key
        if not key or key == stored:
            return False
        writer = order.with_context(luumos_shopify_bypass_lock=True)
        writer.luumos_shopify_shipping_address_key = key
        if not stored or order.state == 'cancel':
            return False

        old_partner = order.partner_shipping_id
        new_partner = self._luumos_shopify_upsert_child_address(
            order.partner_id, self._luumos_shopify_body_shipping_address(body), 'delivery')
        if not new_partner or new_partner == old_partner:
            return False
        old_label = old_partner._display_address(without_name=True) or old_partner.display_name
        new_label = new_partner._display_address(without_name=True) or new_partner.display_name
        Picking = self.env['stock.picking']
        pickings = order.picking_ids.filtered(
            lambda p: p.picking_type_code == 'outgoing'
            and p.state not in ('done', 'cancel'))
        if not pickings:
            order.message_post(
                body=Markup('<p>%s</p><p>%s<br/>%s</p>') % (
                    _('Shopify changed the delivery address after everything was '
                      'shipped. Odoo kept the old address.'),
                    _('Old: %s') % old_label, _('New: %s') % new_label),
                message_type='comment', subtype_xmlid='mail.mt_note')
            return False

        status, blocked, released = order._luumos_shopify_3pl_release_pickings(pickings)
        if status == 'blocked':
            changeable = Picking
        else:
            changeable = pickings - Picking.browse([p.id for p in blocked])

        if changeable:
            writer.write({
                'partner_shipping_id': new_partner.id,
                # A new country must not re-tax an order the customer paid.
                'fiscal_position_id': order.fiscal_position_id.id,
            })
            # sale_stock leaves a "you should update the partner" warning on
            # every open delivery; these are updated right here.
            changeable.activity_ids.filtered(
                lambda a: a.activity_type_id == self.env.ref(
                    'mail.mail_activity_data_warning', raise_if_not_found=False)
                and 'delivery address has been changed' in (a.note or '')
            ).unlink()
            changeable.write({'partner_id': new_partner.id})
            moved = (old_partner.country_id != new_partner.country_id
                     or (old_partner.zip or '') != (new_partner.zip or ''))
            if moved:
                changeable._luumos_shopify_delivery_address_moved()
            if released:
                released._luumos_shopify_3pl_resend()
            order.message_post(
                body=Markup('<p>%s</p><p>%s<br/>%s</p><p>%s</p>') % (
                    _('Shopify changed the delivery address.'),
                    _('Old: %s') % old_label, _('New: %s') % new_label,
                    _('Deliveries moved to the new address: %s')
                    % ', '.join(changeable.mapped('name'))),
                message_type='comment', subtype_xmlid='mail.mt_note')

        if blocked:
            too_late = any(result == 'too_late' for result in blocked.values())
            summary = (_('Shopify changed the address, the warehouse is already picking')
                       if too_late else
                       _('Shopify changed the address, the warehouse could not be reached'))
            detail = Markup('%s<br/>%s<br/>%s<br/>%s') % (
                _('The customer changed the delivery address in Shopify, but these '
                  'deliveries still go to the old address. Change it with the warehouse '
                  'or by hand.'),
                _('Old: %s') % old_label, _('New: %s') % new_label,
                order._luumos_shopify_3pl_blocked_message(blocked))
            order._luumos_shopify_cc_todo(summary, detail)
        return bool(changeable)

    # ------------------------------------------------------------------ #
    #  Product lines + variant resolution                                 #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_build_product_lines(self, instance, body, fiscal_position):
        """Build (0, 0, vals) commands for each Shopify product line item.

        Gift-card line items (``isGiftCard``) are diverted to the gift-card
        extra-line handler (they have no sellable product.product). Everything
        else resolves to a real variant, is priced NET (gross − tax) at its FULL
        (pre-discount) unit price, and any Shopify discount allocated to the line
        is booked as a SEPARATE negative ``sale.order.line`` on the configured
        discount product, so downstream discount manipulation works.

        Shopify allocates BOTH per-line discounts AND order-level discounts
        (allocationMethod ACROSS/EACH) onto the individual line items via
        ``discountAllocations``, so summing them per line captures every kind of
        discount consistently — there is no separate order-level discount line.

        The negative discount line carries the SAME taxes as the discounted
        product line (the previous line's ``tax_ids``) so its tax offsets
        exactly; the discount amount is stripped to net at the line's Shopify tax
        rate so ``net × (1 + rate)`` re-grosses back to the amount the customer
        was actually discounted, keeping the order total reconciled.

        When no discount product is configured we fall back to the previous
        behaviour — a native per-line percentage discount that keeps the order
        total correct (never silently mis-booked) — and log a warning so the
        missing ``shopify_connector_by_luumos.discount_product_id`` config is obvious.
        """
        cmds = []
        discount_product = self._luumos_shopify_config_product('discount_product_id')
        for node in self._luumos_shopify_line_item_nodes(body):
            if node.get('isGiftCard') or node.get('gift_card'):
                # Booked in _luumos_shopify_build_extra_lines against the configured
                # gift-card product, so all config-product-dependent lines live
                # in one place.
                continue
            product = self._luumos_shopify_resolve_variant(instance, node)  # raises if unresolved
            qty = node.get('quantity') or 1
            # Resolve the taxes FIRST: whether the price has to be stripped to
            # net at all depends on what the resolved Odoo tax expects.
            tax_ids = self._luumos_shopify_line_tax_ids(node, product, fiscal_position, body)
            unit_net = self._luumos_shopify_line_unit_net(node, qty, tax_ids)
            line_vals = {
                'product_id': product.id,
                'name': node.get('name') or product.display_name,
                'product_uom_qty': qty,
                'price_unit': unit_net,
                # Shopify LineItem GID — lets the refund handler match refunded
                # quantities back to this exact line.
                'luumos_shopify_line_id': node.get('id') or node.get('admin_graphql_api_id'),
            }
            if tax_ids is not None:
                line_vals['tax_ids'] = [(6, 0, tax_ids)]
            cmds.append((0, 0, line_vals))

            # Discount handling (separate negative line). `line_vals` stays a
            # live reference inside the tuple just appended, so the unconfigured
            # fallback can still fold a native discount % onto the product line.
            allocated = self._luumos_shopify_line_discount_amount(node)
            if not allocated:
                continue
            if discount_product:
                cmds.append(self._luumos_shopify_build_line_discount_cmd(
                    node, product, tax_ids, allocated, discount_product))
            else:
                discount_pct = self._luumos_shopify_line_discount_pct(
                    node, unit_net, qty, tax_ids)
                if discount_pct:
                    line_vals['discount'] = discount_pct
                _logger.warning(
                    'shopify_connector_by_luumos: Shopify discount %.2f on order line "%s" '
                    'booked as a native %.4f%% line discount — no discount '
                    'product configured; set '
                    'shopify_connector_by_luumos.discount_product_id to book a '
                    'separate negative discount line.',
                    allocated, node.get('name'), discount_pct,
                )
        return cmds

    def _luumos_shopify_build_line_discount_cmd(self, node, product, tax_ids, allocated,
                                       discount_product):
        """Build the (0, 0, vals) command for a line's negative discount line.

        A single ``sale.order.line`` on the
        discount product, qty 1, ``price_unit`` = −(discount), named
        ``Discount for <product>``, carrying the SAME taxes as the discounted
        product line so the tax offsets exactly (including the "no tax on the
        product line ⇒ no tax on the discount" case).

        The Shopify ``allocatedAmountSet`` is a GROSS (tax-inclusive) figure. We
        strip it to net at the line's Shopify tax rate ONLY when the discount
        line actually carries tax, so Odoo re-applies that tax and the line total
        re-grosses to exactly the amount discounted. A tax-free line keeps the
        full amount (no stripping), so its total equals the discount as-is.
        """
        # Same resolved taxes as the discounted product line (empty when the
        # product line is tax-free — tax_ids is None only when the product has no
        # default sale taxes).
        disc_tax_ids = tax_ids if tax_ids is not None else []
        # No stripping when the line is tax-free, and none when the resolved tax
        # is price-included — there the discount, like the price, stays gross.
        strip = bool(disc_tax_ids) and not self._luumos_shopify_taxes_price_included(disc_tax_ids)
        rate = self._luumos_shopify_line_tax_rate(node) if strip else 0.0
        disc_net = round(allocated / (1.0 + rate), 2)
        return (0, 0, {
            'product_id': discount_product.id,
            'name': _('Discount for %s') % (node.get('name') or product.display_name),
            'product_uom_qty': 1,
            'price_unit': -disc_net,
            'tax_ids': [(6, 0, disc_tax_ids)],
        })

    def _luumos_shopify_sync_order_line_quantities(self, order, body):
        """Reflect a Shopify order edit's line quantities onto the SO lines,
        reconciling the money asymmetrically so it stays correct even after the
        order is invoiced.

        Each SO line is matched back to its Shopify LineItem by ``luumos_shopify_line_id``
        (stamped on import). Per changed line:

          * **INCREASE** — always applied. The extra quantity is un-invoiced, so
            the payment workflow that runs right after books a SECOND invoice for
            just the delta (see ``sale.order._luumos_shopify_workflow_invoice``), and
            registers its payment when the order is paid.
          * **DECREASE / removal** — applied only while the LINE itself is not yet
            invoiced (``qty_invoiced == 0``); a removed line comes back with
            ``currentQuantity = 0`` and is reduced to 0. Reducing an
            already-invoiced line is deliberately left to the refund / credit-note
            path: Shopify raises a refund for the returned money and the
            refund queue reverses exactly that quantity into a CN AND reduces the
            line — doing it here too would double-count.

        Quantity source: a Shopify order EDIT does not touch a line item's
        ``quantity`` (the original ordered amount, immutable) — it moves
        ``currentQuantity`` (units ordered minus removed/refunded). So we read
        ``currentQuantity`` and only fall back to ``quantity`` when it is absent
        (older payload / un-edited order, where the two are equal). Reading
        ``quantity`` alone was the original bug: an edit from 1 → 2 left it at 1.

        Guards: only lines PRESENT in the current body are touched (a line Shopify
        didn't send is left alone); and once an outgoing delivery is ``done`` the
        goods have shipped, so we never re-quantify.
        """
        if any(
            p.state == 'done'
            for p in order.picking_ids.filtered(
                lambda p: p.picking_type_code == 'outgoing'
            )
        ):
            return
        qty_by_gid = {}
        for node in self._luumos_shopify_line_item_nodes(body):
            gid = node.get('id') or node.get('admin_graphql_api_id')
            if gid:
                # currentQuantity reflects Shopify order edits; quantity does not.
                raw_qty = node.get('currentQuantity')
                if raw_qty is None:
                    raw_qty = node.get('quantity')
                qty_by_gid[gid] = int(raw_qty or 0)
        all_order_lines = list(order.order_line)
        for line in all_order_lines:
            gid = line.luumos_shopify_line_id
            # Only touch lines Shopify actually sent this round; `in` (not a
            # truthiness test) so a removed line — currentQuantity 0 — is still
            # considered for reduction.
            if not gid or gid not in qty_by_gid:
                continue
            new_qty = qty_by_gid[gid]
            if new_qty == line.product_uom_qty:
                continue
            # A line removed in Shopify (an edit, or the whole order cancelled)
            # takes its Odoo discount line with it. The discount line has no
            # LineItem id, so it never gets a quantity of its own from Shopify:
            # left at 1, it would turn a cancelled order negative.
            discounts = order.order_line.browse()
            if new_qty == 0:
                discounts = order.order_line.browse([
                    svc.id for svc in order._luumos_shopify_adjacent_service_lines(
                        all_order_lines, line)
                    if svc.price_unit < 0 and svc.product_uom_qty
                    and svc.qty_invoiced == 0])
            # Increase: always (delta invoices via the workflow). Decrease: only an
            # un-invoiced line; an invoiced-line reduction is the refund/CN path's
            # job (avoids a double credit note).
            if new_qty > line.product_uom_qty or line.qty_invoiced == 0:
                # `price_unit` is re-asserted in the SAME write. It is a stored
                # compute (readonly=False) depending on `product_uom_qty`, and it
                # only leaves the price alone when `technical_price_unit` DIFFERS
                # from it ("the user typed this") — on an imported line the two
                # are equal, so a quantity write re-prices the line off the Odoo
                # pricelist and destroys what the customer was actually charged:
                # a 75.00 Shopify line would come back as the product's 1.00
                # Odoo list price, and a −10.00 discount line as +1.00.
                # An explicit value in the same write wins
                # over the recompute. Shopify is the price master here; Odoo's
                # pricelist has no say in what an order already charged.
                vals = {'product_uom_qty': new_qty, 'price_unit': line.price_unit}
                if new_qty < line.product_uom_qty:
                    # The delivery may already be picked at the warehouse.
                    lowered = order._luumos_shopify_lower_line_qty(line, vals, _('An order edit'))
                    if lowered and discounts:
                        # `price_unit` re-asserted for the same reason as above.
                        for svc in discounts:
                            svc.with_context(luumos_shopify_bypass_lock=True).write({
                                'product_uom_qty': 0, 'price_unit': svc.price_unit})
                else:
                    # The delivery may already be at a warehouse: it is sent again
                    # with the extra units, or CC gets a To-Do (order edits).
                    order._luumos_shopify_change_line_qty(line, vals, _('An order edit'))

    def _luumos_shopify_add_new_order_lines(self, instance, order, body):
        """Append SO lines for products ADDED to a Shopify order via an order
        edit.

        A newly-added line item comes back with a ``luumos_shopify_line_id`` that matches
        no existing SO line. We rebuild the order's product lines exactly like the
        CREATE path (``_luumos_shopify_build_product_lines`` — same variant resolution,
        pricing, taxes and the negative discount line) and append only the
        NEW ones (plus each new line's trailing discount line). The new line is
        un-invoiced, so the payment workflow books its invoice. Skipped
        once an outgoing delivery is ``done`` — the goods already shipped.
        """
        if any(
            p.state == 'done'
            for p in order.picking_ids.filtered(
                lambda p: p.picking_type_code == 'outgoing'
            )
        ):
            return
        existing_gids = set(order.order_line.mapped('luumos_shopify_line_id')) - {False}
        new_gids = set()
        for node in self._luumos_shopify_line_item_nodes(body):
            if node.get('isGiftCard') or node.get('gift_card'):
                continue
            gid = node.get('id') or node.get('admin_graphql_api_id')
            if gid and gid not in existing_gids:
                new_gids.add(gid)
        if not new_gids:
            return
        cmds = self._luumos_shopify_build_product_lines(instance, body, order.fiscal_position_id)
        # Keep each NEW product line and the discount line that immediately
        # follows it (discount lines carry no luumos_shopify_line_id).
        new_cmds = []
        keep = False
        for cmd in cmds:
            vals = cmd[2] if len(cmd) > 2 else {}
            gid = vals.get('luumos_shopify_line_id')
            if gid:
                keep = gid in new_gids
                if keep:
                    new_cmds.append(cmd)
            elif keep:
                new_cmds.append(cmd)
        if new_cmds:
            # The delivery may already be at a warehouse: it is sent again with the
            # new lines, or CC gets a To-Do (order edits).
            products = self.env['product.product'].browse([
                cmd[2]['product_id'] for cmd in new_cmds
                if cmd[2].get('luumos_shopify_line_id') and cmd[2].get('product_id')])
            order._luumos_shopify_add_lines(new_cmds, products, _('An order edit'))

    def _luumos_shopify_resolve_variant(self, instance, node):
        """Resolve a Shopify line item to a product.product.

        Precedence: ``external.id`` ('variant') on the variant GID → SKU
        (default_code) → barcode.

        UNRESOLVED-VARIANT DECISION:
        we RAISE a retryable ValueError rather than silently minting a placeholder
        product. Orders can arrive before the product sync has imported/linked the
        variant; a retryable failure lets the mixin back the line off and re-run
        it, so the line self-heals once the product sync catches up. The alternative —
        creating a stub product — would corrupt the catalog and break SKU/barcode
        dedup permanently.
        """
        Mapper = self.env['luumos.shopify.external.id'].sudo()
        Product = self.env['product.product'].sudo()
        variant = node.get('variant') or {}
        variant_gid = variant.get('id') or variant.get('admin_graphql_api_id')

        product = False
        if variant_gid:
            product = Mapper._luumos_shopify_resolve(instance, 'variant', variant_gid)
        if not product:
            sku = node.get('sku') or variant.get('sku')
            if sku:
                product = Product.search([('default_code', '=', sku)], limit=1)
        if not product:
            barcode = variant.get('barcode')
            if barcode:
                product = Product.search([('barcode', '=', barcode)], limit=1)

        if not product or not product.exists():
            raise ValueError(
                'Unresolved Shopify variant %s (sku=%s) on order line "%s" — '
                'product not yet imported/linked. Retrying so the line self-heals '
                'once product sync catches up.'
                % (variant_gid, node.get('sku'), node.get('name'))
            )
        return product

    def _luumos_shopify_line_unit_net(self, node, qty, tax_ids=None):
        """Unit price at the line's FULL (pre-discount) list level.

        Shopify prices are gross (tax-inclusive at the shop). We strip the tax so
        Odoo stores a NET price_unit and re-applies the exclude tax, keeping
        B2B/B2C invoices internally identical.

        Stripping uses the line's Shopify tax RATE (``gross / (1 + rate)``) so the
        net stays anchored to the FULL list price regardless of any discount.
        This matters for the separate negative-discount-line shape: the
        ``taxLines`` amounts reflect tax on the *discounted* subtotal, so
        subtracting them from the *original* (pre-discount) unit price would
        inflate the net and make the order drift. Dividing the original unit
        price by the rate keeps the product line at true list net, so the
        discount line offsets it exactly.

        When the line carries no tax rate we fall back to subtracting the
        absolute tax total, then to the gross price (already-net / tax-free
        shop), so the value is never under-stated.

        ``tax_ids`` are the taxes actually resolved for the line. When any of
        them is price-INCLUDED, Odoo already reads ``price_unit`` as gross, so
        stripping here would remove the tax a second time and under-state the
        line by the full rate. We hand Shopify's gross price straight through
        and let Odoo's tax-included engine do the split.
        """
        gross_unit = self._luumos_shopify_amount(node.get('originalUnitPriceSet')
                                        or node.get('discountedUnitPriceSet'))
        if self._luumos_shopify_taxes_price_included(tax_ids):
            return gross_unit
        rate = self._luumos_shopify_line_tax_rate(node)
        if rate:
            return round(gross_unit / (1.0 + rate), 2)
        if not qty:
            return gross_unit
        # Rate absent — strip the absolute per-unit tax (whole-line ÷ qty).
        tax_total = sum(self._luumos_shopify_amount(tl.get('priceSet'))
                        for tl in (node.get('taxLines') or []))
        return round(gross_unit - (tax_total / qty), 2)

    def _luumos_shopify_line_discount_amount(self, node):
        """Total Shopify discount allocated to a line (GROSS, shop currency).

        Sums the per-line ``discountAllocations`` — where Shopify places BOTH
        line-level discounts AND order-level discounts distributed across the
        line (allocationMethod ACROSS/EACH) — and falls back to
        ``totalDiscountSet`` when the allocation list is absent. Returns a
        positive float (0.0 when the line carries no discount). This is the
        single source of truth for both the negative-discount-line path and the
        percentage fallback below.
        """
        allocated = sum(self._luumos_shopify_amount(a.get('allocatedAmountSet'))
                        for a in (node.get('discountAllocations') or []))
        if not allocated:
            allocated = self._luumos_shopify_amount(node.get('totalDiscountSet'))
        return allocated

    @staticmethod
    def _luumos_shopify_line_tax_rate(node):
        """Combined Shopify tax rate for a line (sum of its ``taxLines`` rates).

        Shopify ``taxLines[].rate`` is a fraction (0.081 for 8.1%). Summed so a
        multi-tax line strips correctly; 0.0 when the line carries no tax lines.
        """
        return sum(float(tl.get('rate') or 0.0)
                   for tl in LuumosShopifyOrderQueueLine._luumos_shopify_line_tax_lines(node))

    @staticmethod
    def _luumos_shopify_line_tax_lines(node):
        """A line's tax lines across GraphQL (taxLines) + webhook (tax_lines)."""
        node = node or {}
        return node.get('taxLines') or node.get('tax_lines') or []

    def _luumos_shopify_line_discount_pct(self, node, unit_net, qty, tax_ids=None):
        """Convert a Shopify per-line discount allocation to an Odoo percentage.

        FALLBACK path only (used when no discount product is configured — see
        ``_luumos_shopify_build_product_lines``). Odoo's native
        ``sale.order.line.discount`` is a percentage; we express the allocated
        discount amount as a % of the line subtotal so the order total still
        reconciles without inventing a discount product. The preferred path books
        a separate negative discount line instead.

        The allocation is GROSS and ``unit_net`` is NET whenever the price was
        stripped, so dividing one by the other overstated every discount by the
        tax ON the discount — 8.1% of it here. An order with two
        75.00 lines and a 10.00 discount each was booked as 14.41% of 69.38, totalling
        128.38 where Shopify charged 130.00, and the 1.62 was then reported as a
        "rounding drift" it never was. The allocation is now stripped to net at
        the line's rate first, and left gross when the resolved tax is
        price-included (there ``unit_net`` is gross too, so both sides match).

        NOTE this shape can only ever be approximate: ``discount`` is a
        percentage stored at 2 decimals, so an arbitrary money discount is not
        exactly representable. Residual cents are left to the rounding
        reconciliation. Configure ``shopify_connector_by_luumos.discount_product_id`` for
        the exact separate negative line.
        """
        allocated = self._luumos_shopify_line_discount_amount(node)
        base = unit_net * (qty or 1)
        if not (allocated and base):
            return 0.0
        if not self._luumos_shopify_taxes_price_included(tax_ids):
            rate = self._luumos_shopify_line_tax_rate(node)
            if rate:
                allocated = allocated / (1.0 + rate)
        return round((allocated / base) * 100.0, 4)

    # ------------------------------------------------------------------ #
    #  Shipping / delivery lines                                          #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_build_shipping_lines(self, body, fiscal_position):
        """Build a delivery line per Shopify shipping line.

        When ``shopify_connector_by_luumos.shipping_product_id`` is configured (see
        ``models/res_config_settings.py``), each shipping line becomes a REAL
        ``sale.order.line`` on that service product carrying the order's
        fiscal-position taxes — so the imported total matches Shopify. When the
        product is unconfigured we keep the historic note-line fallback so
        nothing crashes.

        Pricing follows the same rule as a product line: the price is
        stripped to NET (gross − tax) only when the resolved tax is
        price-EXCLUDED. On a tax-INCLUDED tax Odoo already reads ``price_unit``
        as gross, so stripping removed the tax a second time — CHF 13.00 of
        Shopify shipping landed as 12.03 and the missing 0.97 came back as a
        bogus "rounding adjustment" line.
        """
        cmds = []
        product = self._luumos_shopify_config_product('shipping_product_id')
        for node in self._luumos_shopify_shipping_line_nodes(body):
            gross = self._luumos_shopify_amount(node.get('discountedPriceSet')
                                       or node.get('originalPriceSet'))
            if not gross:
                continue
            tax_total = sum(self._luumos_shopify_amount(tl.get('priceSet'))
                            for tl in (node.get('taxLines') or []))
            net = round(gross - tax_total, 2)
            title = node.get('title') or 'Shipping'
            if product:
                tax_ids = self._luumos_shopify_line_tax_ids(node, product, fiscal_position, body)
                line_vals = {
                    'product_id': product.id,
                    'name': title,
                    'product_uom_qty': 1,
                    'price_unit': (gross if self._luumos_shopify_taxes_price_included(tax_ids)
                                   else net),
                }
                if tax_ids is not None:
                    line_vals['tax_ids'] = [(6, 0, tax_ids)]
                cmds.append((0, 0, line_vals))
                continue
            _logger.info(
                'shopify_connector_by_luumos: shipping line "%s" net=%.2f on order — '
                'no shipping product configured; recorded as a note line '
                '(set shopify_connector_by_luumos.shipping_product_id).',
                title, net,
            )
            cmds.append((0, 0, {
                'display_type': 'line_note',
                'name': _('Shipping: %s (%.2f) — no shipping product configured')
                % (title, net),
            }))
        return cmds

    def _luumos_shopify_apply_carrier_choice(self, instance, body, order_vals):
        """Pin a customer-chosen shipping variant to its mapped operational carrier.

        Search-only (never creates a delivery.carrier): resolve each Shopify shipping
        line's title to an EXISTING delivery method by name; the first one that has
        ``luumos_shopify_map_to_carrier_id`` set writes that carrier onto the order, plus
        whatever ``_luumos_shopify_carrier_lock_vals`` returns so a carrier-routing module
        leaves the choice alone. The mapping field is empty by default, so every
        unmapped order is untouched. Mutates ``order_vals`` in place; no-op on no
        match.
        """
        Carrier = self.env['delivery.carrier'].sudo()
        company_id = instance.company_id.id if instance.company_id else False
        company_ids = [company_id, False]
        for node in self._luumos_shopify_shipping_line_nodes(body):
            title = node.get('title')
            if not title:
                continue
            carrier = Carrier.search(
                [('name', '=', title), ('company_id', 'in', company_ids)], limit=1)
            target = carrier.luumos_shopify_map_to_carrier_id
            if target:
                order_vals['carrier_id'] = target.id
                order_vals.update(self._luumos_shopify_carrier_lock_vals())
                return

    @api.model
    def _luumos_shopify_carrier_lock_vals(self):
        """Extension point: extra ``sale.order`` values that pin a carrier the
        customer chose at checkout, so automatic carrier routing does not
        replace it.

        Empty by default; a carrier-routing bridge overrides it.
        """
        return {}

    # ------------------------------------------------------------------ #
    #  Extra lines: gift card / discount / tip / duty                     #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_build_extra_lines(self, instance, body, fiscal_position):
        """Gift-card / order-discount / tip / duty lines.

        Each amount becomes a REAL ``sale.order.line`` when its configured
        service product is set (see ``models/res_config_settings.py``), so the
        imported total matches Shopify exactly:

        * gift-card line items → ``giftcard_product_id`` line (gift cards carry
          no sellable variant);
        * duties (per-line, summed) → ``duty_product_id`` line;
        * tip (order ``totalTipReceivedSet`` / webhook ``total_tip_received``) →
          ``tip_product_id`` line;
        * order-level discounts are NOT handled here — Shopify allocates them
          onto the individual line items (``discountAllocations``), so they are
          booked as negative discount lines alongside per-line discounts in
          ``_luumos_shopify_build_product_lines``.

        The note-line fallback is kept ONLY when the relevant product is
        unconfigured, so an unset product never crashes the import — it just
        records the amount as a visible note.
        """
        cmds = []

        # Gift-card line items (no sellable product.product) → config product.
        giftcard_product = self._luumos_shopify_config_product('giftcard_product_id')
        for node in self._luumos_shopify_line_item_nodes(body):
            if not (node.get('isGiftCard') or node.get('gift_card')):
                continue
            amount = self._luumos_shopify_amount(node.get('originalUnitPriceSet')) * (node.get('quantity') or 1)
            name = node.get('name') or 'Gift card'
            # Stamp the LineItem GID and the gift-card marker: without them a
            # gift card is indistinguishable from any other service line, so the
            # refund handler could not match it and a re-import would add it a
            # second time (its GID was never in `existing_gids`).
            gid = node.get('id') or node.get('admin_graphql_api_id')
            if giftcard_product:
                cmds.append((0, 0, {
                    'product_id': giftcard_product.id,
                    'name': name,
                    'product_uom_qty': 1,
                    'price_unit': amount,
                    'tax_ids': [(6, 0, [])],
                    'luumos_shopify_line_id': gid,
                    'luumos_shopify_is_gift_card': True,
                }))
                continue
            _logger.info(
                'shopify_connector_by_luumos: gift-card line "%s" amount=%.2f — no gift-card '
                'product configured; recorded as a note line '
                '(set shopify_connector_by_luumos.giftcard_product_id).',
                name, amount,
            )
            cmds.append((0, 0, {
                'display_type': 'line_note',
                'name': _('Gift card: %s (%.2f) — no gift-card product configured')
                % (name, amount),
                'luumos_shopify_line_id': gid,
                'luumos_shopify_is_gift_card': True,
            }))

        # Duties (per line, summed) → config product.
        duty_total = 0.0
        for node in self._luumos_shopify_line_item_nodes(body):
            for duty in (node.get('duties') or []):
                duty_total += self._luumos_shopify_amount(duty.get('price'))
        if duty_total:
            duty_product = self._luumos_shopify_config_product('duty_product_id')
            if duty_product:
                line_vals = {
                    'product_id': duty_product.id,
                    'name': _('Duties'),
                    'product_uom_qty': 1,
                    'price_unit': duty_total,
                }
                tax_ids = self._luumos_shopify_line_tax_ids({}, duty_product, fiscal_position, body)
                if tax_ids is not None:
                    line_vals['tax_ids'] = [(6, 0, tax_ids)]
                cmds.append((0, 0, line_vals))
            else:
                _logger.info(
                    'shopify_connector_by_luumos: duties total=%.2f — no duty product '
                    'configured; recorded as a note line '
                    '(set shopify_connector_by_luumos.duty_product_id).',
                    duty_total,
                )
                cmds.append((0, 0, {
                    'display_type': 'line_note',
                    'name': _('Duties (%.2f) — no duty product configured') % duty_total,
                }))

        # Tip (order-level total; webhook `total_tip_received` / GraphQL
        # `totalTipReceivedSet`) → config product. Absent on today's ORDER_HYDRATE
        # query, so this only fires for webhook bodies / a future query field.
        tip_total = self._luumos_shopify_amount(body.get('totalTipReceivedSet'))
        if not tip_total and body.get('total_tip_received'):
            try:
                tip_total = float(body.get('total_tip_received') or 0.0)
            except (TypeError, ValueError):
                tip_total = 0.0
        if tip_total:
            tip_product = self._luumos_shopify_config_product('tip_product_id')
            if tip_product:
                line_vals = {
                    'product_id': tip_product.id,
                    'name': _('Tip'),
                    'product_uom_qty': 1,
                    'price_unit': tip_total,
                }
                tax_ids = self._luumos_shopify_line_tax_ids({}, tip_product, fiscal_position)
                if tax_ids is not None:
                    line_vals['tax_ids'] = [(6, 0, tax_ids)]
                cmds.append((0, 0, line_vals))
            else:
                _logger.info(
                    'shopify_connector_by_luumos: tip total=%.2f — no tip product '
                    'configured; recorded as a note line '
                    '(set shopify_connector_by_luumos.tip_product_id).',
                    tip_total,
                )
                cmds.append((0, 0, {
                    'display_type': 'line_note',
                    'name': _('Tip (%.2f) — no tip product configured') % tip_total,
                }))

        return cmds

    # ------------------------------------------------------------------ #
    #  Tax / fiscal position                                              #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _luumos_shopify_order_taxes_included(body):
        """True when Shopify's line prices already CONTAIN the tax.

        ``Order.taxesIncluded`` is the shop-level flag as it stood when the order
        was placed. It is the single most important number on the payload for
        getting totals right.
        """
        body = body or {}
        if 'taxesIncluded' in body:
            return bool(body.get('taxesIncluded'))
        # Webhook bodies arrive in the REST shape (see _luumos_shopify_line_item_nodes),
        # where the same flag is snake_case. Missing it here would silently tax
        # every webhook-imported order as if Shopify prices were net.
        return bool(body.get('taxes_included'))

    def _luumos_shopify_resolve_market(self, instance, country):
        """The Shopify Market whose region contains ``country``.

        The Market column of ``luumos.shopify.tax.mapping`` was dead: ``_luumos_shopify_resolve``
        was called with ``market=None``, so a mapping row carrying a Market could
        never match and the +4 specificity points it is scored on were
        unreachable. Shopify does not put the market on the order payload, but
        it does tell us each market's region countries at import time
        (``luumos.shopify.market.region_country_ids``, filled by Import Markets), so the
        ship-to country resolves it.

        A country that appears in two markets is a configuration error on the
        Shopify side; we take the primary market first and then the lowest
        sequence, so the answer is at least deterministic. Returns an empty
        recordset when the markets were never imported — the resolver then
        behaves exactly as it did before, on country alone.
        """
        if not country:
            return self.env['luumos.shopify.market'].browse()
        return self.env['luumos.shopify.market'].sudo().search([
            ('luumos_shopify_instance_id', '=', instance.id),
            ('active', '=', True),
            ('region_country_ids', 'in', [country.id]),
        ], order='is_primary desc, sequence asc, id asc', limit=1)

    # ------------------------------------------------------------------ #
    #  Tax verification gate                                     #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_tax_line_amount(self, tax_line):
        """Money on one Shopify tax line, across GraphQL and webhook shapes."""
        amount = self._luumos_shopify_amount(tax_line.get('priceSet'))
        if amount:
            return amount
        try:
            return float(tax_line.get('price') or 0.0)
        except (TypeError, ValueError):
            return 0.0

    def _luumos_shopify_order_tax_total(self, body):
        """Total tax Shopify charged on the order, across both payload shapes."""
        total = self._luumos_shopify_amount(body.get('currentTotalTaxSet')
                                   or body.get('totalTaxSet'))
        if total:
            return total
        try:
            return float(body.get('current_total_tax')
                         or body.get('total_tax') or 0.0)
        except (TypeError, ValueError):
            return 0.0

    def _luumos_shopify_order_tax_lines(self, body):
        """Every Shopify tax line on the order, item by item.

        Built from the LINE ITEMS (plus shipping lines) rather than the order's
        own ``taxLines`` block, and only falling back to that block when the
        items carry none. The item-level figures are the current ones: an order
        edit restates them, which is exactly why Shopify offers
        ``currentTotalTaxSet`` alongside ``totalTaxSet``. Reading the order-level
        block first would compare Odoo's rebuilt-from-items total against a
        pre-edit summary and call a correct import a mismatch.
        """
        body = body or {}
        rebuilt = []
        for node in self._luumos_shopify_line_item_nodes(body):
            rebuilt.extend(self._luumos_shopify_line_tax_lines(node))
        for node in self._luumos_shopify_shipping_line_nodes(body):
            rebuilt.extend(self._luumos_shopify_line_tax_lines(node))
        if rebuilt:
            return rebuilt
        return body.get('taxLines') or body.get('tax_lines') or []

    @staticmethod
    def _luumos_shopify_rate_key(rate):
        """Percentage rate rounded to 4 dp — the key both sides are grouped on."""
        return round(float(rate or 0.0), 4)

    def _luumos_shopify_shopify_tax_by_rate(self, body):
        """{rate%: amount} for what Shopify charged."""
        totals = {}
        for tax_line in self._luumos_shopify_order_tax_lines(body):
            rate = self._luumos_shopify_rate_key(float(tax_line.get('rate') or 0.0) * 100.0)
            totals[rate] = round(
                totals.get(rate, 0.0) + self._luumos_shopify_tax_line_amount(tax_line), 2)
        return totals

    def _luumos_shopify_odoo_tax_by_rate(self, order):
        """{rate%: amount} for what Odoo computed on the order.

        Grouped by the line's COMBINED percentage rate, which is the same thing
        ``_luumos_shopify_line_tax_rate`` sums on the Shopify side, so a line carrying two
        taxes lands in one bucket on both sides instead of being split one way
        here and another way there.
        """
        totals = {}
        for line in order.order_line:
            if line.display_type:
                continue
            rate = self._luumos_shopify_rate_key(sum(
                tax.amount for tax in line.tax_ids
                if tax.amount_type == 'percent'))
            totals[rate] = round(totals.get(rate, 0.0) + line.price_tax, 2)
        return totals

    def _luumos_shopify_verify_order_tax(self, order, body):
        """Compare Odoo's tax against Shopify's. Returns a note, or ''.

        Two questions, both answered against the SAME per-order budget the
        rounding reconciliation uses (``_luumos_shopify_rounding_budget``), because the
        artefact being tolerated is identical — per-unit net rounding on a
        tax-inclusive shop, which grows with the quantity:

        1. does the order's total tax agree?
        2. does the tax agree RATE BY RATE? A right total with a wrong split is
           the interesting failure: one line at 0% and another at double is
           exactly what a bad fiscal position produces, and the totals still
           add up.

        Deliberately NOT per sale.order.line. A discounted line is imported as
        the product line at full list net PLUS a separate negative discount line
        carrying the same taxes, while Shopify reports one tax figure
        for the discounted subtotal. Per line the two are supposed to differ;
        summed per rate they must agree. Comparing per line would flag every
        discounted order and teach everyone to ignore the flag.
        """
        shopify_total = round(self._luumos_shopify_order_tax_total(body), 2)
        odoo_total = round(order.amount_tax, 2)
        budget = self._luumos_shopify_rounding_budget(order)
        problems = []

        drift = round(odoo_total - shopify_total, 2)
        if abs(drift) > budget:
            problems.append(
                _('total tax: Odoo %(odoo).2f vs Shopify %(shopify).2f '
                  '(off by %(drift).2f, tolerance %(budget).2f)',
                  odoo=odoo_total, shopify=shopify_total,
                  drift=drift, budget=budget))

        shopify_by_rate = self._luumos_shopify_shopify_tax_by_rate(body)
        odoo_by_rate = self._luumos_shopify_odoo_tax_by_rate(order)
        for rate in sorted(set(shopify_by_rate) | set(odoo_by_rate)):
            shopify_amount = shopify_by_rate.get(rate, 0.0)
            odoo_amount = odoo_by_rate.get(rate, 0.0)
            if not shopify_amount and not odoo_amount:
                continue
            rate_drift = round(odoo_amount - shopify_amount, 2)
            if abs(rate_drift) <= budget:
                continue
            if rate not in shopify_by_rate:
                problems.append(
                    _('%(rate)s%%: Odoo charged %(odoo).2f at a rate Shopify '
                      'never used', rate=rate, odoo=odoo_amount))
            elif rate not in odoo_by_rate:
                problems.append(
                    _('%(rate)s%%: Shopify charged %(shopify).2f and Odoo has no '
                      'line at that rate', rate=rate, shopify=shopify_amount))
            else:
                problems.append(
                    _('%(rate)s%%: Odoo %(odoo).2f vs Shopify %(shopify).2f '
                      '(off by %(drift).2f)',
                      rate=rate, odoo=odoo_amount, shopify=shopify_amount,
                      drift=rate_drift))

        if not problems:
            return ''
        return _('Tax differs from Shopify on %(order)s — %(problems)s.',
                 order=order.name, problems='; '.join(problems))

    def _luumos_shopify_check_order_tax(self, instance, order, body):
        """Run the verification, stamp the order, and say whether to HOLD it.

        Self-guarded on purpose: this gate exists to protect the accounting, and
        a bug inside it must never be able to dead-letter an order that imported
        correctly. A failure here leaves the order at ``not_checked`` and lets
        the normal workflow run, which is the behaviour that existed before.
        """
        try:
            with self.env.cr.savepoint():
                note = self._luumos_shopify_verify_order_tax(order, body)
        except Exception:  # noqa: BLE001 — verification must never break import.
            _logger.exception(
                'shopify_connector_by_luumos: tax verification failed on order %s — '
                'leaving it unchecked.', order.name)
            return False
        if not note:
            order.sudo().write({
                'luumos_shopify_tax_status': 'match',
                'luumos_shopify_tax_mismatch_note': False,
            })
            return False
        order.sudo().write({
            'luumos_shopify_tax_status': 'mismatch',
            'luumos_shopify_tax_mismatch_note': note,
        })
        order._luumos_shopify_workflow_log(note, level='warning')
        return bool(instance.luumos_shopify_hold_on_tax_mismatch)

    def _luumos_shopify_shopify_tax_ids(self, instance, tax_lines, taxes_included):
        """Find (or create) the Odoo sale taxes matching what Shopify charged.

        For each Shopify ``taxLines`` entry, take its rate and the order's inclusion flag and get
        the Odoo tax that means the same thing. Three steps, most specific first:

        1. an explicit ``account.tax.luumos_shopify_tax_code`` — deterministic, and the
           only answer when the company has several taxes at the same rate and
           inclusion;
        2. the accounting facts (sale, percent, rate, inclusion, company) — what
           this did before codes existed, and still right while each
           rate-and-inclusion pair has exactly one tax;
        3. create one, stamped with the code so step 1 answers next time.

        We never match on the tax NAME: name matching creates a second
        8.1%-included tax even when the company already has one, and renaming a
        tax breaks imports. Matching on facts and codes means the taxes can be
        renamed to whatever the accounting wants.

        Returns a list of tax ids, or ``[]`` when nothing could be resolved.
        """
        Tax = self.env['account.tax'].sudo()
        company = instance.company_id or self.env.company
        ids = []
        for tax_line in (tax_lines or []):
            rate = round(float(tax_line.get('rate') or 0.0) * 100.0, 4)
            if not rate:
                continue
            title = tax_line.get('title') or 'Shopify Tax'
            code = Tax._luumos_shopify_build_tax_code(title, rate, taxes_included)
            tax = Tax._luumos_shopify_find_by_tax_code(code, company)
            if not tax:
                tax = self._luumos_shopify_tax_by_accounting_facts(
                    company, rate, taxes_included, code)
            if not tax:
                tax = self._luumos_shopify_create_shopify_tax(
                    company, title, rate, taxes_included, code)
            # Record that a Shopify order landed on this tax. Best
            # effort — a stamp must never be the reason an order fails to
            # import.
            try:
                with self.env.cr.savepoint():
                    tax._luumos_shopify_stamp_sync()
            except Exception:  # noqa: BLE001
                _logger.exception(
                    'shopify_connector_by_luumos: could not stamp sync dates on tax %s.',
                    tax.display_name)
            ids.append(tax.id)
        return ids

    def _luumos_shopify_tax_by_accounting_facts(self, company, rate, taxes_included, code):
        """The company's sale tax at this rate and inclusion, if exactly one.

        More than one match is a genuine ambiguity — two 8.1%-included taxes
        posting to different accounts are not interchangeable — so say so loudly
        and name the code that would settle it. We still return the first rather
        than failing the import: a tax that is probably right beats a queue line
        stuck at 3am, and the log says which order to go and check.
        """
        override = 'tax_included' if taxes_included else 'tax_excluded'
        matches = self.env['account.tax'].sudo().search([
            ('type_tax_use', '=', 'sale'),
            ('amount_type', '=', 'percent'),
            ('amount', '=', rate),
            ('price_include_override', '=', override),
            ('company_id', '=', company.id),
        ], limit=2)
        if len(matches) > 1:
            _logger.warning(
                'shopify_connector_by_luumos: %s has several %s %.4f%% sale taxes (%s) and '
                'none carries the Shopify tax code "%s" — using "%s". Set that '
                'code on the tax Shopify means to stop this being a guess.',
                company.display_name,
                'tax-included' if taxes_included else 'tax-excluded', rate,
                ', '.join(matches.mapped('display_name')), code,
                matches[0].display_name,
            )
        return matches[:1]

    def _luumos_shopify_create_shopify_tax(self, company, title, rate, taxes_included, code):
        """Last resort: the company has nothing that means what Shopify charged.

        Stamped with ``code`` so the next order resolves it explicitly and the
        name is then free to change.
        """
        name = '%s (%s%% %s)' % (
            title, rate, 'incl.' if taxes_included else 'excl.')
        tax = self.env['account.tax'].sudo().create({
            'name': name,
            'amount': rate,
            'amount_type': 'percent',
            'type_tax_use': 'sale',
            'price_include_override': 'tax_included' if taxes_included else 'tax_excluded',
            'company_id': company.id,
            'luumos_shopify_tax_code': code,
        })
        _logger.warning(
            'shopify_connector_by_luumos: no %s %.4f%% sale tax existed on %s — created '
            '"%s" (id %s, code "%s") to match what Shopify charged. Check its '
            'accounts before invoicing.',
            'tax-included' if taxes_included else 'tax-excluded',
            rate, company.display_name, name, tax.id, code,
        )
        return tax

    def _luumos_shopify_line_tax_ids(self, node, product, fiscal_position, body=None):
        """Resolve the Odoo tax_ids for a line.

        Two strategies, chosen by ``instance.luumos_shopify_apply_tax_in_order``:

        * ``create_shopify_tax`` (default):
          the tax Shopify actually charged wins — its rate AND the order's
          ``taxesIncluded`` flag. On a tax-inclusive shop this resolves a
          price-included Odoo tax, which is what lets the gross price import
          verbatim and the order total match Shopify exactly.
        * ``odoo_tax``: the product's default SALE taxes, remapped by the order's
          fiscal position — Odoo is the tax authority and Shopify's own figures
          are ignored.

        On a tax-inclusive shop the second is quietly wrong: Shopify sends 145.00 gross, we
        pick the company's price-EXCLUDED 8.1% tax, strip to 134.14, and 5 units
        re-gross to 725.03 against Shopify's 725.00. That 0.03 is not a rounding
        artefact to absorb — it is the wrong tax on the line.

        A line Shopify charged NO tax on resolves in this order:
        the ship-to country's row in ``luumos_shopify_country_tax_ids``, else the
        instance's ``luumos_shopify_fallback_tax_id``, and only then the product's default
        tax. Both of the first two need the order ``body``; the tip line passes
        none and keeps its product tax.

        Returns a list of tax ids, or ``None`` to leave Odoo's default in place.
        """
        instance = self.luumos_shopify_instance_id
        if (instance.luumos_shopify_apply_tax_in_order or 'create_shopify_tax') == 'create_shopify_tax':
            shopify_tax_ids = self._luumos_shopify_shopify_tax_ids(
                instance, self._luumos_shopify_line_tax_lines(node),
                self._luumos_shopify_order_taxes_included(body))
            if shopify_tax_ids:
                return shopify_tax_ids
            # No taxLines (a tax-free line, or duties/shipping with none):
            # country table, then fallback tax.
            if body is not None:
                configured = self._luumos_shopify_country_tax_ids(body)
                if configured:
                    return configured
            # Nothing configured — fall through to Odoo's own resolution rather
            # than leaving the line untaxed.
        default_taxes = product.taxes_id.filtered(
            lambda t: t.company_id == (self.luumos_shopify_instance_id.company_id or self.env.company)
        ) or product.taxes_id
        if not default_taxes:
            return None
        if fiscal_position:
            mapped = fiscal_position.map_tax(default_taxes)
            return mapped.ids
        return default_taxes.ids

    @staticmethod
    def _luumos_shopify_order_ship_country_code(body):
        """Upper-case ISO code of the order's SHIP-TO country, or False.

        Ship-to only, no billing fallback (``shipping_address.country_code``).
        GraphQL and webhook shapes both.
        """
        body = body or {}
        addr = body.get('shippingAddress') or body.get('shipping_address') or {}
        code = addr.get('countryCodeV2') or addr.get('country_code') or addr.get('countryCode')
        return str(code).strip().upper() if code else False

    def _luumos_shopify_country_tax_ids(self, body):
        """Tax ids for a line Shopify charged no tax on: the ship-to country's
        row, else the instance fallback tax. ``[]`` when neither is set."""
        instance = self.luumos_shopify_instance_id
        code = self._luumos_shopify_order_ship_country_code(body)
        if code:
            row = instance.luumos_shopify_country_tax_ids.filtered(
                lambda r: (r.country_code or '').upper() == code)[:1]
            if row.tax_ids:
                return row.tax_ids.ids
        return instance.luumos_shopify_fallback_tax_id.ids

    def _luumos_shopify_taxes_price_included(self, tax_ids):
        """True when any of ``tax_ids`` treats ``price_unit`` as GROSS.

        ``price_include`` is the resolved boolean: it folds the per-tax
        ``price_include_override`` together with the company's default, which is
        why we read it rather than the override alone. A ``None``/empty
        ``tax_ids`` (Odoo's own default left in place) is treated as excluded —
        the historical behaviour.
        """
        if not tax_ids:
            return False
        taxes = self.env['account.tax'].browse(tax_ids).exists()
        return any(taxes.mapped('price_include'))

    # ------------------------------------------------------------------ #
    #  Payment gateway routing                                            #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_apply_payment_gateway(self, instance, body, order_vals):
        """Map the Shopify gateway → luumos.shopify.payment.gateway and set workflow flags.

        Records the raw gateway code on the order for audit; the journal + auto
        picking/invoice flags on the mapping drive the downstream workflow
        (payment posting consumes them). Returns the matched mapping (or empty).
        """
        gateway_code = self._luumos_shopify_order_gateway_code(body)
        if gateway_code:
            order_vals['luumos_shopify_payment_gateway'] = gateway_code
        if not gateway_code:
            return self.env['luumos.shopify.payment.gateway'].sudo().browse()
        mapping = self.env['luumos.shopify.payment.gateway']._luumos_shopify_match(
            instance, gateway_code, self._luumos_shopify_tags_str(body.get('tags')))
        if not mapping:
            _logger.info(
                'shopify_connector_by_luumos: no payment-gateway mapping for "%s" on %s — '
                'order imported without workflow routing (TODO: add a luumos.shopify.payment.gateway row).',
                gateway_code, instance.display_name,
            )
        return mapping

    @staticmethod
    def _luumos_shopify_order_gateway_code(body):
        """First sale transaction's gateway, else webhook ``gateway`` field."""
        txns = body.get('transactions')
        nodes = txns.get('nodes') if isinstance(txns, dict) else txns
        for txn in (nodes or []):
            if (txn.get('kind') or '').upper() in ('SALE', 'CAPTURE', 'AUTHORIZATION') \
                    and txn.get('gateway'):
                return txn.get('gateway')
        for txn in (nodes or []):
            if txn.get('gateway'):
                return txn.get('gateway')
        # Webhook shapes: a scalar `gateway` or a `payment_gateway_names` list.
        if body.get('gateway'):
            return body.get('gateway')
        names = body.get('payment_gateway_names') or []
        return names[0] if names else False

    # ------------------------------------------------------------------ #
    #  Rounding reconciliation                                            #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_reconcile_rounding(self, order, body):
        """Compare Odoo's total to Shopify's; add a rounding line if drift > €0.05.

        BACKLOG "Rounding tolerance per order": a whole-order mismatch above the
        per-order budget (``_luumos_shopify_rounding_budget``) gets a single order-level
        rounding line so the Odoo total matches what the customer was charged.
        Within budget we absorb the cents into the lines themselves.
        """
        shopify_total = self._luumos_shopify_amount(body.get('currentTotalPriceSet')
                                           or body.get('totalPriceSet'))
        if not shopify_total:
            return
        odoo_total = order.amount_total
        drift = round(shopify_total - odoo_total, 2)
        if not drift:
            return
        budget = self._luumos_shopify_rounding_budget(order)
        within_budget = abs(drift) <= budget
        # A tax-inclusive price or discount imported as a rounded net re-grosses
        # a cent or two off Shopify's authoritative total. Absorbing it
        # into the lines keeps the order free of a cosmetic adjustment line — but
        # it only works when a whole cent of some line's price moves the total by
        # exactly the drift, which a qty > 1 line cannot do (one cent of unit
        # price is qty cents of total). So this is an attempt, not a guarantee.
        if within_budget and self._luumos_shopify_absorb_rounding_drift(order, shopify_total):
            _logger.info(
                'shopify_connector_by_luumos: order %s drift %.2f absorbed into the order '
                'lines — total now matches Shopify (%.2f)',
                order.name, drift, shopify_total,
            )
            return
        # The absorber may have improved the drift without closing it, so re-read
        # the total rather than trusting the figure computed above.
        drift = round(shopify_total - order.amount_total, 2)
        if not drift:
            return
        if within_budget:
            _logger.info(
                'shopify_connector_by_luumos: order %s drift %.2f is within budget %.2f but '
                'lands between cents — booking a rounding line so the total matches '
                'Shopify (%.2f)',
                order.name, drift, budget, shopify_total,
            )
        else:
            _logger.warning(
                'shopify_connector_by_luumos: order %s total drift %.2f > %.2f — adding rounding line '
                '(shopify=%.2f odoo=%.2f)',
                order.name, drift, budget, shopify_total, order.amount_total,
            )
        rounding_product = self._luumos_shopify_rounding_product(order.company_id)
        if not rounding_product:
            # Odoo 18 forbids a product-less amount line, so with no configured
            # rounding product we can't force the total. Record the drift as a
            # note so it's visible + auditable (set
            # shopify_connector_by_luumos.rounding_product_id to absorb it into a real,
            # tax-free amount line instead).
            _logger.warning(
                'shopify_connector_by_luumos: order %s has no rounding product configured — '
                'drift %.2f recorded as a note (set shopify_connector_by_luumos.rounding_product_id).',
                order.name, drift,
            )
            order.with_context(luumos_shopify_bypass_lock=True).write({
                'order_line': [(0, 0, {
                    'display_type': 'line_note',
                    'name': _('Shopify rounding drift %.2f — no rounding product configured') % drift,
                })],
            })
            return
        order.with_context(luumos_shopify_bypass_lock=True).write({
            'order_line': [(0, 0, {
                'product_id': rounding_product.id,
                'name': _('Shopify rounding adjustment'),
                'product_uom_qty': 1,
                'price_unit': drift,
                'tax_ids': [(6, 0, [])],
            })],
        })

    def _luumos_shopify_rounding_budget(self, order):
        """Largest drift still explicable as per-unit net rounding.

        Stripping gross to net rounds to the cent per UNIT, so the worst-case
        error grows with the quantity — roughly half a cent per unit, re-grossed
        by the tax. A FLAT tolerance therefore stops covering the same artefact
        somewhere around ten units, which is how a five-unit order lands three
        cents out and a fifty-unit one gets a visible rounding line for what is
        still only rounding. The budget scales with the taxed quantity, keeps
        ``ROUNDING_TOLERANCE`` as its floor, and is capped at
        ``MAX_ROUNDING_BUDGET`` so a genuinely missing line still surfaces.
        """
        qty = sum(abs(line.product_uom_qty) for line in order.order_line
                  if not line.display_type and line.tax_ids)
        return min(max(ROUNDING_TOLERANCE, round(0.01 * qty, 2)),
                   MAX_ROUNDING_BUDGET)

    def _luumos_shopify_absorb_rounding_drift(self, order, shopify_total):
        """Nudge line net(s) by whole cents so the order total lands on
        Shopify's authoritative total exactly.

        Two things make an imported order miss Shopify's total. Tax-inclusive
        discounts are imported as a rounded *net*
        (``round(gross / (1 + rate), 2)`` in ``_luumos_shopify_build_line_discount_cmd``);
        Odoo re-adds tax per line and the re-grossed discount can miss Shopify's
        total by a cent or two. Under ``round_per_line`` tax rounding — the
        company setting here — the order total is the plain sum of the lines'
        ``price_total``, so we can hill-climb: each pass commit the single
        whole-cent net change that *strictly* reduces the remaining drift, using
        the live ``order.amount_total`` as ground truth. Discount lines are the
        natural sink; a non-discount taxed line is used only as a fallback when a
        discount line alone can't reach the exact cent (e.g. two equal discount
        lines that both jump two cents). Only strictly-improving steps are kept,
        so it never oscillates, and a bounded guard caps the work.

        The same artefact hits UNDISCOUNTED orders through the product line:
        ``round(gross / (1 + rate), 2)`` is up to half a cent off per unit, and
        that error is multiplied by the quantity — five units at 145.00 gross
        and 8.1% land on 725.03 against Shopify's 725.00. So the
        climb runs on any order with taxed lines, not only discounted ones.

        Returns True when the total ends exactly on ``shopify_total``, False
        when there is nothing to move or the climb cannot close it — the caller
        then keeps the prior log-and-accept behaviour. The caller has already
        gated on ``ROUNDING_TOLERANCE``, so only sub-tolerance cents are ever
        moved, and the money follows Shopify, which is what the customer paid.
        """
        real = order.order_line.filtered(lambda l: not l.display_type and l.tax_ids)
        if not real:
            return False
        discounts = real.filtered(lambda l: l.price_unit < 0)
        # Discount lines first — a gross discount rounded to net is the single
        # largest source of drift, and moving it leaves list prices untouched.
        # Product lines are the fallback, and the ONLY sink on an undiscounted
        # order, where the drift is per-unit rounding times the quantity.
        candidates = discounts + (real - discounts)
        step = 0.01

        def drift():
            return round(shopify_total - order.amount_total, 2)

        guard, max_steps = 0, 4 * len(candidates) + 20
        while guard < max_steps:
            guard += 1
            d = drift()
            if not d:
                return True
            direction = step if d > 0 else -step
            best_line, best_price, best_abs = None, None, abs(d)
            for line in candidates:
                original = line.price_unit
                trial = round(original + direction, 2)
                line.price_unit = trial
                new_abs = abs(drift())
                line.price_unit = original          # revert the probe
                if new_abs < best_abs:
                    best_abs, best_line, best_price = new_abs, line, trial
            if best_line is None:
                break                                # no cent step improves
            best_line.price_unit = best_price        # commit the best step
        return not drift()

    # Default service product (by internal reference) per config key, used when
    # the key is unset. Rounding has no default.
    _LUUMOS_SHOPIFY_FALLBACK_CONFIG_PRODUCT_CODES = {
        'shipping_product_id': 'shopifyshippingproduct',
        'discount_product_id': 'shopifydiscountproduct',
        'giftcard_product_id': 'shopifygifcardproduct',
        'tip_product_id': 'shopifytip',
        'duty_product_id': 'shopifydutiesproduct',
    }

    def _luumos_shopify_config_product(self, key):
        """Resolve an order-import service product from ir.config_parameter.

        ``key`` is the bare config suffix — ``shipping_product_id``,
        ``giftcard_product_id``, ``duty_product_id``, ``tip_product_id`` or
        ``rounding_product_id`` — set from Settings → Shopify Connector → Order
        Import Products (see ``models/res_config_settings.py``). The Many2one
        config field stores the product id as a string; we browse it back.
        Returns an empty recordset when unset or stale, so every caller can keep
        a note-line fallback and never crash on an unconfigured product.

        An unset key falls back to the default service product for the same
        money (``_LUUMOS_SHOPIFY_FALLBACK_CONFIG_PRODUCT_CODES``). Without it, an unconfigured
        instance would book the discount as a line % and shipping as a note
        line, leaving the order short by the shipping.
        """
        Param = self.env['ir.config_parameter'].sudo()
        Product = self.env['product.product'].sudo()
        raw = Param.get_str('shopify_connector_by_luumos.%s' % key)
        product = Product.browse()
        if raw:
            try:
                product = Product.browse(int(raw)).exists()
            except (TypeError, ValueError):
                product = Product.browse()
        if not product and self._LUUMOS_SHOPIFY_FALLBACK_CONFIG_PRODUCT_CODES.get(key):
            product = Product.search([
                ('default_code', '=ilike', self._LUUMOS_SHOPIFY_FALLBACK_CONFIG_PRODUCT_CODES[key]),
            ], limit=1)
        return product

    def _luumos_shopify_rounding_product(self, company):
        """Resolve the configured rounding product, if any.

        Thin wrapper over ``_luumos_shopify_config_product('rounding_product_id')``
        (``shopify_connector_by_luumos.rounding_product_id``, set from Settings). Returns
        empty when unset so the caller falls back to a note line. ``company`` is
        accepted for signature stability with the caller.
        """
        return self._luumos_shopify_config_product('rounding_product_id')

    # ------------------------------------------------------------------ #
    #  Currency + address helpers                                          #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_resolve_currency(self, instance, body):
        """The currency this order is booked in, read off the booked amounts.

        Deliberately asks ``_luumos_shopify_currency_code`` — i.e. the very same side of
        the price set the line amounts come from — so a figure and its label can
        never drift apart: either 165.90 EUR or 154.28 CHF, never 165.90 CHF
       . Falls back to the shop currency only when the payload carries
        no money at all, where every amount is 0 anyway.
        """
        Currency = self.env['res.currency'].sudo().with_context(active_test=False)
        code = self._luumos_shopify_currency_code(body.get('currentTotalPriceSet')
                                         or body.get('totalPriceSet'))
        if code:
            currency = Currency.search([('name', '=', code)], limit=1)
            if not currency:
                # Booking these amounts under some other currency would restate
                # the order by the exchange rate without saying so, so refuse.
                raise ValueError(
                    'Shopify quoted this order in %s, a currency this database '
                    'does not have. Add it under Accounting > Configuration > '
                    'Currencies and retry the line.' % code)
            if not currency.active:
                _logger.warning(
                    'Shopify order %s is in %s, which is archived in Odoo — the '
                    'order is booked in it, but without an active rate the '
                    'company-currency figures on the invoice will be wrong.',
                    body.get('name') or self.external_id, code)
            return currency
        code = instance.luumos_shopify_currency_code
        if code:
            currency = Currency.search([('name', '=', code)], limit=1)
            if currency:
                return currency
        return (instance.company_id or self.env.company).currency_id

    def _luumos_shopify_resolve_pricelist(self, instance, partner, currency, market=False):
        """A pricelist that prices in ``currency``, so the order agrees with itself.

        ``sale.order.currency_id`` is a STORED COMPUTE off the pricelist
        (``_compute_currency_id`` = ``pricelist_id.currency_id or
        company_id.currency_id``). Writing the currency alone holds only until
        something touches the pricelist or the company, and in the meantime the
        order shows "EUR 165.90" next to a pricelist named "Default (CHF)".
        So an EUR order is given an EUR pricelist outright.

        This never re-prices a line: ``sale.order.line._compute_price_unit``
        depends on the product, the UoM and the quantity — not on the pricelist
        — and every imported line is created with an explicit ``price_unit``
        from Shopify. (A later QUANTITY write does re-price off the pricelist;
        that hazard is older than this method and documented at the line builder.)

        Precedence, deterministic because several pricelists may share a
        currency: the pricelist mapped on the order's Shopify market (which is
        what that mapping is for — the prices in it are the ones pushed to that
        market), else the partner's own, else one named after the currency code,
        else the first of the company's own, else one created on the spot. Each
        candidate counts only when it actually prices in ``currency``.
        """
        Pricelist = self.env['product.pricelist'].sudo()
        if not currency:
            return Pricelist.browse()
        company = instance.company_id or self.env.company
        mapped = market.pricelist_id if market else Pricelist.browse()
        if mapped and mapped.currency_id == currency:
            return mapped
        own = partner.property_product_pricelist if partner else Pricelist.browse()
        if own and own.currency_id == currency:
            return own
        candidates = Pricelist.search([
            ('currency_id', '=', currency.id),
            ('company_id', 'in', [company.id, False]),
        ])
        if candidates:
            mine = candidates.filtered(lambda pl: pl.company_id == company) or candidates
            named = mine.filtered(
                lambda pl: (pl.name or '').strip().upper() == currency.name.upper())
            return (named or mine)[:1]
        _logger.info(
            'Shopify: no %s pricelist on company %s — creating one so %s orders '
            'can be booked in the currency the customer paid.',
            currency.name, company.display_name, currency.name)
        return Pricelist.create({
            'name': currency.name,
            'currency_id': currency.id,
            'company_id': company.id,
        })

    def _luumos_shopify_address_vals(self, addr):
        """Map a Shopify address dict → res.partner field vals (camel/snake)."""
        if not addr:
            return {}
        country = self._luumos_shopify_resolve_country(
            addr.get('countryCodeV2') or addr.get('country_code') or addr.get('country'))
        state = self._luumos_shopify_resolve_state(
            country, addr.get('provinceCode') or addr.get('province_code'), addr.get('province'))
        return {
            'street': addr.get('address1') or False,
            'street2': addr.get('address2') or False,
            'city': addr.get('city') or False,
            'zip': addr.get('zip') or False,
            'state_id': state.id if state else False,
            'country_id': country.id if country else False,
        }

    def _luumos_shopify_upsert_child_address(self, parent, addr, address_type):
        """Contact for one order address under ``parent``.

        Resolves through res.partner._luumos_shopify_find_or_create_address: ``parent``
        itself when the address is its own, an existing invoice / delivery /
        other child with the same address, else a new child. An existing
        contact's address is never rewritten — earlier orders and invoices
        point at it. An address without a street resolves to ``parent``.
        """
        if not addr:
            return parent
        vals = self._luumos_shopify_address_vals(addr)
        first = addr.get('firstName') or addr.get('first_name') or ''
        last = addr.get('lastName') or addr.get('last_name') or ''
        vals.update({
            'name': ('%s %s' % (first, last)).strip() or parent.name,
            'phone': addr.get('phone') or False,
        })
        if addr.get('company'):
            vals['luumos_shopify_company_name'] = addr.get('company')
        if parent.email:
            vals['email'] = parent.email
        return parent._luumos_shopify_find_or_create_address(vals, address_type) or parent

    def _luumos_shopify_resolve_country(self, country_name_or_code):
        if not country_name_or_code:
            return self.env['res.country'].browse()
        return self.env['res.country'].sudo().search([
            '|', ('code', '=ilike', country_name_or_code),
            ('name', '=ilike', country_name_or_code),
        ], limit=1)

    def _luumos_shopify_resolve_state(self, country, state_code, state_name):
        if not country or not (state_code or state_name):
            return self.env['res.country.state'].browse()
        State = self.env['res.country.state'].sudo()
        domain = [('country_id', '=', country.id)]
        if state_code:
            state = State.search(domain + [('code', '=ilike', state_code)], limit=1)
            if state:
                return state
        if state_name:
            return State.search(domain + [('name', '=ilike', state_name)], limit=1)
        return State.browse()

    # ------------------------------------------------------------------ #
    #  Small helpers                                                      #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_line_item_nodes(self, body):
        """Normalise line items across GraphQL (lineItems.nodes) + webhook."""
        items = body.get('lineItems')
        if isinstance(items, dict):
            return items.get('nodes') or []
        if isinstance(items, list):
            return items
        return body.get('line_items') or []

    def _luumos_shopify_shipping_line_nodes(self, body):
        """Normalise shipping lines across GraphQL (shippingLines.nodes) + webhook."""
        lines = body.get('shippingLines')
        if isinstance(lines, dict):
            return lines.get('nodes') or []
        if isinstance(lines, list):
            return lines
        return body.get('shipping_lines') or []

    def _luumos_shopify_books_presentment(self):
        """Whether this instance books orders in the currency the customer paid.

        Shopify hands every amount twice: ``shopMoney`` is the figure it has
        already converted into the shop's own currency, ``presentmentMoney`` is
        what the customer was actually charged. A German customer paying
        EUR 165.90 produces both an EUR 165.90 presentment amount and a
        CHF ~154.28 shop amount, and reading the wrong one turns a EUR order
        into a CHF one. The instance says which one it wants; the
        default is the customer's own currency.
        """
        instance = self[:1].luumos_shopify_instance_id[:1]
        return (instance.luumos_shopify_order_currency or 'presentment') == 'presentment'

    def _luumos_shopify_money_block(self, money_set):
        """The one MoneyV2 dict inside a Shopify price set we book amounts from.

        Returns ``{}`` for anything unusable, the dict itself when it is already
        a bare MoneyV2 (``{'amount': ..., 'currencyCode': ...}``), and otherwise
        the side ``_luumos_shopify_books_presentment`` asks for. Falls back to
        ``shopMoney`` when a payload carries no presentment side at all — a
        single-currency shop sends both and they are equal, but an older
        payload (or a hand-written fixture) may not.
        """
        if not isinstance(money_set, dict) or not money_set:
            return {}
        if 'shopMoney' not in money_set and 'presentmentMoney' not in money_set:
            return money_set
        if self._luumos_shopify_books_presentment():
            block = money_set.get('presentmentMoney') or money_set.get('shopMoney')
        else:
            block = money_set.get('shopMoney') or {}
        return block if isinstance(block, dict) else {}

    def _luumos_shopify_amount(self, money_set):
        """Pull a float amount out of a Shopify price set, in the booked currency."""
        money = self._luumos_shopify_money_block(money_set)
        if not money:
            return 0.0
        try:
            return float(money.get('amount') or 0.0)
        except (TypeError, ValueError):
            return 0.0

    def _luumos_shopify_currency_code(self, money_set):
        """The ISO code of the booked side of a Shopify price set, or False."""
        return self._luumos_shopify_money_block(money_set).get('currencyCode') or False

    def _luumos_shopify_parse_dt(self, value):
        """Parse a Shopify ISO-8601 datetime → naive UTC for Odoo, or False.

        Delegates to the shared parser — see the note there; the
        inline version never parsed a `T` separator and always answered False.
        """
        return luumos_shopify_parse_datetime(value)

    @staticmethod
    def _luumos_shopify_hydrate_cost(data):
        """Best-effort GraphQL cost from a hydrate response; 0 for webhooks."""
        cost = ((data.get('extensions') or {}).get('cost') or {}) if isinstance(data, dict) else {}
        return int(cost.get('actualQueryCost') or 0)
