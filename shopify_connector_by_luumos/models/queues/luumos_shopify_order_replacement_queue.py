# -*- coding: utf-8 -*-
"""Shopify order-replacement queue — OUTBOUND Odoo → Shopify order edit.

The PERMANENT home for the Shopify side of a free replacement: the
order-replacement wizard adds zero-price replacement line(s) to the Odoo
order and enqueues one line here to mirror them onto the Shopify order via an
*order edit*.

Sequence (``_process_outbound``): orderEditBegin → per line orderEditAddVariant
(``allowDuplicates``) + orderEditAddLineItemDiscount (100%, customer pays 0) →
orderEditCommit (``notifyCustomer: false``). After the commit we re-read the order's
line items and write each new ``LineItem`` GID back onto the matching
``sale.order.line.luumos_shopify_line_id`` so downstream fulfilment can track the delivery.

RE-ENTRANCY: ``luumos_shopify_order_edit_committed`` is stamped —
and durably committed — right after ``orderEditCommit`` succeeds. A retry of a line
that failed AFTER the commit (e.g. during the write-back) then SKIPS the edit
mutations and only redoes the idempotent write-back, so the Shopify order is never
edited twice. The write-back itself is idempotent: an already-mapped sale line
(``luumos_shopify_line_id`` set) is skipped.
"""
import json
import logging

from odoo import fields, models

from ...services.graphql_client import ShopifyAPIError
from ...services.graphql_ops.order_replacement import (
    ORDER_EDIT_ADD_DISCOUNT,
    ORDER_EDIT_ADD_VARIANT,
    ORDER_EDIT_BEGIN,
    ORDER_EDIT_COMMIT,
    ORDER_LINE_ITEMS,
)

_logger = logging.getLogger(__name__)


class LuumosShopifyOrderReplacementQueue(models.Model):
    _name = 'luumos.shopify.order.replacement.queue'
    _inherit = 'luumos.shopify.queue.header.mixin'
    _description = 'Shopify Order Replacement Queue'

    line_ids = fields.One2many(
        'luumos.shopify.order.replacement.queue.line', 'luumos_shopify_queue_id', string='Lines')


