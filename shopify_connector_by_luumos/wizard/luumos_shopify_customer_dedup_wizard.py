# -*- coding: utf-8 -*-
"""Merge Duplicate Customers wizard.

Cleans up a large, messy customer base (duplicate emails, junk names), for
example after customers were imported from several sources. Everything is dry-run-first: the
scan actions are read-only and write nothing, the merge actions are destructive
and hidden behind explicit confirm buttons.

Two independent dedup passes:

* TOP-LEVEL CONTACTS (``parent_id = False``) grouped by normalized email.
  ``action_scan`` classifies each group into AUTO-MERGE (survivor + similar-name
  duplicates), REVIEW/name-differs, and REVIEW/user-linked; ``action_merge``
  auto-merges only the AUTO-MERGE losers.

* CHILD ADDRESSES (``type`` delivery / invoice ONLY) grouped, per parent, by
  normalized (type, name, street, zip, city). ``action_scan_child_addresses``
  reports them; ``action_merge_child_addresses`` folds the duplicates into a
  survivor child (the native merge moves every order/invoice address reference
  along with all other foreign keys, in SQL, so nothing is reassigned by hand).
  ``contact``-type children are deliberately EXCLUDED: Odoo syncs the parent's
  address onto every contact-type child, so two different people under the
  same (often junk, Shopify "company"-field) parent share one address and would
  be folded into one person. The name is part of the key for the same reason.

Both merge paths use Odoo's NATIVE partner merge
(``base.partner.merge.automatic.wizard._merge``) so every reference — sale
orders, invoices, addresses, mail, foreign keys — is reassigned to the survivor
exactly the way the standard Contacts "Merge" action would do it. The merge
rewrites foreign keys in SQL, which deliberately does NOT trigger stored
recomputes on historical documents (fiscal position, taxes, chatter). The
wizard must never re-point those references through the ORM: a batched ORM
write marks ``sale.order.fiscal_position_id`` for recompute on every touched
order, and third-party overrides of that compute are not always batch-safe — the recompute then fails at
flush time with "Expected singleton", outside any per-group guard.

Every merge group runs inside a flushing savepoint: pending computations are
flushed while still inside the group's guard, and a failing group is rolled
back (cache and pending recomputes discarded) without poisoning the groups
that follow or the final commit.

Under-detection guard (main historical bug): the candidate SEARCH must NEVER
filter on ``customer_rank`` — otherwise a real customer's rank-0 twin is dropped
from its group, often shrinking the group below 2 so it is never flagged. We
search ALL top-level contacts with an email, group them, and only THEN require
that a group contains at least one real customer (when ``only_customers``).

Safety rails baked into classification:
* A partner linked to a user (``user_ids``) is NEVER merged away — Odoo's native
  merge refuses it, and merging an employee/portal identity is a policy call.
  It is listed under REVIEW/user-linked and may still be the survivor.
* A would-be loser whose name diverges from the survivor's (SequenceMatcher
  ratio < 0.6, or a junk name, or name == email) is not auto-merged — it is
  listed under REVIEW/name-differs for a human to decide.
* A would-be loser holding a TRUSTED bank account (``res.partner.bank``
  ``allow_out_payment``) is never merged, in either pass: the native merge
  moves a loser's bank accounts with an ORM write that the account module
  refuses on trusted accounts ("You cannot modify the account number or partner
  of an account that has been trusted"), so the whole group would fail. It is
  listed under REVIEW/trusted-bank instead. The survivor may hold one — its own
  accounts are never rewritten.

The native ``_merge`` caps a single call at 3 contacts for safety, so losers are
folded in batches of "survivor + up to 2 losers" onto the same survivor across
successive calls.
"""
import difflib
import logging
import re
import string
from collections import OrderedDict

from odoo import _, fields, models

_logger = logging.getLogger(__name__)

# Native Odoo partner-merge wizard (addons/base/wizard/base_partner_merge.py).
# Verified signature: _merge(self, partner_ids, dst_partner=None, extra_checks=True)
_MERGE_MODEL = 'base.partner.merge.automatic.wizard'
# Native _merge refuses > 3 contacts per call ("For safety reasons, you cannot
# merge more than 3 contacts together."), so we fold at most 2 losers per call.
_MERGE_MAX_LOSERS_PER_CALL = 2
# Below this SequenceMatcher ratio on normalized names, a loser is sent to
# manual REVIEW instead of being auto-merged.
_NAME_SIMILARITY_THRESHOLD = 0.6
# Whitespace + zero-width characters stripped when normalizing emails / text.
_NORM_STRIP_RE = re.compile(r'[\s​‌‍﻿]+')

