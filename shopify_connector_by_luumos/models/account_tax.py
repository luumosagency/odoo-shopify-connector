# -*- coding: utf-8 -*-
"""Explicit Shopify-tax → Odoo-tax mapping.

The order importer resolves the tax Shopify charged from its accounting facts:
sale / percent / rate / inclusion / company. That identifies a tax unambiguously
only while the company has ONE sale tax per rate-and-inclusion pair. The moment
two exist — the same 8.1% included posting to different accounts, say — the
facts stop identifying anything and the importer is guessing.

``luumos_shopify_tax_code`` removes the guess: stamp the Shopify tax line's identity on
the Odoo tax that should carry it, and the importer matches on that first.

It is deliberately NOT the tax NAME. Matching on a generated name means
creating a duplicate 8.1% tax whenever the name differs, and the names in the
chart of accounts cannot be changed without breaking the matching. A code is
free of that: rename the taxes however the accounting wants.
"""
import re

from odoo import _, api, fields, models
from odoo.exceptions import ValidationError

_WHITESPACE = re.compile(r'\s+')


class AccountTax(models.Model):
    _inherit = 'account.tax'

    luumos_shopify_tax_code = fields.Char(
        string='Shopify Tax Code',
        index=True,
        copy=False,
        help='Identity of the Shopify tax line this Odoo tax stands for, as '
             '"title|rate|incl" or "title|rate|excl" — e.g. "mwst|8.1|incl" for '
             'a Shopify line titled MwSt at 8.1%% on a tax-inclusive order.\n\n'
             'Set this when the company has more than one sale tax at the same '
             'rate and inclusion, so the order importer knows which one Shopify '
             'means instead of picking whichever sorts first. Leave it empty to '
             'let the importer match on rate and inclusion alone.\n\n'
             'Stored lower-case with whitespace collapsed; matching ignores '
             'case. The tax NAME plays no part in matching, so renaming taxes '
             'is safe.',
    )

    luumos_shopify_initial_sync_date = fields.Datetime(
        string='Shopify Initial Sync', readonly=True, copy=False,
        help='When an imported Shopify order first resolved to this tax.')
    luumos_shopify_last_sync_date = fields.Datetime(
        string='Shopify Last Sync', readonly=True, copy=False,
        help='Most recent time an imported Shopify order resolved to this tax. '
             'A tax that Shopify orders no longer land on stops moving here, '
             'which is how you spot one that can be archived.')

    def _luumos_shopify_stamp_sync(self):
        """Record the initial (first time only) + last sync timestamps.

        Without them the tax mapping is invisible after the fact — nothing on
        the chart of accounts says which taxes Shopify orders actually resolve
        to, so duplicate taxes cannot be told apart from the taxes still in
        use. These two stamps answer that from the order importer itself, and
        they are the evidence a cleanup needs before archiving anything.

        Writes with ``sudo`` because the importer runs as the queue user, which
        has no rights on ``account.tax``.
        """
        now = fields.Datetime.now()
        for rec in self:
            vals = {'luumos_shopify_last_sync_date': now}
            if not rec.luumos_shopify_initial_sync_date:
                vals['luumos_shopify_initial_sync_date'] = now
            rec.sudo().write(vals)
        return True

    # ------------------------------------------------------------------ #
    #  Code normalisation                                                 #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _luumos_shopify_normalize_tax_code(code):
        """Canonical form of a tax code: trimmed, collapsed, lower-case.

        Stored normalised rather than matched with ``=ilike`` on purpose: an
        ilike pattern treats ``%`` and ``_`` as wildcards, and a code like
        "mwst_8.1" would then match things it does not mean.
        """
        if not code:
            return False
        return _WHITESPACE.sub(' ', str(code).strip()).lower() or False

    @api.model
    def _luumos_shopify_build_tax_code(self, title, rate, taxes_included):
        """The code a Shopify tax line resolves to.

        ``rate`` is a percentage (8.1), not Shopify's fraction (0.081).

        The rate is part of the key on purpose. A title-only mapping would keep
        pointing at the 8.1% tax on the day Switzerland moves to another rate,
        silently booking the wrong VAT instead of failing over to a new tax.
        """
        rate_text = ('%.4f' % float(rate or 0.0)).rstrip('0').rstrip('.') or '0'
        return self._luumos_shopify_normalize_tax_code('%s|%s|%s' % (
            title or 'Shopify Tax',
            rate_text,
            'incl' if taxes_included else 'excl',
        ))

    @api.model
    def _luumos_shopify_find_by_tax_code(self, code, company):
        """The company's active sale tax carrying ``code``, or an empty record.

        Archived taxes are excluded: an archived tax must not keep claiming
        Shopify's lines. The importer then falls back to the accounting facts.
        """
        if not code:
            return self.browse()
        return self.search([
            ('luumos_shopify_tax_code', '=', self._luumos_shopify_normalize_tax_code(code)),
            ('company_id', '=', company.id),
        ], limit=1)

    # ------------------------------------------------------------------ #
    #  Persistence                                                        #
    # ------------------------------------------------------------------ #

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if 'luumos_shopify_tax_code' in vals:
                vals['luumos_shopify_tax_code'] = self._luumos_shopify_normalize_tax_code(
                    vals['luumos_shopify_tax_code'])
        return super().create(vals_list)

    def write(self, vals):
        if 'luumos_shopify_tax_code' in vals:
            vals = dict(vals, luumos_shopify_tax_code=self._luumos_shopify_normalize_tax_code(
                vals['luumos_shopify_tax_code']))
        return super().write(vals)

    @api.constrains('luumos_shopify_tax_code', 'company_id')
    def _luumos_shopify_check_tax_code_unique(self):
        """One code, one tax — otherwise the mapping guesses again.

        Archived taxes count: an archived duplicate would surface the collision
        only later, when somebody unarchives it.
        """
        for tax in self:
            if not tax.luumos_shopify_tax_code:
                continue
            duplicate = self.with_context(active_test=False).search([
                ('id', '!=', tax.id),
                ('luumos_shopify_tax_code', '=', tax.luumos_shopify_tax_code),
                ('company_id', '=', tax.company_id.id),
            ], limit=1)
            if duplicate:
                raise ValidationError(_(
                    'Shopify tax code "%(code)s" is already used by tax '
                    '"%(other)s". A code must identify exactly one tax, '
                    'otherwise imported orders would still have to guess.',
                    code=tax.luumos_shopify_tax_code, other=duplicate.display_name,
                ))
