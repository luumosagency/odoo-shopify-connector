# -*- coding: utf-8 -*-
"""luumos.shopify.tag — a normalised Shopify tag.

Backs the `product.template.luumos_shopify_tags` and `res.partner.luumos_shopify_tags`
(customer tags) many2many fields so tags round-trip between
Odoo and Shopify without duplication. `_luumos_shopify_get_or_create` is the single
choke point the inbound import uses to resolve a list of tag-name strings into
a recordset (creating what's missing), so importing the same tag twice — in any
casing — never mints a duplicate.
"""
from odoo import fields, models


class LuumosShopifyTag(models.Model):
    _name = 'luumos.shopify.tag'
    _description = 'Shopify Tag'
    _rec_name = 'name'
    _order = 'name'

    name = fields.Char(string='Tag', required=True, index=True)

    _luumos_shopify_tag_name_uniq = models.Constraint(
        'unique(name)',
        'A Shopify tag with this name already exists.',
    )

    def _luumos_shopify_get_or_create(self, names):
        """Resolve a list of tag-name strings → a luumos.shopify.tag recordset.

        Trims whitespace, drops blanks, and dedupes case-insensitively (so
        "Sale" and "sale" collapse to one). Existing tags are matched
        case-insensitively; only genuinely new names are created. Returns the
        full recordset in a stable order.
        """
        if not names:
            return self.browse()

        # Trim + drop blanks, preserving first-seen order while deduping on a
        # lowercased key so repeats / case-variants collapse to one entry.
        cleaned = []
        seen = set()
        for raw in names:
            if raw is None:
                continue
            name = str(raw).strip()
            if not name:
                continue
            key = name.lower()
            if key in seen:
                continue
            seen.add(key)
            cleaned.append(name)
        if not cleaned:
            return self.browse()

        # Match existing tags case-insensitively (`in` is case-sensitive on most
        # databases, so sweep the remainder one =ilike at a time).
        by_key = {t.name.lower(): t for t in self.search([('name', 'in', cleaned)])}
        missing = []
        for n in cleaned:
            if n.lower() in by_key:
                continue
            match = self.search([('name', '=ilike', n)], limit=1)
            if match:
                by_key[match.name.lower()] = match
            else:
                missing.append(n)
        if missing:
            for tag in self.create([{'name': n} for n in missing]):
                by_key[tag.name.lower()] = tag

        result = self.browse()
        for n in cleaned:
            tag = by_key.get(n.lower())
            if tag:
                result |= tag
        return result
