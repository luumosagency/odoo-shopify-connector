# -*- coding: utf-8 -*-
"""stock.picking extensions for the Shopify connector.

Connector fields use the `luumos_shopify_*` prefix on standard Odoo models so they never
clash with fields added by other modules.
"""
import logging
from collections.abc import Iterable
from datetime import timedelta

from odoo import _, api, fields, models
from odoo.exceptions import UserError
from odoo.fields import Domain
from odoo.service.model import PG_CONCURRENCY_EXCEPTIONS_TO_RETRY

from .mixins.luumos_shopify_queue_constants import PRIORITY_CRON
from ..services.graphql_ops.fulfillment import (
    FULFILLMENT_ORDER_MERGE,
    FULFILLMENT_ORDER_SPLIT,
)

_logger = logging.getLogger(__name__)

ORDER_EDIT_HOLD_PARAM = 'shopify_connector_by_luumos.order_edit_hold_minutes'
ORDER_EDIT_HOLD_DEFAULT = 15



class StockPicking(models.Model):
    _inherit = 'stock.picking'

    luumos_shopify_instance_id = fields.Many2one(
        'luumos.shopify.instance', string='Shopify Instance (Connector)', index=True, copy=False,
    )
    luumos_shopify_fulfillment_id = fields.Char(
        string='Shopify Fulfillment GID', index=True, copy=False,
    )
    luumos_shopify_fulfillment_order_id = fields.Char(
        string='Shopify Fulfillment Order GID', copy=False,
    )
    luumos_shopify_return_id = fields.Char(
        string='Shopify Return ID', index=True, copy=False,
        help='Shopify Return GID this incoming transfer was created from '
             '(set on return import). Marks the transfer as a Shopify return.',
    )
    luumos_shopify_last_status = fields.Char(string='Last Status', copy=False)
    luumos_shopify_last_status_at = fields.Datetime(string='Last Status At', copy=False)
    luumos_shopify_last_error = fields.Text(string='Last Error', copy=False)
    luumos_shopify_mirror_attempts = fields.Integer(
        string='Fulfilled-on-Shopify Retries', copy=False, default=0,
        help='How often the hourly retry tried to validate this delivery. Shopify '
             'already shows it as fulfilled (for example a sale in the shop), but '
             'the order import could not validate it. After 3 failed tries CC gets '
             'a To-Do on the order.')
    luumos_shopify_initial_sync_date = fields.Datetime(
        string='Initial Sync', readonly=True, copy=False,
        help='When this transfer was first synced with Shopify: its fulfillment '
             'order landing at import, or its fulfillment (import or export).')
    luumos_shopify_last_sync_date = fields.Datetime(
        string='Last Sync', readonly=True, copy=False,
        help='Most recent successful sync of this transfer with Shopify '
             '(fulfillment order, fulfillment, or tracking refresh).')
    # Replacement: delivery of lines added by the Replace Items wizard
    # (``sale.order.line.luumos_shopify_is_replacement``). Exchange: delivery of the lines an
    # exchange ships out (``sale.order.line.luumos_shopify_exchange_return_picking_id``).
    # A bridge that marks exchanges its own way extends
    # ``_luumos_shopify_delivery_kind_domains``. Non-stored + ``search`` so the Records
    # actions can filter on it.
    luumos_shopify_delivery_kind = fields.Selection([
        ('standard', 'Standard'),
        ('replacement', 'Replacement'),
        ('exchange', 'Exchange'),
    ], string='Delivery Kind', compute='_luumos_shopify_compute_delivery_kind',
        search='_luumos_shopify_search_delivery_kind',
        help='Replacement: delivery of free replacement lines '
             '(Replace Items wizard). Exchange: outgoing delivery of the '
             'items an exchange ships out. Standard: everything else.')

    @api.model
    def _luumos_shopify_delivery_kind_domains(self):
        """Per-kind domains on stock.picking. Extension point: a bridge adds
        its own marker with ``Domain.OR`` on the kind it knows."""
        return {
            'exchange': [('move_ids.sale_line_id.luumos_shopify_exchange_return_picking_id', '!=', False)],
            'replacement': [('move_ids.sale_line_id.luumos_shopify_is_replacement', '=', True)],
        }

    def _luumos_shopify_compute_delivery_kind(self):
        kinds = self._luumos_shopify_delivery_kind_domains()
        exchange = self.filtered_domain(kinds['exchange']) if kinds.get('exchange') else self.browse()
        replacement = (self.filtered_domain(kinds['replacement'])
                       if kinds.get('replacement') else self.browse())
        for picking in self:
            if picking in exchange:
                picking.luumos_shopify_delivery_kind = 'exchange'
            elif picking in replacement:
                picking.luumos_shopify_delivery_kind = 'replacement'
            else:
                picking.luumos_shopify_delivery_kind = 'standard'

    def _luumos_shopify_search_delivery_kind(self, operator, value):
        if operator not in ('=', '!=', 'in', 'not in'):
            raise NotImplementedError(
                'Unsupported operator %r on luumos_shopify_delivery_kind' % operator)
        # Odoo 19 hands '=' over as 'in' with an OrderedSet of values.
        if isinstance(value, str) or not isinstance(value, Iterable):
            value = [value]
        wanted = set(value)
        if operator in ('!=', 'not in'):
            wanted = {'standard', 'replacement', 'exchange'} - wanted
        kinds = self._luumos_shopify_delivery_kind_domains()
        special = [Domain(d) for d in kinds.values() if d is not None]
        parts = []
        for kind in wanted:
            if kind == 'standard':
                # Everything that is neither of the special kinds.
                parts.append(Domain.AND(~d for d in special) if special else Domain.TRUE)
            elif kinds.get(kind) is not None:
                parts.append(Domain(kinds[kind]))
        if not parts:
            return Domain.FALSE
        return Domain.OR(parts)

    # ------------------------------------------------------------------ #
    #  External warehouse (3PL) extension points                         #
    # ------------------------------------------------------------------ #
    #
    # A delivery that has already been sent to an external warehouse must be
    # cancelled THERE before Odoo cancels or changes it, and the warehouse may
    # refuse once it has started picking. The connector drives that through
    # the methods below; by default no delivery is at a warehouse and every
    # method is a no-op. A bridge module (one per warehouse system) overrides
    # them. Results are always one of:
    #
    #   'cancelled'  the warehouse cancelled it, Odoo may cancel/change it
    #   'too_late'   the warehouse is already picking or refused: use a return
    #   'error'      the warehouse could not be reached: try again later
    #   'skipped'    nothing at the warehouse to cancel

    def _luumos_shopify_3pl_applies(self):
        """True when this delivery is at an external warehouse that has to
        cancel it before Odoo may cancel or change it."""
        self.ensure_one()
        return False

    def _luumos_shopify_3pl_cancel_blockers(self):
        """``{picking: 'too_late'|'error'}`` for the deliveries in ``self`` the
        warehouse would NOT cancel right now. Read-only: called before the
        first cancel, so that several deliveries are cancelled all or nothing."""
        return {}

    def _luumos_shopify_3pl_try_cancel(self, reason=None):
        """Cancel this delivery at the warehouse. Never raises; returns one of
        the results listed above."""
        self.ensure_one()
        return 'skipped'

    def _luumos_shopify_3pl_resend(self):
        """The order changed after the warehouse cancelled these deliveries:
        send them again with the lines that are left (a delivery cancelled in
        Odoo is not sent again)."""
        return None

    def _luumos_shopify_3pl_skip_cancel_context(self):
        """Context keys that switch off the bridge's own cancel-first hooks
        (on ``action_cancel``, order line writes) while the connector has
        already released the deliveries itself."""
        return {}

    @api.model
    def _luumos_shopify_3pl_blocked_message(self, blocked):
        """One line per delivery in ``blocked`` (``{picking: result}``)."""
        lines = []
        for picking, result in blocked.items():
            if result == 'too_late':
                lines.append(_('%s: the warehouse is already picking it, '
                               'use the return process.') % picking.name)
            else:
                lines.append(_('%s: the warehouse could not be reached, '
                               'try again later.') % picking.name)
        return '\n'.join(lines)

    def _luumos_shopify_tag_replacement_delivery(self, reason):
        """Called on the delivery of a free replacement (Replace Items wizard)
        with its ``luumos.shopify.order.reason``. No-op by default; a warehouse bridge
        can pass the reason on (a delivery tag, a note for the packer)."""
        return None

    def _luumos_shopify_delivery_address_moved(self):
        """Called after Shopify moved these open deliveries to an address in
        another country or zip. No-op by default; a carrier-allocation bridge
        picks the carrier again here."""
        return None

    # ------------------------------------------------------------------ #
    #  Returns-app extension point                                       #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_exchange_checkout_amounts(self):
        """``(paid, return_fee)`` a returns app collected at its own checkout
        for the exchange this return transfer belongs to, in the order
        currency. ``(0.0, 0.0)`` by default; a returns-app bridge overrides it.
        """
        self.ensure_one()
        return 0.0, 0.0

    @api.model
    def _luumos_shopify_order_edit_hold_minutes(self):
        """Minutes a new Shopify order is held back from the warehouse, so the
        customer can still edit it. 0 switches the hold off."""
        raw = self.env['ir.config_parameter'].sudo().get_param(
            ORDER_EDIT_HOLD_PARAM, ORDER_EDIT_HOLD_DEFAULT)
        try:
            return max(int(raw), 0)
        except (TypeError, ValueError):
            return ORDER_EDIT_HOLD_DEFAULT

    def _luumos_shopify_order_edit_held(self, now=None, minutes=None):
        """True while the Shopify order behind this delivery is younger than
        the edit hold. A warehouse bridge does not send such a delivery yet.
        Deliveries of orders that do not come from Shopify are never held."""
        self.ensure_one()
        if minutes is None:
            minutes = self._luumos_shopify_order_edit_hold_minutes()
        sale = self.sale_id
        if not minutes or not sale or not sale.date_order or not sale.luumos_shopify_instance_id:
            return False
        now = now or fields.Datetime.now()
        return sale.date_order > now - timedelta(minutes=minutes)

    @api.model_create_multi
    def create(self, vals_list):
        pickings = super().create(vals_list)
        pickings._luumos_shopify_link_to_order_instance()
        return pickings

    def _luumos_shopify_link_to_order_instance(self):
        """Stamp the Shopify instance on a transfer of a Shopify order.

        Without it the ONLY thing that puts a Shopify field on a delivery is
        ``_luumos_shopify_stamp_fulfilled_picking``, which needs a Shopify fulfillment
        GID. So for the whole window between "order imported" and "Shopify
        fulfilled" a delivery would carry no Shopify identity at all and the
        Shopify tab would stay hidden — exactly the window in which staff pick,
        pack and look for it.

        A transfer cannot name its order at create: ``sale_id`` is computed
        from ``move_ids.sale_line_id``, and Odoo creates the picking first and
        moves the stock moves onto it a moment later — which is also how a
        backorder is filled. So the real hook is ``stock.move.write`` attaching a
        ``picking_id`` (below); ``create`` covers the rarer picking that is born
        with its moves. Idempotent, and never overwrites an instance another flow
        already resolved.
        """
        todo = self.filtered(
            lambda p: not p.luumos_shopify_instance_id and p.sale_id.luumos_shopify_instance_id)
        for picking in todo:
            picking.luumos_shopify_instance_id = picking.sale_id.luumos_shopify_instance_id

    def _luumos_shopify_stamp_sync(self):
        """Record the initial (first time only) + last sync timestamps."""
        now = fields.Datetime.now()
        for rec in self:
            vals = {'luumos_shopify_last_sync_date': now}
            if not rec.luumos_shopify_initial_sync_date:
                vals['luumos_shopify_initial_sync_date'] = now
            rec.write(vals)

    def _luumos_shopify_resolve_instance(self):
        self.ensure_one()
        if self.luumos_shopify_instance_id and self.luumos_shopify_instance_id.state == 'active':
            return self.luumos_shopify_instance_id
        if self.sale_id:
            inst = self.sale_id._luumos_shopify_resolve_instance()
            if inst:
                return inst
        return self.env['luumos.shopify.instance'].browse()

    def _luumos_shopify_order_gid(self, instance):
        """Shopify Order GID behind this picking, or False."""
        self.ensure_one()
        order = self.sale_id
        if not order:
            return False
        rec = self.env['luumos.shopify.external.id'].sudo().search([
            ('luumos_shopify_instance_id', '=', instance.id),
            ('res_model', '=', 'sale.order'),
            ('res_id', '=', order.id),
            ('external_type', '=', 'order'),
        ], limit=1)
        return rec.external_id if rec else (order.luumos_shopify_external_id or False)

    def _luumos_shopify_ensure_fulfillment_order(self):
        """Return this picking's Shopify fulfillment order GID, fetching it if missing.

        Every fulfillment-order mirror (split, merge, location move) needs the FO
        GID, and the import now stamps it — but deliveries created before that
        landed, or whose order arrived while the stamp failed, carry nothing. This
        resolver fills the gap on demand: one ``fulfillmentOrders`` query on the
        picking's Shopify order, the open FOs matched to this picking, stamped and
        returned. Cheap after the first call — the GID is stored.

        Sibling deliveries of the same order that already hold a GID have theirs
        excluded, so a split order never hands two pickings the same FO.

        Returns the GID or False; never raises — a caller gating on it must
        degrade to "no Shopify mirror", not to a broken warehouse operation.
        """
        self.ensure_one()
        if self.luumos_shopify_fulfillment_order_id:
            return self.luumos_shopify_fulfillment_order_id
        if self.picking_type_code != 'outgoing' or self.state == 'cancel':
            return False
        try:
            with self.env.cr.savepoint():
                from ..services.graphql_ops.fulfillment import FULFILLMENT_ORDERS_QUERY

                instance = self._luumos_shopify_resolve_instance()
                if not instance:
                    return False
                order_gid = self._luumos_shopify_order_gid(instance)
                if not order_gid:
                    return False
                client = instance._luumos_shopify_get_client()
                response = client.execute(FULFILLMENT_ORDERS_QUERY, {'id': order_gid})
                nodes = ((((response.get('data') or {}).get('order') or {})
                          .get('fulfillmentOrders') or {}).get('nodes') or [])
                taken = set(self.sale_id.picking_ids.mapped('luumos_shopify_fulfillment_order_id')) - {False}
                open_nodes = [
                    fo for fo in nodes
                    if fo.get('id') and fo['id'] not in taken
                    and (fo.get('status') or '').upper() not in ('CLOSED', 'CANCELLED', 'INCOMPLETE')
                ]
                if not open_nodes:
                    return False
                gid = self.env['luumos.shopify.location.mapping'].sudo(
                    )._luumos_shopify_match_fulfillment_orders(instance, self, open_nodes)[0][1]
                self.sudo().write({
                    'luumos_shopify_instance_id': instance.id,
                    'luumos_shopify_fulfillment_order_id': gid,
                })
                self.env['luumos.shopify.external.id'].sudo()._luumos_shopify_set(
                    instance, self, 'fulfillment_order', gid)
                # Earliest moment we hold this order's FO line items — stamp the
                # per-move mapping now so the split mirror reads a fact later
                # instead of re-guessing it.
                self._luumos_shopify_stamp_move_fulfillment_lines(
                    instance, [fo for fo in open_nodes if fo.get('id') == gid])
                self.sudo()._luumos_shopify_stamp_sync()
                _logger.info(
                    'shopify_connector_by_luumos: resolved fulfillment order %s for delivery %s.',
                    gid, self.name)
                return gid
        except Exception as exc:  # noqa: BLE001 — a missing GID is not a fatal error
            _logger.warning(
                'shopify_connector_by_luumos: could not resolve the Shopify fulfillment order '
                'for delivery %s: %s', self.name, exc)
            return False

    def _luumos_shopify_enqueue_fulfillment(self):
        if self.env.context.get('luumos_shopify_skip_fulfillment_enqueue'):
            # An INBOUND Shopify fulfillment is driving this picking to done (see
            # luumos.shopify.fulfillment.queue.line._process_inbound). The fulfillment
            # already exists on Shopify — enqueuing an outbound push here would
            # duplicate it. This is the fulfillment-side analogue of the order
            # `luumos_shopify_skip_outbound` guard.
            return
        if not self.env['ir.config_parameter'].sudo().get_param('shopify_connector_by_luumos.sync_fulfillment'):
            return
        Queue = self.env['luumos.shopify.fulfillment.queue']
        Line = self.env['luumos.shopify.fulfillment.queue.line']

        eligible = self.filtered(
            lambda p: p.picking_type_code == 'outgoing'
            and p.state == 'done'
            and not p.luumos_shopify_fulfillment_id
        )
        if not eligible:
            return

        # Group by instance to keep one batch header per instance per call.
        by_instance = {}
        for picking in eligible:
            instance = picking._luumos_shopify_resolve_instance()
            if not instance or not instance.luumos_shopify_auto_sync_fulfillments:
                continue
            by_instance.setdefault(instance.id, []).append(picking)

        for instance_id, pickings in by_instance.items():
            instance = self.env['luumos.shopify.instance'].browse(instance_id)
            ids = [p.id for p in pickings]
            for chunk in [ids[i:i + 50] for i in range(0, len(ids), 50)]:
                queue = Queue.create({
                    'luumos_shopify_instance_id': instance.id,
                    'trigger_source': 'hook',
                })
                for pid in chunk:
                    Line._luumos_shopify_enqueue(
                        instance,
                        direction='outbound',
                        res_model='stock.picking', res_id=pid,
                        priority=PRIORITY_CRON, trigger_source='hook', queue=queue,
                    )

    def button_validate(self):
        result = super().button_validate()
        done_pickings = self.filtered(lambda p: p.state == 'done')
        if done_pickings:
            # Write the validation now, before any savepoint below. A savepoint
            # flushes on entry, OUTSIDE its own protection: when another
            # transaction had just written the same transfer (a returns-app
            # status webhook, for example), the conflict surfaced
            # inside the return hook, was logged as a hook failure, and left a
            # dead transaction that broke the next module's query. Raised here
            # it is a plain concurrent update, which Odoo retries.
            self.env.flush_all()
            done_pickings._luumos_shopify_enqueue_fulfillment()
            done_pickings._luumos_shopify_maybe_enqueue_return()
        return result

    # ------------------------------------------------------------------ #
    #  Outbound returns — the triggers                                   #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_is_return(self):
        """Is this transfer goods coming BACK from a customer?

        Incoming, and sourced from the customer location — the shape both the
        negative-line spawn and the Create Return wizard produce. The
        operation type alone is not enough: an ordinary supplier receipt is
        incoming too, and sending one to Shopify as a return would ask the
        customer to send back goods they never had.
        """
        self.ensure_one()
        if self.picking_type_id.code != 'incoming':
            return False
        customers = self.env.ref('stock.stock_location_customers',
                                 raise_if_not_found=False)
        locations = self.move_ids.mapped('location_id') | self.location_id
        return bool(customers and customers in locations)

    def _luumos_shopify_return_sale_lines(self):
        """The NEGATIVE goods lines this return transfer stands for.

        Returns come in two shapes, and only one of them
        links the way you would expect:

        * **negative-line spawned** — the credit line came first and Odoo's
          stock rule made the transfer, so ``move.sale_line_id`` IS the negative
          line. Read it straight.
        * **Odoo's own Return button / the Create Return wizard** — the moves
          are reversals of the DELIVERY, so ``move.sale_line_id`` is the
          POSITIVE line that was sold. The negative lines are matched by
          product against the ones not yet returned on Shopify.

        Two kinds of line are left out of both shapes:

        * one that already carries a ReturnLineItem GID — it is on Shopify
          already, and returning the same goods twice is what the batch's
          replay guard exists to stop;
        * a SERVICE line. Shopify has no ReturnLineItem for a discount or a fee;
          it prorates them into the refund. Worse than useless here:
          the create payload refuses any line it cannot point at a
          FulfillmentLineItem, so one discount line would fail the whole batch
          instead of riding along with it.
        """
        self.ensure_one()

        def _open(lines):
            return lines.filtered(
                lambda s: s.product_uom_qty < 0
                and not s.luumos_shopify_return_line_id
                and s.product_id.type != 'service')

        direct = _open(self.move_ids.mapped('sale_line_id'))
        if direct:
            return direct
        order = self.sale_id
        if not order:
            return self.env['sale.order.line']
        products = self.move_ids.mapped('product_id')
        return _open(order.order_line).filtered(
            lambda s: s.product_id in products)

    def _luumos_shopify_return_kind(self):
        """``'exchange'`` when replacement lines are tagged against this
        transfer, otherwise ``'create'``.

        The tag is the only link between the goods coming back and the goods
        going out, so it is also the only thing that decides which mutation
        this return is.
        """
        self.ensure_one()
        Queue = self.env['luumos.shopify.return.queue.line'].sudo()
        replacements = Queue._luumos_shopify_exchange_replacement_lines(self.sale_id, self)
        return 'exchange' if replacements else 'create'

    def _luumos_shopify_maybe_enqueue_return(self, trigger_source='hook'):
        """Queue the Shopify return for every transfer whose instance asks for it.

        Automatic, so it is gated per instance and it never raises: validating a
        transfer in Odoo must not fail because Shopify is unreachable or because
        a mapping is missing. Problems are logged and left on the transfer's
        chatter through the queue line; the manual button is the way to retry
        once they are fixed.
        """
        for picking in self:
            try:
                with self.env.cr.savepoint():
                    instance = picking._luumos_shopify_resolve_instance()
                    if (not instance
                            or not instance._luumos_shopify_owns_returns_of(picking.sale_id)
                            or not picking._luumos_shopify_is_return()):
                        continue
                    if picking.luumos_shopify_return_id:
                        # It came FROM Shopify: the return already exists there and
                        # creating another would take the same goods back twice.
                        continue
                    picking._luumos_shopify_queue_return(instance, trigger_source=trigger_source)
            except PG_CONCURRENCY_EXCEPTIONS_TO_RETRY:
                # Not a Shopify problem: the request must be retried whole, and
                # swallowing it would leave the transaction unusable.
                raise
            except Exception as exc:  # noqa: BLE001 — see the docstring.
                _logger.exception(
                    'shopify_connector_by_luumos: queueing the Shopify return for %s '
                    'failed: %s. The transfer is validated; queue it by hand '
                    'with "Create Return in Shopify".', picking.display_name, exc)

    def _luumos_shopify_queue_return(self, instance, trigger_source='manual'):
        """``(line, problems)`` — enqueue this transfer as a create or a swap."""
        self.ensure_one()
        Queue = self.env['luumos.shopify.return.queue.line'].sudo()
        sale_lines = self._luumos_shopify_return_sale_lines()
        if not sale_lines:
            return Queue.browse(), [_(
                'No returned (negative) sale order line was found for %s. A '
                'return transfer on its own does not credit the customer: add '
                'the negative line first, then queue it.'
            ) % self.display_name]
        if self._luumos_shopify_return_kind() == 'exchange':
            return Queue._luumos_shopify_enqueue_exchange(
                instance, sale_lines, picking=self, trigger_source=trigger_source)
        return Queue._luumos_shopify_enqueue_create(
            instance, sale_lines, picking=self, trigger_source=trigger_source)

    def action_luumos_shopify_create_return(self):
        """Button: create this return on Shopify (as a swap where one is tagged).

        Manual and ungated, like the webhook buttons: the per-instance switch
        governs the automatic trigger, not what an operator can ask for.
        """
        self.ensure_one()
        instance = self._luumos_shopify_resolve_instance()
        if not instance:
            raise UserError(_('This transfer is not linked to an active Shopify instance.'))
        if self.state != 'done':
            raise UserError(_(
                'Validate the return transfer first — Shopify is told what came '
                'back, so the goods have to be back.'))
        if self.luumos_shopify_return_id:
            raise UserError(_(
                'This transfer already carries Shopify return %s.'
            ) % self.luumos_shopify_return_id)
        _line, problems = self._luumos_shopify_queue_return(instance, trigger_source='manual')
        return self._luumos_shopify_return_feedback(
            problems, _('Queued for Shopify.'),
            _('The return is on its way to Shopify.'))

    def action_luumos_shopify_cancel_return(self):
        """Button: cancel this transfer's Shopify return."""
        self.ensure_one()
        instance = self._luumos_shopify_resolve_instance()
        if not instance:
            raise UserError(_('This transfer is not linked to an active Shopify instance.'))
        if not self.luumos_shopify_return_id:
            raise UserError(_('This transfer carries no Shopify return to cancel.'))
        self.env['luumos.shopify.return.queue.line'].sudo()._luumos_shopify_enqueue_cancel(
            instance, self.luumos_shopify_return_id, picking=self, trigger_source='manual')
        return self._luumos_shopify_return_feedback(
            [], _('Queued for Shopify.'),
            _('Cancelling Shopify return %s.') % self.luumos_shopify_return_id)

    @api.model
    def _luumos_shopify_return_feedback(self, problems, title, message):
        """A sticky warning when something was skipped, a plain toast when not.

        Problems are not exceptions here on purpose: the queue takes what it
        can and reports the rest, so a half-queueable return still gets its
        queueable half sent rather than nothing.
        """
        if problems:
            title, message = _('Not everything was queued'), '\n'.join(problems)
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': title, 'message': message,
                'type': 'warning' if problems else 'success',
                'sticky': bool(problems),
            },
        }

    # ------------------------------------------------------------------ #
    #  Location move — reassign the Shopify FO when the delivery's source  #
    #  location / operation type changes BEFORE validation        #
    # ------------------------------------------------------------------ #

    def write(self, vals):
        """Mirror a pre-validation source-location change onto Shopify.

        When an operator changes a delivery's OPERATION TYPE (``picking_type_id``)
        or its source LOCATION (``location_id``) before it is validated, the
        fulfilment should move to the Shopify location that maps to the new
        fulfilling location. We enqueue an outbound ``fulfillmentOrderMove`` for
        each eligible picking so Shopify fulfils from the same place Odoo will.

        Loop protection: our own write-backs never touch ``location_id`` /
        ``picking_type_id``, but the ``luumos_shopify_skip_location_move`` context flag is
        honoured so any caller can suppress the mirror explicitly.
        """
        result = super().write(vals)
        if (not self.env.context.get('luumos_shopify_skip_location_move')
                and ('location_id' in vals or 'picking_type_id' in vals)):
            self._luumos_shopify_maybe_enqueue_location_move()
        return result

    def _luumos_shopify_note_location_move_skipped(self, instance, reason):
        """Record on the delivery that the location mirror did NOT run.

        The mirror's skips were invisible: they went to the server log only, so a
        switched operation type that Shopify never heard about looked exactly
        like one it did. Writes under ``luumos_shopify_skip_location_move`` and
        touches neither ``location_id`` nor ``picking_type_id``, so it cannot
        re-enter the hook that called it, and it never raises — a note must not
        break the operator's write.
        """
        self.ensure_one()
        try:
            with self.env.cr.savepoint():
                self.sudo().with_context(luumos_shopify_skip_location_move=True).write({
                    'luumos_shopify_instance_id': self.luumos_shopify_instance_id.id or instance.id,
                    'luumos_shopify_last_status': 'location_move_skipped',
                    'luumos_shopify_last_status_at': fields.Datetime.now(),
                    'luumos_shopify_last_error': reason,
                })
                self.env['luumos.shopify.log'].sudo()._luumos_shopify_log(
                    instance,
                    _('Delivery %s: the Shopify fulfilling location was not updated.')
                    % self.name,
                    level='warning', direction='outbound', message=reason,
                )
        except Exception:  # noqa: BLE001 — a note must never break the write.
            _logger.exception(
                'shopify_connector_by_luumos: could not note the skipped location move on %s.',
                self.name,
            )
        return True

    def _luumos_shopify_maybe_enqueue_location_move(self):
        """Enqueue a ``fulfillmentOrderMove`` for each eligible picking.

        Eligible = an outgoing delivery that is still un-validated
        (state not ``done``/``cancel``), already mapped to a Shopify fulfillment
        order (``luumos_shopify_fulfillment_order_id``) but NOT yet fulfilled on Shopify
        (no ``luumos_shopify_fulfillment_id`` — a created Fulfillment closes its FO, which
        can no longer be moved), whose instance is active with auto-sync on and
        whose new source location resolves to a Shopify Location GID.

        Idempotency + newest-wins: the payload carries only the ``op`` marker; the
        handler re-resolves the picking's CURRENT location at processing time and
        skips when the FO already sits at that location. An unresolved location
        mapping logs + skips here (the picking write is never broken).
        """
        if not self.env['ir.config_parameter'].sudo().get_param(
                'shopify_connector_by_luumos.sync_fulfillment'):
            return
        Queue = self.env['luumos.shopify.fulfillment.queue']
        Line = self.env['luumos.shopify.fulfillment.queue.line']
        Mapping = self.env['luumos.shopify.location.mapping'].sudo()

        eligible = self.filtered(
            lambda p: p.picking_type_code == 'outgoing'
            and p.state not in ('done', 'cancel')
            and p._luumos_shopify_ensure_fulfillment_order()
            and not p.luumos_shopify_fulfillment_id
        )
        if not eligible:
            return

        by_instance = {}
        for picking in eligible:
            instance = picking._luumos_shopify_resolve_instance()
            if not instance:
                continue
            if not instance.luumos_shopify_auto_sync_fulfillments:
                picking._luumos_shopify_note_location_move_skipped(instance, _(
                    'The operation type changed, but fulfillment auto-sync is '
                    'switched off on Shopify instance "%s", so Shopify was not '
                    'told to fulfil from the new location.'
                ) % instance.display_name)
                continue
            gid = Mapping._luumos_shopify_resolve_location_gid(instance, picking.location_id)
            if not gid:
                # Defensive: no mapping for the new source location. The picking
                # write itself is never broken; the operator adds a mapping and
                # re-triggers by touching the location again.
                _logger.info(
                    'shopify_connector_by_luumos: picking %s changed source location to %s '
                    'but no active luumos.shopify.location.mapping resolves it to a Shopify '
                    'location; skipping fulfillment-order move.',
                    picking.name, picking.location_id.display_name,
                )
                # Say so ON THE DELIVERY too. This used to go only to the server
                # log, so an operator who switched the operation type saw nothing
                # at all happen and had no way to tell a successful mirror from a
                # silent skip.
                picking._luumos_shopify_note_location_move_skipped(instance, _(
                    'The source location is now "%s", which no active Shopify '
                    'location mapping covers, so Shopify was not told to fulfil '
                    'from there. Add the mapping under Shopify → Configuration → '
                    'Mappings → Locations, then touch the operation type again.'
                ) % picking.location_id.display_name)
                continue
            by_instance.setdefault(instance.id, []).append(picking)

        for instance_id, pickings in by_instance.items():
            instance = self.env['luumos.shopify.instance'].browse(instance_id)
            queue = Queue.sudo().create({
                'luumos_shopify_instance_id': instance.id,
                'trigger_source': 'hook',
            })
            for picking in pickings:
                Line._luumos_shopify_enqueue(
                    instance,
                    direction='outbound',
                    res_model='stock.picking', res_id=picking.id,
                    external_id=picking.luumos_shopify_fulfillment_order_id,
                    payload={'op': 'location_move'},
                    priority=PRIORITY_CRON, trigger_source='hook', queue=queue,
                )
            if not queue.line_ids:
                queue.sudo().unlink()

    def action_luumos_shopify_sync_tracking(self):
        """Gear-menu — manually push this delivery's fulfillment to Shopify.

        Unlike the automatic ``button_validate`` hook (gated by the Sync
        Fulfillments toggle + the per-instance flag), this is an explicit operator
        action, so it enqueues regardless of the toggle. Only validated (done)
        outgoing deliveries linked to a Shopify order and not already fulfilled on
        Shopify are eligible; opens the created fulfillment queue line(s).
        """
        Queue = self.env['luumos.shopify.fulfillment.queue'].sudo()
        Line = self.env['luumos.shopify.fulfillment.queue.line'].sudo()
        lines = Line.browse()
        for picking in self:
            instance = picking._luumos_shopify_resolve_instance()
            if (not instance or picking.picking_type_code != 'outgoing'
                    or picking.state != 'done' or picking.luumos_shopify_fulfillment_id):
                continue
            header = Queue.create({
                'luumos_shopify_instance_id': instance.id, 'trigger_source': 'manual',
            })
            line = Line._luumos_shopify_enqueue(
                instance, direction='outbound', res_model='stock.picking',
                res_id=picking.id, priority=PRIORITY_CRON,
                trigger_source='manual', queue=header,
            )
            if not header.line_ids:
                header.unlink()
            if line:
                lines |= line
        if not lines:
            raise UserError(_(
                'No validated, unfulfilled Shopify delivery to sync. Only a done '
                'outgoing delivery linked to a Shopify order that is not already '
                'fulfilled on Shopify can be synced.'))
        action = {
            'type': 'ir.actions.act_window',
            'name': _('Shopify Fulfillment Queue'),
            'res_model': lines._name,
            'target': 'current',
        }
        if len(lines) == 1:
            action.update({'res_id': lines.id, 'view_mode': 'form'})
        else:
            action.update({'domain': [('id', 'in', lines.ids)], 'view_mode': 'list,form'})
        return action

    @api.model
    def _luumos_shopify_cron_sync_fulfillments(self):
        """Sweep validated deliveries not yet fulfilled on Shopify and enqueue them.

        Catches deliveries validated while Sync Fulfillments was off (or whose
        outbound enqueue was otherwise missed). Gated by the Sync Fulfillments
        toggle + per-instance flag via ``_luumos_shopify_enqueue_fulfillment`` (a no-op
        when they are off), so the cron can stay active without side effects.

        Only deliveries validated on or after the instance's "Sweep Missed
        Fulfillments Since" are swept; an instance without it is left alone.
        Unbounded, a first run would queue every historical delivery, including
        ones another app already fulfilled without leaving its id in Odoo.
        """
        instances = self.env['luumos.shopify.instance'].search([
            ('luumos_shopify_fulfillment_sweep_since', '!=', False),
            ('luumos_shopify_auto_sync_fulfillments', '=', True),
        ])
        for instance in instances:
            pickings = self.search([
                ('picking_type_code', '=', 'outgoing'),
                ('state', '=', 'done'),
                ('luumos_shopify_fulfillment_id', '=', False),
                ('date_done', '>=', instance.luumos_shopify_fulfillment_sweep_since),
                '|', ('luumos_shopify_instance_id', '=', instance.id),
                ('sale_id.luumos_shopify_instance_id', '=', instance.id),
            ], order='date_done, id', limit=500)
            if pickings:
                pickings._luumos_shopify_enqueue_fulfillment()

    # ------------------------------------------------------------------ #
    #  Retry — deliveries already fulfilled on Shopify but still open    #
    # ------------------------------------------------------------------ #

    _LUUMOS_SHOPIFY_MIRROR_MAX_ATTEMPTS = 3

    @api.model
    def _luumos_shopify_cron_retry_fulfilled_mirror(self, limit=50):
        """Validate open deliveries that Shopify already shows as fulfilled.

        An order imported already fulfilled (a sale in the shop) gets its
        delivery stamped with the Shopify fulfillment, then validated in a
        savepoint. When that validation fails (on 26.11.2026 a database timeout
        on the stock valuation entry), the order stays imported and the stamped
        delivery stays open with only a log line. Every other path stamps a
        delivery that is already done, so "open and stamped" means exactly that
        failure. Each run retries those deliveries; after
        ``_LUUMOS_SHOPIFY_MIRROR_MAX_ATTEMPTS`` failed tries CC gets a To-Do on the order
        and the retry stops.
        """
        pickings = self.search([
            ('picking_type_code', '=', 'outgoing'),
            ('state', 'not in', ('done', 'cancel')),
            ('luumos_shopify_fulfillment_id', '!=', False),
            ('luumos_shopify_mirror_attempts', '<', self._LUUMOS_SHOPIFY_MIRROR_MAX_ATTEMPTS),
            ('sale_id.luumos_shopify_external_id', '!=', False),
        ], order='id', limit=limit)
        for picking in pickings:
            picking._luumos_shopify_retry_fulfilled_mirror()
        return pickings

    def _luumos_shopify_retry_fulfilled_mirror(self):
        """One retry: fetch the order from Shopify and validate this delivery
        for the fulfilled quantities, without sending anything to Shopify.

        Returns True when the delivery is done afterwards. Never raises.
        """
        self.ensure_one()
        order = self.sale_id
        instance = order.luumos_shopify_instance_id or self.luumos_shopify_instance_id
        attempts = self.luumos_shopify_mirror_attempts + 1
        self.sudo().write({'luumos_shopify_mirror_attempts': attempts})
        error = False
        try:
            with self.env.cr.savepoint():
                if not instance:
                    raise UserError(_('The order has no Shopify instance.'))
                body = instance._luumos_shopify_backfill_fetch_order(order.luumos_shopify_external_id)
                if not body:
                    raise UserError(_('Shopify has no order %s.') % order.luumos_shopify_external_id)
                self.env['luumos.shopify.order.queue.line'].sudo()._luumos_shopify_validate_fulfilled_picking(
                    instance, order, body, picking=self)
        except Exception as exc:  # noqa: BLE001 — a cron retry must never stop the run.
            error = str(exc) or exc.__class__.__name__
            self.env.invalidate_all()
            _logger.warning(
                'shopify_connector_by_luumos: retry %s of the fulfilled delivery %s (%s) failed: %s',
                attempts, self.name, order.name, error)

        if self.state == 'done':
            order.message_post(
                body=_('%(picking)s validated on retry: Shopify already shows it as '
                       'fulfilled, nothing was sent to Shopify.', picking=self.name),
                message_type='comment', subtype_xmlid='mail.mt_note')
            _logger.info('shopify_connector_by_luumos: fulfilled delivery %s (%s) validated on retry %s.',
                         self.name, order.name, attempts)
            return True

        error = error or _('Shopify shows no fulfilled quantity for the lines of this delivery.')
        if instance:
            try:
                with self.env.cr.savepoint():
                    self.env['luumos.shopify.log'].sudo()._luumos_shopify_log(
                        instance,
                        _('Retry %(n)s of %(max)s: could not validate %(picking)s for '
                          'already-fulfilled order %(order)s.',
                          n=attempts, max=self._LUUMOS_SHOPIFY_MIRROR_MAX_ATTEMPTS,
                          picking=self.name, order=order.name),
                        level='error', direction='inbound', message=error,
                    )
            except Exception:  # noqa: BLE001 — logging must never break the run.
                _logger.exception('shopify_connector_by_luumos: could not write luumos.shopify.log entry.')
        if attempts >= self._LUUMOS_SHOPIFY_MIRROR_MAX_ATTEMPTS:
            order._luumos_shopify_cc_todo(
                _('Delivery not validated: Shopify already shows it as fulfilled'),
                _('Shopify already shows %(picking)s as fulfilled (for example a sale '
                  'in the shop), but Odoo could not validate it after %(n)s tries. '
                  'Check the delivery and validate it; nothing more is sent to '
                  'Shopify. Last error: %(error)s',
                  picking=self.name, n=attempts, error=error))
        return False

    # ------------------------------------------------------------------ #
    #  Split — mirror the Odoo backorder split onto Shopify              #
    # ------------------------------------------------------------------ #

    def action_split_transfer(self):
        """Split this transfer, mirroring the split on Shopify.

        Odoo's native
        ``action_split_transfer`` carves the un-done demand off into a backorder
        picking so a partial ship can be validated on its own. On Shopify, a
        fulfillment order is the atomic fulfillable unit, so we call
        ``fulfillmentOrderSplit`` to split the linked fulfillment order the same
        way, then rewrite the backorder's ``luumos_shopify_fulfillment_order_id`` to the
        *remaining* fulfillment order Shopify handed back.

        Only pickings that (a) resolve to a Shopify order and (b) already carry a
        ``luumos_shopify_fulfillment_order_id`` are split on Shopify; everything else keeps
        the stock behaviour untouched. Shopify failures are logged, never fatal —
        the Odoo split must always succeed (it's a warehouse operation), the
        Shopify mirror is best-effort and self-heals on the next fulfillment sync.
        """
        # Snapshot the split-eligible pickings + their pre-split backorder ids so
        # we can find the newly-created backorder after super() runs.
        eligible = self.filtered(lambda p: p._luumos_shopify_ensure_fulfillment_order())
        pre_backorder_ids = {
            p.id: set(p.backorder_ids.ids) for p in eligible
        }

        result = super().action_split_transfer()

        for picking in eligible:
            try:
                with self.env.cr.savepoint():
                    picking._luumos_shopify_split_fulfillment_order(pre_backorder_ids.get(picking.id, set()))
            except Exception as exc:  # noqa: BLE001 — never let the mirror break the split
                _logger.warning(
                    'shopify_connector_by_luumos: fulfillmentOrderSplit failed for picking %s '
                    '(Odoo split still succeeded): %s', picking.name, exc,
                )
        return result

    def _luumos_shopify_split_fulfillment_order(self, pre_backorder_ids):
        """Call fulfillmentOrderSplit for this picking + rewrite the backorder GID.

        ``pre_backorder_ids`` is the set of backorder ids that existed *before* the
        split, so ``self.backorder_ids - pre_backorder_ids`` isolates the picking
        Odoo just created for the not-yet-shipped remainder.
        """
        self.ensure_one()
        instance = self._luumos_shopify_resolve_instance()
        if not instance:
            return
        fo_gid = self.luumos_shopify_fulfillment_order_id
        if not fo_gid:
            return

        # The remaining (un-done) quantities go to the backorder ⇒ we split THOSE
        # line items off. Build FulfillmentOrderLineItemsInput from the split
        # response's own line ids, so we ask Shopify to split the same demand.
        # We drive the split by the picking's still-open moves (quantity==0 after
        # validate = fully moved to backorder; quantity<demand = partially).
        backorder = (self.backorder_ids.filtered(lambda b: b.id not in pre_backorder_ids)[:1]
                     or self.env['stock.picking'])
        if not backorder:
            _logger.info(
                'shopify_connector_by_luumos: picking %s split produced no backorder — '
                'nothing to mirror on Shopify.', self.name)
            return

        # Split the whole fulfillment order (no explicit line items ⇒ Shopify
        # keeps the shipped part on the original FO and moves the rest to a new
        # remaining FO). We pass the backorder's demanded quantities as the split
        # so the remaining FO carries exactly the un-shipped units.
        split_line_items = self._luumos_shopify_split_line_items(instance, backorder)
        if not split_line_items:
            _logger.info(
                'shopify_connector_by_luumos: picking %s — no mappable line items to split '
                'on Shopify.', self.name)
            return

        variables = {'fulfillmentOrderSplits': [{
            'fulfillmentOrderId': fo_gid,
            'fulfillmentOrderLineItems': split_line_items,
        }]}
        client = instance._luumos_shopify_get_client()
        response = client.execute(FULFILLMENT_ORDER_SPLIT, variables)
        payload = ((response.get('data') or {}).get('fulfillmentOrderSplit') or {})
        user_errors = payload.get('userErrors') or []
        if user_errors:
            _logger.warning(
                'shopify_connector_by_luumos: fulfillmentOrderSplit userErrors for picking %s: %s',
                self.name, user_errors)
            return

        splits = payload.get('fulfillmentOrderSplits') or []
        if not splits:
            return
        split = splits[0] or {}
        # `remainingFulfillmentOrder` = the un-shipped part ⇒ the backorder.
        remaining = split.get('remainingFulfillmentOrder') or {}
        remaining_gid = remaining.get('id')
        if remaining_gid:
            backorder.sudo().write({
                'luumos_shopify_instance_id': instance.id,
                'luumos_shopify_fulfillment_order_id': remaining_gid,
            })
            self.env['luumos.shopify.external.id'].sudo()._luumos_shopify_set(
                instance, backorder, 'fulfillment_order', remaining_gid)
            _logger.info(
                'shopify_connector_by_luumos: split fulfillment order %s → backorder %s now '
                'maps to remaining FO %s.', fo_gid, backorder.name, remaining_gid)

        # `fulfillmentOrder` = the split-off shipped part ⇒ stays on THIS picking.
        shipped_fo = split.get('fulfillmentOrder') or {}
        shipped_gid = shipped_fo.get('id')
        if shipped_gid and shipped_gid != fo_gid:
            self.sudo().write({'luumos_shopify_fulfillment_order_id': shipped_gid})
            self.env['luumos.shopify.external.id'].sudo()._luumos_shopify_set(
                instance, self, 'fulfillment_order', shipped_gid)

        # Both sides now hold FulfillmentOrderLineItem ids Shopify has just
        # minted; the ids the moves carried (the backorder's inherited by copy
        # from the moves it split off) are gone. Re-derive them.
        self._luumos_shopify_restamp_split_moves(instance, backorder, remaining)
        self._luumos_shopify_restamp_split_moves(instance, self, shipped_fo)

    def _luumos_shopify_split_line_items(self, instance, backorder):
        """Build FulfillmentOrderLineItemsInput for the backorder's demand.

        Each move names its own fulfillment-order line item
        (``stock.move.luumos_shopify_fulfillment_line_id``) — a backorder move
        inherits the stamp from the move it split off. Moves that predate the
        stamp fall back to re-fetching this picking's fulfillment order and
        matching by variant GID → SKU, which also stamps them for next time.

        Moves we still cannot place are named in the log rather than dropped in
        silence: under-splitting leaves Shopify holding units Odoo has already
        moved to the backorder, and that drift used to be invisible.
        """
        from ..services.graphql_ops.fulfillment import FULFILLMENT_ORDERS_QUERY

        moves = backorder.move_ids.filtered(
            lambda m: m.product_id and int(m.product_uom_qty or 0) > 0)
        if not moves:
            return []

        remaining_by_foli = {}
        if any(not m.luumos_shopify_fulfillment_line_id for m in moves):
            order_gid = self._luumos_shopify_order_gid(instance)
            if not order_gid:
                return []
            client = instance._luumos_shopify_get_client()
            response = client.execute(FULFILLMENT_ORDERS_QUERY, {'id': order_gid})
            fo_nodes = [
                fo for fo in ((((response.get('data') or {}).get('order') or {})
                               .get('fulfillmentOrders') or {}).get('nodes') or [])
                if fo.get('id') == self.luumos_shopify_fulfillment_order_id
            ]
            for fo in fo_nodes:
                for foli in ((fo.get('lineItems') or {}).get('nodes') or []):
                    remaining = foli.get('remainingQuantity')
                    if remaining is None:
                        remaining = foli.get('totalQuantity') or 0
                    remaining_by_foli[foli.get('id')] = remaining
            unmatched = self._luumos_shopify_stamp_move_fulfillment_lines(
                instance, fo_nodes, moves=moves)
            if unmatched:
                _logger.warning(
                    'shopify_connector_by_luumos: picking %s — no fulfillment-order line '
                    'item matched %s; Shopify keeps those units on the original '
                    'fulfillment order while Odoo moved them to the backorder.',
                    self.name,
                    ', '.join(unmatched.mapped('product_id.display_name')),
                )

        split_items = []
        for move in moves.filtered('luumos_shopify_fulfillment_line_id'):
            qty = int(move.product_uom_qty or 0)
            remaining = remaining_by_foli.get(move.luumos_shopify_fulfillment_line_id)
            split_items.append({
                'id': move.luumos_shopify_fulfillment_line_id,
                'quantity': min(qty, remaining) if remaining else qty,
            })
        return split_items

    def _luumos_shopify_stamp_move_fulfillment_lines(self, instance, fo_nodes, moves=None):
        """Stamp each move with the FulfillmentOrderLineItem it corresponds to.

        ``fo_nodes`` are ``fulfillmentOrders`` nodes shaped like
        ``FULFILLMENT_ORDERS_QUERY`` returns them (``lineItems.nodes[].lineItem``
        carrying ``sku`` and ``variant.id``). Only moves that carry no stamp yet
        are touched, so this is idempotent and cheap to call from every place
        that already holds the line items.

        Returns the recordset of moves left unmatched — a real signal, not a
        silent skip: they are line items Shopify does not know about under this
        fulfillment order (unsynced variant, or already fulfilled elsewhere).
        """
        self.ensure_one()
        moves = self.move_ids if moves is None else moves
        fo_lines = []  # (fo_gid, foli_id, variant_gid, sku)
        for fo in fo_nodes or ():
            fo_gid = fo.get('id')
            if not fo_gid:
                continue
            for foli in ((fo.get('lineItems') or {}).get('nodes') or []):
                foli_id = foli.get('id')
                if not foli_id:
                    continue
                li = foli.get('lineItem') or {}
                fo_lines.append((
                    fo_gid, foli_id,
                    (li.get('variant') or {}).get('id'), li.get('sku'),
                ))

        used = set(moves.mapped('luumos_shopify_fulfillment_line_id')) - {False}
        unmatched = self.env['stock.move']
        for move in moves.filtered(
                lambda m: m.product_id and not m.luumos_shopify_fulfillment_line_id):
            match = self._luumos_shopify_match_fo_line(
                fo_lines, used,
                self._luumos_shopify_move_variant_gid(instance, move),
                move.product_id.default_code,
            )
            if not match:
                unmatched |= move
                continue
            fo_gid, foli_id = match
            used.add(foli_id)
            move.sudo().write({
                'luumos_shopify_fulfillment_order_id': fo_gid,
                'luumos_shopify_fulfillment_line_id': foli_id,
            })
        return unmatched

    def _luumos_shopify_restamp_split_moves(self, instance, picking, fo_node):
        """Re-point a split picking's moves at the line items Shopify just minted.

        ``fulfillmentOrderSplit`` creates fresh ``FulfillmentOrderLineItem`` ids
        on BOTH sides, so the stamps the moves carry (including the ones a
        backorder inherited by copy) name line items that no longer exist. Clear
        and re-derive them from the split response.
        """
        if not picking or not (fo_node or {}).get('id'):
            return
        picking.move_ids.sudo().write({
            'luumos_shopify_fulfillment_order_id': False,
            'luumos_shopify_fulfillment_line_id': False,
        })
        picking._luumos_shopify_stamp_move_fulfillment_lines(instance, [fo_node])

    @staticmethod
    def _luumos_shopify_match_fo_line(fo_lines, used, variant_gid, sku):
        """First ``(fo_gid, foli_id)`` matching by variant GID then SKU, unused."""
        if variant_gid:
            for fo_gid, foli_id, v_gid, _sku in fo_lines:
                if foli_id not in used and v_gid and v_gid == variant_gid:
                    return fo_gid, foli_id
        if sku:
            for fo_gid, foli_id, _v_gid, fo_sku in fo_lines:
                if foli_id not in used and fo_sku and fo_sku == sku:
                    return fo_gid, foli_id
        return False

    def _luumos_shopify_move_variant_gid(self, instance, move):
        """Resolve the Shopify variant GID for a move's product, or False."""
        return self.env['luumos.shopify.external.id'].sudo()._luumos_shopify_variant_gid(
            instance, move.product_id)

    # ------------------------------------------------------------------ #
    #  Merge — combine two deliveries' fulfillment orders on Shopify     #
    # ------------------------------------------------------------------ #

    def action_luumos_shopify_merge_fulfillment_orders(self):
        """Merge these deliveries' Shopify fulfillment orders into one.

        The symmetric counterpart of ``action_split_transfer``. Odoo 18 has no
        native *merge-deliveries* action (only ``action_split_transfer`` exists),
        so this is an explicit operator/server-action primitive: select two or
        more outgoing deliveries of the SAME Shopify order that are still
        un-shipped and combine their fulfillment orders on Shopify via
        ``fulfillmentOrderMerge`` so the surviving delivery maps to a single
        merged fulfillment order.

        HARD SHOPIFY LIMITATION: a ``Fulfillment`` is immutable once created —
        Shopify has no ``fulfillmentMerge``. Only fulfillment *orders* holding
        unfulfilled line items can be merged. So this refuses (``UserError``) the
        moment ANY selected delivery already carries a ``luumos_shopify_fulfillment_id``:
        two already-shipped fulfillments cannot be folded together; they would
        have to be cancelled and recreated, which is lossy — we never do that
        implicitly.
        """
        merged = self._luumos_shopify_merge_fulfillment_orders()
        if not merged:
            raise UserError(_(
                'Nothing to merge on Shopify. Select two or more un-shipped '
                'outgoing deliveries of the same Shopify order, each already '
                'mapped to a Shopify fulfillment order.'))
        return True

    def _luumos_shopify_merge_fulfillment_orders(self):
        """Call ``fulfillmentOrderMerge`` for these pickings + repoint the mapping.

        Returns the merged fulfillment-order GID (str) on success, or ``False``
        when there is nothing mergeable. Raises ``UserError`` when the selection
        is inconsistent or a picking is already fulfilled (the immutability
        limitation), so an operator/server-action gets a clear reason rather than
        a silent no-op.
        """
        from ..services.graphql_ops.fulfillment import FULFILLMENT_ORDERS_QUERY

        pickings = self.filtered(lambda p: p.picking_type_code == 'outgoing')
        if len(pickings) < 2:
            raise UserError(_(
                'Select at least two outgoing Shopify deliveries to merge.'))

        # Immutability guard — an already-created Fulfillment cannot be merged.
        already = pickings.filtered(lambda p: p.luumos_shopify_fulfillment_id)
        if already:
            raise UserError(_(
                'Cannot merge on Shopify: %s already shipped a Shopify '
                'fulfillment. A Fulfillment is immutable once created — Shopify '
                'has no way to merge existing fulfillments (they would have to be '
                'cancelled and recreated). Only un-shipped deliveries can be '
                'merged.', ', '.join(already.mapped('name'))))

        orders = pickings.mapped('sale_id')
        if len(orders) != 1 or not orders:
            raise UserError(_(
                'All deliveries to merge must belong to the same Shopify order.'))
        order = orders

        instance = pickings[0]._luumos_shopify_resolve_instance()
        if not instance:
            raise UserError(_('These deliveries do not resolve to a Shopify instance.'))

        # Every picking must already map to an open fulfillment order.
        without_fo = pickings.filtered(lambda p: not p.luumos_shopify_fulfillment_order_id)
        if without_fo:
            raise UserError(_(
                'Cannot merge: %s is not mapped to a Shopify fulfillment order.',
                ', '.join(without_fo.mapped('name'))))
        fo_gids = list(dict.fromkeys(pickings.mapped('luumos_shopify_fulfillment_order_id')))
        if len(fo_gids) < 2:
            # All pickings already share one FO ⇒ nothing to merge (the "merge
            # falls out of a single picking" case).
            return False

        order_gid = self._luumos_shopify_order_gid_for(instance, order)
        if not order_gid:
            raise UserError(_(
                'Order %s has no Shopify order mapping; cannot merge on Shopify.',
                order.name))

        client = instance._luumos_shopify_get_client()
        response = client.execute(FULFILLMENT_ORDERS_QUERY, {'id': order_gid})
        fo_nodes = (((response.get('data') or {}).get('order') or {})
                    .get('fulfillmentOrders') or {}).get('nodes') or []

        # Index open line items per fulfillment order GID.
        items_by_fo = {}
        for fo in fo_nodes:
            fo_gid = fo.get('id')
            if fo_gid not in fo_gids:
                continue
            status = (fo.get('status') or '').upper()
            if status in ('CLOSED', 'CANCELLED'):
                continue
            items = []
            for foli in ((fo.get('lineItems') or {}).get('nodes') or []):
                foli_id = foli.get('id')
                qty = foli.get('remainingQuantity')
                if qty is None:
                    qty = foli.get('totalQuantity') or 0
                if foli_id and qty > 0:
                    items.append({'id': foli_id, 'quantity': int(qty)})
            if items:
                items_by_fo[fo_gid] = items

        merge_intents = [
            {'fulfillmentOrderId': fo_gid, 'fulfillmentOrderLineItems': items}
            for fo_gid, items in items_by_fo.items()
        ]
        if len(merge_intents) < 2:
            _logger.info(
                'shopify_connector_by_luumos: merge for order %s — fewer than two open '
                'fulfillment orders resolved (%d); nothing to merge.',
                order.name, len(merge_intents))
            return False

        variables = {'fulfillmentOrderMergeInputs': [{'mergeIntents': merge_intents}]}
        merge_response = client.execute(FULFILLMENT_ORDER_MERGE, variables)
        payload = ((merge_response.get('data') or {}).get('fulfillmentOrderMerge') or {})
        user_errors = payload.get('userErrors') or []
        if user_errors:
            raise UserError(_(
                'Shopify fulfillmentOrderMerge failed: %s', user_errors))

        merges = payload.get('fulfillmentOrderMerges') or []
        merged_fo = (merges[0] or {}).get('fulfillmentOrder') if merges else {}
        merged_gid = (merged_fo or {}).get('id')
        if not merged_gid:
            raise UserError(_(
                'Shopify fulfillmentOrderMerge returned no merged fulfillment order.'))

        # Repoint every merged picking's denormalised FO field to the single
        # merged fulfillment order. The ``luumos.shopify.external.id`` table enforces
        # ``unique(instance, external_type, external_id)``, so a fulfillment-order
        # GID can map to exactly ONE record: we make the first picking the
        # mapping owner and drop the siblings' now-stale FO rows (their source
        # fulfillment orders no longer exist after the merge). The denormalised
        # ``luumos_shopify_fulfillment_order_id`` (no such constraint) is still written on
        # every merged picking so each delivery knows its merged FO.
        Mapper = self.env['luumos.shopify.external.id'].sudo()
        primary = pickings[0]
        pickings.sudo().write({
            'luumos_shopify_instance_id': instance.id,
            'luumos_shopify_fulfillment_order_id': merged_gid,
        })
        for picking in pickings[1:]:
            Mapper.search([
                ('luumos_shopify_instance_id', '=', instance.id),
                ('res_model', '=', 'stock.picking'),
                ('res_id', '=', picking.id),
                ('external_type', '=', 'fulfillment_order'),
            ]).unlink()
        Mapper._luumos_shopify_set(instance, primary, 'fulfillment_order', merged_gid)
        _logger.info(
            'shopify_connector_by_luumos: merged fulfillment orders %s → %s for order %s '
            '(%d deliveries repointed).',
            fo_gids, merged_gid, order.name, len(pickings))
        return merged_gid

    def _luumos_shopify_order_gid_for(self, instance, order):
        """Resolve a sale.order's Shopify order GID (external.id 'order' → denorm)."""
        if not order:
            return False
        Mapper = self.env['luumos.shopify.external.id'].sudo()
        rec = Mapper.search([
            ('luumos_shopify_instance_id', '=', instance.id),
            ('res_model', '=', 'sale.order'),
            ('res_id', '=', order.id),
            ('external_type', '=', 'order'),
        ], limit=1)
        if rec:
            return rec.external_id
        return order.luumos_shopify_external_id or False


