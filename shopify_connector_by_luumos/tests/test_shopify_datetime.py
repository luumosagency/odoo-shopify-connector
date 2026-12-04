# -*- coding: utf-8 -*-
"""Shopify timestamps actually parse now.

Four call sites shared one idiom —
``fields.Datetime.to_datetime(value.replace('Z', '').split('+')[0])`` — and it
never worked: Odoo's ``to_datetime`` accepts only ``'%Y-%m-%d %H:%M:%S'``, so
the ``T`` separator Shopify always sends made it raise, and every caller
swallowed the exception and stored False. Where a value carried an offset,
stripping it would have labelled a local time as UTC on top of that.

Found while fixing the products/* webhook shape: a product import that reached
``publishedAt`` correctly still wrote an empty ``luumos_shopify_published_at``.
"""
from datetime import date, datetime

from odoo.tests import TransactionCase, tagged

from odoo.addons.shopify_connector_by_luumos.services.shopify_datetime import (
    luumos_shopify_parse_date,
    luumos_shopify_parse_datetime,
)


@tagged('post_install', '-at_install')
class TestLuumosShopifyDatetimeParsing(TransactionCase):

    def test_the_shape_shopify_actually_sends(self):
        # THE regression: a `T` separator with a Z suffix, which is what every
        # GraphQL timestamp looks like and what always used to answer False.
        self.assertEqual(luumos_shopify_parse_datetime('2026-09-29T10:29:48Z'),
                         datetime(2026, 9, 29, 10, 29, 48))

    def test_an_offset_is_converted_not_stripped(self):
        # 12:29:48 in Zurich is 10:29:48 UTC. The old idiom stored 12:29:48.
        self.assertEqual(luumos_shopify_parse_datetime('2026-09-29T12:29:48+02:00'),
                         datetime(2026, 9, 29, 10, 29, 48))

    def test_a_naive_iso_value_is_taken_as_is(self):
        self.assertEqual(luumos_shopify_parse_datetime('2026-09-29T10:29:48'),
                         datetime(2026, 9, 29, 10, 29, 48))

    def test_odoos_own_format_still_parses(self):
        self.assertEqual(luumos_shopify_parse_datetime('2026-09-29 10:29:48'),
                         datetime(2026, 9, 29, 10, 29, 48))

    def test_a_bare_date_parses_to_midnight(self):
        self.assertEqual(luumos_shopify_parse_datetime('2026-09-29'),
                         datetime(2026, 9, 29, 0, 0, 0))

    def test_an_already_parsed_value_passes_through(self):
        self.assertEqual(luumos_shopify_parse_datetime(datetime(2026, 9, 29, 10, 29, 48)),
                         datetime(2026, 9, 29, 10, 29, 48))
        self.assertEqual(luumos_shopify_parse_datetime(date(2026, 9, 29)),
                         datetime(2026, 9, 29, 0, 0, 0))

    def test_nothing_and_nonsense_answer_false_rather_than_raising(self):
        # A timestamp is never worth failing an import over — but it must not
        # be quietly invented either.
        for value in (None, False, '', 'not a date', '2026-13-45T99:99:99Z', 42):
            self.assertIs(luumos_shopify_parse_datetime(value), False, repr(value))

    def test_the_date_variant_reduces_and_does_not_crash_on_false(self):
        # The payout site called .date() on the False it had just produced.
        self.assertEqual(luumos_shopify_parse_date('2026-09-29T12:29:48+02:00'),
                         date(2026, 9, 29))
        self.assertIs(luumos_shopify_parse_date('not a date'), False)

    def test_every_queue_helper_delegates_to_it(self):
        # One idiom, one implementation — the four sites must not drift again.
        for model, method in (
                ('luumos.shopify.product.queue.line', '_luumos_shopify_parse_dt'),
                ('luumos.shopify.order.queue.line', '_luumos_shopify_parse_dt'),
                ('luumos.shopify.refund.queue.line', '_luumos_shopify_parse_dt'),
        ):
            parse = getattr(self.env[model], method)
            self.assertEqual(parse('2026-09-29T10:29:48Z'),
                             datetime(2026, 9, 29, 10, 29, 48), model)
        self.assertEqual(
            self.env['luumos.shopify.payout']._luumos_shopify_parse_date('2026-09-29T10:29:48Z'),
            date(2026, 9, 29))
