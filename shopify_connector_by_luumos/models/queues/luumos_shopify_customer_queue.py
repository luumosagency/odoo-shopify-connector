# -*- coding: utf-8 -*-
import logging

from odoo import fields, models

from ...services.graphql_ops.customer import (
    CUSTOMER_ADDRESS_CREATE,
    CUSTOMER_ADDRESS_UPDATE,
    CUSTOMER_CREATE,
    CUSTOMER_HYDRATE,
    CUSTOMER_SEARCH_BY_EMAIL,
    CUSTOMER_UPDATE,
)
from ...services.graphql_client import ShopifyAPIError, ShopifyTransientError

_logger = logging.getLogger(__name__)


class LuumosShopifyCustomerQueue(models.Model):
    _name = 'luumos.shopify.customer.queue'
    _inherit = 'luumos.shopify.queue.header.mixin'
    _description = 'Shopify Customer Queue'

    line_ids = fields.One2many('luumos.shopify.customer.queue.line', 'luumos_shopify_queue_id', string='Lines')


class LuumosShopifyCustomerQueueLine(models.Model):
    _name = 'luumos.shopify.customer.queue.line'
    _inherit = 'luumos.shopify.queue.line.mixin'
    _description = 'Shopify Customer Queue Line'

    _luumos_shopify_entity_type = 'customer'
    _luumos_shopify_header_model = 'luumos.shopify.customer.queue'
    _luumos_shopify_sync_param = 'shopify_connector_by_luumos.sync_customer'
    _luumos_shopify_purge_param = 'shopify_connector_by_luumos.shopify_customer_queue_dlt'

    luumos_shopify_queue_id = fields.Many2one(
        'luumos.shopify.customer.queue', required=True, ondelete='cascade', index=True,
    )

    # ------------------------------------------------------------------ #
    #  Hydrate query                                                     #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_hydrate_query(self):
        """Return ``(query, variables)`` fetching this customer by GID.

        The query lives in ``services/graphql_ops/customer.py:CUSTOMER_HYDRATE``
        (one module per entity); it carries the per-address name / company / street2 /
        province fields this handler needs to build billing + shipping contacts.
        Validated against the Admin GraphQL schema (2026-04); ``email`` /
        ``phone`` / ``addresses`` are deprecated-but-resolving and kept for
        consistency with the order handler's ``customer { email }`` shape.
        """
        self.ensure_one()
        external_id = (self.external_id or '').strip()
        # Manual import "by email": the operator pastes an email into the wizard
        # instead of a GID. A customer GID is `gid://shopify/Customer/<n>`, so an
        # email can never be a valid ID! variable — resolve it to the customer's
        # GID via a Shopify email search first, then hydrate by that GID.
        if external_id and '@' in external_id and not external_id.startswith('gid://'):
            gid = self._luumos_shopify_resolve_customer_gid_by_email(external_id)
            if not gid:
                raise ShopifyAPIError(
                    'No Shopify customer found with email "%s".' % external_id)
            return CUSTOMER_HYDRATE, {'id': gid}
        return CUSTOMER_HYDRATE, {'id': external_id}

    def _luumos_shopify_resolve_customer_gid_by_email(self, email):
        """Return the Shopify customer GID for an email, or False if none.

        Runs a `customers(query:"email:...")` search on the instance. Best match
        (first result) wins; the caller raises a clear error on no match.
        """
        self.ensure_one()
        client = self.luumos_shopify_instance_id._luumos_shopify_get_client()
        response = client.execute(
            CUSTOMER_SEARCH_BY_EMAIL, {'query': 'email:%s' % email})
        edges = (((response.get('data') or {}).get('customers') or {}).get('edges') or [])
        if not edges:
            return False
        node = edges[0].get('node') or {}
        gid = node.get('id')
        _logger.info('shopify_connector_by_luumos: resolved email %s → customer %s', email, gid)
        return gid or False

    # ------------------------------------------------------------------ #
    #  Inbound handler                                                    #
    # ------------------------------------------------------------------ #

    def _process_inbound(self):
        """Import / update a Shopify customer as a res.partner.

        Business rules:

        * Idempotency first — resolve the partner through ``luumos.shopify.external.id``
          ('customer') before touching res.partner.
        * EMAIL is the primary dedup key — when the external mapping is absent,
          an existing partner with the same email is reused (never duplicated).
        * Empty-parent-email fallback — if the matched partner is a child whose
          parent has no email, keep the child (the "real" partner) rather than
          promoting to a company/parent that can't be reached: promote to the parent ONLY when
          ``partner.parent_id and partner.parent_id.email``.
        * A company's own partner (``res.company.partner_id``) is never the
          customer — not via the mapping, the email match or the parent climb.
        * Billing + shipping addresses are attached as child contacts of type
          ``invoice`` / ``delivery``.

        Returns ``{'actual_cost': ...}``.
        """
        self.ensure_one()
        instance = self.luumos_shopify_instance_id
        Mapper = self.env['luumos.shopify.external.id'].sudo()
        Partner = self.env['res.partner'].sudo()

        data = self._luumos_shopify_hydrate()
        external_id = (data.get('id') or data.get('admin_graphql_api_id')
                       or self.external_id)
        if not external_id:
            raise ValueError('Customer has no external id (id / admin_graphql_api_id).')

        email = self._luumos_shopify_customer_email(data)
        phone = data.get('phone') or (data.get('defaultAddress') or {}).get('phone')

        # 1) Idempotency (mapping) + 2) email-primary dedup with the
        #    empty-parent-email promotion. Never a company's own partner.
        partner = Partner._luumos_shopify_find_customer_partner(
            instance, external_id, email, job_line=self)

        # 3) Create or update the top-level partner.
        name, full_name = self._luumos_shopify_best_customer_name(data, email, phone)
        partner_vals = {
            'name': name,
            'email': email or False,
            'phone': phone or False,
            'is_company': False,
            'customer_rank': 1,
        }
        # Fold the default address onto the top-level partner: the customer
        # record is seeded from ``default_address``.
        partner_vals.update(self._luumos_shopify_address_vals(data.get('defaultAddress') or {}))
        # Never blank out an existing email with a null from an update.
        if not email:
            partner_vals.pop('email', None)

        if partner:
            # A Shopify account often carries only a first name (Klaviyo signup
            # forms) or the same word twice ("Annette Annette", "C.Mangal
            # C.Mangal"). The order import already named the contact from the
            # order's address; such a name would replace "Annette Gleisner" with
            # "Annette", and a warehouse rejects the delivery for a missing last name
            # Only a first + last name replaces an existing name.
            if not full_name and partner.name:
                partner_vals.pop('name', None)
            # NEVER rewrite company_id on an EXISTING partner. The contact's
            # company is already established, and forcing the instance's company
            # onto a partner that has records in another company (helpdesk
            # tickets, sale orders, …) trips Odoo's company-consistency
            # constraint — "You cannot update the company of this partner because
            # it would lead to inconsistency with some of its tickets".
            # company_id is only ever set when we CREATE the partner below.
            partner.write(partner._luumos_shopify_own_address_vals(
                {k: v for k, v in partner_vals.items() if v not in (None, False)}
                or {'is_company': False}))
        else:
            partner = Partner.create(
                dict(partner_vals, company_id=instance.company_id.id or False))

        # 4) Idempotency mapping (upsert; no-op if already set) + store the
        #    Shopify link on the partner itself (GID + instance) and stamp dates.
        Mapper._luumos_shopify_set(instance, partner, 'customer', external_id)
        partner_link_vals = {
            'luumos_shopify_instance_id': instance.id,
            'luumos_shopify_external_id': external_id,
        }
        # Capture the Shopify defaultAddress GID onto the main partner's own
        # address-GID slot (NOT luumos_shopify_external_id, which holds the Customer GID
        # here) so a later export can customerAddressUpdate it in place instead
        # of creating a duplicate default address.
        default_addr_gid = (data.get('defaultAddress') or {}).get('id')
        if default_addr_gid:
            partner_link_vals['luumos_shopify_address_gid'] = default_addr_gid
        partner.write(partner_link_vals)
        # The customer's Shopify tags as badges. A body without the
        # key (thin webhook) leaves them alone.
        if 'tags' in data:
            partner._luumos_shopify_apply_shopify_tags(data.get('tags'))
        partner._luumos_shopify_stamp_sync()

        # 5) A second address as a delivery child.
        #    The default address lives on the main contact itself (step 3) and
        #    never gets a child of its own. The first other address that is
        #    not the main contact's own resolves through the shared address
        #    matcher: an existing child with the same address is reused ('other'
        #    children included), otherwise one delivery child is
        #    created. Shopify keeps duplicate addresses per customer; those
        #    resolve to the same contact instead of one contact each.
        shipping_src = self._luumos_shopify_pick_shipping_address(
            partner, data.get('addresses') or [], data.get('defaultAddress'))
        if shipping_src:
            self._luumos_shopify_upsert_child_address(partner, shipping_src, 'delivery')

        # Return the resolved partner so the queue line links directly to it
        # (Res / Linked Record) — inbound customer lines otherwise stay unlinked
        #. _luumos_shopify_stamp_linked_record only fills a missing link.
        return {'actual_cost': self._luumos_shopify_hydrate_cost(data),
                'res_model': 'res.partner', 'res_id': partner.id}

    # ------------------------------------------------------------------ #
    #  Outbound handler (customer EXPORT — mirror of the product export)  #
    # ------------------------------------------------------------------ #

    def _process_outbound(self):
        """Export a res.partner as a Shopify customer (create-or-update).

        The mirror of ``luumos.shopify.product.queue.line._process_outbound``. Odoo is
        authoritative for the exported field set; the whole upsert is ONE
        customerCreate / customerUpdate call so it is idempotent by construction.

        Create-vs-update decision (in order):

          1. ``partner.luumos_shopify_external_id`` (a ``gid://shopify/Customer/...``) OR
             the ``luumos.shopify.external.id('customer')`` mapping is set → **UPDATE**
             with that GID.
          2. Else search Shopify by ``partner.email`` (CUSTOMER_SEARCH_BY_EMAIL)
             — a hit means the email already exists on Shopify → **UPDATE** with
             the found GID (and adopt it onto the partner).
          3. Else → **CREATE**.

        In every case we store the returned/known customer GID on
        ``partner.luumos_shopify_external_id`` + ``partner.luumos_shopify_instance_id``, write the
        ``luumos.shopify.external.id('customer')`` mapping, push any returned address GIDs
        onto the matching child partners, and stamp the sync dates.

        Address handling (two paths, chosen for a single round-trip on the
        common create path):

          * CREATE — the inline ``CustomerInput.addresses`` seeds the whole
            address book in one round-trip. We then capture the returned GIDs:
            the exporting partner's OWN (default) address GID lands on
            ``partner.luumos_shopify_address_gid`` (from ``customer.defaultAddress`` /
            the first returned address), and each child address GID lands on the
            matching child's ``luumos_shopify_external_id`` — see
            ``_luumos_shopify_store_exported_addresses``.
          * UPDATE — ``CustomerInput.addresses`` is deliberately omitted (it is
            deprecated and would clobber Shopify's address list), so after the
            customerUpdate we reconcile addresses one-by-one through the
            dedicated ``customerAddress{Create,Update}`` mutations via
            ``_luumos_shopify_sync_customer_addresses`` (best-effort per address).
        """
        self.ensure_one()
        instance = self.luumos_shopify_instance_id
        if self.res_model and self.res_model != 'res.partner':
            raise ValueError(
                'Customer export line is bound to %s, expected res.partner.' % self.res_model
            )
        partner = self.env['res.partner'].sudo().browse(self.res_id)
        if not partner or not partner.exists():
            raise ValueError('Customer export line %s: partner %s no longer exists.'
                             % (self.id, self.res_id))

        Mapper = self.env['luumos.shopify.external.id'].sudo()

        # --- Create-vs-update-vs-search resolution --------------------- #
        # 1) Known GID (external.id mapping first, then the denormalised marker).
        existing_gid = Mapper._luumos_shopify_lookup(
            instance, 'res.partner', partner.id, 'customer',
        ) or partner.luumos_shopify_external_id or False
        # 2) No GID → search Shopify by email; a hit becomes an UPDATE.
        if not existing_gid and partner.email:
            existing_gid = self._luumos_shopify_resolve_customer_gid_by_email(partner.email) or False

        # --- Build the CustomerInput + fire the right mutation --------- #
        include_addresses = not existing_gid  # addresses on CREATE only.
        customer_input, child_addresses = self._luumos_shopify_build_customer_input(
            partner, existing_gid, include_addresses,
        )
        mutation = CUSTOMER_UPDATE if existing_gid else CUSTOMER_CREATE
        op_name = 'customerUpdate' if existing_gid else 'customerCreate'

        client = instance._luumos_shopify_get_client()
        result = client.execute(mutation, {'input': customer_input})
        payload = (result.get('data') or {}).get(op_name) or {}
        self._luumos_shopify_raise_on_customer_user_errors(payload.get('userErrors') or [], op_name)

        customer = payload.get('customer') or {}
        customer_gid = customer.get('id') or existing_gid
        if not customer_gid:
            # No userErrors but no customer back — treat as transient (retry).
            raise ShopifyTransientError(
                '%s returned no customer for partner %s.' % (op_name, partner.display_name)
            )

        # --- Store the customer GID + mapping + stamp ------------------ #
        partner.write({
            'luumos_shopify_instance_id': instance.id,
            'luumos_shopify_external_id': customer_gid,
        })
        Mapper._luumos_shopify_set(instance, partner, 'customer', customer_gid)

        # --- Address sync -------------------------------------------------
        # CREATE: inline addresses already seeded them → just capture the
        # returned GIDs (own → luumos_shopify_address_gid, children → luumos_shopify_external_id).
        # UPDATE: no inline addresses were sent → reconcile via the dedicated
        # per-address mutations so edited Odoo addresses push back.
        if include_addresses:
            if child_addresses:
                self._luumos_shopify_store_exported_addresses(
                    instance, partner, customer, child_addresses)
        else:
            self._luumos_shopify_sync_customer_addresses(instance, partner, customer_gid)

        partner._luumos_shopify_stamp_sync()
        return {'actual_cost': 10}

    # ------------------------------------------------------------------ #
    #  Outbound — CustomerInput builder                                   #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_build_customer_input(self, partner, existing_gid, include_addresses):
        """Map a res.partner → (CustomerInput dict, [child address partners]).

        Only fields Odoo is authoritative for. Returns the input plus the ordered
        list of child address partners whose GIDs we expect back (parallel to the
        ``addresses`` list we send) so the caller can map returned MailingAddress
        GIDs onto them. child_addresses is empty when ``include_addresses`` is
        False (UPDATE path).
        """
        first_name, last_name = self._luumos_shopify_split_name(partner.name)
        customer_input = {}
        if existing_gid:
            customer_input['id'] = existing_gid
        if first_name:
            customer_input['firstName'] = first_name
        if last_name:
            customer_input['lastName'] = last_name
        if partner.email:
            customer_input['email'] = partner.email
        if partner.phone:
            customer_input['phone'] = partner.phone
        note = getattr(partner, 'comment', False)
        if note:
            customer_input['note'] = note

        tags = self._luumos_shopify_export_customer_tags(partner)
        if tags:
            customer_input['tags'] = tags

        child_addresses = self.env['res.partner'].browse()
        if include_addresses:
            addresses, child_addresses = self._luumos_shopify_export_address_inputs(partner)
            if addresses:
                customer_input['addresses'] = addresses
        return customer_input, child_addresses

    def _luumos_shopify_export_customer_tags(self, partner):
        """Tags for CustomerInput.tags: the customer's Shopify tags.

        Odoo's own contact tags are never sent. customerUpdate replaces the
        whole tag list in Shopify, so sending them used to wipe the customer's
        Shopify tags (e.g. ``testorder``). No Shopify tags = the key is left
        out and Shopify keeps what it has.
        """
        return partner.luumos_shopify_tags.mapped('name')

    def _luumos_shopify_export_address_inputs(self, partner):
        """Build the MailingAddressInput list from the partner + its child
        invoice/delivery contacts.

        Returns ``(inputs, child_partners)`` where the two lists are parallel —
        ``child_partners[i]`` is the res.partner that produced ``inputs[i]`` (the
        partner itself for its own address, or a child contact), so the caller
        can stamp each returned MailingAddress GID onto the right record.

        The partner's OWN address is first (it becomes Shopify's defaultAddress),
        then each child invoice/delivery contact that carries a usable address.
        """
        inputs = []
        sources = []  # parallel res.partner records.

        own = self._luumos_shopify_mailing_address_input(partner)
        if own:
            inputs.append(own)
            sources.append(partner)

        children = partner.child_ids.filtered(
            lambda c: c.type in ('invoice', 'delivery'))
        for child in children:
            addr = self._luumos_shopify_mailing_address_input(child)
            if addr:
                inputs.append(addr)
                sources.append(child)

        child_partners = self.env['res.partner'].browse([p.id for p in sources])
        return inputs, child_partners

    def _luumos_shopify_mailing_address_input(self, partner):
        """Map a res.partner → MailingAddressInput dict, or False when it carries
        no usable postal address (street / city / zip all empty)."""
        if not any((partner.street, partner.city, partner.zip)):
            return False
        first_name, last_name = self._luumos_shopify_split_name(partner.name)
        address = {}
        if partner.street:
            address['address1'] = partner.street
        if partner.street2:
            address['address2'] = partner.street2
        if partner.city:
            address['city'] = partner.city
        if partner.zip:
            address['zip'] = partner.zip
        if first_name:
            address['firstName'] = first_name
        if last_name:
            address['lastName'] = last_name
        # The Shopify address's own company line, or a parent company's name.
        company = partner.luumos_shopify_company_name or (
            partner.parent_id.name if partner.parent_id and partner.parent_id.is_company else False)
        if company:
            address['company'] = company
        if partner.phone:
            address['phone'] = partner.phone
        # MailingAddressInput has ONLY the *Code variants — map Odoo codes.
        if partner.country_id and partner.country_id.code:
            address['countryCode'] = partner.country_id.code
        if partner.state_id and partner.state_id.code:
            address['provinceCode'] = partner.state_id.code
        return address

    @staticmethod
    def _luumos_shopify_split_name(name):
        """Split a display name into (firstName, lastName).

        Everything before the last space is the first name, the last token is the
        last name; a single-token name → firstName only (lastName empty), per the
        task spec ("use name→firstName if no space")."""
        name = (name or '').strip()
        if not name:
            return '', ''
        parts = name.split()
        if len(parts) == 1:
            return parts[0], ''
        return ' '.join(parts[:-1]), parts[-1]

    # ------------------------------------------------------------------ #
    #  Outbound — response mapping                                        #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_store_exported_addresses(self, instance, partner, customer, child_addresses):
        """Stamp each returned MailingAddress GID onto the partner that produced it.

        Shopify returns ``customer.addresses`` in creation order, parallel to the
        ``addresses`` list we sent, so we zip them onto ``child_addresses`` (the
        parallel source partners, where the exporting ``partner`` itself is the
        source of its OWN address). Routing:

          * the exporting partner's own (default) address GID → its
            ``luumos_shopify_address_gid`` (its ``luumos_shopify_external_id`` already holds the
            Customer GID and must NOT be clobbered), preferring the authoritative
            ``customer.defaultAddress.id`` when present;
          * every child invoice/delivery contact's address GID →
            its ``luumos_shopify_external_id`` (+ instance), mirroring the import."""
        returned = customer.get('addresses') or []
        default_gid = (customer.get('defaultAddress') or {}).get('id')
        for source_partner, node in zip(child_addresses, returned):
            addr_gid = (node or {}).get('id')
            if not addr_gid or not source_partner:
                continue
            if source_partner == partner:
                source_partner.write({
                    'luumos_shopify_instance_id': instance.id,
                    'luumos_shopify_address_gid': default_gid or addr_gid,
                })
            else:
                source_partner.write({
                    'luumos_shopify_instance_id': instance.id,
                    'luumos_shopify_external_id': addr_gid,
                })
            source_partner._luumos_shopify_stamp_sync()

    # ------------------------------------------------------------------ #
    #  Outbound — per-address sync (UPDATE path, dedicated mutations)     #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_sync_customer_addresses(self, instance, partner, customer_gid):
        """Push the partner's own + child addresses via the dedicated
        ``customerAddress{Create,Update}`` mutations (the UPDATE path, where the
        deprecated ``CustomerInput.addresses`` is intentionally NOT sent).

        Per address:
          * MAIN partner's own address (street/city/zip present) — if
            ``partner.luumos_shopify_address_gid`` is set → customerAddressUpdate that GID
            (setAsDefault=True); else customerAddressCreate (setAsDefault=True)
            and store the returned GID in ``partner.luumos_shopify_address_gid``.
          * each CHILD (type invoice/delivery) with a usable postal address — if
            ``child.luumos_shopify_external_id`` is set → customerAddressUpdate that GID;
            else customerAddressCreate and store the returned GID in
            ``child.luumos_shopify_external_id``.

        Best-effort PER ADDRESS: any userError or exception on a single address
        is logged to luumos.shopify.log and that address is skipped — a bad address never
        fails the whole customer export. Addresses removed in Odoo are NOT
        deleted on Shopify (customerAddressDelete is a deliberate follow-up)."""
        client = instance._luumos_shopify_get_client()

        # 1) The main partner's OWN (default) address.
        own = self._luumos_shopify_mailing_address_input(partner)
        if own:
            new_gid = self._luumos_shopify_push_customer_address(
                client, instance, customer_gid, own,
                address_gid=partner.luumos_shopify_address_gid or False,
                set_as_default=True,
            )
            if new_gid:
                partner.write({
                    'luumos_shopify_instance_id': instance.id,
                    'luumos_shopify_address_gid': new_gid,
                })
                partner._luumos_shopify_stamp_sync()

        # 2) Child invoice/delivery addresses.
        children = partner.child_ids.filtered(
            lambda c: c.type in ('invoice', 'delivery'))
        for child in children:
            addr = self._luumos_shopify_mailing_address_input(child)
            if not addr:
                continue
            new_gid = self._luumos_shopify_push_customer_address(
                client, instance, customer_gid, addr,
                address_gid=child.luumos_shopify_external_id or False,
                set_as_default=False,
            )
            if new_gid:
                child.write({
                    'luumos_shopify_instance_id': instance.id,
                    'luumos_shopify_external_id': new_gid,
                })
                child._luumos_shopify_stamp_sync()

    def _luumos_shopify_push_customer_address(self, client, instance, customer_gid,
                                     address, address_gid, set_as_default):
        """Create (``address_gid`` falsy) or update one customer address.

        Returns the resulting MailingAddress GID on success, or ``None`` on any
        userError / exception (logged to luumos.shopify.log, address skipped). Never
        raises — best-effort per the contract of ``_luumos_shopify_sync_customer_addresses``."""
        try:
            with self.env.cr.savepoint():
                if address_gid:
                    result = client.execute(CUSTOMER_ADDRESS_UPDATE, {
                        'customerId': customer_gid,
                        'addressId': address_gid,
                        'address': address,
                        'setAsDefault': set_as_default,
                    })
                    payload = (result.get('data') or {}).get('customerAddressUpdate') or {}
                else:
                    result = client.execute(CUSTOMER_ADDRESS_CREATE, {
                        'customerId': customer_gid,
                        'address': address,
                        'setAsDefault': set_as_default,
                    })
                    payload = (result.get('data') or {}).get('customerAddressCreate') or {}
                user_errors = payload.get('userErrors') or []
                if user_errors:
                    self._luumos_shopify_log_address_skip(
                        instance, 'userErrors: %s' % user_errors)
                    return None
                return (payload.get('address') or {}).get('id') or address_gid or None
        except Exception as exc:  # noqa: BLE001 — best-effort; must not fail export.
            self._luumos_shopify_log_address_skip(instance, str(exc))
            return None

    def _luumos_shopify_log_address_skip(self, instance, message):
        """Log a skipped address to _logger + best-effort luumos.shopify.log. Never raises."""
        _logger.warning('shopify_connector_by_luumos: customer address sync skipped — %s', message)
        try:
            with self.env.cr.savepoint():
                self.env['luumos.shopify.log'].sudo()._luumos_shopify_log(
                    instance, 'Customer address sync skipped',
                    level='warning', direction='outbound',
                    message=message, job_line=self,
                )
        except Exception:  # noqa: BLE001 — logging must never fail the export.
            _logger.debug('shopify_connector_by_luumos: could not write luumos.shopify.log address-skip entry.')

    def _luumos_shopify_raise_on_customer_user_errors(self, user_errors, operation):
        """Raise on customerCreate / customerUpdate userErrors.

        Mirrors the product export's classifier: a throttle-flavoured error
        raises ShopifyTransientError (retryable); every other userError is a
        validation error → ShopifyAPIError (non-retryable in the drain)."""
        if not user_errors:
            return
        message = '%s userErrors: %s' % (operation, user_errors)
        transient = any(
            (err.get('code') or '') in ('THROTTLED',)
            or 'try again' in (err.get('message') or '').lower()
            for err in user_errors
        )
        if transient:
            raise ShopifyTransientError(message)
        raise ShopifyAPIError(message)

    # ------------------------------------------------------------------ #
    #  Dedup + naming helpers                                            #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_search_partner_by_email(self, email):
        """Email-primary dedup — case-insensitive, first match.

        Ports ``common_connector_library.res_partner.search_partner_by_email``
        (that library is NOT a dependency here, so the one-liner is inlined).
        """
        if not email:
            return self.env['res.partner'].browse()
        Partner = self.env['res.partner'].sudo()
        return Partner.search([
            ('email', '=ilike', email),
            ('id', 'not in', list(Partner._luumos_shopify_protected_partner_ids())),
        ], limit=1)

    @staticmethod
    def _luumos_shopify_customer_names(data):
        """First / last name, tolerating both GraphQL and webhook key casing."""
        first = data.get('firstName') or data.get('first_name') or ''
        last = data.get('lastName') or data.get('last_name') or ''
        return first, last

    @staticmethod
    def _luumos_shopify_is_full_name(first_name, last_name):
        """True when there is a first AND a last name and they are not the same
        word repeated (Shopify accounts from signup forms: "Annette Annette")."""
        first = (first_name or '').strip()
        last = (last_name or '').strip()
        return bool(first and last and first.casefold() != last.casefold())

    def _luumos_shopify_best_customer_name(self, data, email, phone):
        """``(name, is_full)`` for the contact of a Shopify customer.

        The account's first + last name, else the default address's first +
        last name. With neither, the best partial name (a repeated word once),
        email or phone, and ``is_full`` is False."""
        first, last = self._luumos_shopify_customer_names(data)
        if self._luumos_shopify_is_full_name(first, last):
            return '%s %s' % (first.strip(), last.strip()), True
        addr = data.get('defaultAddress') or data.get('default_address') or {}
        addr_first = addr.get('firstName') or addr.get('first_name') or ''
        addr_last = addr.get('lastName') or addr.get('last_name') or ''
        if self._luumos_shopify_is_full_name(addr_first, addr_last):
            return '%s %s' % (addr_first.strip(), addr_last.strip()), True
        if (first or '').strip().casefold() == (last or '').strip().casefold():
            last = ''
        return self._luumos_shopify_customer_display_name(first, last, email, phone), False

    @staticmethod
    def _luumos_shopify_customer_email(data):
        """Customer email across GraphQL / webhook / V2 shapes."""
        return (data.get('email')
                or (data.get('defaultEmailAddress') or {}).get('emailAddress')
                or False)

    @staticmethod
    def _luumos_shopify_customer_display_name(first_name, last_name, email, phone):
        """Name from first/last, falling back to email then phone."""
        name = ('%s %s' % (first_name or '', last_name or '')).strip()
        if not name:
            name = email or phone or ''
        return name or 'Shopify Customer'

    # ------------------------------------------------------------------ #
    #  Address helpers (parent → child contact structure)                #
    # ------------------------------------------------------------------ #

    def _luumos_shopify_pick_shipping_address(self, partner, addresses, default_src):
        """First address that is neither the default one nor the main contact's own."""
        default_gid = (default_src or {}).get('id')
        main_key = partner._luumos_shopify_address_key()
        for addr in addresses:
            if addr is default_src or (default_gid and addr.get('id') == default_gid):
                continue
            key = partner._luumos_shopify_address_key_of(self._luumos_shopify_child_address_vals(partner, addr))
            if key and key != main_key:
                return addr
        return None

    def _luumos_shopify_address_vals(self, addr):
        """Map a Shopify MailingAddress dict → res.partner field vals.

        Reads both GraphQL (camelCase) and webhook (snake_case) key shapes so
        the same handler serves the hydrate-fetch and webhook-body paths.
        """
        if not addr:
            return {}
        country_code = (addr.get('countryCodeV2') or addr.get('country_code')
                        or addr.get('country'))
        state_code = addr.get('provinceCode') or addr.get('province_code')
        state_name = addr.get('province')
        zipcode = addr.get('zip')
        country = self._luumos_shopify_resolve_country(country_code)
        state = self._luumos_shopify_resolve_state(country, state_code, state_name)
        return {
            'street': addr.get('address1') or False,
            'street2': addr.get('address2') or False,
            'city': addr.get('city') or False,
            'zip': zipcode or False,
            'state_id': state.id if state else False,
            'country_id': country.id if country else False,
        }

    def _luumos_shopify_child_address_vals(self, parent, addr):
        """res.partner vals of one Shopify address shown as a contact of ``parent``."""
        vals = self._luumos_shopify_address_vals(addr)
        first = addr.get('firstName') or addr.get('first_name') or ''
        last = addr.get('lastName') or addr.get('last_name') or ''
        vals.update({
            'name': ('%s %s' % (first, last)).strip() or parent.name,
            'phone': addr.get('phone') or False,
        })
        if addr.get('company'):
            vals['luumos_shopify_company_name'] = addr['company']
        # Carry the parent's email down so the address contact is reachable.
        if parent.email:
            vals['email'] = parent.email
        return vals

    def _luumos_shopify_upsert_child_address(self, parent, addr, address_type):
        """Contact for one Shopify address under ``parent``.

        Resolves through res.partner._luumos_shopify_find_or_create_address: the
        address child already linked to the address GID, the main contact
        when it is its own address, an existing child with the same address,
        or a new child. Never rewrites the address of an existing contact.
        Returns an empty recordset when the address has no street.
        """
        if not addr:
            return self.env['res.partner'].browse()
        return parent._luumos_shopify_find_or_create_address(
            self._luumos_shopify_child_address_vals(parent, addr), address_type,
            address_gid=addr.get('id') or False,
            instance=parent.luumos_shopify_instance_id or self.luumos_shopify_instance_id)

    # ------------------------------------------------------------------ #
    #  Country / state resolution (self-contained — ccl is not a dep)     #
    # ------------------------------------------------------------------ #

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
    #  Cost                                                               #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _luumos_shopify_hydrate_cost(data):
        """Best-effort GraphQL cost from a hydrate response; 0 for webhooks."""
        cost = ((data.get('extensions') or {}).get('cost') or {}) if isinstance(data, dict) else {}
        return int(cost.get('actualQueryCost') or 0)