class LuumosShopifyOrderReplacementQueueLine(models.Model):
    _name = 'luumos.shopify.order.replacement.queue.line'
    _inherit = 'luumos.shopify.queue.line.mixin'
    _description = 'Shopify Order Replacement Queue Line'

    _luumos_shopify_entity_type = 'order_replacement'
    # A manual request goes out within seconds, not at the next tick.
    _luumos_shopify_drain_cron = 'shopify_connector_by_luumos.ir_cron_luumos_shopify_drain_order_replacement'
    _luumos_shopify_header_model = 'luumos.shopify.order.replacement.queue'
    _luumos_shopify_sync_param = 'shopify_connector_by_luumos.sync_order_replacement'
    _luumos_shopify_purge_param = 'shopify_connector_by_luumos.shopify_order_replacement_queue_dlt'

    luumos_shopify_queue_id = fields.Many2one(
        'luumos.shopify.order.replacement.queue', required=True, ondelete='cascade', index=True,
    )
    # Every outcome (done / retry / dead-letter) lands on the sale order chatter.
    _luumos_shopify_chatter_linked_record = True
    luumos_shopify_order_edit_committed = fields.Boolean(
        string='Order Edit Committed', copy=False,
        help='Set (and durably committed) right after orderEditCommit succeeds. A '
             'retry of this line then skips the edit mutations and only redoes the '
             'line-item write-back, so the Shopify order is never edited twice.',
    )

    # ------------------------------------------------------------------ #
    #  Outbound handler                                                  #
    # ------------------------------------------------------------------ #

    def _process_outbound(self):
        """Run (or resume) the Shopify order-edit for this replacement.

        PAYLOAD CONTRACT (JSON in ``payload``)::

            {
              "note": <str>,
              "lines": [
                {"sale_line_id": <int>,
                 "variant_gid": "<ProductVariant GID>",
                 "quantity": <int>}
              ]
            }

        The line carries ``res_model='sale.order'``, ``res_id=<order id>`` and
        ``external_id=<order GID>``.
        """
        self.ensure_one()
        instance = self.luumos_shopify_instance_id
        if not self.external_id:
            raise ValueError('Order-replacement line missing order external_id (Order GID).')
        try:
            payload = json.loads(self.payload or '{}')
        except ValueError as exc:
            raise ValueError('Order-replacement payload not parseable: %s' % exc)

        lines = payload.get('lines') or []
        if not lines:
            raise ValueError('Order-replacement payload carries no lines.')

        order = self.env['sale.order'].sudo().browse(self.res_id)
        if not order.exists():
            raise ValueError('Order-replacement order %s no longer exists.' % self.res_id)

        order_gid = self._luumos_shopify_as_gid(self.external_id, 'Order')
        note = payload.get('note') or 'Replacement'
        client = instance._luumos_shopify_get_client()

        # Edit the Shopify order once — a retry after the commit skips this and
        # only redoes the (idempotent) write-back below.
        if not self.luumos_shopify_order_edit_committed:
            self._luumos_shopify_run_edit_mutations(client, order_gid, lines, note)

        # Write-back is BEST-EFFORT and must never raise: once the order edit is
        # committed on Shopify, a local write-back failure must not roll back the
        # per-line savepoint (that would clear luumos_shopify_order_edit_committed and
        # re-edit the order on retry). A failure here is logged; a later manual
        # re-process re-reads and completes the mapping (write-back is idempotent).
        written = 0
        try:
            with self.env.cr.savepoint():
                written = self._luumos_shopify_write_back_line_items(client, order, order_gid, lines)
        except Exception:  # noqa: BLE001 — best-effort; never re-edit on a write-back error.
            _logger.exception(
                'shopify_connector_by_luumos: order-edit write-back failed for order %s '
                '(edit already committed on Shopify) — leaving luumos_shopify_line_id unmapped.',
                order.name,
            )

        _logger.info(
            'shopify_connector_by_luumos: committed Shopify order edit for order %s (%d line(s), '
            '%d written back)', order.name, len(lines), written,
        )
        summary = self._luumos_shopify_safe_summary(
            lambda: 'Shopify order edit committed for order %s: %d replacement line(s) '
            'added at 0.00, %d line item id(s) written back' % (order.name, len(lines), written))
        return {'actual_cost': 10, 'summary': summary}

    # ------------------------------------------------------------------ #
    #  Edit-session mutations                                            #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_run_edit_mutations(self, client, order_gid, lines, note):
        """orderEditBegin → per line addVariant + 100% discount → commit.

        Order edits are NON-idempotent (a re-run adds the variant again), so the
        commit must never be repeated. Two guards make that safe on the queue
        spine WITHOUT a mid-savepoint ``cr.commit()`` (which would break the
        drain's per-line savepoint): (1) ``luumos_shopify_order_edit_committed`` is set the
        instant ``orderEditCommit`` succeeds, and (2) NOTHING that can raise runs
        after it — the caller's write-back is best-effort — so the per-line
        savepoint is never rolled back once the edit is committed, and the marker
        persists with the normal mark-done. (A hard process crash in the narrow
        window between Shopify's commit and Odoo's mark-done is the only residual
        re-edit risk — the same class every outbound handler carries.)
        """
        # Resolve every variant BEFORE opening the edit session, so an
        # unresolvable one fails without leaving an abandoned calculated order
        # behind on Shopify.
        resolved = [(line, self._luumos_shopify_line_variant_gid(line)) for line in lines]

        begin = self._luumos_shopify_edit_execute(client, ORDER_EDIT_BEGIN, {'id': order_gid},
                                         'orderEditBegin')
        calc_order_gid = (begin.get('calculatedOrder') or {}).get('id')
        if not calc_order_gid:
            raise ShopifyAPIError('orderEditBegin returned no calculatedOrder id.')

        for line, variant_gid in resolved:
            add = self._luumos_shopify_edit_execute(client, ORDER_EDIT_ADD_VARIANT, {
                'id': calc_order_gid,
                'variantId': variant_gid,
                'quantity': int(line.get('quantity') or 1),
            }, 'orderEditAddVariant')
            calc_line_gid = (add.get('calculatedLineItem') or {}).get('id')
            if not calc_line_gid:
                raise ShopifyAPIError('orderEditAddVariant returned no calculatedLineItem id.')
            self._luumos_shopify_edit_execute(client, ORDER_EDIT_ADD_DISCOUNT, {
                'id': calc_order_gid,
                'lineItemId': calc_line_gid,
                'discount': {'percentValue': 100.0, 'description': note},
            }, 'orderEditAddLineItemDiscount')

        self._luumos_shopify_edit_execute(client, ORDER_EDIT_COMMIT, {
            'id': calc_order_gid,
            'notifyCustomer': False,
            'staffNote': note,
        }, 'orderEditCommit')

        # Stamp the commit marker immediately. Nothing that can raise runs after
        # this point (the write-back is best-effort), so the per-line savepoint is
        # never rolled back once the edit is committed — the marker persists with
        # the normal mark-done, guarding against a double edit on retry. No
        # mid-drain cr.commit() (it would destroy the drain's savepoint).
        self.luumos_shopify_order_edit_committed = True

    def _luumos_shopify_line_variant_gid(self, line):
        """The variant GID for one payload line, re-resolved at RUN time.

        The wizard snapshots the GID when it enqueues. A snapshot taken while
        the product was still unmapped freezes ``False`` into the payload, so
        every retry re-read that same False and the line could never recover —
        it only burned its attempts. Resolving from ``sale_line_id``
        here means a replay after the product is mapped actually succeeds.
        """
        variant_gid = line.get('variant_gid')
        if variant_gid:
            return variant_gid
        sol = self.env['sale.order.line'].sudo().browse(line.get('sale_line_id') or 0)
        if sol.exists():
            variant_gid = self.env['luumos.shopify.external.id'].sudo()._luumos_shopify_variant_gid(
                self.luumos_shopify_instance_id, sol.product_id)
        if not variant_gid:
            raise ValueError(
                'Order-replacement line missing variant_gid: Shopify knows no '
                'product variant for %s. Sync the product to Shopify, then '
                'replay this line.'
                % (sol.product_id.display_name if sol.exists()
                   else 'sale line %s' % line.get('sale_line_id')))
        return variant_gid

    def _luumos_shopify_edit_execute(self, client, query, variables, op_name):
        """Run one order-edit operation; raise on userErrors; return its payload.

        The GraphQL client returns a parsed dict and raises ``ShopifyAPIError`` on
        top-level ``errors``. We unwrap the single root field (the mutation /
        query result), surface any ``userErrors`` as a ``ShopifyAPIError`` (a
        validation failure — non-retryable, dead-letters rather than looping), and
        return the result dict.
        """
        response = client.execute(query, variables)
        data = (response or {}).get('data') or {}
        result = next(iter(data.values()), None) if data else None
        if not isinstance(result, dict):
            raise ShopifyAPIError('%s returned no data.' % op_name)
        user_errors = result.get('userErrors') or []
        if user_errors:
            raise ShopifyAPIError('%s userErrors: %s' % (op_name, user_errors))
        return result

    # ------------------------------------------------------------------ #
    #  Write-back (idempotent)                                           #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_write_back_line_items(self, client, order, order_gid, lines):
        """Map each committed Shopify line item back onto its Odoo sale line.

        Re-reads the order's line items (the ``CalculatedLineItem`` ids never
        survive the commit), then for each payload line whose sale line is not yet
        mapped assigns a new ``LineItem`` GID matched by ProductVariant GID and
        writes it to ``sale.order.line.luumos_shopify_line_id``. Idempotent: an already
        mapped sale line is skipped, so a retry only fills the gaps. Returns the
        number of sale lines written this pass.
        """
        pending = []
        for line in lines:
            sol = self.env['sale.order.line'].sudo().browse(line.get('sale_line_id'))
            if not sol.exists():
                raise ValueError('Sale order line %s no longer exists.' % line.get('sale_line_id'))
            if sol.luumos_shopify_line_id:
                continue  # already mapped — idempotent skip
            pending.append((sol, line))
        if not pending:
            return 0

        res = self._luumos_shopify_edit_execute_query(client, ORDER_LINE_ITEMS, {'id': order_gid})
        nodes = ((res.get('lineItems') or {}).get('nodes')) or []
        known = set(order.order_line.mapped('luumos_shopify_line_id')) - {False}

        # ProductVariant GID → [new LineItem GIDs not yet mapped in Odoo].
        candidates = {}
        for node in nodes:
            gid = node.get('id')
            if not gid or gid in known:
                continue
            variant_gid = (node.get('variant') or {}).get('id')
            if variant_gid:
                candidates.setdefault(variant_gid, []).append(gid)

        written = 0
        missing = []
        for sol, line in pending:
            pool = candidates.get(line.get('variant_gid')) or []
            if pool:
                sol.write({'luumos_shopify_line_id': pool.pop(0)})
                written += 1
            else:
                missing.append(line.get('variant_gid'))
        if missing:
            raise ValueError(
                'Order edit committed, but no new Shopify line item was found for '
                'variant(s): %s — retrying the write-back only.'
                % ', '.join(str(m) for m in missing))
        return written

    def _luumos_shopify_edit_execute_query(self, client, query, variables):
        """Run the post-commit re-read query and return the ``order`` object.

        A read has no ``userErrors``; the GraphQL client still raises
        ``ShopifyAPIError`` on top-level ``errors``. Returns the single root
        (``order``) object, or raises when the order could not be read.
        """
        response = client.execute(query, variables)
        data = (response or {}).get('data') or {}
        order = data.get('order')
        if not isinstance(order, dict):
            raise ShopifyAPIError('order line-items re-read returned no order.')
        return order
