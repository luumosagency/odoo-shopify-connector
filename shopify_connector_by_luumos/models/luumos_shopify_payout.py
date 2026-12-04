# -*- coding: utf-8 -*-
"""Shopify Payments payout import + bank reconciliation.

Payouts are read through:

* the GraphQL transport (``services/graphql_ops/payout.py``), and
* **native** ``account.bank.statement`` / ``account.bank.statement.line``
  records rather than custom bank-line fields.

Two models:

* ``luumos.shopify.payout`` — one Shopify payout (a deposit to the merchant's bank). Holds
  its transaction lines, the generated ``account.bank.statement``, and a small
  state machine (draft → generated → processed).
* ``luumos.shopify.payout.transaction`` — one balance transaction (charge / refund /
  adjustment / dispute / fee) inside a payout.

Business rules:

1. **Idempotency** — a payout is keyed by its Shopify id through
   ``luumos.shopify.external.id`` ('payout'); re-importing never duplicates it.
2. **Fee synthesis** — Shopify does not emit a transaction line for its fees;
   one "fees" line is synthesised from the GraphQL ``summary`` money bags.
3. **Order resolution** — each charge/refund line resolves to a ``sale.order``.
   GraphQL gives us the order
   GID (``associatedOrder.id``) so we resolve through ``luumos.shopify.external.id``
   ('order') directly, falling back to the sale.order Shopify-GID column.
4. **Statement generation** — one ``account.bank.statement`` per payout on the
   configured settlement journal, one statement line per transaction, dated on
   the payout issue date. A final line for the net payout/withdrawal balances
   the statement to the deposited ``net`` amount, leaving a payout counter-line
   for manual/rule reconciliation.
5. **Reconciliation** — best-effort auto-match of each charge/refund statement
   line against the source order's **posted** invoice/refund. See
   ``process_bank_statement`` for what is matched automatically and what is
   left to the accountant.

Activation: this is **cron-driven**, not queue-driven — a payout import is a
periodic pull spanning many orders, not a per-webhook work unit, so it does not
fit the one-entity-per-line queue model. ``luumos.shopify.payment.queue`` is wired to
delegate to :meth:`_luumos_shopify_import_payouts` so a payment line CAN kick an import,
but the primary trigger is the cron.
"""
import logging
from datetime import timedelta

from odoo import _, api, fields, models
from odoo.exceptions import UserError
from odoo.tools import float_compare, float_is_zero

from ..services.graphql_ops.payout import PAYOUT_LIST, PAYOUT_TRANSACTIONS
from ..services.shopify_datetime import luumos_shopify_parse_date

_logger = logging.getLogger(__name__)

# GraphQL PayoutStatus enum → our lowercase selection.
_PAYOUT_STATUS = {
    'SCHEDULED': 'scheduled',
    'IN_TRANSIT': 'in_transit',
    'PAID': 'paid',
    'FAILED': 'failed',
    'CANCELED': 'cancelled',
    'CANCELLED': 'cancelled',
}

# GraphQL BalanceTransaction `type` (BalanceTransactionType enum) → our selection.
# The enum is UPPER_SNAKE on GraphQL; the selection keeps lowercase values so
# downstream rules (charge/refund) read naturally.
_TXN_TYPE = {
    'CHARGE': 'charge',
    'REFUND': 'refund',
    'DISPUTE': 'dispute',
    'RESERVE': 'reserve',
    'ADJUSTMENT': 'adjustment',
    'CREDIT': 'credit',
    'DEBIT': 'debit',
    'PAYOUT': 'payout',
    'PAYOUT_FAILURE': 'payout_failure',
    'PAYOUT_CANCELLATION': 'payout_cancellation',
    'TRANSFER': 'payout',            # balance→bank transfer == the payout line
    'PAYMENT_REFUND': 'payment_refund',
    'ANOMALY_CREDIT': 'credit',
    'ANOMALY_CREDIT_REVERSAL': 'debit',
    'ANOMALY_DEBIT': 'debit',
    'ANOMALY_DEBIT_REVERSAL': 'credit',
    'SHOPIFY_COLLECTIVE_DEBIT': 'debit',
    'SHOPIFY_COLLECTIVE_DEBIT_REVERSAL': 'shopify_collective_debit_reversal',
    'SHOPIFY_SOURCE_ADJUSTMENT': 'adjustment',
}

# Transaction types whose statement lines we try to auto-reconcile against an
# order invoice/refund. Everything else needs a manual/rule counterpart account.
_ORDER_LINKED_TYPES = ('charge', 'refund', 'payment_refund')

