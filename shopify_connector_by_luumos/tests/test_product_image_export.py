# -*- coding: utf-8 -*-
"""Product IMAGE export via Shopify staged uploads (Odoo → Shopify).

Network-free: the client's `execute` is monkeypatched to answer
stagedUploadsCreate from scripted data, AND the module-level multipart HTTP
POST (`_luumos_shopify_post_staged_upload`) is monkeypatched so no real network is
touched. We assert that a template with an image yields FileSetInput entries
pointing at the Shopify-hosted resourceUrl, and that an upload failure yields
[] without raising.

Every queue line is created against a real header (luumos_shopify_queue_id is
required=True) and carries luumos_shopify_instance_id.
"""
from odoo.tests import TransactionCase, tagged

from odoo.addons.shopify_connector_by_luumos.models.queues import luumos_shopify_product_queue as pq_mod

FAKE_RESOURCE_URL = (
    'https://shopify-staged-uploads.storage.googleapis.com/'
    'tmp/26371970/products/abc123/template.png'
)

# A 1x1 transparent PNG (base64 string) so image_1920 is truthy → a file is staged.
PNG_1x1 = (
    'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk'
    '+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=='
)


class _FakeStagingClient:
    """Records calls; answers stagedUploadsCreate from scripted data."""

    def __init__(self, staged_targets=None, user_errors=None):
        self.calls = []
        self.user_errors = user_errors or []
        if staged_targets is None:
            staged_targets = [{
                'url': 'https://shopify-staged-uploads.storage.googleapis.com/',
                'resourceUrl': FAKE_RESOURCE_URL,
                'parameters': [
                    {'name': 'key', 'value': 'tmp/26371970/products/abc123/template.png'},
                    {'name': 'policy', 'value': 'eyJ4eHgiOiJ5eXkifQ=='},
                    {'name': 'x-goog-signature', 'value': 'deadbeef'},
                ],
            }]
        self.staged_targets = staged_targets

    def execute(self, query, variables=None):
        self.calls.append((query, variables))
        if 'stagedUploadsCreate' in query:
            return {'data': {'stagedUploadsCreate': {
                'stagedTargets': self.staged_targets,
                'userErrors': self.user_errors,
            }}}
        return {'data': {}}


