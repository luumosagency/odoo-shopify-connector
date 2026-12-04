# -*- coding: utf-8 -*-
"""Tests for the status fields behind Shopify > Records (18.0.2.41.0).

* ``sale.order.luumos_shopify_return_status`` — derived from the order's Shopify
  return transfers (incoming pickings with a Shopify Return ID).
* ``stock.picking.luumos_shopify_delivery_kind`` — replacement / exchange resolved at
  runtime through satellite-module fields; here (satellites absent) every
  picking is ``standard`` and the search for the other kinds is empty.
"""
from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestLuumosShopifyRecordsStatus(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Records Status Test Shop',
            'company_id': cls.env.company.id,
            'luumos_shopify_shop_domain': 'records-status-test.myshopify.com',
            'state': 'active',
        })
        cls.partner = cls.env['res.partner'].create({'name': 'Records Customer'})
        cls.warehouse = cls.env['stock.warehouse'].search(
            [('company_id', '=', cls.env.company.id)], limit=1)
        cls.order = cls.env['sale.order'].create({
            'partner_id': cls.partner.id,
            'luumos_shopify_instance_id': cls.instance.id,
        })
        cls.group = cls.env['procurement.group'].create({
            'name': cls.order.name, 'sale_id': cls.order.id,
        })
        cls.product = cls.env['product.product'].create({
            'name': 'Records Status Product', 'type': 'consu',
        })

    def _picking(self, incoming=True, **vals):
        """A transfer of the order: picking.group_id (and so sale_id) is
        related to its moves, so the picking needs one move carrying the
        order's procurement group to show up in order.picking_ids."""
        ptype = self.warehouse.in_type_id if incoming else self.warehouse.out_type_id
        src = ptype.default_location_src_id.id or self.env.ref('stock.stock_location_suppliers').id
        dest = ptype.default_location_dest_id.id or self.env.ref('stock.stock_location_customers').id
        vals.update({
            'partner_id': self.partner.id,
            'picking_type_id': ptype.id,
            'location_id': src,
            'location_dest_id': dest,
            'move_ids': [(0, 0, {
                'name': self.product.name,
                'product_id': self.product.id,
                'product_uom_qty': 1,
                'product_uom': self.product.uom_id.id,
                'location_id': src,
                'location_dest_id': dest,
                'group_id': self.group.id,
            })],
        })
        return self.env['stock.picking'].create(vals)

    @staticmethod
    def _set_state(picking, state):
        # picking.state is computed from its moves.
        picking.move_ids.write({'state': state})

    # ---- return status ------------------------------------------------- #

    def test_no_return_picking_means_no_return(self):
        self.assertEqual(self.order.luumos_shopify_return_status, 'NO_RETURN')
        self._picking(incoming=False)  # a plain delivery does not count
        self.assertEqual(self.order.luumos_shopify_return_status, 'NO_RETURN')

    def test_open_return_is_requested_then_returned_when_done(self):
        ret = self._picking(luumos_shopify_return_id='gid://shopify/Return/1')
        self.assertIn(ret, self.order.picking_ids)
        self.assertEqual(ret.sale_id, self.order)
        self.assertEqual(self.order.luumos_shopify_return_status, 'RETURN_REQUESTED')
        self._set_state(ret, 'done')
        self.assertEqual(self.order.luumos_shopify_return_status, 'RETURNED')

    def test_mixed_returns_are_in_progress_and_cancelled_ignored(self):
        first = self._picking(luumos_shopify_return_id='gid://shopify/Return/2')
        second = self._picking(luumos_shopify_return_id='gid://shopify/Return/3')
        self._set_state(first, 'done')
        self.assertEqual(self.order.luumos_shopify_return_status, 'IN_PROGRESS')
        self._set_state(second, 'cancel')
        self.assertEqual(self.order.luumos_shopify_return_status, 'RETURNED',
                         'a cancelled return transfer must not count')
        self._set_state(first, 'cancel')
        self.assertEqual(self.order.luumos_shopify_return_status, 'NO_RETURN')

    # ---- payment stamps ------------------------------------------------ #

    def test_payment_stamp_sync_sets_initial_once(self):
        journal = self.env['account.journal'].search(
            [('type', '=', 'bank'), ('company_id', '=', self.env.company.id)], limit=1)
        payment = self.env['account.payment'].create({
            'partner_id': self.partner.id, 'amount': 10.0,
            'payment_type': 'inbound', 'partner_type': 'customer',
            'journal_id': journal.id,
        })
        self.assertFalse(payment.luumos_shopify_initial_sync_date)
        payment._luumos_shopify_stamp_sync()
        initial = payment.luumos_shopify_initial_sync_date
        self.assertTrue(initial)
        self.assertEqual(payment.luumos_shopify_last_sync_date, initial)
        payment._luumos_shopify_stamp_sync()
        self.assertEqual(payment.luumos_shopify_initial_sync_date, initial, 'initial is set once')

    # ---- delivery kind ------------------------------------------------- #

    def test_delivery_kind_defaults_to_standard(self):
        picking = self._picking(incoming=False)
        self.assertEqual(picking.luumos_shopify_delivery_kind, 'standard')

    def test_delivery_kind_search_is_safe_without_satellites(self):
        picking = self._picking(incoming=False)
        Picking = self.env['stock.picking']
        self.assertIn(picking, Picking.search([('luumos_shopify_delivery_kind', '=', 'standard')]))
        self.assertIn(picking, Picking.search([('luumos_shopify_delivery_kind', '!=', 'exchange')]))
        kinds = Picking._luumos_shopify_delivery_kind_domains()
        for kind in ('replacement', 'exchange'):
            found = Picking.search([('luumos_shopify_delivery_kind', '=', kind)])
            if kinds[kind] is None:
                self.assertFalse(found, '%s must be empty when its module is absent' % kind)
            else:
                self.assertNotIn(picking, found)
