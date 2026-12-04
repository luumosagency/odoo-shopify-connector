# -*- coding: utf-8 -*-
"""Driver for the Shopify Bulk Operations API.

`run_bulk_query(instance, query, ...)` is the one reusable entry point: it
submits a bulk export, polls until it finishes, streams the resulting JSONL,
reconstructs the parent/child tree from `__parentId`, and yields one dict per
ROOT object (children nested under a synthetic ``__children`` key).

Design notes
------------
* Network is confined to two seams so tests stay offline:
  ``instance._luumos_shopify_get_client().execute`` (submit + poll, already logs to
  luumos.shopify.execution.log and reconciles the rate-limit bucket) and the
  module-level ``_iter_jsonl_lines(url, ...)`` httpx stream. Tests monkeypatch
  the client and ``_iter_jsonl_lines``.
* Error contract mirrors the rest of the connector: transient conditions
  (timeout waiting, network) raise ShopifyTransientError so the caller may
  retry; a FAILED op / errorCode / userError raises ShopifyAPIError (terminal).
* One QUERY bulk op runs per shop at a time. ``run_bulk_query`` pre-checks
  ``currentBulkOperation`` and refuses to submit while one is in flight, so the
  guard lives in the reusable helper (every caller inherits it).
"""
import json
import logging
import time

from odoo import _

from .graphql_ops.bulk import (
    BULK_OPERATION_RUN_QUERY,
    CURRENT_BULK_OPERATION,
    BULK_STATUS_COMPLETED,
    BULK_STATUS_FAILED,
    BULK_STATUS_CANCELED,
    BULK_STATUS_EXPIRED,
    BULK_STATUS_IN_FLIGHT,
)
from .graphql_client import ShopifyAPIError, ShopifyTransientError

_logger = logging.getLogger(__name__)

# Defaults: poll every 5s, give up after 30 min. A full-catalog export usually
# finishes in seconds-to-minutes; the cap guards against a wedged op holding a
# worker forever.
DEFAULT_POLL_INTERVAL = 5.0
DEFAULT_TIMEOUT = 30 * 60.0
# JSONL downloads can be large; give the stream a generous read window.
JSONL_DOWNLOAD_TIMEOUT = 300.0


def _current_bulk_operation(instance):
    """Return the shop's current QUERY BulkOperation dict, or {}.

    Thin wrapper around the poll query so both the pre-submit guard and the
    poll loop share one code path.
    """
    client = instance._luumos_shopify_get_client()
    response = client.execute(CURRENT_BULK_OPERATION)
    return ((response.get('data') or {}).get('currentBulkOperation')) or {}


def _submit_bulk_query(instance, query):
    """Fire bulkOperationRunQuery. Returns the created BulkOperation dict.

    Raises ShopifyAPIError on userErrors or a missing operation.
    """
    client = instance._luumos_shopify_get_client()
    response = client.execute(BULK_OPERATION_RUN_QUERY, {'query': query})
    payload = ((response.get('data') or {}).get('bulkOperationRunQuery')) or {}
    user_errors = payload.get('userErrors') or []
    if user_errors:
        raise ShopifyAPIError(
            instance.env._('bulkOperationRunQuery userErrors: %s') % json.dumps(user_errors)[:500]
        )
    operation = payload.get('bulkOperation') or {}
    if not operation.get('id'):
        raise ShopifyAPIError(
            instance.env._('bulkOperationRunQuery returned no bulkOperation (userErrors empty).')
        )
    return operation


def _iter_jsonl_lines(url, *, timeout=JSONL_DOWNLOAD_TIMEOUT):
    """Stream a bulk-result JSONL file and yield one parsed dict per line.

    Isolated as a module-level function (a) to keep memory bounded via httpx
    line streaming and (b) as the single network seam tests monkeypatch.
    Blank lines are skipped; a malformed line raises ShopifyAPIError (a
    truncated/corrupt export is not something a retry fixes).
    """
    try:
        import httpx
    except ImportError as exc:  # pragma: no cover - httpx ships in the runtime.
        raise ShopifyTransientError(
            _('The httpx package is required to download bulk operation results.')
        ) from exc

    try:
        with httpx.Client(timeout=timeout) as client:
            with client.stream('GET', url) as response:
                if response.status_code != 200:
                    raise ShopifyTransientError(
                        _('Bulk result download HTTP %s') % response.status_code
                    )
                for line in response.iter_lines():
                    if not line:
                        continue
                    try:
                        yield json.loads(line)
                    except ValueError as exc:
                        raise ShopifyAPIError(
                            _('Malformed JSONL line in bulk result: %s') % str(exc)
                        ) from exc
    except httpx.HTTPError as exc:
        raise ShopifyTransientError(
            _('Bulk result download failed: %s') % exc
        ) from exc