@tagged('post_install', '-at_install')
class TestLuumosShopifyProductImageExport(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.instance = cls.env['luumos.shopify.instance'].create({
            'name': 'Image Export Test Shop',
            'company_id': cls.env.company.id,
            'luumos_shopify_shop_domain': 'image-export-test.myshopify.com',
            'state': 'active',
        })
        cls.template = cls.env['product.template'].create({
            'name': 'Merino Wool Beanie',
            'list_price': 39.0,
            'luumos_shopify_status': 'active',
            'image_1920': PNG_1x1,
        })

    # -- helpers ------------------------------------------------------- #

    def _make_line(self):
        queue = self.env['luumos.shopify.product.queue'].create({
            'luumos_shopify_instance_id': self.instance.id,
        })
        return self.env['luumos.shopify.product.queue.line'].create({
            'luumos_shopify_queue_id': queue.id,
            'luumos_shopify_instance_id': self.instance.id,
            'entity_type': 'product',
            'direction': 'outbound',
            'res_model': 'product.template',
            'res_id': self.template.id,
        })

    def _patch_client(self, fake):
        self.patch(type(self.instance), '_luumos_shopify_get_client', lambda self: fake)

    def _patch_upload(self, return_value=True):
        """Monkeypatch the module-level multipart POST; record its calls."""
        posted = []

        def fake_post(url, parameters, data_bytes, filename, mime):
            posted.append({
                'url': url,
                'parameters': parameters,
                'data_bytes': data_bytes,
                'filename': filename,
                'mime': mime,
            })
            if isinstance(return_value, Exception):
                raise return_value
            return return_value

        self.patch(pq_mod, '_luumos_shopify_post_staged_upload', fake_post)
        return posted

    # -- tests --------------------------------------------------------- #

    def test_stage_upload_returns_resource_url_file(self):
        """Template image → stagedUploadsCreate + bytes POST → one FileSetInput
        referencing the Shopify-hosted resourceUrl."""
        fake = _FakeStagingClient()
        self._patch_client(fake)
        posted = self._patch_upload(return_value=True)
        line = self._make_line()

        files = line._luumos_shopify_export_image_files(self.template)

        self.assertEqual(files, [{
            'originalSource': FAKE_RESOURCE_URL,
            'contentType': 'IMAGE',
        }])
        # stagedUploadsCreate was called with the schema-correct input shape.
        self.assertEqual(len(fake.calls), 1)
        staged_input = fake.calls[0][1]['input'][0]
        self.assertEqual(staged_input['resource'], 'IMAGE')
        self.assertEqual(staged_input['httpMethod'], 'POST')
        self.assertEqual(staged_input['mimeType'], 'image/png')
        self.assertTrue(staged_input['filename'].startswith('template-'))
        self.assertTrue(staged_input['filename'].endswith('.png'))
        # The bytes were POSTed to the signed target with the real PNG payload.
        self.assertEqual(len(posted), 1)
        self.assertTrue(posted[0]['data_bytes'].startswith(b'\x89PNG'))
        self.assertEqual(posted[0]['mime'], 'image/png')
        # Parameters are carried through (order preserved for the signed POST).
        self.assertEqual(posted[0]['parameters'][0]['name'], 'key')

    def test_upload_failure_yields_empty_no_raise(self):
        """A non-2xx upload (fake POST returns False) → [] and never raises."""
        fake = _FakeStagingClient()
        self._patch_client(fake)
        self._patch_upload(return_value=False)
        line = self._make_line()

        files = line._luumos_shopify_export_image_files(self.template)

        self.assertEqual(files, [])

    def test_staging_user_errors_yield_empty_no_raise(self):
        """A stagedUploadsCreate userError → image skipped, [] returned."""
        fake = _FakeStagingClient(staged_targets=[], user_errors=[
            {'field': ['input', '0', 'filename'], 'message': 'Filename is invalid'},
        ])
        self._patch_client(fake)
        posted = self._patch_upload(return_value=True)
        line = self._make_line()

        files = line._luumos_shopify_export_image_files(self.template)

        self.assertEqual(files, [])
        # No bytes POST is attempted when staging itself errored.
        self.assertEqual(posted, [])

    def test_upload_exception_is_isolated(self):
        """An exception raised by the POST is swallowed → [] (best-effort)."""
        fake = _FakeStagingClient()
        self._patch_client(fake)
        self._patch_upload(return_value=RuntimeError('simulated transport failure'))
        line = self._make_line()

        files = line._luumos_shopify_export_image_files(self.template)

        self.assertEqual(files, [])

    def test_variant_own_image_sets_variant_file(self):
        """A variant with its OWN image (image_variant_1920, distinct from the
        template image) gets it staged + attached via ProductVariantSetInput.file."""
        # A distinct 2x2 red PNG so the variant image differs from the template.
        red_png = (
            'iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAYAAABytg0kAAAAEklEQVR4nGP8'
            'z8Dwn4EIwDiqEF0RAF9zAv9V4B7BAAAAAElFTkSuQmCC'
        )
        variant = self.template.product_variant_ids[:1]
        variant.image_variant_1920 = red_png

        fake = _FakeStagingClient()
        self._patch_client(fake)
        posted = self._patch_upload(return_value=True)
        line = self._make_line()

        variant_input = line._luumos_shopify_build_variant_set_input(variant, has_options=False)

        self.assertEqual(variant_input.get('file'), {
            'originalSource': FAKE_RESOURCE_URL,
            'contentType': 'IMAGE',
        })
        # Filename identifies the variant; bytes POSTed once.
        self.assertEqual(len(posted), 1)
        self.assertTrue(posted[0]['filename'].startswith('variant-'))

    def test_variant_image_identical_to_template_skipped(self):
        """A variant image identical to the template image is NOT re-uploaded."""
        variant = self.template.product_variant_ids[:1]
        variant.image_variant_1920 = PNG_1x1  # same bytes as the template image

        fake = _FakeStagingClient()
        self._patch_client(fake)
        posted = self._patch_upload(return_value=True)
        line = self._make_line()

        variant_input = line._luumos_shopify_build_variant_set_input(variant, has_options=False)

        self.assertNotIn('file', variant_input)
        self.assertEqual(posted, [])