_SETTLEMENT_JOURNAL_PARAM = 'shopify_connector_by_luumos.settlement_journal_id'


class LuumosShopifyPayout(models.Model):
    _name = 'luumos.shopify.payout'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _description = 'Shopify Payout'
    _order = 'payout_date desc, id desc'

    name = fields.Char(required=True, default=lambda self: _('New'), copy=False, tracking=True)
    luumos_shopify_instance_id = fields.Many2one(
        'luumos.shopify.instance', string='Instance', required=True, ondelete='cascade', index=True,
    )
    external_id = fields.Char(
        string='Payout GID', index=True, copy=False,
        help='Shopify ShopifyPaymentsPayout GID (gid://shopify/ShopifyPaymentsPayout/<n>).',
    )
    payout_reference_id = fields.Char(
        string='Payout Reference ID', index=True, copy=False,
        help='The numeric legacyResourceId of the payout (used for the '
             'balanceTransactions "payout_id:<n>" filter).',
    )
    payout_date = fields.Date(help='The date the payout was issued.')
    currency_id = fields.Many2one('res.currency', string='Currency')
    amount = fields.Monetary(
        string='Net Amount', currency_field='currency_id',
        help='The net amount deposited to the bank for this payout.',
    )
    payout_status = fields.Selection([
        ('scheduled', 'Scheduled'),
        ('in_transit', 'In Transit'),
        ('paid', 'Paid'),
        ('failed', 'Failed'),
        ('cancelled', 'Cancelled'),
    ], tracking=True)
    transaction_type = fields.Char(help='Payout direction (deposit / withdrawal).')

    transaction_ids = fields.One2many(
        'luumos.shopify.payout.transaction', 'payout_id', string='Transactions',
    )
    statement_id = fields.Many2one(
        'account.bank.statement', string='Bank Statement', copy=False, ondelete='set null',
    )
    state = fields.Selection([
        ('draft', 'Draft'),
        ('generated', 'Generated'),
        ('partially_processed', 'Partially Processed'),
        ('processed', 'Processed'),
    ], default='draft', tracking=True, copy=False)

    line_count = fields.Integer(compute='_compute_counts')
    reconciled_count = fields.Integer(compute='_compute_counts')

    _sql_constraints = [
        ('luumos_shopify_payout_ref_uniq',
         'unique(luumos_shopify_instance_id, payout_reference_id)',
         'This payout is already imported for this instance.'),
    ]

    @api.depends('transaction_ids.is_reconciled')
    def _compute_counts(self):
        for payout in self:
            payout.line_count = len(payout.transaction_ids)
            payout.reconciled_count = len(
                payout.transaction_ids.filtered('is_reconciled'))

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if vals.get('name', _('New')) == _('New'):
                vals['name'] = self.env['ir.sequence'].next_by_code(
                    'luumos.shopify.payout') or _('New')
        return super().create(vals_list)

    # ------------------------------------------------------------------ #
    #  Import (GraphQL)                                                   #
    # ------------------------------------------------------------------ #

    @api.model
    def _luumos_shopify_import_payouts(self, instance=None, days=30, auto_generate=True):
        """Import Shopify Payments payouts for one or all active instances.

        Cron entry point. For each
        instance, fetch payouts issued in the last ``days`` days, create/refresh
        each payout + its transactions idempotently, and — when
        ``auto_generate`` — generate its bank statement.

        Returns the recordset of imported/refreshed payouts.
        """
        if instance is None:
            instance = self.env['luumos.shopify.instance'].search([('state', '=', 'active')])
        imported = self.browse()
        for inst in instance:
            try:
                with self.env.cr.savepoint():
                    imported |= self._luumos_shopify_import_payouts_for_instance(
                        inst, days=days, auto_generate=auto_generate)
            except Exception as exc:  # never let one shop abort the cron sweep
                _logger.exception(
                    'shopify_connector_by_luumos: payout import failed for instance %s: %s',
                    inst.name, exc)
                if 'luumos.shopify.log' in self.env:
                    self.env['luumos.shopify.log']._luumos_shopify_log(
                        inst, summary='Payout import failed', level='error',
                        message=str(exc))
        return imported

    def _luumos_shopify_import_payouts_for_instance(self, instance, days=30, auto_generate=True):
        """Fetch + persist payouts for a single instance. Returns recordset."""
        client = instance._luumos_shopify_get_client()
        since = fields.Date.context_today(self) - timedelta(days=days)
        # Shopify search syntax on the payouts field: only settled (paid) payouts
        # produce a real bank deposit worth reconciling. issued_at bounds the
        # window.
        query = 'status:paid issued_at:>=%s' % since.isoformat()

        payouts = self.browse()
        for node in self._luumos_shopify_paginate(
                client, PAYOUT_LIST, 'payouts', variables={'query': query}):
            payout = self._luumos_shopify_upsert_payout(instance, node)
            if payout:
                payouts |= payout
                self._luumos_shopify_import_transactions(client, payout)

        if auto_generate:
            for payout in payouts:
                if payout.state == 'draft':
                    payout.generate_bank_statement()
        return payouts

    def _luumos_shopify_upsert_payout(self, instance, node):
        """Create or refresh one luumos.shopify.payout from a GraphQL payout node."""
        Mapper = self.env['luumos.shopify.external.id'].sudo()
        gid = node.get('id')
        ref = node.get('legacyResourceId') or (
            gid.rsplit('/', 1)[-1] if gid else False)
        if not ref:
            _logger.info('shopify_connector_by_luumos: payout node without id — skipped: %s', node)
            return self.browse()

        net = (node.get('net') or {})
        currency = self._luumos_shopify_resolve_currency(net.get('currencyCode'))
        vals = {
            'luumos_shopify_instance_id': instance.id,
            'external_id': gid,
            'payout_reference_id': str(ref),
            'payout_date': self._luumos_shopify_parse_date(node.get('issuedAt')),
            'payout_status': _PAYOUT_STATUS.get(node.get('status'), False),
            'transaction_type': (node.get('transactionType') or '').lower() or False,
            'amount': self._luumos_shopify_to_float(net.get('amount')),
            'currency_id': currency.id if currency else False,
        }

        payout = Mapper._luumos_shopify_resolve(instance, 'payout', gid)
        if not payout:
            payout = self.search([
                ('luumos_shopify_instance_id', '=', instance.id),
                ('payout_reference_id', '=', str(ref)),
            ], limit=1)
        if payout:
            # Only refresh header metadata for a not-yet-generated payout; never
            # rewrite one whose statement already exists.
            if payout.state == 'draft':
                payout.write(vals)
        else:
            payout = self.create(vals)
        Mapper._luumos_shopify_set(instance, payout, 'payout', gid)

        # Stash the summary money bags so we can synthesise the fee line without
        # a second fetch.
        payout._luumos_shopify_summary_cache = node.get('summary') or {}
        return payout

    def _luumos_shopify_import_transactions(self, client, payout):
        """Fetch balance transactions for a payout + synthesise the fee line.

        Idempotent: existing transaction lines (keyed by external_id) are left
        alone; only new ones are created. Never touches a payout whose statement
        is already generated.
        """
        if payout.state != 'draft':
            return
        Txn = self.env['luumos.shopify.payout.transaction'].sudo()
        existing = set(payout.transaction_ids.mapped('external_id'))
        query = 'payout_id:%s' % payout.payout_reference_id

        for node in self._luumos_shopify_paginate(
                client, PAYOUT_TRANSACTIONS, 'balanceTransactions',
                variables={'query': query}):
            gid = node.get('id')
            if gid and gid in existing:
                continue
            Txn.create(payout._luumos_shopify_transaction_vals(node))
            if gid:
                existing.add(gid)

        # Synthesise a single "fees" line from the payout summary (Shopify does
        # not emit a per-fee transaction). Sum charge + refund + adjustment fees.
        summary = getattr(payout, '_luumos_shopify_summary_cache', None) or {}
        fees = sum(self._luumos_shopify_to_float((summary.get(k) or {}).get('amount'))
                   for k in ('chargesFee', 'refundsFee', 'adjustmentsFee',
                             'reservedFundsFee', 'retriedPayoutsFee'))
        if not float_is_zero(fees, precision_digits=2) and 'fees' not in \
                payout.transaction_ids.mapped('transaction_type'):
            Txn.create({
                'payout_id': payout.id,
                'transaction_type': 'fees',
                'amount': -fees,          # fees reduce the deposit
                'fee': 0.0,
                'net_amount': -fees,
                'currency_id': payout.currency_id.id,
            })

    def _luumos_shopify_transaction_vals(self, node):
        """Map a GraphQL balanceTransaction node → luumos.shopify.payout.transaction vals."""
        self.ensure_one()
        Mapper = self.env['luumos.shopify.external.id'].sudo()
        amount = self._luumos_shopify_to_float((node.get('amount') or {}).get('amount'))
        fee = self._luumos_shopify_to_float((node.get('fee') or {}).get('amount'))
        net = self._luumos_shopify_to_float((node.get('net') or {}).get('amount'))
        currency = self._luumos_shopify_resolve_currency(
            (node.get('amount') or {}).get('currencyCode'))

        order = self.browse()
        assoc = node.get('associatedOrder') or {}
        order_gid = assoc.get('id')
        if order_gid:
            order = Mapper._luumos_shopify_resolve(self.luumos_shopify_instance_id, 'order', order_gid)
            if not order:
                order = self.env['sale.order'].sudo().search([
                    ('luumos_shopify_instance_id', '=', self.luumos_shopify_instance_id.id),
                    ('luumos_shopify_external_id', '=', order_gid),
                ], limit=1)

        return {
            'payout_id': self.id,
            'external_id': node.get('id'),
            'source_id': node.get('sourceId') and str(node.get('sourceId')),
            'source_order_gid': order_gid or False,
            'source_type': (node.get('sourceType') or '').lower() or False,
            'transaction_type': _TXN_TYPE.get(node.get('type'), False)
            or ((node.get('type') or '').lower() or False),
            'amount': amount,
            'fee': fee,
            'net_amount': net,
            'order_id': order.id if order else False,
            'currency_id': currency.id if currency else self.currency_id.id,
        }

    # ------------------------------------------------------------------ #
    #  Bank statement generation                                          #
    # ------------------------------------------------------------------ #

    def generate_bank_statement(self):
        """Create an account.bank.statement + one line per transaction.

        The statement lives on the configured settlement journal; each line is dated
        on the payout issue date and carries the transaction amount. Charge /
        refund lines are stamped with their source order + partner so
        :meth:`process_bank_statement` can auto-reconcile them.
        """
        self.ensure_one()
        journal = self._luumos_shopify_settlement_journal()
        self._luumos_shopify_check_currency(journal)

        if self.statement_id:
            raise UserError(_('Payout %s already has a bank statement.') % self.name)

        StatementLine = self.env['account.bank.statement.line'].sudo()
        Partner = self.env['res.partner'].sudo()

        line_cmds = []
        for txn in self.transaction_ids:
            if float_is_zero(txn.amount, precision_digits=2):
                continue
            partner = False
            if txn.order_id:
                partner = Partner._find_accounting_partner(txn.order_id.partner_id)
            ref = self._luumos_shopify_statement_line_ref(txn)
            line = StatementLine.create({
                'journal_id': journal.id,
                'date': self.payout_date or fields.Date.context_today(self),
                'payment_ref': ref,
                'amount': txn.amount,
                'partner_id': partner.id if partner else False,
            })
            txn.statement_line_id = line.id
            line_cmds.append(line.id)

        # Group the freshly-created lines into a single statement so they read as
        # one deposit (native statement lines can exist without a statement, but
        # grouping gives one statement per payout).
        statement = False
        if line_cmds:
            statement = self.env['account.bank.statement'].sudo().create({
                'name': self.name,
                'journal_id': journal.id,
                'line_ids': [(6, 0, line_cmds)],
            })
        self.write({
            'statement_id': statement.id if statement else False,
            'state': 'generated',
        })
        return True

    def _luumos_shopify_statement_line_ref(self, txn):
        """Human-readable payment_ref for a statement line."""
        if txn.transaction_type in _ORDER_LINKED_TYPES and txn.order_id:
            return '%s_%s/%s' % (
                txn.transaction_type, txn.order_id.name, txn.external_id or '')
        base = txn.transaction_type or 'transaction'
        return '%s/%s' % (base, txn.external_id or self.payout_reference_id or '')

    # ------------------------------------------------------------------ #
    #  Reconciliation                                                     #
    # ------------------------------------------------------------------ #

    def process_bank_statement(self):
        """Best-effort auto-reconcile the payout's statement lines.

        Deliberately conservative — a wrong match is worse than no match:

        * For each charge / refund line with a resolved order, find the order's
          **posted** invoice (out_invoice) or refund (out_refund) whose total
          matches the line amount, then reconcile the statement line against the
          receivable move lines of that invoice via the native suspense-line
          ``reconcile()`` path (see ``_luumos_shopify_reconcile_order_line``).
        * Lines with no confident single match are LEFT unreconciled for the
          accountant, with a chatter note.
        * Non-order lines (fees / payout / adjustment) are NOT auto-reconciled
          here — they need a counterpart account per transaction type, which in
          this module is a manual step / bank-reconciliation-model rule.

        Returns True. Sets state to processed / partially_processed.
        """
        self.ensure_one()
        if not self.statement_id:
            raise UserError(_('Generate the bank statement before processing.'))

        notes = []
        for txn in self.transaction_ids:
            line = txn.statement_line_id
            if not line or line.is_reconciled:
                continue
            if txn.transaction_type not in _ORDER_LINKED_TYPES:
                continue
            try:
                with self.env.cr.savepoint():
                    matched = self._luumos_shopify_reconcile_order_line(txn)
                    if not matched:
                        notes.append(_('%s: no confident invoice/refund match — '
                                       'left for manual reconciliation.')
                                     % (line.payment_ref or txn.external_id))
            except Exception as exc:
                _logger.exception(
                    'shopify_connector_by_luumos: reconcile failed for payout line %s: %s',
                    txn.external_id, exc)
                notes.append(_('%s: reconciliation error: %s')
                             % (line.payment_ref or txn.external_id, exc))

        remaining = self.statement_id.line_ids.filtered(lambda l: not l.is_reconciled)
        self.state = 'partially_processed' if remaining else 'processed'
        if notes:
            self.message_post(body='<br/>'.join(notes))
        return True

    def _luumos_shopify_reconcile_order_line(self, txn):
        """Reconcile one charge/refund statement line against its order's move.

        Returns True if reconciled, False if no confident single match.

        Edition-independent native path (no enterprise bank.rec.widget): a bank
        statement line's ``move_id`` carries a liquidity line + a *suspense*
        counterpart line. We (1) re-point the suspense line's account to the
        invoice's receivable account, then (2) ``reconcile()`` it against the
        invoice's open receivable move line. When amounts match exactly this
        fully reconciles the statement line (``is_reconciled`` flips True).

        Match rule (conservative): exactly ONE posted invoice
        (charge → out_invoice) / refund (refund → out_refund) on the source
        order whose total equals the line amount. Any ambiguity → leave manual.
        """
        line = txn.statement_line_id
        order = txn.order_id
        if not order:
            return False

        is_refund = txn.transaction_type in ('refund', 'payment_refund')
        move_type = 'out_refund' if is_refund else 'out_invoice'
        target = abs(txn.amount)

        invoices = order.invoice_ids.filtered(
            lambda m: m.state == 'posted' and m.move_type == move_type
            and float_compare(m.amount_total, target, precision_digits=2) == 0)
        if len(invoices) != 1:
            return False

        receivable = invoices.line_ids.filtered(
            lambda l: l.account_id.account_type == 'asset_receivable'
            and not l.reconciled)
        if len(receivable) != 1:
            return False

        # Re-point the statement line's suspense counterpart to the receivable
        # account, then reconcile it with the invoice's receivable line.
        _liquidity, suspense, _other = line._seek_for_lines()
        if len(suspense) != 1:
            return False
        suspense.write({'account_id': receivable.account_id.id})
        (suspense + receivable).reconcile()
        return line.is_reconciled

    # ------------------------------------------------------------------ #
    #  Cron: auto-process generated statements                            #
    # ------------------------------------------------------------------ #

    @api.model
    def _luumos_shopify_cron_process_statements(self):
        """Reconcile generated-but-unprocessed payout statements (cron)."""
        pending = self.search([
            ('state', 'in', ('generated', 'partially_processed')),
            ('statement_id', '!=', False),
        ], order='payout_date asc')
        for payout in pending:
            try:
                payout.process_bank_statement()
                self.env.cr.commit()
            except Exception as exc:
                self.env.cr.rollback()
                _logger.exception(
                    'shopify_connector_by_luumos: auto-process payout %s failed: %s',
                    payout.name, exc)

    # ------------------------------------------------------------------ #
    #  Config + helpers                                                   #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_settlement_journal(self):
        """Return the configured settlement (bank) journal or raise."""
        Param = self.env['ir.config_parameter'].sudo()
        journal_id = Param.get_param(_SETTLEMENT_JOURNAL_PARAM)
        journal = self.env['account.journal'].browse(int(journal_id)) \
            if journal_id and str(journal_id).isdigit() else False
        if not journal or not journal.exists():
            raise UserError(_(
                'No Shopify settlement journal configured. Set it in '
                'Settings → Shopify Connector (Payout settlement journal).'))
        return journal

    def _luumos_shopify_check_currency(self, journal):
        """Guard: payout currency must match the journal/company currency."""
        self.ensure_one()
        if not self.currency_id:
            return
        journal_currency = journal.currency_id or journal.company_id.currency_id
        if journal_currency and journal_currency != self.currency_id:
            raise UserError(_(
                'Payout %(payout)s is in %(pcur)s but the settlement journal is '
                'in %(jcur)s. They must match.',
                payout=self.name, pcur=self.currency_id.name,
                jcur=journal_currency.name))

    def _luumos_shopify_resolve_currency(self, code):
        if not code:
            return self.env['res.currency']
        return self.env['res.currency'].with_context(active_test=False).search(
            [('name', '=', code)], limit=1)

    @staticmethod
    def _luumos_shopify_to_float(value):
        try:
            return float(value) if value not in (None, '') else 0.0
        except (TypeError, ValueError):
            return 0.0

    @staticmethod
    def _luumos_shopify_parse_date(value):
        """Parse a Shopify ISO-8601 datetime → date, or False.

        Delegates to the shared parser — see the note there. The
        inline version could not parse a `T` separator, and then called
        `.date()` on the False it had just produced.
        """
        return luumos_shopify_parse_date(value)

    def _luumos_shopify_paginate(self, client, query, connection_key, variables=None,
                        page_size=100, max_pages=200):
        """Yield every node of a ``shopifyPaymentsAccount.<connection_key>``
        cursor-paginated connection. Stops at ``max_pages`` as a safety bound.
        """
        variables = dict(variables or {})
        after = None
        for _page in range(max_pages):
            page_vars = dict(variables, first=page_size, after=after)
            response = client.execute(query, page_vars)
            account = (response.get('data') or {}).get('shopifyPaymentsAccount') or {}
            connection = account.get(connection_key) or {}
            for node in (connection.get('nodes') or []):
                yield node
            page_info = connection.get('pageInfo') or {}
            if not page_info.get('hasNextPage'):
                break
            after = page_info.get('endCursor')
            if not after:
                break


