# -*- coding: utf-8 -*-
"""Abstract base for every per-entity queue LINE model.

Holds 100% of the shared queue mechanics — idempotency, the 8-state machine,
exponential-backoff retry, per-instance advisory-lock claim, the rate-limit
budget check, the drain loop, and housekeeping. Concrete per-entity line
models (luumos.shopify.order.queue.line, luumos.shopify.stock.queue.line, …) inherit this and
only declare:

    _name = 'luumos.shopify.<entity>.queue.line'
    _inherit = 'luumos.shopify.queue.line.mixin'
    _luumos_shopify_entity_type = '<entity>'           # idempotency + display
    _luumos_shopify_header_model = 'luumos.shopify.<entity>.queue'
    _luumos_shopify_sync_param  = 'shopify_connector_by_luumos.sync_<entity>'   # global toggle gate
    _luumos_shopify_purge_param = 'shopify_connector_by_luumos.luumos_shopify_<entity>_queue_dlt'  # retention days
    _luumos_shopify_drain_cron  = 'shopify_connector_by_luumos.ir_cron_luumos_shopify_drain_<entity>'  # optional
    luumos_shopify_queue_id = fields.Many2one('luumos.shopify.<entity>.queue', ...)     # concrete header

plus the entity's own `_process_inbound()` / `_process_outbound()` handler(s).
"""
import functools
import hashlib
import json
import logging
import random
import re
import uuid
from datetime import timedelta

from markupsafe import Markup, escape
from psycopg2.errors import InFailedSqlTransaction

from odoo import _, api, fields, models, tools
from odoo.exceptions import UserError
from odoo.service.model import PG_CONCURRENCY_EXCEPTIONS_TO_RETRY

from ...services.graphql_client import ShopifyAPIError
from ...services.statement_timeout import luumos_shopify_apply_statement_timeout

# A line that hits one of these stops the run. InFailedSqlTransaction
# means code inside the line swallowed a database error, almost always a
# concurrent update caught by a best-effort ``except Exception``, and the line
# then ran on in an aborted transaction.
LUUMOS_SHOPIFY_DRAIN_CONFLICTS = PG_CONCURRENCY_EXCEPTIONS_TO_RETRY + (InFailedSqlTransaction,)
from .luumos_shopify_queue_constants import (
    PRIORITY_BULK,
    PRIORITY_CRON,
    MAX_ATTEMPTS,
    BASE_BACKOFF_SECONDS,
    MAX_BACKOFF_SECONDS,
)

_logger = logging.getLogger(__name__)

# Models the "Odoo Record" link always offers, on top of those in the
# external-id map.
LUUMOS_SHOPIFY_RECORD_REF_BASE_MODELS = (
    'sale.order', 'product.template', 'product.product', 'res.partner',
    'stock.picking', 'account.move', 'account.payment',
)

# Payloads are written as {"topic": ..., "body": ...}, so the topic sits at the
# very start. Reading it there skips parsing an order body of 100 KB per row.
_LUUMOS_SHOPIFY_TOPIC_PREFIX_RE = re.compile(r'^\s*\{\s*"topic"\s*:\s*"([^"\\]*)"')

# gid://shopify/FulfillmentOrder/55?x=1 -> ("FulfillmentOrder", "55")
_LUUMOS_SHOPIFY_GID_RE = re.compile(r'^gid://shopify/([A-Za-z]+)/([^?/]+)')
# FulfillmentOrder -> Fulfillment Order
_LUUMOS_SHOPIFY_CAMEL_RE = re.compile(r'(?<=[a-z])(?=[A-Z])')


def _luumos_shopify_readable_gid(external_id):
    """``gid://shopify/FulfillmentOrder/55`` reads as ``Fulfillment Order 55``.

    Anything that is not a plain GID (composite keys, numeric ids) is shown as
    it is, so nothing is ever hidden.
    """
    match = _LUUMOS_SHOPIFY_GID_RE.match(external_id or '')
    if not match:
        return external_id
    kind, ref = match.groups()
    return f'{_LUUMOS_SHOPIFY_CAMEL_RE.sub(" ", kind)} {ref}'


def _luumos_shopify_payload_topic(payload):
    """The webhook topic of a queue payload, or ''."""
    if not payload:
        return ''
    match = _LUUMOS_SHOPIFY_TOPIC_PREFIX_RE.match(payload[:300])
    if match:
        return match.group(1)
    try:
        data = json.loads(payload)
    except (ValueError, TypeError):
        return ''
    topic = data.get('topic') if isinstance(data, dict) else None
    return topic if isinstance(topic, str) else ''

# Key under which the pending drain-cron wake-ups are aggregated on the cursor's
# precommit data, per Odoo's "{module}.{feature}" convention for that dict.
DRAIN_REQUEST_KEY = 'shopify_connector_by_luumos.drain_requests'