class StockMove(models.Model):
    _inherit = 'stock.move'

    # Which Shopify FulfillmentOrderLineItem this move ships. Holding the
    # fulfillment order at PICKING level only would force every consumer that
    # needs a per-move line-item id (the split mirror, the fulfillment export)
    # to re-fetch the order's fulfillment orders and re-guess the mapping by
    # variant GID → SKU on each call, silently dropping whatever it could not
    # match — which under-splits a transfer. So the pair is stored on the move,
    # as full GIDs.
    #
    # `copy` is left at its default (True) ON PURPOSE: a backorder's moves are
    # created by copying the moves they split from, and the remainder of a demand
    # line is still the same Shopify line item. Both sides are re-stamped from
    # the fulfillmentOrderSplit response once Shopify mints new ids.
    luumos_shopify_fulfillment_order_id = fields.Char(
        string='Shopify Fulfillment Order GID',
        help='Fulfillment order on Shopify that owns this move.')
    luumos_shopify_fulfillment_line_id = fields.Char(
        string='Shopify FO Line Item GID', index='btree_not_null',
        help='Fulfillment-order line item on Shopify that corresponds to this '
             'move. Set the first time the connector sees the order\'s '
             'fulfillment-order line items.')

    # --- Return leg ----------------------------------------------
    # Outbound return operations (returnProcess / returnClose / returnCancel)
    # address a return LINE, not the return header: the ``returnLineItems``
    # array of ``returnProcess`` is ``[{id: gid://shopify/ReturnLineItem/<n>,
    # quantity: <int>}]``. The inbound return handler reads that id off the
    # hydrate payload to build the move and keeps it here, so an outbound close
    # has the line id to send.
    #
    # These live as plain Char on the move rather than in ``luumos.shopify.external.id``
    # for the same reason ``luumos_shopify_fulfillment_line_id`` does: they are
    # per-move LINE ids read in bulk while building a mutation payload, and
    # ``luumos.shopify.external.id``'s ``luumos_shopify_record_uniq`` constraint allows only one id
    # per (record, type) — fine here, but a search per line is not.
    #
    # ``copy=False``: a return move copied onto another transfer is NOT the same
    # Shopify return line, and re-sending its id would process the wrong return.
    luumos_shopify_return_line_id = fields.Char(
        string='Shopify Return Line Item GID', index='btree_not_null', copy=False,
        help='ReturnLineItem on Shopify that this move receives. This is the id '
             'returnProcess / returnClose address, NOT the Return header id '
             '(that one lives on the picking as luumos_shopify_return_id).')
    luumos_shopify_line_id = fields.Char(
        string='Shopify Line Item GID', index='btree_not_null', copy=False,
        help='Original order LineItem the returned goods came from. Kept as the '
             'join key back to sale.order.line.luumos_shopify_line_id for orders whose '
             'return moves could not be linked to a sale line at import time.')
    luumos_shopify_return_sale_line_id = fields.Many2one(
        'sale.order.line', string='Returned Sale Line', index='btree_not_null',
        copy=False, ondelete='set null',
        help='The order line these goods were sold on, as Shopify named it. The '
             'move also carries it as stock.move.sale_line_id, which links the '
             'return to its order, but is never to_refund, so it feeds neither '
             'qty_delivered nor invoicing. Lets the outbound return queue walk '
             'credit note line -> sale line -> ReturnLineItem GID.')

    def _prepare_merge_moves_distinct_fields(self):
        """Never merge two moves that receive DIFFERENT Shopify return lines.

        Odoo's ``_merge_moves`` collapses same-product/same-route moves on
        ``action_confirm``, which is right for a delivery and wrong for a return:
        Shopify splits one sold line into several ``ReturnLineItem``s whenever the
        customer returns the units under different reasons, so a 2-unit return of
        one variant arrives as two nodes. Merged, the survivor keeps one GID and
        the other is lost — and ``returnProcess`` would then be told to process a
        line the customer never sent back while the real one stays open.
        """
        return super()._prepare_merge_moves_distinct_fields() + ['luumos_shopify_return_line_id']

    def write(self, vals):
        """Link a transfer to its Shopify instance as soon as it holds a move.

        ``stock.picking.sale_id`` is computed from ``move_ids.sale_line_id``,
        so a delivery knows nothing about its
        sale order until its moves are attached to it. That attachment is exactly
        this write (``_assign_picking`` for a new delivery, ``_create_backorder``
        for a backorder), which makes it the one place that catches every
        transfer of a Shopify order. See
        ``stock.picking._luumos_shopify_link_to_order_instance``.
        """
        result = super().write(vals)
        if vals.get('picking_id'):
            self.picking_id._luumos_shopify_link_to_order_instance()
        return result
