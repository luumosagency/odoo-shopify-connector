# -*- coding: utf-8 -*-
"""Customer EXPORT (Odoo → Shopify) tests.

Network-free: ``luumos.shopify.instance._luumos_shopify_get_client`` is monkeypatched to a fake
recording client whose ``execute`` answers customerCreate / customerUpdate and
the CUSTOMER_SEARCH_BY_EMAIL query from scripted data, so ``_process_outbound``
runs end-to-end (create-vs-update-vs-search decision → input build → GID storage
→ stamp) without a live Shopify client.

Every queue line is created against a real header (luumos_shopify_queue_id is
required=True) and passes luumos_shopify_instance_id.
"""
from odoo.tests import TransactionCase, tagged

from odoo.addons.shopify_connector_by_luumos.services.graphql_client import ShopifyAPIError

CUSTOMER_GID = 'gid://shopify/Customer/8008008008'
FOUND_GID = 'gid://shopify/Customer/7007007007'
ADDRESS_GIDS = [
    'gid://shopify/MailingAddress/8008008008?model_name=CustomerAddress&id=1',
    'gid://shopify/MailingAddress/8008008008?model_name=CustomerAddress&id=2',
]
# GID a customerAddressCreate hands back for a brand-new Odoo address.
NEW_ADDR_GID = 'gid://shopify/MailingAddress/9009009009?model_name=CustomerAddress&id=9'


class _FakeClient:
    """Records every call; answers customer mutations, the per-address
    mutations, and the email search from scripted data.

    ``address_user_errors`` (when set) makes every customerAddress{Create,Update}
    return a userError so the best-effort skip path can be exercised.
    ``address_create_gid`` is the GID a customerAddressCreate returns; a
    customerAddressUpdate echoes back the ``addressId`` it was given.
    """

    def __init__(self, customer=None, user_errors=None, search_gid=None,
                 address_create_gid=NEW_ADDR_GID, address_user_errors=None):
        self.calls = []
        self.customer = customer
        self.user_errors = user_errors or []
        self.search_gid = search_gid
        self.address_create_gid = address_create_gid
        self.address_user_errors = address_user_errors or []

    def execute(self, query, variables=None):
        self.calls.append((query, variables))
        if 'customerByEmail' in query:
            edges = [{'node': {'id': self.search_gid}}] if self.search_gid else []
            return {'data': {'customers': {'edges': edges}}}
        # NOTE: check the per-address mutations first — "customerAddressCreate"
        # does not contain the substring "customerCreate", but keep it explicit.
        if 'customerAddressCreate' in query:
            address = None if self.address_user_errors else {'id': self.address_create_gid}
            return {'data': {'customerAddressCreate': {
                'address': address,
                'userErrors': self.address_user_errors,
            }}}
        if 'customerAddressUpdate' in query:
            addr_id = (variables or {}).get('addressId')
            address = None if self.address_user_errors else {'id': addr_id}
            return {'data': {'customerAddressUpdate': {
                'address': address,
                'userErrors': self.address_user_errors,
            }}}
        if 'customerCreate' in query:
            return {'data': {'customerCreate': {
                'customer': self.customer,
                'userErrors': self.user_errors,
            }}}
        if 'customerUpdate' in query:
            return {'data': {'customerUpdate': {
                'customer': self.customer,
                'userErrors': self.user_errors,
            }}}
        return {'data': {}}

    def op_calls(self, marker):
        return [c for c in self.calls if marker in c[0]]