class LuumosShopifyQueueLineMixin(models.AbstractModel):
    _name = 'luumos.shopify.queue.line.mixin'
    _description = 'Shopify Queue Line (abstract base)'
    _order = 'priority asc, next_run_at asc, id asc'
    _rec_name = 'name'

    # Class attributes overridden by each concrete model.
    _luumos_shopify_entity_type = 'other'
    _luumos_shopify_header_model = None
    _luumos_shopify_sync_param = None
    _luumos_shopify_purge_param = None
    # XML id of this queue's drain cron. Set it to have an enqueue wake that
    # cron immediately instead of leaving the work until its next tick
    #; left None, the queue keeps its plain cron cadence.
    _luumos_shopify_drain_cron = None
    # True when the global sync toggle gates only the INBOUND side of this
    # queue. Outbound lines are gated where they are queued (per instance, or a
    # person pressing a button), so the drain runs them whatever the toggle
    # says and its cron stays active.
    _luumos_shopify_toggle_gates_inbound_only = False

    luumos_shopify_instance_id = fields.Many2one(
        'luumos.shopify.instance', string='Store', required=True, ondelete='cascade', index=True,
    )
    entity_type = fields.Char(
        required=True, index=True,
        default=lambda self: self._luumos_shopify_entity_type,
        help='Constant per queue model; kept for the idempotency key + display.',
    )
    direction = fields.Selection([
        ('inbound', 'Shopify → Odoo'),
        ('outbound', 'Odoo → Shopify'),
    ], required=True, default='outbound', index=True)

    res_model = fields.Char(index=True)
    res_id = fields.Many2oneReference(model_field='res_model')
    external_id = fields.Char(index=True, help='Shopify GID or numeric id, when known.')
    payload = fields.Text(help='JSON-encoded payload (webhook body, query inputs, etc.).')
    luumos_shopify_payload_pretty = fields.Html(
        string='Payload (readable)', compute='_luumos_shopify_compute_payload_pretty',
        sanitize=False,
        help='The payload rendered as a key/value table. The raw JSON stays '
             'below it — this is a reading aid, never the stored value.',
    )

    # Direct click-through to the Odoo record this line touches, plus whether the
    # line is a CREATE or an UPDATE. Both are computed (never stored): the
    # reference is resolved live from res_model/res_id or the external-id map, and
    # the operation is parsed from the webhook payload topic.
    luumos_shopify_record_ref = fields.Reference(
        selection='_luumos_shopify_record_ref_selection', string='Odoo Record',
        compute='_luumos_shopify_compute_record_ref',
        help='Direct link to the linked Odoo record (order / product / customer / '
             '…), resolved from res_model+res_id or the Shopify external-id map.',
    )
    luumos_shopify_operation = fields.Selection(
        [('create', 'Create'), ('update', 'Update'), ('other', 'Other')],
        string='Operation', compute='_luumos_shopify_compute_operation',
        help='Whether this work unit is a CREATE or an UPDATE, best-effort parsed '
             'from the webhook payload topic (e.g. "orders/create").',
    )

    state = fields.Selection([
        ('pending', 'Pending'),
        ('claimed', 'Claimed'),
        ('in_progress', 'In Progress'),
        ('retrying', 'Retrying'),
        ('done', 'Done'),
        ('dead_letter', 'Dead-Letter'),
        ('cancelled', 'Cancelled'),
        ('paused', 'Paused'),
    ], default='pending', required=True, index=True)

    priority = fields.Integer(
        default=PRIORITY_CRON, required=True, index=True,
        help='Lower runs first. 10 = webhook, 50 = cron, 90 = bulk.',
    )
    attempt = fields.Integer(default=0, required=True)
    next_run_at = fields.Datetime(default=fields.Datetime.now, index=True)
    last_error = fields.Text()
    last_run_at = fields.Datetime()

    source_event_id = fields.Char(
        index=True,
        help='X-Shopify-Webhook-Id for webhooks, bulk-op GID for bulk lines, '
             'or hash of (store, entity, external_id) for cron-generated lines.',
    )
    idempotency_key = fields.Char(index=True)
    dedup_window_until = fields.Datetime()

    estimated_cost = fields.Integer(
        default=10,
        help='Estimated GraphQL cost points. Checked against the rate-limit budget before claim.',
    )
    actual_cost = fields.Integer(default=0)
    luumos_shopify_result_summary = fields.Text(
        string='Result Summary', readonly=True, copy=False,
        help='Human-readable note of what actually changed when this line was '
             'processed (e.g. "Created order #1042", "variant TOTE-1 price 55.00", '
             '"Set available = 7 …"). Written on completion; when a handler '
             'supplies no rich note it falls back to a generic '
             '"<Created|Updated|Exported|Imported> <entity> <ref>" line so every '
             'object type records something.',
    )

    # Human label. A dedicated STORED field (not an override of the reserved,
    # non-stored `display_name`): with `_rec_name = 'display_name'` Odoo's base
    # name machinery read `self[_rec_name]` = the computed display_name itself
    # and yielded an empty string in list views. A real stored `name` breaks
    # that circularity, renders reliably, and is sortable.
    name = fields.Char(string='Name', compute='_luumos_shopify_compute_name', store=True)

    # Inherited by every concrete line model and applied to its own table.
    # entity_type is constant per table, so (instance, external_id, source_event_id)
    # is the effective dedup key.
    _sql_constraints = [
        ('luumos_shopify_idempotency_uniq',
         'unique(luumos_shopify_instance_id, external_id, source_event_id)',
         'Duplicate work unit (same instance, external id, and source event).'),
    ]

    # ------------------------------------------------------------------ #
    #  Schema                                                             #
    # ------------------------------------------------------------------ #

    def init(self):
        """Per-concrete-table partial indexes (names derived from self._table)."""
        if not self._table or self._abstract:
            return
        self.env.cr.execute(f"""
            CREATE INDEX IF NOT EXISTS {self._table}_runnable_idx
            ON {self._table} (luumos_shopify_instance_id, priority, next_run_at, id)
            WHERE state IN ('pending', 'retrying')
        """)
        self.env.cr.execute(f"""
            CREATE INDEX IF NOT EXISTS {self._table}_dedup_idx
            ON {self._table} (dedup_window_until)
            WHERE dedup_window_until IS NOT NULL
        """)

    @api.depends('entity_type', 'external_id', 'res_model', 'res_id')
    def _luumos_shopify_compute_name(self):
        """What a person reads in the lists: "Order 1001", not a GID.

        The queue a line sits in already says what kind of work it is, so the
        name only says which object.
        """
        for rec in self:
            if rec.external_id:
                rec.name = _luumos_shopify_readable_gid(rec.external_id)
            elif rec.res_model and rec.res_id and rec.res_model in self.env:
                record = self.env[rec.res_model].sudo().browse(rec.res_id).exists()
                rec.name = record.display_name if record else f'{rec.res_model} #{rec.res_id}'
            else:
                rec.name = _('Not linked yet')

    # ------------------------------------------------------------------ #
    #  Direct record access + operation (create/update)                  #
    # ------------------------------------------------------------------ #

    @api.model
    def _luumos_shopify_record_ref_selection(self):
        """Models a queue line can point at, for the Reference field.

        The union of the distinct ``res_model`` values in the Shopify
        external-id map and a known baseline set, each with its ``ir.model``
        display name. Models not installed in this registry are skipped.

        Odoo evaluates this on every view load AND on every assignment of
        the field (``Reference.convert_to_cache`` validates the model against
        it), so it must be cheap: the result is cached per language and the
        map is read with one ``SELECT DISTINCT`` instead of loading its
        ~180k rows as records, which made each queue view take 10 s or more.
        """
        return list(self._luumos_shopify_record_ref_selection_cached(self.env.lang or 'en_US'))

    @api.model
    @tools.ormcache('lang')
    def _luumos_shopify_record_ref_selection_cached(self, lang):
        models = set(LUUMOS_SHOPIFY_RECORD_REF_BASE_MODELS)
        self.env.cr.execute(
            'SELECT DISTINCT res_model FROM luumos_shopify_external_id WHERE res_model IS NOT NULL')
        models.update(row[0] for row in self.env.cr.fetchall())
        installed = sorted(m for m in models if m in self.env)
        names = {
            m.model: m.name
            for m in self.env['ir.model'].sudo().with_context(lang=lang).search(
                [('model', 'in', installed)])
        }
        return tuple((model, names.get(model) or model) for model in installed)

    @api.model
    def _luumos_shopify_record_ref_models(self):
        return {model for model, _label in self._luumos_shopify_record_ref_selection()}

    @api.depends('res_model', 'res_id', 'external_id', 'luumos_shopify_instance_id', 'direction')
    def _luumos_shopify_compute_record_ref(self):
        ExternalId = self.env['luumos.shopify.external.id'].sudo()
        # A model outside the selection would make the assignment raise.
        allowed = self._luumos_shopify_record_ref_models() if self else set()
        for rec in self:
            ref = False
            try:
                # (a) direct res_model / res_id on the line.
                if rec.res_model and rec.res_id and rec.res_model in allowed:
                    if self.env[rec.res_model].browse(rec.res_id).exists():
                        ref = '%s,%s' % (rec.res_model, rec.res_id)
                # (b) otherwise resolve via the Shopify external-id mapping —
                # INBOUND lines only. An outbound line always carries an
                # authoritative res_model/res_id set by the enqueuing hook from
                # the exact Odoo record, so its Linked Record must be that record
                # and nothing else. The external-id fallback keys on the line's
                # external_id, which for some entities (e.g. stock: a Location
                # GID) is NOT a record key and could resolve to an unrelated
                # record — showing a "Linked Record" that disagrees with Res.
                # Only inbound webhook lines, which may reference
                # a Shopify GID before a direct res_id is known, use the map.
                if not ref and rec.external_id and rec.direction == 'inbound':
                    mapping = ExternalId.search([
                        ('luumos_shopify_instance_id', '=', rec.luumos_shopify_instance_id.id),
                        ('external_id', '=', rec.external_id),
                    ], limit=1)
                    if mapping and mapping.res_model in allowed:
                        if self.env[mapping.res_model].browse(mapping.res_id).exists():
                            ref = '%s,%s' % (mapping.res_model, mapping.res_id)
            except Exception:
                # A broken/renamed target model must never break the whole view.
                ref = False
            rec.luumos_shopify_record_ref = ref

    @api.depends('payload')
    def _luumos_shopify_compute_operation(self):
        for rec in self:
            operation = 'other'
            topic = _luumos_shopify_payload_topic(rec.payload)
            if topic.endswith('/create'):
                operation = 'create'
            elif topic.endswith('/update') or topic.endswith('/updated'):
                operation = 'update'
            rec.luumos_shopify_operation = operation

    # ------------------------------------------------------------------ #
    #  Readable payload                                          #
    # ------------------------------------------------------------------ #

    # A queue payload is one long JSON string. Reading it in a textarea means
    # counting braces, so the form also renders it as a flat key/value table:
    # nested objects become dotted paths, list items carry their index. The
    # raw field stays on the form underneath, so nothing here has to be
    # lossless — but it must never be WRONG, hence no truncation of values.
    _LUUMOS_SHOPIFY_PRETTY_MAX_ROWS = 400

    @api.depends('payload')
    def _luumos_shopify_compute_payload_pretty(self):
        for rec in self:
            rec.luumos_shopify_payload_pretty = rec._luumos_shopify_render_blob(rec.payload)

    def _luumos_shopify_render_blob(self, blob):
        """Render a JSON blob as a key/value table; plain text when it is not JSON."""
        if not blob:
            return False
        try:
            data = json.loads(blob)
        except (ValueError, TypeError):
            # Not JSON (a bare string, a truncated write): show it as-is
            # rather than pretending it has structure.
            return Markup('<pre class="mb-0">%s</pre>') % blob
        if isinstance(data, (dict, list)) and not data:
            return Markup('<p class="text-muted mb-0">Empty payload.</p>')
        rows = list(self._luumos_shopify_flatten_blob(data))
        extra = len(rows) - self._LUUMOS_SHOPIFY_PRETTY_MAX_ROWS
        body = Markup('').join(
            Markup('<tr><td class="text-muted" style="white-space:nowrap;'
                   'vertical-align:top;padding-right:1em">%s</td>'
                   '<td style="word-break:break-word">%s</td></tr>') % (key, value)
            for key, value in rows[:self._LUUMOS_SHOPIFY_PRETTY_MAX_ROWS]
        )
        table = Markup(
            '<table class="table table-sm o_list_table mb-0">%s</table>') % body
        if extra > 0:
            table += Markup(
                '<p class="text-muted mb-0"><i>%s more row(s) — see the raw '
                'JSON below.</i></p>') % extra
        return table

    @api.model
    def _luumos_shopify_flatten_blob(self, value, prefix=''):
        """Yield (dotted path, rendered scalar) pairs, both already escaped.

        Escaping happens HERE, on the leaves, because the caller wraps the
        result in Markup: a payload carrying ``<script>`` in a customer note
        must render as text, not as markup.
        """
        if isinstance(value, dict):
            if not value:
                yield escape(prefix or '(root)'), Markup('<i>{}</i>')
                return
            for key, item in value.items():
                path = '%s.%s' % (prefix, key) if prefix else str(key)
                yield from self._luumos_shopify_flatten_blob(item, path)
        elif isinstance(value, (list, tuple)):
            if not value:
                yield escape(prefix or '(root)'), Markup('<i>[]</i>')
                return
            for index, item in enumerate(value):
                yield from self._luumos_shopify_flatten_blob(item, '%s[%d]' % (prefix, index))
        elif value is None:
            yield escape(prefix or '(root)'), Markup('<i>null</i>')
        elif isinstance(value, bool):
            yield escape(prefix or '(root)'), escape('true' if value else 'false')
        else:
            yield escape(prefix or '(root)'), escape(str(value))

    # ------------------------------------------------------------------ #
    #  Idempotency + enqueue                                              #
    # ------------------------------------------------------------------ #

    @api.model
    def _luumos_shopify_make_idempotency_key(self, instance_id, entity_type, external_id, source_event_id):
        components = '|'.join(str(x or '') for x in [instance_id, entity_type, external_id, source_event_id])
        return hashlib.sha256(components.encode('utf-8')).hexdigest()

    @staticmethod
    def _luumos_shopify_as_gid(ref, resource):
        """Normalise a Shopify reference to its Admin GID form.

        Webhook bodies are REST-shaped and carry NUMERIC ids (e.g. a refund's
        ``order_id`` = 450789469), while the external-id map keys on Admin
        GIDs (``gid://shopify/Order/450789469``). Resolving a numeric id
        against the GID-keyed map silently misses — which would dead-letter every
        refund/return with "order not yet imported/linked" even though the order
        was present. This wraps a bare numeric id into the GID
        for ``resource`` (e.g. 'Order'); a value already a GID, or non-numeric,
        is returned unchanged.
        """
        if not ref:
            return ref
        ref = str(ref).strip()
        if ref.startswith('gid://') or not ref.isdigit():
            return ref
        return 'gid://shopify/%s/%s' % (resource, ref)

    # Trigger sources whose enqueue should wake the drain cron. A `cron` or
    # `bulk` enqueue is batch work with nobody waiting on the result — waking
    # the drain from inside a backfill of thousands of lines would only thrash
    # the cron worker against a queue it is already about to read.
    _LUUMOS_SHOPIFY_INSTANT_SOURCES = ('webhook', 'hook', 'manual')

    @api.model
    def _luumos_shopify_enqueue(self, instance, *, trigger_source='manual', **kwargs):
        """Create a work unit on this queue, then wake its drain cron.

        The enqueue itself is `_luumos_shopify_enqueue_line`; this wrapper exists so the
        wake-up covers EVERY path that leaves runnable work behind — a freshly
        created line, a collapsed one, a replayed dead-letter — without each of
        those returns having to remember to ask for it.
        """
        line = self._luumos_shopify_enqueue_line(
            instance, trigger_source=trigger_source, **kwargs)
        if (line
                and line.state in ('pending', 'retrying')
                and trigger_source in self._LUUMOS_SHOPIFY_INSTANT_SOURCES):
            self._luumos_shopify_request_drain()
        return line

    def _luumos_shopify_request_drain(self):
        """Ask this queue's drain cron to run now, not at its next tick.

        `ir.cron._trigger()` writes a trigger row and NOTIFYs the cron workers
        on commit, so an order webhook lands within a second or two instead of
        waiting out the drain interval.

        The webhook stays asynchronous on purpose. Processing the order inline
        would have to finish inside Shopify's webhook timeout, and an import
        that ran long would be redelivered as a duplicate — which is the whole
        reason the work was put on a queue. This only removes the waiting.

        The trigger is deferred to precommit and deduplicated per queue model
        because `_trigger` queues a `_notifydb` postcommit hook that opens its
        OWN postgres connection, one per call. Asking per line would open a
        connection per line the moment anything enqueues in bulk.
        """
        if not self._luumos_shopify_drain_cron:
            return
        precommit = self.env.cr.precommit
        pending = precommit.data.get(DRAIN_REQUEST_KEY)
        if pending is None:
            pending = precommit.data[DRAIN_REQUEST_KEY] = set()
            precommit.add(functools.partial(self._luumos_shopify_fire_drain_requests, self.env))
        pending.add(self._luumos_shopify_drain_cron)

    @api.model
    def _luumos_shopify_fire_drain_requests(self, env):
        """Trigger every drain cron asked for during this transaction."""
        for xmlid in env.cr.precommit.data.get(DRAIN_REQUEST_KEY, ()):
            cron = env.ref(xmlid, raise_if_not_found=False)
            # An inactive cron ignores a past-dated trigger (`_trigger_list`
            # drops it), so there is nothing to wake: that queue is not being
            # drained at all, which is a configuration matter, not a lag one.
            if cron and cron.sudo().active:
                cron.sudo()._trigger()

    @api.model
    def _luumos_shopify_enqueue_line(
        self, instance, *, direction='outbound',
        res_model=None, res_id=None, external_id=None,
        payload=None, priority=PRIORITY_CRON,
        source_event_id=None, estimated_cost=10,
        trigger_source='manual', queue=None,
    ):
        """Create a work unit on THIS entity's queue, deduplicated.

        The target model IS the routing decision — callers do
        env['luumos.shopify.order.queue.line']._luumos_shopify_enqueue(...). entity_type comes
        from the concrete model's `_luumos_shopify_entity_type`.
        """
        entity_type = self._luumos_shopify_entity_type
        # Hooks enqueue in the triggering user's context (e.g. a salesperson
        # confirming an order who is not a Shopify user). The queue is system
        # infrastructure, so writes run as sudo.
        Line = self.sudo()

        # A TRUTHY source_event_id means the caller handed us a real delivery /
        # event id (a webhook X-Shopify-Webhook-Id, a bulk-op GID, …): each such
        # id names one specific delivery. A FALSY one means this is an auto-keyed
        # re-request (a manual export button, cron, or hook re-syncing a record)
        # with no unique delivery id, so we derive a DETERMINISTIC key from
        # (instance, entity, external_id, res_model#res_id) that is identical for
        # every re-request of the same record. This distinction drives the DONE
        # handling below.
        explicit_event = bool(source_event_id)
        if not source_event_id:
            source_event_id = self._luumos_shopify_make_idempotency_key(
                instance.id, entity_type, external_id, f'{res_model}#{res_id}',
            )
        idempotency_key = self._luumos_shopify_make_idempotency_key(
            instance.id, entity_type, external_id, source_event_id,
        )

        # Find ANY prior line with this idempotency key — the unique constraint
        # `(instance, external_id, source_event_id)` spans ALL states, so we must
        # never create a second line for it while the first still exists.
        existing = Line.search([
            ('luumos_shopify_instance_id', '=', instance.id),
            ('idempotency_key', '=', idempotency_key),
        ], limit=1)
        if existing:
            if existing.state in ('pending', 'claimed', 'in_progress', 'retrying'):
                # Still queued / running → genuine dedup (e.g. webhook retry).
                return existing
            if existing.state == 'done':
                # A DONE line is an IMMUTABLE historical record of completed work
                # and must never be reset/mutated by a re-enqueue (otherwise a
                # manual product export would resurrect the prior done line back
                # to pending, destroying the audit trail of past done queues).
                # Two sub-cases, split on whether this is the same delivery:
                #
                #   • explicit_event → the SAME delivery already ran to completion
                #     (e.g. Shopify redelivers a webhook whose X-Shopify-Webhook-Id
                #     we already handled). Reprocessing would duplicate the effect,
                #     so we DEDUP: return the done line as a no-op. This is what
                #     stops duplicate-webhook storms from ever creating new lines.
                #
                #   • not explicit_event → an auto-keyed re-request (manual export
                #     button, cron, hook). This is genuinely NEW work on an
                #     already-completed record ("export this product again now").
                #     The done line stays as history; we mint a fresh, DISTINCT
                #     source_event_id — the deterministic key would otherwise
                #     collide with the done line on the unique constraint — and
                #     fall through to CREATE a new line. A still-pending re-request
                #     is caught by the non-terminal dedup above, so rapid
                #     double-clicks before completion still collapse onto one line;
                #     only a re-request AFTER completion opens a new line.
                if explicit_event:
                    return existing
                source_event_id = '%s:%s' % (source_event_id, uuid.uuid4().hex)
                idempotency_key = self._luumos_shopify_make_idempotency_key(
                    instance.id, entity_type, external_id, source_event_id,
                )
                # fall through to the collapse/create path below.
            else:
                # Non-done terminal line (dead_letter / cancelled / paused): a
                # FAILED or HELD attempt, NOT a completed record, so re-requesting
                # it touches no success history. For an explicit MANUAL re-request,
                # re-run THIS line — that IS "retry this now". For an automatic
                # re-request the event was already handled, so return a no-op dedup.
                # (Dead-letter / cancelled lines are also user-replayable via the
                # explicit action_luumos_shopify_replay button, whose behaviour is unchanged.)
                if trigger_source == 'manual':
                    revals = {
                        'state': 'pending', 'attempt': 0, 'last_error': False,
                        'next_run_at': fields.Datetime.now(), 'priority': priority,
                    }
                    if payload is not None:
                        revals['payload'] = json.dumps(payload)
                    existing.write(revals)
                return existing

        # Collapse repeated inbound updates for the SAME entity onto the one
        # unprocessed line already queued for it, instead of minting a new line
        # per webhook delivery. Webhooks pass a DISTINCT source_event_id
        # (X-Shopify-Webhook-Id) per delivery, so the exact idempotency-key
        # lookup above never catches successive updates of one order/product/
        # customer — each previously got its own line (the reporter's bug). Here,
        # when an unprocessed line for this (instance, entity, external_id,
        # direction) already exists, we refresh it with the newest body and reuse
        # it, so N updates collapse to a single pending work unit.
        #
        # Only `pending`/`retrying` lines are reused — they are provably not in
        # flight. `claimed`/`in_progress` lines are deliberately excluded: a
        # worker may be mid-process, and mutating its payload/priority underneath
        # it would corrupt that run; we fall through and create a fresh line so
        # the in-flight unit is left untouched (its result still lands, and the
        # newest state rides the new line). `paused` (operator hold) and terminal
        # lines (done/dead_letter/cancelled) are likewise not reused. Only inbound
        # lines with a truthy external_id qualify; cron/bulk lines without an
        # external id keep today's create-per-call behaviour.
        #
        # OUTBOUND, auto-keyed re-requests collapse the same way. The
        # exact-key lookup above can only dedup while the record's FIRST line is
        # still unprocessed: once it is `done`, every later auto-keyed enqueue
        # mints a distinct `K:<uuid>` key, so the lookup keeps finding only the
        # done line and opens a new line each time. A picking that writes the
        # quant twice (reserve, then done) therefore left two queue lines holding
        # the same number. Matched on the RECORD rather than on external_id
        # alone, because one Shopify location carries a line per variant.
        collapse_domain = [
            ('luumos_shopify_instance_id', '=', instance.id),
            ('entity_type', '=', entity_type),
            ('external_id', '=', external_id),
            ('direction', '=', direction),
            ('state', 'in', ('pending', 'retrying')),
        ]
        collapse_outbound = (
            external_id and direction == 'outbound' and not explicit_event
            and res_model and res_id)
        if collapse_outbound:
            # A line keyed "op:..." does its own job (e.g. mark an order paid);
            # an ordinary re-request must not take it over.
            collapse_domain += [('res_model', '=', res_model),
                                ('res_id', '=', res_id),
                                '!', ('source_event_id', '=like', 'op:%')]
        if (external_id and direction == 'inbound') or collapse_outbound:
            collapsible = Line.search(
                collapse_domain, limit=1, order='id asc')
            if collapsible:
                cvals = {
                    # Fresh newest-state work — surface it now, drop the stale
                    # error, and demote a `retrying` line back to `pending` with a
                    # clean attempt counter (its prior failure no longer applies to
                    # this replaced payload).
                    'state': 'pending',
                    'attempt': 0,
                    'last_error': False,
                    'next_run_at': fields.Datetime.now(),
                    # Lower number = more urgent; keep the line at least as urgent
                    # as it already was (never demote a webhook line to cron
                    # priority just because a cron re-enqueued the same entity).
                    'priority': min(collapsible.priority, priority),
                }
                if payload is not None:
                    cvals['payload'] = json.dumps(payload)
                collapsible.write(cvals)
                return collapsible

        if not queue:
            queue = self.env[self._luumos_shopify_header_model].sudo().create({
                'luumos_shopify_instance_id': instance.id,
                'trigger_source': trigger_source,
            })

        return Line.create({
            'luumos_shopify_queue_id': queue.id,
            'luumos_shopify_instance_id': instance.id,
            'entity_type': entity_type,
            'direction': direction,
            'res_model': res_model,
            'res_id': res_id,
            'external_id': external_id,
            'payload': json.dumps(payload) if payload is not None else False,
            'priority': priority,
            'source_event_id': source_event_id,
            'idempotency_key': idempotency_key,
            'estimated_cost': estimated_cost,
            'dedup_window_until': fields.Datetime.now() + timedelta(days=7),
        })

    # ------------------------------------------------------------------ #
    #  State machine                                                      #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_claim(self):
        """Claim runnable lines inside a per-(table, instance) advisory lock.

        The lock key includes self._table so the 9 entity drains for one
        instance don't serialize against each other.
        """
        if not self:
            return self.browse()
        instance_ids = self.mapped('luumos_shopify_instance_id').ids
        claimed = self.browse()
        for instance_id in instance_ids:
            lock_key = self._luumos_shopify_claim_lock_key(self._table, instance_id)
            self.env.cr.execute("SELECT pg_try_advisory_xact_lock(%s)", (lock_key,))
            if not self.env.cr.fetchone()[0]:
                continue
            instance_lines = self.filtered(lambda l: l.luumos_shopify_instance_id.id == instance_id)
            instance_lines.write({'state': 'claimed', 'last_run_at': fields.Datetime.now()})
            # Flush NOW: the UPDATE takes the row locks up front, so a
            # concurrent writer surfaces here, before any line runs — not later
            # inside the first line's savepoint, where the flush sits outside
            # its protection and aborts the whole transaction.
            instance_lines.flush_recordset(['state', 'last_run_at'])
            claimed |= instance_lines
        return claimed

    @staticmethod
    def _luumos_shopify_claim_lock_key(table, instance_id):
        """Advisory lock key for one (table, instance) — the SAME in every worker.

        Python's ``hash()`` of a str is salted per process, so a key built
        from it differed between workers and the lock never excluded another
        worker. A digest is stable everywhere.
        """
        digest = hashlib.sha1(f'luumos_shopify:{table}:instance:{instance_id}'.encode()).hexdigest()
        return int(digest[:8], 16) % (2 ** 31)

    def _luumos_shopify_mark_done(self, result=0):
        """Mark line(s) done, recording actual_cost + a human result summary.

        ``result`` is what the handler returned via ``_luumos_shopify_process``: either
        the ``{'actual_cost': N, 'summary': <str>}`` dict (``summary`` optional)
        or a bare int cost (older handlers / defensive). ``summary`` is stored on
        ``luumos_shopify_result_summary``; when a handler supplies none we synthesise a
        GENERIC "<verb> <entity> <ref>" line so EVERY object type gets something
        visible on the line.

        Building that note must NEVER fail the sync — the whole summary step is
        wrapped, so a summary error degrades to a blank note, never a failed (or
        rolled-back) line. The processing having succeeded matters more than the
        note.
        """
        if isinstance(result, dict):
            actual_cost = int(result.get('actual_cost') or 0)
            summary = result.get('summary')
        else:
            actual_cost = int(result or 0)
            summary = None
        base_vals = {'state': 'done', 'last_error': False, 'actual_cost': actual_cost}
        for line in self:
            vals = dict(base_vals)
            try:
                with self.env.cr.savepoint():
                    vals['luumos_shopify_result_summary'] = summary or line._luumos_shopify_generic_summary()
            except Exception:  # noqa: BLE001 — a summary error must not fail the sync.
                _logger.exception(
                    'shopify_connector_by_luumos: could not build result summary for line %s', line.id,
                )
            line.write(vals)
            line._luumos_shopify_post_record_chatter(
                _('Shopify sync done (%(line)s): %(summary)s') % {
                    'line': line.display_name,
                    'summary': vals.get('luumos_shopify_result_summary') or _('processed'),
                })

    def _luumos_shopify_generic_summary(self):
        """Last-resort human note when a handler supplies no rich summary.

        "<Created|Updated|Exported|Imported> <entity_type> <external_id or
        res_model#res_id>" — so every object type (order / product / stock /
        customer / fulfillment / return / refund / payment / metafield) records
        SOMETHING even when its handler builds no rich diff. Best-effort: the
        caller wraps this so a failure here can never fail the sync.
        """
        self.ensure_one()
        if self.luumos_shopify_operation == 'create':
            verb = 'Created'
        elif self.luumos_shopify_operation == 'update':
            verb = 'Updated'
        else:
            verb = 'Exported' if self.direction == 'outbound' else 'Imported'
        ref = self.external_id or (
            '%s#%s' % (self.res_model, self.res_id)
            if self.res_model and self.res_id else ''
        )
        return ('%s %s %s' % (verb, self.entity_type or 'record', ref)).strip()

    def _luumos_shopify_safe_summary(self, builder):
        """Run a result-summary ``builder`` defensively → str | None.

        A result summary is a cosmetic note; constructing it must NEVER fail the
        actual sync. Any exception raised by ``builder`` is logged and swallowed,
        yielding None so ``_luumos_shopify_mark_done`` falls back to the generic line.
        Handlers call this to wrap their rich-summary construction.
        """
        try:
            return builder() or None
        except Exception:  # noqa: BLE001 — summary building is best-effort.
            _logger.exception(
                'shopify_connector_by_luumos: result-summary builder failed for %s', self._name,
            )
            return None

    def _luumos_shopify_build_field_diffs(self, before, after, labels):
        """Return ``['<label> "old" → "new"', ...]`` for the CHANGED fields.

        The shared old→new diff formatter behind the field-level result
        summaries: the note spells out
        *what changed* — e.g. ``title "Test Product BBB" → "Test Product BB"`` —
        not just "Updated product X". Inbound handlers snapshot the display
        values of the fields their write is about to touch BEFORE the write
        (``before``), snapshot them again AFTER (``after``), and pass both here
        with an ORDERED ``{field: human label}`` map that BOTH selects which
        fields to report and fixes the emit order.

        Only a field present in ``labels`` whose display string actually
        changed produces a line, formatted ``<label> "<old>" → "<new>"``. A
        field absent from a snapshot reads as the empty string, so a value that
        appeared/cleared still diffs. Best-effort: callers run it under
        ``_luumos_shopify_safe_summary`` so a formatting error degrades to the generic
        note rather than failing (or rolling back) the sync.
        """
        diffs = []
        for field, label in (labels or {}).items():
            old = before.get(field, '')
            new = after.get(field, '')
            if old == new:
                continue
            diffs.append('%s "%s" → "%s"' % (label, old, new))
        return diffs

    def _luumos_shopify_mark_retry(self, error_message, retryable=True):
        for line in self:
            new_attempt = line.attempt + 1
            if not retryable or new_attempt >= MAX_ATTEMPTS:
                line.write({
                    'state': 'dead_letter',
                    'attempt': new_attempt,
                    'last_error': error_message,
                })
                if line.luumos_shopify_queue_id:
                    line.luumos_shopify_queue_id.message_post(
                        body=_('Line %s reached dead-letter after %d attempts: %s')
                        % (line.display_name, new_attempt, error_message)
                    )
                line._luumos_shopify_post_record_chatter(
                    _('Shopify sync FAILED (%(line)s) — no further automatic retry '
                      'after %(attempts)d attempt(s). Error: %(error)s. Fix the cause '
                      'and use "Process Now" on the queue line.') % {
                        'line': line.display_name, 'attempts': new_attempt,
                        'error': error_message,
                    })
                continue
            backoff = min(BASE_BACKOFF_SECONDS * (2 ** new_attempt), MAX_BACKOFF_SECONDS)
            jitter = backoff * random.uniform(-0.2, 0.2)
            line.write({
                'state': 'retrying',
                'attempt': new_attempt,
                'last_error': error_message,
                'next_run_at': fields.Datetime.now() + timedelta(seconds=backoff + jitter),
            })
            line._luumos_shopify_post_record_chatter(
                _('Shopify sync attempt %(attempt)d failed (%(line)s), will retry '
                  'automatically. Error: %(error)s') % {
                    'attempt': new_attempt, 'line': line.display_name,
                    'error': error_message,
                })

    # Opt-in per entity: lines that mirror an operator-triggered Odoo action
    # (order removal / replacement) post every outcome — done, retry,
    # dead-letter — on the linked record's chatter, so the operator never has to
    # open the queue to learn what happened. Bulk sync entities (products, stock,
    # orders imports) keep this off: their volume would drown the chatter.
    _luumos_shopify_chatter_linked_record = False

    def _luumos_shopify_chatter_wanted(self):
        """Does THIS line report its outcome on the linked record's chatter?

        Yes when the entity opted in (``_luumos_shopify_chatter_linked_record``) OR the
        line is a MANUAL OUTBOUND request — an operator clicked "Shopify: Sync
        Template / Variant / Stock / Order" on a record and expects the answer
        there (18.0.2.43.0). Manual INBOUND lines (the Manual Operation wizard's
        bulk imports) stay quiet: one note per imported record would drown the
        chatter of thousands of products.
        """
        self.ensure_one()
        # trigger_source lives on the queue header (one header per enqueue call).
        return bool(self._luumos_shopify_chatter_linked_record or (
            self.luumos_shopify_queue_id.trigger_source == 'manual'
            and self.direction == 'outbound'))

    def _luumos_shopify_post_record_chatter(self, body):
        """Best-effort chatter note on the linked Odoo record.

        Posts ``body`` (plain text, escaped by message_post) on
        ``res_model``/``res_id`` when ``_luumos_shopify_chatter_wanted`` and the record is
        a ``mail.thread``. Never raises: the queue outcome is already recorded on
        the line; a chatter failure must not undo it.
        """
        for line in self:
            if not line._luumos_shopify_chatter_wanted():
                continue
            try:
                with self.env.cr.savepoint():
                    if not (line.res_model and line.res_id):
                        continue
                    Model = self.env.get(line.res_model)
                    if Model is None or not hasattr(Model, 'message_post'):
                        continue
                    record = Model.sudo().browse(line.res_id)
                    if not record.exists():
                        continue
                    record.message_post(body=body, message_type='comment',
                                        subtype_xmlid='mail.mt_note')
            except Exception:  # noqa: BLE001 — chatter is best-effort.
                _logger.exception(
                    'shopify_connector_by_luumos: could not post chatter for line %s', line.id)

    def action_luumos_shopify_replay(self):
        for line in self:
            if line.state not in ('dead_letter', 'cancelled'):
                raise UserError(
                    _('Only dead-letter or cancelled lines can be replayed (state: %s).') % line.state
                )
            line.write({'state': 'pending', 'attempt': 0, 'last_error': False,
                        'next_run_at': fields.Datetime.now()})

    def action_luumos_shopify_cancel(self):
        for line in self:
            if line.state in ('done', 'cancelled', 'dead_letter'):
                continue
            line.write({'state': 'cancelled'})

    def action_luumos_shopify_pause(self):
        for line in self:
            if line.state in ('done', 'cancelled', 'dead_letter'):
                continue
            line.write({'state': 'paused'})

    def action_luumos_shopify_resume(self):
        for line in self:
            if line.state != 'paused':
                continue
            line.write({'state': 'pending', 'next_run_at': fields.Datetime.now()})

    def action_luumos_shopify_process_now(self):
        """Process the selected line(s) immediately, on demand.

        The manual counterpart to the drain cron: it runs a line NOW regardless
        of the per-entity sync toggle and the cron schedule (an explicit user
        action is the authorization), mirroring the drain's per-line handling —
        SAVEPOINT isolation, mark-done on success, mark-retry/dead-letter on
        failure. Already-terminal lines are skipped. This is the "process
        manually with a button from the queue" entry point.
        """
        for line in self:
            if line.state in ('done', 'cancelled'):
                continue
            instance = line.luumos_shopify_instance_id
            if instance.state != 'active':
                raise UserError(_(
                    'Store %s is not active — cannot process %s.'
                ) % (instance.display_name, line.display_name))
            try:
                with self.env.cr.savepoint():
                    line.write({'state': 'in_progress'})
                    result = line._luumos_shopify_process()
                    line._luumos_shopify_mark_done(result)
            except NotImplementedError as exc:
                line._luumos_shopify_mark_retry(str(exc), retryable=False)
                self.env['luumos.shopify.log']._luumos_shopify_log(
                    instance, summary='Missing handler', level='critical',
                    message=str(exc), job_line=line,
                )
            except ShopifyAPIError as exc:
                line._luumos_shopify_mark_retry(str(exc), retryable=False)
            except Exception as exc:
                _logger.exception('shopify_connector_by_luumos: manual process failed for %s: %s',
                                  line.display_name, exc)
                line._luumos_shopify_mark_retry(str(exc), retryable=True)
        return True

    # Lines this batch action will actually run. Includes dead_letter (failed)
    # lines — selecting failed queues and processing them is exactly the point of
    # the batch action; a dead_letter line is reset for a fair retry
    # before running (see action_luumos_shopify_process_selected). Only `done` (already
    # succeeded) and `cancelled` (deliberately cancelled — use Replay to revive)
    # are skipped.
    _LUUMOS_SHOPIFY_PROCESSABLE_STATES = (
        'pending', 'claimed', 'in_progress', 'retrying', 'paused', 'dead_letter',
    )

    def action_luumos_shopify_process_selected(self):
        """Process every SELECTED line now — the multi-record "Process Selected".

        Bound to the list-view Action/gear menu (ir.actions.server) so an
        operator can tick several queue lines and drain them in one click. Each
        line is run through ``action_luumos_shopify_process_now`` — the SAME per-line core
        the drain cron uses (SAVEPOINT isolation, mark-done on success,
        mark-retry / dead-letter on failure) — inside its own try/except so one
        failure never aborts the batch; a failed line still records its
        error/state via the normal path. Failed (dead_letter) lines ARE
        processed — reset for a fair retry first; only already-done and
        deliberately-cancelled lines are skipped. Returns a sticky notification
        summarising processed / failed / skipped counts.
        """
        processed = failed = skipped = 0
        for line in self:
            if line.state not in self._LUUMOS_SHOPIFY_PROCESSABLE_STATES:
                skipped += 1
                continue
            # A failed (dead_letter) line has exhausted its retries — reset the
            # counter so this explicit re-process gets a fair run, mirroring
            # action_luumos_shopify_replay.
            if line.state == 'dead_letter':
                line.write({'attempt': 0, 'last_error': False})
            try:
                with self.env.cr.savepoint():
                    # Reuse the single-line manual entry point (which itself mirrors
                    # the cron's SAVEPOINT + state handling). It swallows processing
                    # errors into mark-retry/dead-letter, so the only thing that can
                    # raise here is e.g. an inactive-instance UserError — caught below.
                    line.action_luumos_shopify_process_now()
            except Exception as exc:
                failed += 1
                _logger.exception(
                    'shopify_connector_by_luumos: process-selected failed for %s: %s',
                    line.display_name, exc)
                continue
            # The per-line path set the terminal state: done = success, anything
            # else (retrying / dead_letter / paused) counts as not-processed.
            if line.state == 'done':
                processed += 1
            else:
                failed += 1

        if failed:
            level, title = 'warning', _('Process Selected — completed with errors')
        else:
            level, title = 'success', _('Process Selected — done')
        message = _('%(processed)s processed, %(failed)s failed, %(skipped)s skipped.') % {
            'processed': processed, 'failed': failed, 'skipped': skipped,
        }
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': title,
                'message': message,
                'type': level,
                'sticky': False,
                'next': {'type': 'ir.actions.act_window_close'},
            },
        }

    # ------------------------------------------------------------------ #
    #  Dispatcher (per-direction, overridden per entity)                  #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_process(self):
        """Route a single line to its direction handler.

        Returns the handler RESULT dict, normalised to at least
        ``{'actual_cost': <int-ish>}`` and optionally carrying a ``summary``
        string (a human-readable note of what changed, consumed by
        ``_luumos_shopify_mark_done``). A handler that returns a bare int (or None) is
        tolerated and coerced, so the ``{'actual_cost': N}``-only contract every
        handler already honours keeps working unchanged.
        """
        self.ensure_one()
        if self.direction == 'inbound':
            result = self._process_inbound()
        else:
            result = self._process_outbound()
        if isinstance(result, dict):
            result.setdefault('actual_cost', 0)
            # Link the line to the Odoo record its handler resolved so
            # the queue offers direct record access (Res / Linked Record).
            # Inbound handlers know the record only at process time; without
            # this an inbound line stays unlinked and the external-id fallback
            # can miss (the line carries a GID while the mapping is keyed on the
            # numeric id). Handlers opt in by returning res_model/res_id.
            self._luumos_shopify_stamp_linked_record(
                result.get('res_model'), result.get('res_id'))
            return result
        return {'actual_cost': int(result or 0)}

    def _luumos_shopify_stamp_linked_record(self, res_model, res_id):
        """Persist the Odoo record a handler resolved onto this line.

        Only FILLS a missing link — it never overwrites an authoritative one an
        enqueuing hook already set (outbound lines always carry the exact record
        they export, so their Linked Record must stay that record).
        A no-op when the handler supplied nothing or the line is already linked.
        """
        self.ensure_one()
        if not res_model or not res_id:
            return
        if self.res_model and self.res_id:
            return
        if res_model not in self.env:
            return
        self.write({'res_model': res_model, 'res_id': res_id})

    # ------------------------------------------------------------------ #
    #  Hydrate (thin-webhook vs full-fetch)                                #
    # ------------------------------------------------------------------ #

    # Concrete line models set this True when the thin-webhook body is NOT usable
    # downstream and the full GraphQL entity must always be fetched instead.
    _luumos_shopify_force_full_fetch = False

    def _luumos_shopify_schedule_mail_events(self, order):
        """Have the Shopify emails of ``order`` read into its chatter.

        Bulk lines (backfills, bulk imports) skip it: a historic import is not a
        moment Shopify sent anybody an email.
        """
        self.ensure_one()
        if order and self.priority < PRIORITY_BULK:
            order._luumos_shopify_schedule_mail_events()

    def _luumos_shopify_hydrate(self):
        """Return the full entity for this line as a plain dict.

        The one reusable "thin webhook vs full fetch" path so no handler has
        to re-implement it. Two sources, in priority order:

        1. The webhook payload already carries the whole entity — Shopify
           delivers the full body on most create/update topics. We stash that
           under ``payload['body']`` at enqueue time, so if it's present and
           truthy we parse and return it (no network, no cost).
        2. Otherwise we only have ``self.external_id`` (a Shopify GID), e.g.
           for cron- or bulk-generated lines. We fetch the entity by GID via
           GraphQL, delegating the actual (query, variables) to the concrete
           line model's ``_luumos_shopify_hydrate_query()`` hook, and unwrap the single
           root object from ``response['data']``.

        Returns the parsed entity dict. Raises ValueError when the line has
        neither a usable payload body nor an external_id to fetch from.
        """
        self.ensure_one()

        # 1) Payload-present path — full entity already in the webhook body.
        #    Skipped when the model demands the full GraphQL shape
        #    (_luumos_shopify_force_full_fetch): a webhook's REST snake_case body would
        #    misparse downstream (e.g. orders — see the order line model).
        if self.payload and not self._luumos_shopify_force_full_fetch:
            try:
                payload = json.loads(self.payload)
            except ValueError:
                payload = None
            body = (payload or {}).get('body') if isinstance(payload, dict) else None
            if body:
                return body

        # 2) Full-fetch path — resolve the entity by GID over GraphQL.
        if not self.external_id:
            raise ValueError(
                '%s: cannot hydrate — line has neither a payload body nor an '
                'external_id to fetch from.' % self._name
            )
        query, variables = self._luumos_shopify_hydrate_query()
        client = self.luumos_shopify_instance_id._luumos_shopify_get_client()
        response = client.execute(query, variables)
        data = response.get('data') or {}
        # Single-root queries (product/customer/order by id) return exactly one
        # top-level key; return that object so callers get the entity directly.
        if len(data) == 1:
            return next(iter(data.values())) or {}
        return data

    def _luumos_shopify_hydrate_query(self):
        """Return ``(query, variables)`` used to fetch this entity by GID.

        Overridden by each concrete line model, which imports its query string
        from ``services/graphql_ops/<entity>.py``. The base has no entity, so
        it raises with a clear message pointing at the missing override.
        """
        raise NotImplementedError(
            '%s: _luumos_shopify_hydrate_query() not implemented. Override it to return '
            '(query, variables) fetching this entity by self.external_id (GID).'
            % self._name
        )

    def _process_inbound(self):
        """Override in the concrete model. Default = not implemented."""
        raise NotImplementedError(
            f'{self._name}: inbound processing not implemented.'
        )

    def _process_outbound(self):
        """Override in the concrete model. Default = not implemented."""
        raise NotImplementedError(
            f'{self._name}: outbound processing not implemented.'
        )

    # ------------------------------------------------------------------ #
    #  Drain (per-entity cron) + housekeeping                             #
    # ------------------------------------------------------------------ #

    @api.model
    def _luumos_shopify_drain_gate_domain(self):
        """Which lines the global sync toggle lets the drain run.

        ``None`` = none (the toggle is off), ``[]`` = all of them. With
        ``_luumos_shopify_toggle_gates_inbound_only``, a toggle that is off still lets
        the outbound lines through.
        """
        if not self._luumos_shopify_sync_param:
            return []
        Param = self.env['ir.config_parameter'].sudo()
        if Param.get_param(self._luumos_shopify_sync_param):
            return []
        if self._luumos_shopify_toggle_gates_inbound_only:
            return [('direction', '=', 'outbound')]
        return None

    @api.model
    def _luumos_shopify_cron_drain(self, batch_size=50):
        """Drain this entity's pending/retrying lines.

        Gated by the global sync toggle (`_luumos_shopify_sync_param`) — flipping a
        sync off in Settings stops processing even for already-queued lines,
        except the outbound lines of a queue whose toggle gates only the
        inbound side (`_luumos_shopify_drain_gate_domain`).
        Each line runs in a SAVEPOINT so one failure doesn't roll back the batch.
        """
        # Cron-stall watchdog + statement-timeout hardening (luumos_shopify_cron_health).
        # Bound every statement on this cursor first, so even a Postgres lock
        # wait can't freeze the worker for days, then ride the drain with the watchdog tick so it survives its
        # own cron hanging — one enabled drain reports another's stall.
        luumos_shopify_apply_statement_timeout(self.env.cr, self.env)
        self.env['luumos.shopify.instance']._luumos_shopify_watchdog_tick()

        gate = self._luumos_shopify_drain_gate_domain()
        if gate is None:
            return

        runnable = self.search(gate + [
            ('state', 'in', ['pending', 'retrying']),
            ('next_run_at', '<=', fields.Datetime.now()),
        ], limit=batch_size, order='priority asc, next_run_at asc, id asc')
        if not runnable:
            return

        try:
            claimed = runnable._luumos_shopify_claim()
        except PG_CONCURRENCY_EXCEPTIONS_TO_RETRY as exc:
            # Another transaction touched these lines since this run read them.
            # Nothing has run yet: drop this run, the next one picks them up.
            self.env.cr.rollback()
            _logger.warning('shopify_connector_by_luumos: %s claim hit a concurrent update (%s) — '
                            'this run stops, the lines run on the next one.',
                            self._name, exc)
            return
        if not claimed:
            _logger.info('shopify_connector_by_luumos: %s no claimable lines (lock held elsewhere)', self._name)
            return

        for index, line in enumerate(claimed):
            instance = line.luumos_shopify_instance_id
            if instance.state != 'active':
                line.write({'state': 'paused'})
                continue
            if instance.luumos_shopify_currently_available < line.estimated_cost:
                wait = max(1.0, (line.estimated_cost - instance.luumos_shopify_currently_available)
                           / max(1.0, instance.luumos_shopify_restore_rate))
                line.write({'state': 'pending',
                            'next_run_at': fields.Datetime.now() + timedelta(seconds=min(60.0, wait + 0.5))})
                continue
            try:
                with self.env.cr.savepoint():
                    line.write({'state': 'in_progress'})
                    result = line._luumos_shopify_process()
                    line._luumos_shopify_mark_done(result)
            except NotImplementedError as exc:
                line._luumos_shopify_mark_retry(str(exc), retryable=False)
                self.env['luumos.shopify.log']._luumos_shopify_log(
                    instance, summary='Missing handler', level='critical',
                    message=str(exc), job_line=line,
                )
            except ShopifyAPIError as exc:
                # Non-transient Shopify error (validation / 4xx / userError):
                # retrying won't fix it, so dead-letter immediately instead of
                # burning MAX_ATTEMPTS. ShopifyTransientError / ShopifyThrottledError
                # are separate classes and still fall through to the retry branch.
                line._luumos_shopify_mark_retry(str(exc), retryable=False)
            except LUUMOS_SHOPIFY_DRAIN_CONFLICTS as exc:
                # Another transaction changed a row this line needs. This
                # transaction's snapshot can never write that row, so the lines
                # after it would fail the same way: retry this one, hand the
                # rest back to pending and stop. What already ran is kept.
                # The savepoint is already rolled back, so the transaction is
                # usable again even when the line ran on aborted.
                _logger.warning('shopify_connector_by_luumos: %s line %s hit a concurrent update (%s) — '
                                'it retries, the rest of the batch runs on the next run.',
                                self._name, line.display_name, exc)
                self._luumos_shopify_drain_stop(line, claimed[index + 1:], exc)
                return
            except Exception as exc:
                _logger.exception('shopify_connector_by_luumos: %s line %s failed (attempt %d): %s',
                                  self._name, line.display_name, line.attempt + 1, exc)
                try:
                    with self.env.cr.savepoint():
                        line._luumos_shopify_mark_retry(str(exc), retryable=True)
                except Exception:
                    # The transaction itself is gone (the failure aborted it):
                    # nothing more can run or be recorded in it. Roll it back so
                    # the run ends cleanly; every line of it runs again next time.
                    _logger.exception('shopify_connector_by_luumos: failed to mark retry on line %s — '
                                      'rolling this run back.', line.id)
                    self.env.cr.rollback()
                    return

    def _luumos_shopify_drain_stop(self, line, rest, exc):
        """Retry ``line`` and hand the unprocessed ``rest`` back to pending.

        Returns False when even that fails — the transaction is aborted — in
        which case the run is rolled back: its claims are undone with it, so no
        line is left stuck in ``claimed``.
        """
        try:
            with self.env.cr.savepoint():
                line._luumos_shopify_mark_retry(str(exc), retryable=True)
                if rest:
                    rest.write({'state': 'pending'})
            return True
        except Exception:
            _logger.exception('shopify_connector_by_luumos: could not hand back the batch after a '
                              'concurrent update — rolling this run back.')
            self.env.cr.rollback()
            return False

    @api.model
    def _luumos_shopify_retention_days(self):
        """Days a finished line is kept: this queue's own parameter when someone
        set one, else the retention of Settings, which applies to every queue."""
        Param = self.env['ir.config_parameter'].sudo()
        for key in (self._luumos_shopify_purge_param,
                    'shopify_connector_by_luumos.queue_retention_days'):
            raw = Param.get_param(key) if key else False
            if raw in (False, None, ''):
                continue
            try:
                return max(int(raw), 0)
            except (TypeError, ValueError):
                _logger.warning('shopify_connector_by_luumos: %s is %r, not a number of days.',
                                key, raw)
        return 0

    @api.model
    def _luumos_shopify_cron_purge_done(self):
        """Delete this entity's `done` lines older than its retention window."""
        Param = self.env['ir.config_parameter'].sudo()
        if not Param.get_param('shopify_connector_by_luumos.is_queue_delete'):
            return
        days = self._luumos_shopify_retention_days()
        if not days:
            return
        cutoff = fields.Datetime.now() - timedelta(days=days)
        stale = self.search([('state', '=', 'done'), ('create_date', '<', cutoff)],
                            limit=500, order='create_date asc')
        if stale:
            _logger.info('shopify_connector_by_luumos: purging %d done lines from %s (>%d days)',
                         len(stale), self._name, days)
            stale.unlink()

    @api.model
    def _luumos_shopify_cron_gc_dedup(self):
        """Clear expired dedup-window keys so the unique index stays small."""
        cutoff = fields.Datetime.now()
        stale = self.search([('state', '=', 'done'), ('dedup_window_until', '<', cutoff)], limit=2000)
        if stale:
            stale.write({'source_event_id': False, 'dedup_window_until': False})