class LuumosShopifyPayoutTransaction(models.Model):
    _name = 'luumos.shopify.payout.transaction'
    _description = 'Shopify Payout Transaction'
    _order = 'payout_id, id'
    _rec_name = 'external_id'

    payout_id = fields.Many2one(
        'luumos.shopify.payout', string='Payout', required=True, ondelete='cascade', index=True,
    )
    luumos_shopify_instance_id = fields.Many2one(
        related='payout_id.luumos_shopify_instance_id', store=True, index=True,
    )
    external_id = fields.Char(
        string='Transaction GID', index=True,
        help='Shopify ShopifyPaymentsBalanceTransaction GID.',
    )
    source_id = fields.Char(help='Id of the resource that led to the transaction.')
    source_order_gid = fields.Char(help='GID of the source order, when any.')
    source_type = fields.Char(help='charge / refund / adjustment / dispute / …')
    transaction_type = fields.Selection([
        ('charge', 'Charge'),
        ('refund', 'Refund'),
        ('dispute', 'Dispute'),
        ('reserve', 'Reserve'),
        ('adjustment', 'Adjustment'),
        ('credit', 'Credit'),
        ('debit', 'Debit'),
        ('payout', 'Payout'),
        ('payout_failure', 'Payout Failure'),
        ('payout_cancellation', 'Payout Cancellation'),
        ('fees', 'Fees'),
        ('payment_refund', 'Payment Refund'),
        ('shopify_collective_debit_reversal', 'Shopify Collective Debit Reversal'),
    ], string='Balance Transaction Type')
    currency_id = fields.Many2one('res.currency', string='Currency')
    amount = fields.Monetary(currency_field='currency_id',
                             help='Gross amount of the transaction.')
    fee = fields.Monetary(currency_field='currency_id',
                          help='Fees deducted from the transaction amount.')
    net_amount = fields.Monetary(currency_field='currency_id',
                                 help='Net amount of the transaction.')
    order_id = fields.Many2one('sale.order', string='Order', index=True)
    statement_line_id = fields.Many2one(
        'account.bank.statement.line', string='Statement Line',
        copy=False, ondelete='set null',
    )
    is_reconciled = fields.Boolean(
        related='statement_line_id.is_reconciled', store=True,
        string='Reconciled?',
    )

    _sql_constraints = [
        ('luumos_shopify_payout_txn_uniq',
         'unique(payout_id, external_id)',
         'This balance transaction is already imported for this payout.'),
    ]
