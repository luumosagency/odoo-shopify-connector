# -*- coding: utf-8 -*-
"""Re-linking a Shopify object after the Odoo record was deleted.

An order cancelled and then deleted in Odoo leaves its mapping rows behind.
``_luumos_shopify_resolve`` already drops a row whose record is gone, but only
callers that resolve first benefit — the fulfillment mirror on the order-import
path creates a picking and calls ``_luumos_shopify_set`` straight away, so the reimport
died on the database constraint instead::

    duplicate key value violates unique constraint
    "luumos_shopify_external_id_luumos_shopify_external_id_uniq"

These tests pin the self-heal and the one case it must NOT cover: a Shopify
object whose Odoo record is still alive is not up for grabs.
"""
from odoo.exceptions import ValidationError
from odoo.tests import TransactionCase, tagged

FULFILLMENT_GID = 'gid://shopify/Fulfillment/7000000000090'


@tagged('post_install', '-at_install')
class TestLuumosShopifyExternalIdRelink(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Relink Test Shop',
            'company_id': cls.env.company.id,
            'luumos_shopify_shop_domain': 'relink-test.myshopify.com',
        })
        cls.Mapper = cls.env['luumos.shopify.external.id']
        cls.partner = cls.env['res.partner'].create({'name': 'Relink Customer'})

    def _picking(self, name, order=None):
        """A delivery, optionally one that still belongs to a sale order.

        ``stock.picking.sale_id`` links it to the order (stored, with an
        inverse), which is what the orphan test reads — so a picking handed an ``order`` is a
        live claimant, and one without is an orphaned leftover.
        """
        picking_type = self.env['stock.picking.type'].search(
            [('code', '=', 'outgoing')], limit=1)
        vals = {
            'name': name,
            'picking_type_id': picking_type.id,
            'location_id': picking_type.default_location_src_id.id,
            'location_dest_id': picking_type.default_location_dest_id.id,
            'partner_id': self.partner.id,
        }
        if order is not None:
            vals['sale_id'] = order.id
        return self.env['stock.picking'].create(vals)

    def _order(self, name):
        return self.env['sale.order'].create({
            'name': name, 'partner_id': self.partner.id,
        })

    # ------------------------------------------------------------------ #

    def test_a_deleted_records_link_is_released(self):
        """The reimport re-links the GID to the fresh picking."""
        gone = self._picking('RELINK/OLD')
        self.Mapper._luumos_shopify_set(self.instance, gone, 'fulfillment', FULFILLMENT_GID)
        gone.unlink()

        fresh = self._picking('RELINK/NEW')
        row = self.Mapper._luumos_shopify_set(
            self.instance, fresh, 'fulfillment', FULFILLMENT_GID)

        self.assertEqual(row.res_id, fresh.id)
        self.assertEqual(
            self.Mapper.search_count([
                ('luumos_shopify_instance_id', '=', self.instance.id),
                ('external_type', '=', 'fulfillment'),
                ('external_id', '=', FULFILLMENT_GID),
            ]), 1, 'the dead row is gone, not kept beside the new one')
        self.assertEqual(
            self.Mapper._luumos_shopify_resolve(self.instance, 'fulfillment', FULFILLMENT_GID),
            fresh)

    def test_a_live_records_link_is_not_stolen(self):
        """Two live pickings cannot both be the same Shopify fulfillment."""
        owner = self._picking('RELINK/OWNER', order=self._order('RELINK/SO'))
        self.Mapper._luumos_shopify_set(self.instance, owner, 'fulfillment', FULFILLMENT_GID)

        other = self._picking('RELINK/OTHER')
        with self.assertRaises(ValidationError) as caught:
            self.Mapper._luumos_shopify_set(
                self.instance, other, 'fulfillment', FULFILLMENT_GID)
        message = str(caught.exception)
        self.assertIn('already linked', message)
        self.assertIn(str(owner.id), message)
        self.assertEqual(
            self.Mapper._luumos_shopify_resolve(self.instance, 'fulfillment', FULFILLMENT_GID),
            owner, 'the rightful owner keeps the link')

    def test_re_asserting_the_same_pair_is_a_no_op(self):
        """The mirror runs on every update — it must stay idempotent."""
        picking = self._picking('RELINK/SAME')
        first = self.Mapper._luumos_shopify_set(
            self.instance, picking, 'fulfillment', FULFILLMENT_GID)
        again = self.Mapper._luumos_shopify_set(
            self.instance, picking, 'fulfillment', FULFILLMENT_GID)
        self.assertEqual(first, again)

    def test_moving_a_record_to_a_free_gid_still_works(self):
        """Re-pointing a record at a GID nobody holds is unchanged behaviour."""
        picking = self._picking('RELINK/MOVE')
        self.Mapper._luumos_shopify_set(self.instance, picking, 'fulfillment', FULFILLMENT_GID)
        other_gid = 'gid://shopify/Fulfillment/7000000000091'
        row = self.Mapper._luumos_shopify_set(
            self.instance, picking, 'fulfillment', other_gid)
        self.assertEqual(row.external_id, other_gid)
        self.assertFalse(
            self.Mapper._luumos_shopify_resolve(self.instance, 'fulfillment', FULFILLMENT_GID))

    def test_another_instance_is_untouched(self):
        """The constraint is per instance, and so is the repair."""
        other_instance = self.env['luumos.shopify.instance'].create({
            'name': 'Relink Other Shop',
            'company_id': self.env.company.id,
            'luumos_shopify_shop_domain': 'relink-other.myshopify.com',
        })
        theirs = self._picking('RELINK/THEIRS')
        self.Mapper._luumos_shopify_set(
            other_instance, theirs, 'fulfillment', FULFILLMENT_GID)

        mine = self._picking('RELINK/MINE')
        self.Mapper._luumos_shopify_set(self.instance, mine, 'fulfillment', FULFILLMENT_GID)

        self.assertEqual(
            self.Mapper._luumos_shopify_resolve(other_instance, 'fulfillment', FULFILLMENT_GID),
            theirs)
        self.assertEqual(
            self.Mapper._luumos_shopify_resolve(self.instance, 'fulfillment', FULFILLMENT_GID),
            mine)

    # -- the record outlived its order ---------------------------------- #

    def test_an_orphaned_delivery_releases_its_fulfillment(self):
        """A reimport: order deleted, its validated delivery stayed.

        The delivery was `done` with an empty `sale_id` and still held
        ``FULFILLMENT_GID``, so an earlier version raised
        instead of letting the reimport through.
        """
        orphan = self._picking('RELINK/ORPHAN')
        self.Mapper._luumos_shopify_set(self.instance, orphan, 'fulfillment', FULFILLMENT_GID)
        self.assertFalse(orphan.sale_id, 'the sale order is gone, the picking is not')

        fresh = self._picking('RELINK/REIMPORT', order=self._order('RELINK/SO2'))
        row = self.Mapper._luumos_shopify_set(
            self.instance, fresh, 'fulfillment', FULFILLMENT_GID)

        self.assertEqual(row.res_id, fresh.id)
        self.assertEqual(
            self.Mapper._luumos_shopify_resolve(self.instance, 'fulfillment', FULFILLMENT_GID),
            fresh)
        self.assertTrue(
            orphan.exists(), 'the old delivery is history, not deleted — only its link goes')

    def test_releasing_a_link_is_written_to_the_shopify_log(self):
        """A GID changing hands is not something to discover by diffing rows."""
        orphan = self._picking('RELINK/ORPHAN/LOG')
        self.Mapper._luumos_shopify_set(self.instance, orphan, 'fulfillment', FULFILLMENT_GID)
        before = self.env['luumos.shopify.log'].search_count(
            [('luumos_shopify_instance_id', '=', self.instance.id)])

        fresh = self._picking('RELINK/REIMPORT/LOG', order=self._order('RELINK/SO3'))
        self.Mapper._luumos_shopify_set(self.instance, fresh, 'fulfillment', FULFILLMENT_GID)

        logs = self.env['luumos.shopify.log'].search(
            [('luumos_shopify_instance_id', '=', self.instance.id)], order='id desc')
        self.assertEqual(len(logs), before + 1)
        self.assertEqual(logs[0].level, 'warning')
        self.assertIn(FULFILLMENT_GID, logs[0].summary)
        self.assertIn(str(orphan.id), logs[0].summary)

    def test_a_cancelled_delivery_releases_its_fulfillment(self):
        """A cancelled delivery is history and is not competing for the GID."""
        order = self._order('RELINK/SO4')
        cancelled = self._picking('RELINK/CANCELLED', order=order)
        cancelled.action_cancel()
        self.assertEqual(cancelled.state, 'cancel')
        self.Mapper._luumos_shopify_set(self.instance, cancelled, 'fulfillment', FULFILLMENT_GID)

        fresh = self._picking('RELINK/AFTER', order=self._order('RELINK/SO5'))
        self.Mapper._luumos_shopify_set(self.instance, fresh, 'fulfillment', FULFILLMENT_GID)

        self.assertEqual(
            self.Mapper._luumos_shopify_resolve(self.instance, 'fulfillment', FULFILLMENT_GID),
            fresh)

    def test_an_orphan_keeps_a_return_link(self):
        """The release is scoped to the links a reimport re-creates.

        A return picking is not rebuilt by an order reimport, so its mapping
        stays protected by the raise even when it has no sale order.
        """
        return_gid = 'gid://shopify/Return/993311'
        orphan = self._picking('RELINK/RETURN')
        self.Mapper._luumos_shopify_set(self.instance, orphan, 'return', return_gid)

        other = self._picking('RELINK/RETURN/OTHER')
        with self.assertRaises(ValidationError):
            self.Mapper._luumos_shopify_set(self.instance, other, 'return', return_gid)
        self.assertEqual(
            self.Mapper._luumos_shopify_resolve(self.instance, 'return', return_gid), orphan)
