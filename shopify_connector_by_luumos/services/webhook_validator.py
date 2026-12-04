# -*- coding: utf-8 -*-
"""HMAC-SHA256 verification for Shopify webhooks.

Shopify signs every webhook delivery with the per-app/per-shop secret.
The signature is the base64-encoded HMAC-SHA256 of the raw request body.
"""
import base64
import hashlib
import hmac
import logging

_logger = logging.getLogger(__name__)


def verify_luumos_shopify_webhook(raw_body, hmac_header, secret):
    """Return True iff the HMAC header matches a recomputation against the body.

    Uses hmac.compare_digest for constant-time comparison.

    Args:
        raw_body (bytes): Raw HTTP request body, BEFORE any JSON parsing or
            re-encoding. Must be the exact bytes Shopify sent.
        hmac_header (str): Value of the X-Shopify-Hmac-Sha256 header.
        secret (str): Per-instance webhook secret.
    """
    if not raw_body or not hmac_header or not secret:
        return False
    if isinstance(secret, str):
        secret = secret.encode('utf-8')
    expected = base64.b64encode(
        hmac.new(secret, raw_body, hashlib.sha256).digest()
    ).decode('utf-8')
    return hmac.compare_digest(expected, hmac_header)
