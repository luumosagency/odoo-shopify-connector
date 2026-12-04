# -*- coding: utf-8 -*-
"""res.partner extensions — connector fields use the luumos_shopify_* prefix."""
import logging
import re
import unicodedata

from odoo import _, api, fields, models
from odoo.exceptions import UserError

from .mixins.luumos_shopify_queue_constants import PRIORITY_CRON

_logger = logging.getLogger(__name__)

_LUUMOS_SHOPIFY_NON_ALNUM = re.compile(r'[^0-9a-z]+')


class ResPartner(models.Model):
    _inherit = 'res.partner'

    luumos_shopify_instance_id = fields.Many2one(
        'luumos.shopify.instance', string='Shopify Instance (Connector)', index=True, copy=False,
    )
    luumos_shopify_external_id = fields.Char(
        string='Shopify GID', index=True, copy=False,
        help='Shopify Customer GID on a main contact, or the MailingAddress GID '
             'on a child delivery / invoice address.')
    luumos_shopify_address_gid = fields.Char(
        string='Shopify Address GID', copy=False,
        help="On a MAIN customer contact: the Shopify MailingAddress GID of that "
             "customer's OWN (default) address. Kept separate from luumos_shopify_external_id "
             "(which holds the Customer GID on a main contact) so a later export can "
             "customerAddressUpdate the default address in place instead of creating "
             "a duplicate. Child address contacts store their MailingAddress GID in "
             "luumos_shopify_external_id instead.")
    luumos_shopify_accepts_marketing = fields.Boolean(copy=False)
    # Odoo 20 dropped res.partner.company_name; the company line of a
    # Shopify address is kept here so an export sends it back unchanged.
    luumos_shopify_company_name = fields.Char(
        string='Company (Shopify address)', copy=False,
        help='The company line of the Shopify address this contact was imported from.')
    # The customer's tags in Shopify, shown as badges. Mirrored on
    # every customer and order import; a customer export sends them back.
    luumos_shopify_tags = fields.Many2many(
        'luumos.shopify.tag', relation='res_partner_luumos_shopify_tag_rel',
        column1='partner_id', column2='luumos_shopify_tag_id',
        string='Shopify Tags', copy=False,
        help='Tags of this customer in Shopify, updated on every customer and '
             'order import. A customer export sends them back to Shopify.')
    luumos_shopify_initial_sync_date = fields.Datetime(
        string='Initial Sync', readonly=True, copy=False,
        help='When this contact/address was first synced with Shopify.')
    luumos_shopify_last_sync_date = fields.Datetime(
        string='Last Sync', readonly=True, copy=False,
        help='Most recent successful sync of this contact/address with Shopify.')
    luumos_shopify_address_type = fields.Char(
        string='Type', compute='_luumos_shopify_compute_address_type',
        help='Role of this Shopify contact/address: Main Contact, Delivery '
             'Address or Invoice Address (derived from the partner address type).')

    # ------------------------------------------------------------------ #
    #  Company and staff partners are never Shopify customers             #
    # ------------------------------------------------------------------ #

    @api.model
    def _luumos_shopify_company_partner_ids(self):
        """Partner ids of every res.company, archived companies included."""
        companies = self.env['res.company'].sudo().with_context(active_test=False).search([])
        return set(companies.partner_id.ids)

    @api.model
    def _luumos_shopify_staff_partner_ids(self):
        """Partner ids of internal users and employees, archived ones included.

        Internal users = ``res.users`` with ``share=False``. Employees (only
        when ``hr`` is installed) contribute their work contact and the
        partner of their linked user.
        """
        ids = set(self.env['res.users'].sudo().with_context(active_test=False).search(
            [('share', '=', False)]).partner_id.ids)
        if 'hr.employee' in self.env:
            employees = self.env['hr.employee'].sudo().with_context(active_test=False).search([])
            ids |= set(employees.work_contact_id.ids)
            ids |= set(employees.user_id.partner_id.ids)
        return ids

    @api.model
    def _luumos_shopify_protected_partner_ids(self):
        """Partners a Shopify customer must never resolve to or rewrite."""
        return self._luumos_shopify_company_partner_ids() | self._luumos_shopify_staff_partner_ids()

    def _luumos_shopify_is_protected_partner(self):
        """True when any partner in ``self`` is a company or staff partner.

        A Shopify customer must never resolve to one: the import writes the
        customer's name and address onto it (the company partner could become
        "Customer Customer", employees' contacts could be renamed).
        """
        return bool(set(self.ids) & self._luumos_shopify_protected_partner_ids())

    @api.model
    def _luumos_shopify_find_customer_partner(self, instance, customer_gid, email, job_line=None):
        """Existing partner for a Shopify customer, never a protected partner.

        Protected = a company's own partner, an internal user's partner or an
        employee's contact (``_luumos_shopify_protected_partner_ids``).

        1. The ``luumos.shopify.external.id`` ('customer') mapping. A mapping onto a
           protected partner is wrong by definition: it is deleted and logged,
           and the customer counts as unmapped.
        2. Email dedup over every partner except protected ones. Promote to
           the parent only when the parent carries an email (the
           empty-parent-email rule) and is not protected.

        Returns an empty recordset when nothing usable matches; the caller
        then creates a fresh partner.
        """
        Mapper = self.env['luumos.shopify.external.id'].sudo()
        Partner = self.sudo()
        protected_ids = self._luumos_shopify_protected_partner_ids()

        partner = Partner.browse()
        if customer_gid:
            partner = Mapper._luumos_shopify_resolve(instance, 'customer', customer_gid) or Partner.browse()
            if partner and partner.id in protected_ids:
                Mapper.search([
                    ('luumos_shopify_instance_id', '=', instance.id),
                    ('external_type', '=', 'customer'),
                    ('external_id', '=', customer_gid),
                ]).unlink()
                self._luumos_shopify_log_protected_partner(
                    instance, partner, customer_gid,
                    'was mapped to it — mapping removed, customer treated as unmapped',
                    job_line=job_line)
                partner = Partner.browse()

        if not partner and email:
            partner = Partner.search([
                ('email', '=ilike', email),
                ('id', 'not in', list(protected_ids)),
            ], limit=1)
            parent = partner.parent_id
            if parent and parent.email and parent.id not in protected_ids:
                partner = parent
        return partner

    @api.model
    def _luumos_shopify_log_protected_partner(self, instance, partner, customer_gid, what, job_line=None):
        summary = ('Shopify customer %s %s: res.partner %s is protected '
                   '(company, internal user or employee contact)') % (
            customer_gid, what, partner.id)
        _logger.warning('shopify_connector_by_luumos: %s', summary)
        try:
            with self.env.cr.savepoint():
                self.env['luumos.shopify.log'].sudo()._luumos_shopify_log(
                    instance, summary, level='warning', direction='inbound',
                    job_line=job_line)
        except Exception:  # noqa: BLE001 — logging must never fail the import.
            _logger.debug('shopify_connector_by_luumos: could not write the protected-partner log entry.')

    # ------------------------------------------------------------------ #
    #  One address = one contact                                 #
    # ------------------------------------------------------------------ #
    #
    # Without this rule a customer backfill creates thousands of address
    # children, most of them copies of the main contact's own address or of an
    # address child that already exists. Every Shopify address — customer import and
    # order import alike — now resolves through _luumos_shopify_find_or_create_address:
    # the main contact when the address is its own, else an existing address
    # child with the same address, else a new child. An existing contact's
    # address is never rewritten, because orders and invoices point at it.

    _LUUMOS_SHOPIFY_ADDRESS_CHILD_TYPES = ('invoice', 'delivery', 'other')

    @api.model
    def _luumos_shopify_normalize_address_part(self, value):
        """Case-, accent-, spacing- and punctuation-insensitive form of a value."""
        if not value:
            return ''
        text = unicodedata.normalize('NFKD', str(value).casefold())
        text = ''.join(ch for ch in text if not unicodedata.combining(ch))
        text = _LUUMOS_SHOPIFY_NON_ALNUM.sub('', text)
        return text.replace('strasse', 'str')

    @api.model
    def _luumos_shopify_address_key_of(self, vals):
        """Comparable key of an address given as res.partner vals, or None.

        Name, street, street2, zip (city when there is no zip) and country.
        The name is part of it because the recipient on a delivery label is
        the contact's name. No street means no key: such an address is never
        matched to anything.
        """
        street = self._luumos_shopify_normalize_address_part(vals.get('street'))
        if not street:
            return None
        country = vals.get('country_id') or False
        if isinstance(country, models.BaseModel):
            country = country.id
        place = (self._luumos_shopify_normalize_address_part(vals.get('zip'))
                 or self._luumos_shopify_normalize_address_part(vals.get('city')))
        return (
            self._luumos_shopify_normalize_address_part(vals.get('name')),
            street,
            self._luumos_shopify_normalize_address_part(vals.get('street2')),
            place,
            country,
        )

    def _luumos_shopify_address_key(self):
        self.ensure_one()
        return self._luumos_shopify_address_key_of({
            'name': self.name, 'street': self.street, 'street2': self.street2,
            'zip': self.zip, 'city': self.city, 'country_id': self.country_id.id,
        })

    def _luumos_shopify_find_or_create_address(self, vals, address_type, address_gid=False,
                                      instance=None):
        """Contact for one Shopify address under the customer ``self``.

        ``vals`` are complete res.partner vals of the address (name, street,
        zip, country_id, phone, …). Returns, in this order:

        1. the address child already linked to ``address_gid`` when its
           address is unchanged;
        2. ``self`` when the address is the main contact's own address, or
           when the main contact has no address yet and the address is for
           the same person (the address is filled in on it);
        3. an existing invoice / delivery / other child with the same address
           (same type preferred) — it only gets the Shopify GID stamped when
           it has none; its address and name are left exactly as they are;
        4. a new child of ``address_type``.

        A child linked to ``address_gid`` whose address no longer matches
        (edited in Shopify) loses the GID and stays untouched for the orders
        that point at it; the new address resolves through 2-4.
        Returns an empty recordset when the address has no street.
        """
        self.ensure_one()
        parent = self.sudo()
        Partner = self.env['res.partner'].sudo()
        key = self._luumos_shopify_address_key_of(vals)
        if not key:
            return Partner.browse()

        children = parent.child_ids.filtered(
            lambda c: c.type in self._LUUMOS_SHOPIFY_ADDRESS_CHILD_TYPES)
        linked = (children.filtered(
            lambda c: c.luumos_shopify_external_id == address_gid).sorted('id')[:1]
            if address_gid else Partner.browse())
        if linked and linked._luumos_shopify_address_key() == key:
            linked._luumos_shopify_fill_missing_address(vals)
            linked._luumos_shopify_stamp_sync()
            return linked
        if linked:
            linked.write({'luumos_shopify_external_id': False})

        if parent._luumos_shopify_address_key() == key:
            parent._luumos_shopify_fill_missing_address(vals)
            return parent
        # A main contact without any address takes this one when it is for the
        # same person. Odoo would copy a first child's address onto it anyway
        # (_handle_first_contact_creation) and leave the same address twice.
        address_fields = parent._address_fields()
        if (not any(parent[f] for f in address_fields)
                and key[0] == self._luumos_shopify_normalize_address_part(parent.name)):
            parent.write(parent._luumos_shopify_own_address_vals(
                {f: vals[f] for f in address_fields if f in vals}))
            return parent

        same = children.filtered(lambda c: c._luumos_shopify_address_key() == key).sorted('id')
        match = same.filtered(lambda c: c.type == address_type)[:1] or same[:1]
        if match:
            match._luumos_shopify_fill_missing_address(vals)
            if address_gid and not match.luumos_shopify_external_id:
                match.write({
                    'luumos_shopify_external_id': address_gid,
                    'luumos_shopify_instance_id': (instance or parent.luumos_shopify_instance_id).id or False,
                })
                match._luumos_shopify_stamp_sync()
            return match

        create_vals = dict(vals, type=address_type, parent_id=parent.id,
                           is_company=False,
                           company_id=parent.company_id.id or False)
        if address_gid:
            create_vals['luumos_shopify_external_id'] = address_gid
            create_vals['luumos_shopify_instance_id'] = (
                instance or parent.luumos_shopify_instance_id).id or False
        child = Partner.create(create_vals)
        if address_gid:
            child._luumos_shopify_stamp_sync()
        return child

    def _luumos_shopify_own_address_vals(self, vals):
        """``vals`` to write on ``self``, kept off its parent's address.

        Odoo 19 treats a child of type ``contact`` as sharing its parent's
        address: an address written on it is written on the parent too (a
        company, a dance school). When ``vals`` give such a child an address
        that differs from its parent's, the child becomes an ``other`` address
        in the same write, so the customer's address stays on the customer.
        """
        self.ensure_one()
        if not (self.parent_id and self.type == 'contact'):
            return vals
        parent = self.parent_id
        for fname in self._address_fields():
            if fname not in vals:
                continue
            value = vals[fname]
            current = parent[fname]
            if isinstance(current, models.BaseModel):
                current = current.id
            if (value or False) != (current or False):
                return dict(vals, type='other')
        return vals

    _LUUMOS_SHOPIFY_FILLABLE_ADDRESS_FIELDS = ('city', 'zip', 'state_id', 'country_id')

    def _luumos_shopify_fill_missing_address(self, vals):
        """Fill the blank city / zip / state / country of a matched contact.

        The address key compares the zip, not the city, so an address with a
        city matches a contact that has none. When the Shopify account's
        default address has no city but the order's address has one, the
        delivery would otherwise go to the contact without a city ("City field
        is required" at the warehouse). Only empty fields are filled; a
        value already on the contact is never changed."""
        self.ensure_one()
        fill = {f: vals[f] for f in self._LUUMOS_SHOPIFY_FILLABLE_ADDRESS_FIELDS
                if vals.get(f) and not self[f]}
        if fill:
            self.sudo().write(self._luumos_shopify_own_address_vals(fill))
        return bool(fill)

    @api.model
    def _luumos_shopify_duplicate_address_report(self, since, instance=None, after_id=0,
                                        limit=None):
        """Address children the import created since ``since`` that copy an address.

        A child copies an address when its key equals its parent's key, or the
        key of an active address child of the same parent with a lower id (the
        oldest copy is the one kept). Returns ``(rows, stats)``; ``stats`` holds
        the counts and the ``last_id`` checked; each row is a
        dict with ``partner``, ``survivor``, ``rule`` and ``in_use`` (the
        contact is referenced by another record and must be left alone).
        Only children carrying a Shopify MailingAddress GID are considered —
        those are the ones the Shopify import created. ``after_id`` / ``limit``
        page through the candidates in id order.
        """
        Partner = self.sudo().with_context(active_test=True)
        domain = [
            ('parent_id', '!=', False),
            ('type', 'in', list(self._LUUMOS_SHOPIFY_ADDRESS_CHILD_TYPES)),
            ('luumos_shopify_external_id', '=like', 'gid://shopify/MailingAddress/%'),
            ('create_date', '>=', since),
            ('id', '>', after_id or 0),
        ]
        if instance:
            domain.append(('luumos_shopify_instance_id', '=', instance.id))
        candidates = Partner.search(domain, order='id', limit=limit)
        stats = {'checked': len(candidates), 'same_as_main': 0, 'same_as_other': 0,
                 'distinct': 0, 'in_use': 0,
                 'last_id': candidates[-1].id if candidates else 0}
        rows = []
        columns = self._luumos_shopify_partner_reference_columns()
        for start in range(0, len(candidates), 5000):
            chunk = candidates[start:start + 5000]
            found = []
            for child in chunk:
                key = child._luumos_shopify_address_key()
                parent = child.parent_id
                if key and parent._luumos_shopify_address_key() == key:
                    found.append((child, parent, 'same_as_main'))
                    continue
                older = parent.child_ids.filtered(
                    lambda c, ch=child: c.id < ch.id
                    and c.type in self._LUUMOS_SHOPIFY_ADDRESS_CHILD_TYPES)
                survivor = (older.filtered(
                    lambda c, k=key: c._luumos_shopify_address_key() == k).sorted('id')[:1]
                    if key else Partner.browse())
                if survivor:
                    found.append((child, survivor, 'same_as_other'))
                else:
                    stats['distinct'] += 1
            in_use = self._luumos_shopify_partner_ids_in_use(
                [c.id for c, _s, _r in found], columns=columns)
            for child, survivor, rule in found:
                stats[rule] += 1
                used = child.id in in_use
                stats['in_use'] += int(used)
                rows.append({'partner': child, 'survivor': survivor,
                             'rule': rule, 'in_use': used})
        return rows, stats

    @api.model
    def _luumos_shopify_partner_reference_columns(self):
        """(table, column) of every stored many2one to res.partner.

        Chatter bookkeeping (followers, notifications, message authors) and a
        contact's own commercial-partner pointer do not count as a use.
        """
        ignored_models = {'mail.followers', 'mail.notification', 'mail.message',
                          'mail.message.reaction', 'bus.presence'}
        fields_ = self.env['ir.model.fields'].sudo().search([
            ('ttype', '=', 'many2one'), ('relation', '=', 'res.partner'),
            ('store', '=', True),
        ])
        cr = self.env.cr
        columns = []
        for field in fields_:
            if field.model in ignored_models or field.model not in self.env:
                continue
            if field.model == 'res.partner' and field.name == 'commercial_partner_id':
                continue
            Model = self.env[field.model]
            model_field = Model._fields.get(field.name)
            if (Model._transient or Model._abstract or not Model._auto
                    or not model_field or not model_field.store
                    or not model_field.column_type):
                continue
            cr.execute(
                'SELECT 1 FROM information_schema.columns '
                'WHERE table_name = %s AND column_name = %s',
                (Model._table, field.name))
            if cr.fetchone():
                columns.append((Model._table, field.name))
        return columns

    @api.model
    def _luumos_shopify_partner_ids_in_use(self, partner_ids, columns=None):
        """Subset of ``partner_ids`` another stored record points at.

        Every stored many2one to res.partner counts — orders, invoices, journal
        items, pickings, tickets, users, another contact's parent — see
        _luumos_shopify_partner_reference_columns.
        """
        if not partner_ids:
            return set()
        if columns is None:
            columns = self._luumos_shopify_partner_reference_columns()
        cr = self.env.cr
        used = set()
        for table, column in columns:
            query = 'SELECT DISTINCT "{col}" FROM "{table}" WHERE "{col}" = ANY(%s)'.format(
                col=column, table=table)
            if table == 'res_partner':
                query += ' AND id <> "{col}"'.format(col=column)
            cr.execute(query, (list(partner_ids),))
            used.update(row[0] for row in cr.fetchall())
        return used

    @api.model
    def _luumos_shopify_archive_duplicate_addresses(self, rows):
        """Archive the copies in ``rows`` that nothing else points at.

        When the kept contact is an address child without a Shopify GID, the
        copy's GID moves onto it so the next import resolves to the kept one.
        Returns the number of archived contacts.
        """
        archived = 0
        for row in rows:
            if row['in_use']:
                continue
            child, survivor = row['partner'], row['survivor']
            gid = child.luumos_shopify_external_id
            vals = {'active': False}
            if survivor.parent_id and gid and not survivor.luumos_shopify_external_id:
                vals['luumos_shopify_external_id'] = False
                child.write(vals)
                survivor.write({
                    'luumos_shopify_external_id': gid,
                    'luumos_shopify_instance_id': child.luumos_shopify_instance_id.id or False,
                })
            else:
                child.write(vals)
            archived += 1
        return archived

    @api.depends('type')
    def _luumos_shopify_compute_address_type(self):
        """Human label for the address role. delivery/invoice map to their address
        label; everything else (a top-level customer contact) is the Main Contact.
        Each Shopify customer always has exactly one Main Contact (the parent),
        optionally plus Delivery / Invoice address children."""
        labels = {'delivery': _('Delivery Address'), 'invoice': _('Invoice Address')}
        for partner in self:
            partner.luumos_shopify_address_type = labels.get(partner.type, _('Main Contact'))

    def _luumos_shopify_stamp_sync(self):
        """Record the initial (first time only) + last sync timestamps."""
        now = fields.Datetime.now()
        for rec in self:
            vals = {'luumos_shopify_last_sync_date': now}
            if not rec.luumos_shopify_initial_sync_date:
                vals['luumos_shopify_initial_sync_date'] = now
            rec.write(vals)

    def _luumos_shopify_apply_shopify_tags(self, tags):
        """Mirror a Shopify customer's tags onto ``luumos_shopify_tags``.

        ``tags`` is a list (GraphQL) or a comma string (webhook). The partner
        is written only when its tags differ, so a re-import that changes
        nothing leaves no trace.
        """
        if isinstance(tags, str):
            names = [t.strip() for t in tags.split(',') if t.strip()]
        elif isinstance(tags, (list, tuple)):
            names = list(tags)
        else:
            names = []
        wanted = self.env['luumos.shopify.tag'].sudo()._luumos_shopify_get_or_create(names)
        for partner in self:
            if partner.luumos_shopify_tags != wanted:
                partner.luumos_shopify_tags = [(6, 0, wanted.ids)]

    # ------------------------------------------------------------------ #
    #  Export (Odoo → Shopify) — manual action (mirror of product export) #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_resolve_export_instance(self):
        """Return the luumos.shopify.instance this partner should export to, or empty.

        Precedence (mirror of product.template._luumos_shopify_resolve_export_instance):
        the partner's own luumos_shopify_instance_id (when active), else the single active
        instance (unambiguous). With zero or several active instances and no
        explicit binding we return empty and let the caller raise a clear error.
        """
        self.ensure_one()
        Instance = self.env['luumos.shopify.instance']
        if self.luumos_shopify_instance_id and self.luumos_shopify_instance_id.state == 'active':
            return self.luumos_shopify_instance_id
        active = Instance.search([('state', '=', 'active')])
        if len(active) == 1:
            return active
        return Instance.browse()

    def action_luumos_shopify_export_to_shopify(self):
        """Manual action: enqueue an outbound customer line per selected partner.

        The queue drain then runs ``_process_outbound`` (create-or-update via
        customerCreate / customerUpdate). Idempotent: ``_luumos_shopify_enqueue`` dedupes
        an already-pending line for the same partner.

        Edge cases skipped sensibly: address-only child contacts (type invoice /
        delivery) are not top-level customers — they ride along on their parent's
        export, so exporting one directly redirects to its commercial parent."""
        QueueLine = self.env['luumos.shopify.customer.queue.line']
        enqueued = 0
        for partner in self:
            target = partner
            # A child address contact is not its own Shopify customer — export
            # the commercial (top-level) partner it belongs to instead.
            if partner.type in ('invoice', 'delivery') and partner.parent_id:
                target = partner.commercial_partner_id or partner.parent_id
            instance = target._luumos_shopify_resolve_export_instance()
            if not instance:
                raise UserError(_(
                    'Cannot resolve a Shopify instance for "%s". Set its Shopify '
                    'Instance, or ensure exactly one active instance exists.'
                ) % target.display_name)
            QueueLine._luumos_shopify_enqueue(
                instance,
                direction='outbound',
                res_model='res.partner',
                res_id=target.id,
                external_id=target.luumos_shopify_external_id or None,
                priority=PRIORITY_CRON,
                trigger_source='manual',
            )
            enqueued += 1
        _logger.info('shopify_connector_by_luumos: enqueued %d customer export line(s).', enqueued)
        return True
