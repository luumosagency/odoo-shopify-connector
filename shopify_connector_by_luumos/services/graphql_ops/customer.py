# -*- coding: utf-8 -*-
"""Customer entity GraphQL operations.

Fetch-by-GID used by luumos.shopify.customer.queue.line._luumos_shopify_hydrate_query().
Validated against the Shopify Admin GraphQL schema (2026-04).

Note: Customer.email / Customer.phone / Customer.addresses are deprecated on the
Admin API in favour of defaultEmailAddress.emailAddress / defaultPhoneNumber.
phoneNumber / addressesV2. They still resolve and match the existing order
handler's `customer { email }` shape, so they are kept here for consistency; switch
to the V2 fields if the target API version has removed them.
"""

# Full customer hydrate: identity + default address (+ a bounded address list),
# each address carrying the per-address name / company / street2 / province the
# customer handler needs to build billing + shipping child contacts. Bind $id to
# the customer GID (gid://shopify/Customer/<n>).
CUSTOMER_HYDRATE = """
            query customerHydrate($id: ID!) {
                customer(id: $id) {
                    id
                    legacyResourceId
                    firstName
                    lastName
                    email
                    phone
                    tags
                    note
                    defaultAddress {
                        id firstName lastName company
                        address1 address2 city
                        province provinceCode
                        country countryCodeV2 zip phone
                    }
                    addresses {
                        id firstName lastName company
                        address1 address2 city
                        province provinceCode
                        country countryCodeV2 zip phone
                    }
                }
            }
        """

# Resolve a customer GID from an email (manual import "by email"): Shopify's
# customer search supports `query:"email:foo@bar.com"`. Bind $query to that
# string. Returns the first (best) match's GID.
CUSTOMER_SEARCH_BY_EMAIL = """
            query customerByEmail($query: String!) {
                customers(first: 1, query: $query) {
                    edges { node { id } }
                }
            }
        """

# Migration match import (Odoo ← Shopify identity only): paginate every Shopify
# customer, returning just the identity keys the match engine needs (id + the
# email/phone match candidates + names for logging). Bind $cursor to the previous
# page's endCursor (null for the first page). email / phone are the deprecated-but-
# resolving fields the rest of this handler reads (kept for consistency — see the
# module note above); validated 2026-04 (INFORM: email/phone deprecated).
# $query (null = every customer) narrows it to one search, e.g. email:"a@b.ch",
# for a per-contact import in Manual Operations.
CUSTOMERS_MIGRATION_QUERY = """
            query customersMigration($cursor: String, $query: String) {
                customers(first: 100, after: $cursor, query: $query) {
                    edges {
                        node {
                            id
                            email
                            phone
                            firstName
                            lastName
                        }
                    }
                    pageInfo { hasNextPage endCursor }
                }
            }
        """

# ---------------------------------------------------------------------------
# EXPORT (Odoo → Shopify) — customer export.
#
# customerCreate / customerUpdate both take a single `input: CustomerInput!`.
# Validated against the Admin GraphQL schema (2026-04) via shopify-dev-mcp:
#
#   CustomerInput fields used here:
#     id        ID       (customerUpdate only — the target Customer GID)
#     firstName String
#     lastName  String
#     email     String
#     phone     String
#     note      String
#     tags      [String!]
#     addresses [MailingAddressInput!]   ← DEPRECATED but still resolving.
#         Shopify recommends the dedicated customerAddress{Create,Update,Delete}
#         mutations. We send `addresses` ONLY on CREATE (it seeds the address
#         book in one round-trip). On UPDATE we send core fields only and leave
#         address reconciliation to the dedicated mutations (follow-up), so an
#         update never clobbers the customer's Shopify-side address list.
#
#   MailingAddressInput fields used here (validated):
#     firstName lastName company address1 address2 city
#     provinceCode (String, e.g. "QC")  countryCode (CountryCode enum, 2-letter)
#     zip phone
#     NOTE: MailingAddressInput has NO `province` / `country` NAME fields — only
#     the *Code variants — so we map res.country.code / res.country.state.code.
#
# Required access scope: write_customers (already granted; read_customers is
# implied by the create/update payload's customer read-back).
#
# Return selection kept tight: the customer GID plus defaultAddress / addresses
# GIDs so the handler can stamp the customer GID on the partner and the returned
# MailingAddress GIDs onto the matching child address partners.
# ---------------------------------------------------------------------------

CUSTOMER_CREATE = """
            mutation customerCreate($input: CustomerInput!) {
                customerCreate(input: $input) {
                    customer {
                        id
                        defaultAddress { id }
                        addresses { id }
                    }
                    userErrors { field message }
                }
            }
        """

CUSTOMER_UPDATE = """
            mutation customerUpdate($input: CustomerInput!) {
                customerUpdate(input: $input) {
                    customer {
                        id
                        defaultAddress { id }
                        addresses { id }
                    }
                    userErrors { field message }
                }
            }
        """

# ---------------------------------------------------------------------------
# EXPORT — dedicated per-address mutations (used on the UPDATE path, where the
# deprecated CustomerInput.addresses is intentionally NOT sent so it can't
# clobber Shopify's address list). These push edited Odoo addresses back one at
# a time.
#
# Validated against the Admin GraphQL schema (2026-04) via shopify-dev-mcp:
#
#   customerAddressCreate(
#       customerId: ID!            ← the parent Customer GID
#       address: MailingAddressInput!
#       setAsDefault: Boolean      ← True for the main partner's own address
#   ) { address { id } userErrors { field message } }
#
#   customerAddressUpdate(
#       customerId: ID!            ← REQUIRED (not addressId-only!) — the parent
#                                    Customer GID the address belongs to
#       addressId: ID!             ← the target MailingAddress GID
#       address: MailingAddressInput!
#       setAsDefault: Boolean
#   ) { address { id } userErrors { field message } }
#
#   NOTE: the payload field is `address` (a MailingAddress), NOT `customerAddress`.
#   MailingAddressInput reuses the exact validated field set from CustomerInput
#   .addresses above (firstName lastName company address1 address2 city
#   provinceCode countryCode zip phone).
#
# Required access scope: write_customers (same as customerCreate/Update).
# ---------------------------------------------------------------------------

CUSTOMER_ADDRESS_CREATE = """
            mutation customerAddressCreate($customerId: ID!, $address: MailingAddressInput!, $setAsDefault: Boolean) {
                customerAddressCreate(customerId: $customerId, address: $address, setAsDefault: $setAsDefault) {
                    address { id }
                    userErrors { field message }
                }
            }
        """

CUSTOMER_ADDRESS_UPDATE = """
            mutation customerAddressUpdate($customerId: ID!, $addressId: ID!, $address: MailingAddressInput!, $setAsDefault: Boolean) {
                customerAddressUpdate(customerId: $customerId, addressId: $addressId, address: $address, setAsDefault: $setAsDefault) {
                    address { id }
                    userErrors { field message }
                }
            }
        """

