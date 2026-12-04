# -*- coding: utf-8 -*-
"""Cancelling or deleting an order frees its delivery's Shopify links.

The reimport self-heal (18.0.2.81.0) repairs the damage after the fact. This is
the other half, asked for on the task: do not leave the damage behind in the
first place. A delivery outlives its order, so the fulfillment GID it carries
has to be handed back when the order is cancelled or deleted — otherwise the
next import of the same Shopify order finds the object already claimed.

The echo-guard tests pin the second symptom of the same leftover: a stale stamp
elsewhere must not be mistaken for the echo of THIS order's fulfillment.
"""
from odoo.tests import TransactionCase, tagged

FULFILLMENT_GID = 'gid://shopify/Fulfillment/7000000000090'
FULFILLMENT_ORDER_GID = 'gid://shopify/FulfillmentOrder/6000000000714'
RETURN_GID = 'gid://shopify/Return/4829511834'


@tagged('post_install', '-at_install')
class TestLuumosShopifyOrderExitReleasesLinks(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Exit Test Shop',
            'company_id': cls.env.company.id,
            'luumos_shopify_shop_domain': 'exit-test.myshopify.com',
        })
        cls.Mapper = cls.env['luumos.shopify.external.id']
        cls.partner = cls.env['res.partner'].create({'name': 'Exit Customer'})

    def _order(self, name):
        return self.env['sale.order'].create({
            'name': name, 'partner_id': self.partner.id,
        })

    def _picking(self, name, order=None):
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

    def _fulfilled(self, name, order):
        """A delivery stamped the way the import stamps a fulfilled order."""
        picking = self._picking(name, order=order)
        picking.write({
            'luumos_shopify_instance_id': self.instance.id,
            'luumos_shopify_fulfillment_id': FULFILLMENT_GID,
            'luumos_shopify_fulfillment_order_id': FULFILLMENT_ORDER_GID,
        })
        self.Mapper._luumos_shopify_set(
            self.instance, picking, 'fulfillment', FULFILLMENT_GID)
        self.Mapper._luumos_shopify_set(
            self.instance, picking, 'fulfillment_order', FULFILLMENT_ORDER_GID)
        return picking

    def _rows(self, picking, external_type):
        return self.Mapper.search([
            ('luumos_shopify_instance_id', '=', self.instance.id),
            ('res_model', '=', 'stock.picking'),
            ('res_id', '=', picking.id),
            ('external_type', '=', external_type),
        ])

    # ------------------------------------------------------------------ #

    def test_cancelling_an_order_frees_its_fulfillment(self):
        order = self._order('EXIT/CANCEL')
        picking = self._fulfilled('EXIT/OUT/CANCEL', order)

        order._action_cancel()

        self.assertEqual(order.state, 'cancel')
        self.assertFalse(picking.luumos_shopify_fulfillment_id)
        self.assertFalse(picking.luumos_shopify_fulfillment_order_id)
        self.assertFalse(self._rows(picking, 'fulfillment'))
        self.assertFalse(self._rows(picking, 'fulfillment_order'))
        self.assertFalse(
            self.Mapper._luumos_shopify_resolve(
                self.instance, 'fulfillment', FULFILLMENT_GID),
            'the Shopify fulfillment is unclaimed again')

    def test_deleting_an_order_frees_its_fulfillment(self):
        order = self._order('EXIT/DELETE')
        picking = self._fulfilled('EXIT/OUT/DELETE', order)

        order.unlink()

        self.assertTrue(picking.exists(), 'the delivery outlives the order')
        self.assertFalse(picking.luumos_shopify_fulfillment_id)
        self.assertFalse(self._rows(picking, 'fulfillment'))

    def test_the_reimport_claims_the_freed_fulfillment(self):
        """The dev's workflow end to end: cancel, delete, import again."""
        order = self._order('EXIT/REIMPORT')
        self._fulfilled('EXIT/OUT/REIMPORT', order)
        order._action_cancel()
        order.unlink()

        fresh = self._picking('EXIT/OUT/REIMPORT/2', order=self._order('EXIT/SO/2'))
        row = self.Mapper._luumos_shopify_set(
            self.instance, fresh, 'fulfillment', FULFILLMENT_GID)

        self.assertEqual(row.res_id, fresh.id)
        self.assertEqual(
            self.Mapper.search_count([
                ('luumos_shopify_instance_id', '=', self.instance.id),
                ('external_type', '=', 'fulfillment'),
                ('external_id', '=', FULFILLMENT_GID),
            ]), 1)

    def test_a_return_link_survives_the_cancel(self):
        """Nothing re-creates a return link, so it is not released."""
        order = self._order('EXIT/RETURN')
        picking = self._fulfilled('EXIT/IN/RETURN', order)
        self.Mapper._luumos_shopify_set(self.instance, picking, 'return', RETURN_GID)

        order._action_cancel()

        self.assertTrue(self._rows(picking, 'return'))
        self.assertFalse(self._rows(picking, 'fulfillment'))

    def test_an_order_without_shopify_links_cancels_quietly(self):
        order = self._order('EXIT/PLAIN')
        self._picking('EXIT/OUT/PLAIN', order=order)

        order._action_cancel()

        self.assertEqual(order.state, 'cancel')

    def test_an_order_without_deliveries_cancels_quietly(self):
        order = self._order('EXIT/NODELIVERY')

        order._action_cancel()

        self.assertEqual(order.state, 'cancel')

    # ---- the echo guard reads the links through the order -------------- #

    def test_the_echo_guard_prefers_the_orders_own_delivery(self):
        orphan = self._picking('EXIT/OUT/ORPHAN')
        orphan.write({'luumos_shopify_fulfillment_id': FULFILLMENT_GID})
        self.Mapper._luumos_shopify_set(
            self.instance, orphan, 'fulfillment', FULFILLMENT_GID)
        order = self._order('EXIT/ECHO')
        own = self._picking('EXIT/OUT/ECHO', order=order)
        own.write({'luumos_shopify_fulfillment_id': FULFILLMENT_GID})

        linked = self.env['luumos.shopify.fulfillment.queue.line']._luumos_shopify_linked_picking(
            self.instance, FULFILLMENT_GID, order)

        self.assertEqual(linked, own)

    def test_an_orphaned_stamp_is_not_an_echo(self):
        """No delivery of this order carries it → the fulfillment is new."""
        orphan = self._picking('EXIT/OUT/ORPHAN2')
        orphan.write({'luumos_shopify_fulfillment_id': FULFILLMENT_GID})
        self.Mapper._luumos_shopify_set(
            self.instance, orphan, 'fulfillment', FULFILLMENT_GID)

        linked = self.env['luumos.shopify.fulfillment.queue.line']._luumos_shopify_linked_picking(
            self.instance, FULFILLMENT_GID, self._order('EXIT/ECHO2'))

        self.assertFalse(linked)

    def test_a_live_delivery_of_another_order_is_still_an_echo(self):
        """Only DEAD holders stop counting — this one is somebody's delivery."""
        other = self._order('EXIT/OTHER')
        held = self._fulfilled('EXIT/OUT/OTHER', other)

        linked = self.env['luumos.shopify.fulfillment.queue.line']._luumos_shopify_linked_picking(
            self.instance, FULFILLMENT_GID, self._order('EXIT/ECHO3'))

        self.assertEqual(linked, held)