def reconstruct_tree(rows):
    """Turn a flat stream of JSONL rows into root objects with nested children.

    Shopify guarantees every nested-connection row appears AFTER its parent and
    that a parent's whole subtree is contiguous (a new root — a row with no
    ``__parentId`` — starts a fresh subtree). So we buffer rows between roots,
    then wire children to parents by id within that subtree and yield the root.
    Children land on ``parent['__children']`` (a list); this is generic and
    handles the full 2-level bulk nesting depth, not just product/variant.

    Memory is bounded by the largest single root subtree, not the whole export.
    """
    current_root = None
    subtree = []  # child rows belonging to current_root's subtree

    def _wire(root, child_rows):
        by_id = {root.get('id'): root}
        for child in child_rows:
            cid = child.get('id')
            if cid:
                by_id[cid] = child
        for child in child_rows:
            parent = by_id.get(child.get('__parentId'))
            if parent is not None:
                parent.setdefault('__children', []).append(child)
        return root

    for row in rows:
        if not isinstance(row, dict):
            continue
        if row.get('__parentId') is None:
            # New root — flush the previous subtree first.
            if current_root is not None:
                yield _wire(current_root, subtree)
            current_root = row
            subtree = []
        else:
            subtree.append(row)
    if current_root is not None:
        yield _wire(current_root, subtree)


def run_bulk_query(instance, query, *, poll_interval=DEFAULT_POLL_INTERVAL,
                   timeout=DEFAULT_TIMEOUT):
    """Run a bulk export end-to-end and yield root dict rows.

    Args:
        instance: luumos.shopify.instance record (provides the GraphQL client + logging).
        query: the inner export query string (un-paginated; see PRODUCT_BULK_QUERY).
        poll_interval: seconds between currentBulkOperation polls.
        timeout: max seconds to wait for COMPLETED before giving up.

    Yields:
        One dict per ROOT object in the result, children nested under
        ``__children``. Zero rows when the op completes with an empty result
        (``url`` is null) — the generator simply yields nothing.

    Raises:
        ShopifyTransientError: another op is in flight, or we timed out / a
            network error occurred (caller may retry).
        ShopifyAPIError: the op FAILED / was CANCELED / EXPIRED, or returned an
            errorCode / userError (terminal — retrying won't help).
    """
    # --- One-op-at-a-time guard (Shopify allows a single QUERY bulk op/shop) ---
    existing = _current_bulk_operation(instance)
    if existing.get('status') in BULK_STATUS_IN_FLIGHT:
        raise ShopifyTransientError(
            instance.env._('A bulk operation is already running on instance %s (status=%s, id=%s). '
              'Wait for it to finish before starting another.')
            % (instance.name, existing.get('status'), existing.get('id'))
        )

    operation = _submit_bulk_query(instance, query)
    op_id = operation.get('id')
    _logger.info('shopify_connector_by_luumos: submitted bulk op %s on instance %s',
                 op_id, instance.name)

    # --- Poll until terminal or timeout ---
    deadline = time.monotonic() + max(1.0, timeout)
    completed = None
    while True:
        current = _current_bulk_operation(instance)
        status = current.get('status')
        if status == BULK_STATUS_COMPLETED:
            completed = current
            break
        if status in (BULK_STATUS_FAILED, BULK_STATUS_CANCELED, BULK_STATUS_EXPIRED):
            raise ShopifyAPIError(
                instance.env._('Bulk operation %s ended with status=%s errorCode=%s.')
                % (op_id, status, current.get('errorCode'))
            )
        if current.get('errorCode'):
            raise ShopifyAPIError(
                instance.env._('Bulk operation %s reported errorCode=%s (status=%s).')
                % (op_id, current.get('errorCode'), status)
            )
        if time.monotonic() >= deadline:
            raise ShopifyTransientError(
                instance.env._('Bulk operation %s did not complete within %ss (last status=%s).')
                % (op_id, int(timeout), status)
            )
        time.sleep(poll_interval)

    # --- COMPLETED: stream + reconstruct. Empty url == zero results. ---
    url = completed.get('url')
    if not url:
        _logger.info('shopify_connector_by_luumos: bulk op %s completed with 0 rows.', op_id)
        return
    _logger.info('shopify_connector_by_luumos: bulk op %s completed (objectCount=%s) — streaming %s',
                 op_id, completed.get('objectCount'), url)
    for root in reconstruct_tree(_iter_jsonl_lines(url)):
        yield root
