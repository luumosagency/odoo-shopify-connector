# -*- coding: utf-8 -*-
"""Test helper: the sale line a test transfer's move belongs to.

Odoo 19 links a transfer to its sale order only through its moves'
``sale_line_id`` (``stock.picking.sale_id`` is computed from it), so a test
delivery needs its move on an order line, as every real delivery is.
"""


def sale_line_for(order, product, qty=1.0):
    """The line of ``order`` selling ``product``; a draft order gets one."""
    line = order.order_line.filtered(lambda l: l.product_id == product)[:1]
    if line or not order:
        return line
    return order.env['sale.order.line'].create({
        'order_id': order.id,
        'product_id': product.id,
        'product_uom_qty': qty,
    })