# Child sub-contact types the child-address pass may ever merge. 'contact'
# children inherit the parent's address (Odoo syncs it), so grouping them by
# address would fold DIFFERENT people into one — they are never considered.
_CHILD_ADDRESS_TYPES = ('delivery', 'invoice')


class LuumosShopifyCustomerDedupWizard(models.TransientModel):
    _name = 'luumos.shopify.customer.dedup.wizard'
    _description = 'Shopify Customer Dedup / Match Migration'

    only_customers = fields.Boolean(
        string='Only Customers', default=True,
        help='A group qualifies only if at least one member is a real customer '
             '(customer_rank > 0). Note: this is a GROUP filter, never a search '
             'filter — every top-level contact with an email is still grouped, '
             'so a customer\'s rank-0 twin is kept in the group and merged away.')
    max_groups = fields.Integer(
        string='Max Groups per Run', default=500,
        help='Safety cap on how many groups a single MERGE run will process. '
             'The dry-run scans are never capped.')
    result_summary = fields.Text(readonly=True)
    preview = fields.Text(readonly=True)

    # ------------------------------------------------------------------ #
    #  Normalization                                                      #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_norm_email(self, email):
        """Lowercase + remove ALL whitespace and zero-width characters. Used for
        the email grouping key AND the child-address comparison keys."""
        return _NORM_STRIP_RE.sub('', email or '').lower()

    # ------------------------------------------------------------------ #
    #  Candidate selection + grouping (top-level contacts)                #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_candidate_domain(self):
        """Top-level contacts with an email. customer_rank is INTENTIONALLY not
        in the search domain (see module docstring): filtering it here would drop
        rank-0 twins out of their groups and hide real duplicates."""
        return [('email', '!=', False), ('parent_id', '=', False)]

    def _luumos_shopify_dup_groups(self):
        """Return an ordered {normalized_email: res.partner recordset}.

        A group qualifies when it has more than one member AND (only_customers is
        off OR at least one member has customer_rank > 0). Order is stable so the
        scan and the merge agree on survivors."""
        self.ensure_one()
        Partner = self.env['res.partner'].sudo()
        candidates = Partner.search(self._luumos_shopify_candidate_domain(), order='id asc')
        groups = OrderedDict()
        for partner in candidates:
            key = self._luumos_shopify_norm_email(partner.email)
            if not key:
                continue
            groups.setdefault(key, Partner.browse())
            groups[key] |= partner
        qualifying = OrderedDict()
        for email, recs in groups.items():
            if len(recs) < 2:
                continue
            if self.only_customers and not any(m.customer_rank > 0 for m in recs):
                continue
            qualifying[email] = recs
        return qualifying

    # ------------------------------------------------------------------ #
    #  Survivor selection + name divergence                               #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_doc_count(self, partner, cache=None):
        """Business documents pointing at this partner: sale orders + customer
        invoices/refunds. ``cache`` (dict keyed by partner id) avoids recompute."""
        if cache is not None and partner.id in cache:
            return cache[partner.id]
        count = self.env['sale.order'].sudo().search_count(
            [('partner_id', '=', partner.id)])
        count += self.env['account.move'].sudo().search_count([
            ('partner_id', '=', partner.id),
            ('move_type', 'in', ('out_invoice', 'out_refund')),
        ])
        if cache is not None:
            cache[partner.id] = count
        return count

    def _luumos_shopify_pick_survivor(self, partners, cache=None):
        """Survivor = most orders/invoices, then prefer a NON-user-linked contact,
        tie-break oldest id. Doc count dominates (a user-linked contact with the
        most docs can still win), but among ties a non-user-linked one is kept."""
        return partners.sorted(key=lambda p: (
            -self._luumos_shopify_doc_count(p, cache), bool(p.user_ids), p.id))[0]

    def _luumos_shopify_is_junk_name(self, name, email):
        """A name that carries no reliable identity signal: empty, equal to the
        email, starting with punctuation, or digits-only."""
        n = (name or '').strip()
        if not n:
            return True
        if email and self._luumos_shopify_norm_email(n) == self._luumos_shopify_norm_email(email):
            return True
        if n[0] in string.punctuation:
            return True
        if n.replace(' ', '').isdigit():
            return True
        return False

    def _luumos_shopify_name_diverges(self, survivor, loser):
        """True when the loser should NOT be auto-merged on name grounds: junk
        name, name == email, or a SequenceMatcher ratio below the threshold."""
        if self._luumos_shopify_is_junk_name(loser.name, loser.email):
            return True
        ln = (loser.name or '').strip().lower()
        sn = (survivor.name or '').strip().lower()
        ratio = difflib.SequenceMatcher(None, ln, sn).ratio()
        return ratio < _NAME_SIMILARITY_THRESHOLD

    def _luumos_shopify_has_trusted_bank(self, partner):
        """True when the partner holds a bank account flagged as trusted
        (``allow_out_payment``). Such a partner must never be a merge LOSER: the
        native merge re-parents the loser's accounts via an ORM write, which the
        account module refuses on trusted accounts and the group fails."""
        if 'allow_out_payment' not in self.env['res.partner.bank']._fields:
            return False
        return any(bank.allow_out_payment for bank in partner.sudo().bank_ids)

    def _luumos_shopify_classify_group(self, partners, cache):
        """Split a qualifying group into (survivor, auto_losers, name_review,
        user_review, bank_review). Order of precedence for a loser: user-linked
        first (never merged), then trusted bank account (never merged), then
        name divergence, else auto-merge."""
        survivor = self._luumos_shopify_pick_survivor(partners, cache)
        auto, name_review, user_review, bank_review = [], [], [], []
        for loser in (partners - survivor):
            if loser.user_ids:
                user_review.append(loser)
            elif self._luumos_shopify_has_trusted_bank(loser):
                bank_review.append(loser)
            elif self._luumos_shopify_name_diverges(survivor, loser):
                name_review.append(loser)
            else:
                auto.append(loser)
        return survivor, auto, name_review, user_review, bank_review

    # ------------------------------------------------------------------ #
    #  Child-address grouping                                             #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_child_dup_groups(self):
        """Return a list of res.partner recordsets, each a set of >1 child
        ADDRESSES sharing the same parent + normalized (type, name, street, zip,
        city). Only ``type`` in :data:`_CHILD_ADDRESS_TYPES` (delivery /
        invoice) is considered — never ``contact`` (see module docstring: those
        inherit the parent's address, so unrelated people would collide).
        Address-less children (no street/zip/city) are skipped — with nothing to
        compare they are not treated as duplicates."""
        self.ensure_one()
        Partner = self.env['res.partner'].sudo()
        children = Partner.search([
            ('parent_id', '!=', False),
            ('type', 'in', list(_CHILD_ADDRESS_TYPES)),
        ], order='id asc')
        buckets = OrderedDict()
        for child in children:
            street = self._luumos_shopify_norm_email(child.street or '')
            zip_ = self._luumos_shopify_norm_email(child.zip or '')
            city = self._luumos_shopify_norm_email(child.city or '')
            if not (street or zip_ or city):
                continue
            key = (child.parent_id.id,
                   self._luumos_shopify_norm_email(child.type or ''),
                   self._luumos_shopify_norm_email(child.name or ''),
                   street, zip_, city)
            buckets.setdefault(key, Partner.browse())
            buckets[key] |= child
        return [recs for recs in buckets.values() if len(recs) > 1]

    def _luumos_shopify_split_child_losers(self, children, survivor):
        """Split a child group's non-survivors into (losers, bank_review):
        children holding a trusted bank account are never merged away."""
        losers, bank_review = children.browse(), children.browse()
        for child in (children - survivor):
            if self._luumos_shopify_has_trusted_bank(child):
                bank_review |= child
            else:
                losers |= child
        return losers, bank_review

    def _luumos_shopify_child_dup_count(self):
        return sum(len(group) - 1 for group in self._luumos_shopify_child_dup_groups())

    # ------------------------------------------------------------------ #
    #  Merge primitive + shared plumbing                                  #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_native_merge(self, survivor, losers):
        """Fold ``losers`` into ``survivor`` via the native merge, batching so no
        single call exceeds the 3-contact cap. Raises on failure (caller guards
        per group). ``losers`` may be a list or a recordset.

        The whole group runs in ONE flushing savepoint: pending ORM writes and
        recomputes are flushed before the savepoint is released, so any error
        they raise surfaces here — inside the caller's guard — and rolls back
        only this group (the savepoint also discards the group's pending
        computations, so they cannot resurface at the final commit)."""
        Merge = self.env[_MERGE_MODEL].sudo()
        with self.env.cr.savepoint():
            remaining = list(losers)
            while remaining:
                batch = remaining[:_MERGE_MAX_LOSERS_PER_CALL]
                remaining = remaining[_MERGE_MAX_LOSERS_PER_CALL:]
                ids = [survivor.id] + [p.id for p in batch]
                Merge._merge(ids, dst_partner=survivor, extra_checks=False)

    def _luumos_shopify_reopen_action(self):
        """Reopen this same wizard so the operator reads the report in place."""
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': _('Customer Dedup'),
            'res_model': self._name,
            'res_id': self.id,
            'view_mode': 'form',
            'target': 'new',
        }

    def _luumos_shopify_audit_log(self, summary, blocks, failed):
        """Best-effort audit into the connector log if an instance is resolvable.

        The connector models are optional: this module is standalone and ships
        to databases where shopify_connector_by_luumos is not installed. When the models
        are absent we simply skip the audit — the dedup itself never depends on
        it (auditing "must never break the wizard")."""
        if 'luumos.shopify.instance' not in self.env or 'luumos.shopify.log' not in self.env:
            return
        instance = self.env['luumos.shopify.instance'].sudo().search(
            [('state', '=', 'active')], limit=1)
        if not instance:
            return
        try:
            with self.env.cr.savepoint():
                self.env['luumos.shopify.log'].sudo()._luumos_shopify_log(
                    instance, summary=summary,
                    level='warning' if failed else 'info',
                    message='\n\n'.join(blocks) or None,
                )
        except Exception:  # noqa: BLE001 — logging must never break the wizard
            _logger.exception('Customer dedup: failed to write luumos.shopify.log audit')

    # ------------------------------------------------------------------ #
    #  Top-level contacts: scan (dry run)                                 #
    # ------------------------------------------------------------------ #

    def action_scan(self):
        """DRY RUN — read-only. Reports AUTO-MERGE, REVIEW/name-differs and
        REVIEW/user-linked sections separately."""
        self.ensure_one()
        Partner = self.env['res.partner'].sudo()
        cache = {}
        scanned = Partner.search_count(self._luumos_shopify_candidate_domain())
        groups = self._luumos_shopify_dup_groups()

        auto_blocks, name_blocks, user_blocks, bank_blocks = [], [], [], []
        auto_count = name_count = user_count = bank_count = 0
        for email, partners in groups.items():
            (survivor, auto, name_review, user_review,
             bank_review) = self._luumos_shopify_classify_group(partners, cache)
            keep_line = _('  KEEP [%(id)s] %(name)s (docs=%(n)s)') % {
                'id': survivor.id, 'name': survivor.name or '(no name)',
                'n': self._luumos_shopify_doc_count(survivor, cache)}
            if auto:
                auto_count += len(auto)
                lines = [email, keep_line]
                for loser in auto:
                    lines.append(_('  merge [%(id)s] %(name)s (docs=%(n)s)') % {
                        'id': loser.id, 'name': loser.name or '(no name)',
                        'n': self._luumos_shopify_doc_count(loser, cache)})
                auto_blocks.append('\n'.join(lines))
            if name_review:
                name_count += len(name_review)
                lines = [email, keep_line]
                for loser in name_review:
                    lines.append(_('  review [%(id)s] %(name)s (docs=%(n)s) — name differs') % {
                        'id': loser.id, 'name': loser.name or '(no name)',
                        'n': self._luumos_shopify_doc_count(loser, cache)})
                name_blocks.append('\n'.join(lines))
            if user_review:
                user_count += len(user_review)
                lines = [email, keep_line]
                for loser in user_review:
                    lines.append(_('  review [%(id)s] %(name)s (docs=%(n)s) — user-linked') % {
                        'id': loser.id, 'name': loser.name or '(no name)',
                        'n': self._luumos_shopify_doc_count(loser, cache)})
                user_blocks.append('\n'.join(lines))
            if bank_review:
                bank_count += len(bank_review)
                lines = [email, keep_line]
                for loser in bank_review:
                    lines.append(_('  review [%(id)s] %(name)s (docs=%(n)s) — trusted bank account') % {
                        'id': loser.id, 'name': loser.name or '(no name)',
                        'n': self._luumos_shopify_doc_count(loser, cache)})
                bank_blocks.append('\n'.join(lines))

        child_dups = self._luumos_shopify_child_dup_count()
        sections = [
            _('=== AUTO-MERGE (survivor + similar-name duplicates) ==='),
            '\n\n'.join(auto_blocks) or _('(none)'),
            '',
            _('=== REVIEW — name differs (manual) ==='),
            '\n\n'.join(name_blocks) or _('(none)'),
            '',
            _('=== REVIEW — user-linked (manual) ==='),
            '\n\n'.join(user_blocks) or _('(none)'),
            '',
            _('=== REVIEW — trusted bank account (manual) ==='),
            '\n\n'.join(bank_blocks) or _('(none)'),
        ]
        self.write({
            'preview': '\n'.join(sections),
            'result_summary': _(
                'DRY RUN. Duplicate-email groups: %(groups)s. Auto-mergeable '
                'duplicates: %(auto)s. Needs review (name differs): %(name)s. '
                'Needs review (user-linked): %(user)s. Needs review (trusted '
                'bank account): %(bank)s. Top-level contacts scanned: '
                '%(scanned)s. Likely duplicate child addresses (separate pass '
                '— use "Scan Child Addresses"): %(children)s.'
            ) % {
                'groups': len(groups), 'auto': auto_count, 'name': name_count,
                'user': user_count, 'bank': bank_count, 'scanned': scanned,
                'children': child_dups,
            },
        })
        return self._luumos_shopify_reopen_action()

    # ------------------------------------------------------------------ #
    #  Top-level contacts: merge (destructive)                            #
    # ------------------------------------------------------------------ #

    def action_merge(self):
        """DESTRUCTIVE — folds only the AUTO-MERGE losers of each group into the
        survivor. Name-divergent and user-linked losers are left untouched. Each
        group is guarded so one failure never aborts the batch."""
        self.ensure_one()
        cache = {}
        groups = self._luumos_shopify_dup_groups()

        processed = failed = merged_away = 0
        blocks = []
        for email, partners in groups.items():
            survivor, auto, _name_rev, _user_rev, _bank_rev = self._luumos_shopify_classify_group(
                partners, cache)
            if not auto:
                continue
            if processed >= self.max_groups:
                break
            processed += 1
            loser_ids = [p.id for p in auto]
            try:
                with self.env.cr.savepoint():
                    self._luumos_shopify_native_merge(survivor, auto)
                    merged_away += len(loser_ids)
                    blocks.append(_('%(email)s -> kept [%(sid)s], merged %(lids)s') % {
                        'email': email, 'sid': survivor.id, 'lids': loser_ids})
            except Exception as exc:  # noqa: BLE001 — one bad group must not abort the batch
                failed += 1
                blocks.append(_('%(email)s -> FAILED: %(err)s') % {
                    'email': email, 'err': exc})
                _logger.exception(
                    'Customer dedup: merge failed for email %s (survivor %s, '
                    'losers %s)', email, survivor.id, loser_ids)
                continue

        summary = _(
            'MERGE COMPLETE. Groups processed: %(processed)s. Contacts merged '
            'away: %(merged)s. Failed groups: %(failed)s.'
        ) % {'processed': processed, 'merged': merged_away, 'failed': failed}
        self.write({
            'preview': '\n\n'.join(blocks) or _('Nothing merged.'),
            'result_summary': summary,
        })
        self._luumos_shopify_audit_log(summary, blocks, failed)
        return self._luumos_shopify_reopen_action()

    # ------------------------------------------------------------------ #
    #  Child addresses: scan (dry run)                                    #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_child_survivor(self, children, cache):
        return children.sorted(
            key=lambda c: (-self._luumos_shopify_doc_count(c, cache), c.id))[0]

    def action_scan_child_addresses(self):
        """DRY RUN — read-only. Reports duplicate child delivery/invoice
        addresses grouped per parent by (type, street, zip, city)."""
        self.ensure_one()
        cache = {}
        dup_groups = self._luumos_shopify_child_dup_groups()

        blocks = []
        dup_count = bank_count = 0
        for children in dup_groups:
            survivor = self._luumos_shopify_child_survivor(children, cache)
            losers, bank_review = self._luumos_shopify_split_child_losers(children, survivor)
            dup_count += len(losers)
            bank_count += len(bank_review)
            parent = survivor.parent_id
            header = _('parent [%(pid)s] %(pname)s — %(type)s / %(street)s / %(zip)s %(city)s') % {
                'pid': parent.id, 'pname': parent.name or '(no name)',
                'type': survivor.type or '', 'street': survivor.street or '',
                'zip': survivor.zip or '', 'city': survivor.city or ''}
            lines = [header, _('  KEEP [%(id)s] %(name)s (docs=%(n)s)') % {
                'id': survivor.id, 'name': survivor.name or '(no name)',
                'n': self._luumos_shopify_doc_count(survivor, cache)}]
            for loser in losers:
                lines.append(_('  merge [%(id)s] %(name)s (docs=%(n)s)') % {
                    'id': loser.id, 'name': loser.name or '(no name)',
                    'n': self._luumos_shopify_doc_count(loser, cache)})
            for loser in bank_review:
                lines.append(_('  review [%(id)s] %(name)s (docs=%(n)s) — trusted bank account') % {
                    'id': loser.id, 'name': loser.name or '(no name)',
                    'n': self._luumos_shopify_doc_count(loser, cache)})
            blocks.append('\n'.join(lines))

        self.write({
            'preview': '\n\n'.join(blocks) or _('No duplicate child addresses found.'),
            'result_summary': _(
                'DRY RUN (child addresses, delivery/invoice only). Duplicate '
                'child-address groups: %(groups)s. Child addresses to merge '
                'away: %(away)s. Needs review (trusted bank account): %(bank)s.'
            ) % {'groups': len(dup_groups), 'away': dup_count, 'bank': bank_count},
        })
        return self._luumos_shopify_reopen_action()

    # ------------------------------------------------------------------ #
    #  Child addresses: merge (destructive)                               #
    # ------------------------------------------------------------------ #

    def action_merge_child_addresses(self):
        """DESTRUCTIVE — folds each group's duplicate children into the survivor
        child via the native merge, which moves every order/invoice address
        reference (and all other FKs) in SQL. Each group is guarded so one
        failure never aborts the batch."""
        self.ensure_one()
        cache = {}
        dup_groups = self._luumos_shopify_child_dup_groups()

        processed = failed = merged_away = 0
        blocks = []
        for children in dup_groups:
            survivor = self._luumos_shopify_child_survivor(children, cache)
            losers, _bank_review = self._luumos_shopify_split_child_losers(children, survivor)
            if not losers:
                continue
            if processed >= self.max_groups:
                break
            processed += 1
            loser_ids = losers.ids
            try:
                with self.env.cr.savepoint():
                    self._luumos_shopify_native_merge(survivor, losers)
                    merged_away += len(loser_ids)
                    blocks.append(_('parent [%(pid)s] -> kept child [%(sid)s], merged %(lids)s') % {
                        'pid': survivor.parent_id.id, 'sid': survivor.id, 'lids': loser_ids})
            except Exception as exc:  # noqa: BLE001 — one bad group must not abort the batch
                failed += 1
                blocks.append(_('parent [%(pid)s] child group -> FAILED: %(err)s') % {
                    'pid': survivor.parent_id.id, 'err': exc})
                _logger.exception(
                    'Customer dedup: child merge failed (survivor %s, losers %s)',
                    survivor.id, loser_ids)
                continue

        summary = _(
            'CHILD MERGE COMPLETE. Groups processed: %(processed)s. Child '
            'addresses merged away: %(merged)s. Failed groups: %(failed)s.'
        ) % {'processed': processed, 'merged': merged_away, 'failed': failed}
        self.write({
            'preview': '\n\n'.join(blocks) or _('Nothing merged.'),
            'result_summary': summary,
        })
        self._luumos_shopify_audit_log(summary, blocks, failed)
        return self._luumos_shopify_reopen_action()