@tagged('post_install', '-at_install')
class TestLuumosShopifyCustomerExport(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Customer Export Test Shop',
            'company_id': cls.env.company.id,
            'luumos_shopify_shop_domain': 'customer-export-test.myshopify.com',
            'state': 'active',
        })
        cls.ExternalId = cls.env['luumos.shopify.external.id']
        cls.country_ch = cls.env.ref('base.ch')

    # -- helpers ------------------------------------------------------- #

    def _make_partner(self, **overrides):
        vals = {
            'name': 'Ada Lovelace',
            'email': 'ada@example.com',
            'phone': '+41791112233',
            'street': 'Bahnhofstrasse 1',
            'city': 'Zurich',
            'zip': '8001',
            'country_id': self.country_ch.id,
            'customer_rank': 1,
        }
        vals.update(overrides)
        return self.env['res.partner'].create(vals)

    def _make_line(self, partner, external_id=None):
        queue = self.env['luumos.shopify.customer.queue'].create({
            'luumos_shopify_instance_id': self.instance.id,
        })
        return self.env['luumos.shopify.customer.queue.line'].create({
            'luumos_shopify_queue_id': queue.id,
            'luumos_shopify_instance_id': self.instance.id,
            'entity_type': 'customer',
            'direction': 'outbound',
            'res_model': 'res.partner',
            'res_id': partner.id,
            'external_id': external_id or None,
        })

    def _customer_node(self, addresses=None):
        return {
            'id': CUSTOMER_GID,
            'defaultAddress': {'id': ADDRESS_GIDS[0]},
            'addresses': addresses if addresses is not None else [
                {'id': ADDRESS_GIDS[0]},
            ],
        }

    def _patch_client(self, fake):
        self.patch(type(self.instance), '_luumos_shopify_get_client', lambda self: fake)

    # -- tests --------------------------------------------------------- #

    def test_the_shopify_address_company_goes_back_out(self):
        """Odoo 20 has no res.partner.company_name: the company line of an
        imported Shopify address is kept on the contact and exported again."""
        partner = self._make_partner(luumos_shopify_company_name='Tanzschule Muster AG')
        address = self._make_line(partner)._luumos_shopify_mailing_address_input(partner)
        self.assertEqual(address['company'], 'Tanzschule Muster AG')

    def test_export_create_new_email(self):
        """No GID, email search returns none → customerCreate; GID stored +
        stamped; addresses included on create; firstName/lastName split."""
        partner = self._make_partner()
        fake = _FakeClient(customer=self._customer_node(), search_gid=None)
        self._patch_client(fake)
        line = self._make_line(partner)

        result = line._process_outbound()
        self.assertEqual(result, {'actual_cost': 10})

        # Searched by email first (no GID known), then CREATE (not UPDATE).
        self.assertEqual(len(fake.op_calls('customerByEmail')), 1)
        create_calls = fake.op_calls('customerCreate')
        self.assertEqual(len(create_calls), 1)
        self.assertFalse(fake.op_calls('customerUpdate'))

        customer_input = create_calls[0][1]['input']
        self.assertNotIn('id', customer_input)  # CREATE carries no GID.
        self.assertEqual(customer_input['firstName'], 'Ada')
        self.assertEqual(customer_input['lastName'], 'Lovelace')
        self.assertEqual(customer_input['email'], 'ada@example.com')
        self.assertEqual(customer_input['phone'], '+41791112233')
        # Addresses sent on CREATE, mapped with the *Code variants.
        self.assertTrue(customer_input.get('addresses'))
        addr = customer_input['addresses'][0]
        self.assertEqual(addr['address1'], 'Bahnhofstrasse 1')
        self.assertEqual(addr['city'], 'Zurich')
        self.assertEqual(addr['zip'], '8001')
        self.assertEqual(addr['countryCode'], 'CH')

        # Customer GID stored on partner + external.id mapping + stamped.
        partner.invalidate_recordset()
        self.assertEqual(partner.luumos_shopify_external_id, CUSTOMER_GID)
        self.assertEqual(partner.luumos_shopify_instance_id, self.instance)
        self.assertTrue(partner.luumos_shopify_initial_sync_date)
        self.assertTrue(partner.luumos_shopify_last_sync_date)
        self.assertEqual(
            self.ExternalId._luumos_shopify_resolve(self.instance, 'customer', CUSTOMER_GID),
            partner,
        )

    def test_export_update_existing_gid(self):
        """partner.luumos_shopify_external_id set → customerUpdate carrying that GID; no
        email search; no addresses on the update input."""
        partner = self._make_partner(luumos_shopify_external_id=CUSTOMER_GID)
        self.ExternalId._luumos_shopify_set(self.instance, partner, 'customer', CUSTOMER_GID)
        fake = _FakeClient(customer=self._customer_node())
        self._patch_client(fake)
        line = self._make_line(partner, external_id=CUSTOMER_GID)

        line._process_outbound()

        self.assertFalse(fake.op_calls('customerByEmail'))  # GID known → no search.
        self.assertFalse(fake.op_calls('customerCreate'))
        update_calls = fake.op_calls('customerUpdate')
        self.assertEqual(len(update_calls), 1)
        customer_input = update_calls[0][1]['input']
        self.assertEqual(customer_input['id'], CUSTOMER_GID)
        # Addresses are NOT clobbered on UPDATE (deprecated input path).
        self.assertNotIn('addresses', customer_input)

    def test_export_email_found_on_shopify(self):
        """No GID but email exists on Shopify → customerUpdate with the found
        GID, and the GID is adopted onto the partner."""
        partner = self._make_partner()
        fake = _FakeClient(
            customer={'id': FOUND_GID, 'defaultAddress': None, 'addresses': []},
            search_gid=FOUND_GID,
        )
        self._patch_client(fake)
        line = self._make_line(partner)

        line._process_outbound()

        self.assertEqual(len(fake.op_calls('customerByEmail')), 1)
        self.assertFalse(fake.op_calls('customerCreate'))
        update_calls = fake.op_calls('customerUpdate')
        self.assertEqual(len(update_calls), 1)
        self.assertEqual(update_calls[0][1]['input']['id'], FOUND_GID)

        partner.invalidate_recordset()
        self.assertEqual(partner.luumos_shopify_external_id, FOUND_GID)
        self.assertEqual(
            self.ExternalId._luumos_shopify_resolve(self.instance, 'customer', FOUND_GID),
            partner,
        )

    def test_export_stores_child_address_gids(self):
        """Returned MailingAddress GIDs land on the matching child partners."""
        partner = self._make_partner()
        child = self.env['res.partner'].create({
            'name': 'Ada Lovelace',
            'type': 'delivery',
            'parent_id': partner.id,
            'street': 'Seefeldstrasse 9',
            'city': 'Zurich',
            'zip': '8008',
            'country_id': self.country_ch.id,
        })
        fake = _FakeClient(customer=self._customer_node(addresses=[
            {'id': ADDRESS_GIDS[0]},
            {'id': ADDRESS_GIDS[1]},
        ]))
        self._patch_client(fake)
        line = self._make_line(partner)

        line._process_outbound()

        customer_input = fake.op_calls('customerCreate')[0][1]['input']
        self.assertEqual(len(customer_input['addresses']), 2)  # own + child.

        # On CREATE the main partner keeps the CUSTOMER GID in luumos_shopify_external_id
        # and its OWN (default) address GID lands in luumos_shopify_address_gid; the child
        # address GID lands in the child's luumos_shopify_external_id.
        partner.invalidate_recordset()
        child.invalidate_recordset()
        self.assertEqual(partner.luumos_shopify_external_id, CUSTOMER_GID)
        self.assertEqual(partner.luumos_shopify_address_gid, ADDRESS_GIDS[0])
        self.assertEqual(child.luumos_shopify_external_id, ADDRESS_GIDS[1])
        self.assertTrue(child.luumos_shopify_last_sync_date)

    # -- UPDATE-path per-address sync (dedicated mutations) ------------ #

    def test_export_update_syncs_existing_addresses(self):
        """UPDATE path: main partner with luumos_shopify_address_gid + a child with a
        MailingAddress GID → both go through customerAddressUpdate (never
        create), each carrying the parent customerId + its own addressId."""
        partner = self._make_partner(
            luumos_shopify_external_id=CUSTOMER_GID, luumos_shopify_address_gid=ADDRESS_GIDS[0])
        self.ExternalId._luumos_shopify_set(self.instance, partner, 'customer', CUSTOMER_GID)
        child = self.env['res.partner'].create({
            'name': 'Ada Lovelace',
            'type': 'delivery',
            'parent_id': partner.id,
            'street': 'Seefeldstrasse 9',
            'city': 'Zurich',
            'zip': '8008',
            'country_id': self.country_ch.id,
            'luumos_shopify_external_id': ADDRESS_GIDS[1],
        })
        fake = _FakeClient(customer=self._customer_node())
        self._patch_client(fake)
        line = self._make_line(partner, external_id=CUSTOMER_GID)

        line._process_outbound()

        # customerUpdate carried NO addresses; both addresses went via
        # customerAddressUpdate, none via customerAddressCreate.
        self.assertNotIn('addresses', fake.op_calls('customerUpdate')[0][1]['input'])
        update_calls = fake.op_calls('customerAddressUpdate')
        self.assertEqual(len(update_calls), 2)
        self.assertFalse(fake.op_calls('customerAddressCreate'))
        # Own address: setAsDefault=True, addressId is the stored default GID,
        # customerId is the parent Customer GID.
        own_vars = update_calls[0][1]
        self.assertEqual(own_vars['customerId'], CUSTOMER_GID)
        self.assertEqual(own_vars['addressId'], ADDRESS_GIDS[0])
        self.assertTrue(own_vars['setAsDefault'])
        # Child address: setAsDefault=False, addressId is the child's GID.
        child_vars = update_calls[1][1]
        self.assertEqual(child_vars['customerId'], CUSTOMER_GID)
        self.assertEqual(child_vars['addressId'], ADDRESS_GIDS[1])
        self.assertFalse(child_vars['setAsDefault'])

    def test_export_update_creates_new_addresses(self):
        """UPDATE path: main partner without luumos_shopify_address_gid + a new Odoo child
        (no GID) → customerAddressCreate for both; returned GIDs get stored."""
        partner = self._make_partner(luumos_shopify_external_id=CUSTOMER_GID)
        self.ExternalId._luumos_shopify_set(self.instance, partner, 'customer', CUSTOMER_GID)
        child = self.env['res.partner'].create({
            'name': 'Grace Hopper',
            'type': 'invoice',
            'parent_id': partner.id,
            'street': 'Limmatquai 2',
            'city': 'Zurich',
            'zip': '8001',
            'country_id': self.country_ch.id,
        })
        fake = _FakeClient(customer=self._customer_node(), address_create_gid=NEW_ADDR_GID)
        self._patch_client(fake)
        line = self._make_line(partner, external_id=CUSTOMER_GID)

        line._process_outbound()

        # No GIDs known → both addresses created, none updated.
        create_calls = fake.op_calls('customerAddressCreate')
        self.assertEqual(len(create_calls), 2)
        self.assertFalse(fake.op_calls('customerAddressUpdate'))
        # Own address is created with setAsDefault=True; child with False.
        self.assertTrue(create_calls[0][1]['setAsDefault'])
        self.assertEqual(create_calls[0][1]['customerId'], CUSTOMER_GID)
        self.assertFalse(create_calls[1][1]['setAsDefault'])

        # Returned GIDs stored: main → luumos_shopify_address_gid, child → luumos_shopify_external_id.
        partner.invalidate_recordset()
        child.invalidate_recordset()
        self.assertEqual(partner.luumos_shopify_address_gid, NEW_ADDR_GID)
        self.assertEqual(partner.luumos_shopify_external_id, CUSTOMER_GID)  # unchanged.
        self.assertEqual(child.luumos_shopify_external_id, NEW_ADDR_GID)
        self.assertTrue(child.luumos_shopify_last_sync_date)

    def test_export_update_address_user_error_swallowed(self):
        """UPDATE path: a per-address userError is logged + skipped — the export
        still succeeds and the address GID is NOT stored."""
        partner = self._make_partner(luumos_shopify_external_id=CUSTOMER_GID)
        self.ExternalId._luumos_shopify_set(self.instance, partner, 'customer', CUSTOMER_GID)
        fake = _FakeClient(
            customer=self._customer_node(),
            address_user_errors=[{'field': ['address', 'zip'], 'message': 'Zip is invalid'}],
        )
        self._patch_client(fake)
        line = self._make_line(partner, external_id=CUSTOMER_GID)

        # Export succeeds despite the address failure.
        result = line._process_outbound()
        self.assertEqual(result, {'actual_cost': 10})
        # The address create was attempted (own address has no GID) but errored.
        self.assertEqual(len(fake.op_calls('customerAddressCreate')), 1)

        # Customer GID stored (export succeeded); no address GID captured.
        partner.invalidate_recordset()
        self.assertEqual(partner.luumos_shopify_external_id, CUSTOMER_GID)
        self.assertFalse(partner.luumos_shopify_address_gid)
        # A luumos.shopify.log warning was written for the skipped address.
        log = self.env['luumos.shopify.log'].search([
            ('luumos_shopify_instance_id', '=', self.instance.id),
            ('summary', '=', 'Customer address sync skipped'),
        ], limit=1)
        self.assertTrue(log)
        self.assertEqual(log.level, 'warning')

    def test_export_user_errors_raise(self):
        """customerCreate validation userErrors → ShopifyAPIError (non-transient)."""
        partner = self._make_partner()
        fake = _FakeClient(customer=None, user_errors=[
            {'field': ['input', 'email'], 'message': 'Email is invalid'},
        ], search_gid=None)
        self._patch_client(fake)
        line = self._make_line(partner)

        with self.assertRaises(ShopifyAPIError):
            line._process_outbound()
        # Nothing stored when the mutation itself failed.
        partner.invalidate_recordset()
        self.assertFalse(partner.luumos_shopify_external_id)
