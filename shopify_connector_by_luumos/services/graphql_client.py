# -*- coding: utf-8 -*-
"""GraphQL client for the Shopify Admin API.

One client object per (instance, request). Stateless beyond the per-call
HTTP client; all rate-limit state lives on the luumos.shopify.instance row so it
survives worker churn on odoo.sh.
"""
import json
import logging
import time

from psycopg2 import errors as pg_errors
from psycopg2.extensions import TRANSACTION_STATUS_INERROR

from odoo import fields, release
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)

# The instance row is busy or changed under us: skip the bookkeeping quietly.
_ROW_BUSY_ERRORS = (pg_errors.LockNotAvailable, pg_errors.SerializationFailure)


def _transaction_aborted(cr):
    cnx = getattr(cr, '_cnx', None)
    return bool(cnx) and cnx.get_transaction_status() == TRANSACTION_STATUS_INERROR


class ShopifyAPIError(UserError):
    """Raised for non-retryable Shopify GraphQL errors (4xx, schema errors, userErrors)."""


class ShopifyThrottledError(UserError):
    """Raised when Shopify returns THROTTLED and in-band retry should NOT be used."""


class ShopifyTransientError(UserError):
    """Raised for transient errors (5xx, network) — caller should retry."""


class ShopifyGraphQLClient:
    """Per-instance client. Construct fresh per request; do not cache long-lived."""

    def __init__(self, instance, request_timeout=30.0, api_version=None):
        self.instance = instance
        self.endpoint = instance._luumos_shopify_resolve_endpoint(api_version=api_version)
        self.access_token = instance.luumos_shopify_access_token
        self.timeout = request_timeout

    def _build_headers(self):
        return {
            'Content-Type': 'application/json',
            'X-Shopify-Access-Token': self.access_token,
            'Accept': 'application/json',
            'User-Agent': f'odoo-shopify-connector/{release.series} (instance={self.instance.id})',
        }

    def execute(self, query, variables=None, *, retry_throttle_once=True):
        """Execute a GraphQL operation. Returns the parsed JSON response.

        Updates the per-instance cost bucket from extensions.cost.throttleStatus.
        On THROTTLED user-error, sleeps based on restoreRate and retries once.
        """
        try:
            import httpx
        except ImportError as exc:
            raise UserError(self.instance.env._(
                'The httpx Python package is required by shopify_connector_by_luumos. '
                'Install it via the project requirements.txt.'
            )) from exc

        body = {'query': query}
        if variables is not None:
            body['variables'] = variables
        payload = json.dumps(body).encode('utf-8')

        attempt = 0
        while True:
            attempt += 1
            self._write_bookkeeping({'luumos_shopify_last_call_at': fields.Datetime.now()})
            call_start = time.monotonic()
            try:
                # HTTP/1.1 is fine at our volume; HTTP/2 would need the optional
                # h2 package which is not part of stock httpx on odoo.sh.
                with httpx.Client(timeout=self.timeout) as client:
                    response = client.post(
                        self.endpoint,
                        content=payload,
                        headers=self._build_headers(),
                    )
            except httpx.TimeoutException as exc:
                self._record_execution_log(
                    query=query, status_code=0,
                    duration_ms=int((time.monotonic() - call_start) * 1000),
                    message=f'Timeout: {exc}',
                )
                raise ShopifyTransientError(
                    self.instance.env._('Shopify call timed out: %s') % exc
                ) from exc
            except httpx.HTTPError as exc:
                self._record_execution_log(
                    query=query, status_code=0,
                    duration_ms=int((time.monotonic() - call_start) * 1000),
                    message=f'HTTP error: {exc}',
                )
                raise ShopifyTransientError(
                    self.instance.env._('Shopify HTTP error: %s') % exc
                ) from exc

            duration_ms = int((time.monotonic() - call_start) * 1000)

            if response.status_code == 429:
                self._record_execution_log(
                    query=query, status_code=429, duration_ms=duration_ms,
                    message='429 Throttled',
                )
                # 429 from Shopify is rare for GraphQL (they prefer THROTTLED in body),
                # but handle it defensively.
                retry_after = float(response.headers.get('Retry-After', '2'))
                if retry_throttle_once and attempt == 1:
                    time.sleep(retry_after)
                    continue
                raise ShopifyThrottledError(
                    self.instance.env._('Shopify returned 429; retry-after=%s') % retry_after
                )
            if 500 <= response.status_code < 600:
                self._record_execution_log(
                    query=query, status_code=response.status_code,
                    duration_ms=duration_ms,
                    message=f'5xx: {response.text[:200]}',
                )
                raise ShopifyTransientError(
                    self.instance.env._('Shopify 5xx (%s): %s') % (response.status_code, response.text[:500])
                )
            if response.status_code != 200:
                self._record_execution_log(
                    query=query, status_code=response.status_code,
                    duration_ms=duration_ms,
                    message=f'HTTP {response.status_code}: {response.text[:200]}',
                )
                raise ShopifyAPIError(
                    self.instance.env._('Shopify HTTP %s: %s') % (response.status_code, response.text[:1000])
                )

            try:
                data = response.json()
            except ValueError as exc:
                self._record_execution_log(
                    query=query, status_code=response.status_code,
                    duration_ms=duration_ms,
                    message=f'Non-JSON body: {response.text[:200]}',
                )
                raise ShopifyAPIError(
                    self.instance.env._('Shopify returned non-JSON body: %s') % response.text[:500]
                ) from exc

            self._reconcile_cost(data.get('extensions') or {})
            actual_cost = ((data.get('extensions') or {}).get('cost') or {}).get('actualQueryCost') or 0

            errors = data.get('errors') or []
            if errors:
                throttled = any(
                    (err.get('extensions') or {}).get('code') == 'THROTTLED'
                    for err in errors
                )
                if throttled and retry_throttle_once and attempt == 1:
                    sleep_for = self._compute_throttle_sleep()
                    _logger.warning(
                        'shopify_connector_by_luumos: THROTTLED on instance %s; sleeping %.2fs before retry',
                        self.instance.name, sleep_for,
                    )
                    self._record_execution_log(
                        query=query, status_code=response.status_code,
                        duration_ms=duration_ms, actual_cost=actual_cost,
                        message=f'THROTTLED — retrying after {sleep_for:.2f}s',
                    )
                    time.sleep(sleep_for)
                    continue
                if throttled:
                    self._record_execution_log(
                        query=query, status_code=response.status_code,
                        duration_ms=duration_ms, actual_cost=actual_cost,
                        message='THROTTLED',
                    )
                    raise ShopifyThrottledError(
                        self.instance.env._('Shopify throttled: %s') % json.dumps(errors)[:500]
                    )
                # Other GraphQL errors are not retryable in-band.
                self._record_execution_log(
                    query=query, status_code=response.status_code,
                    duration_ms=duration_ms, actual_cost=actual_cost,
                    message=f'userErrors: {json.dumps(errors)[:200]}',
                )
                raise ShopifyAPIError(
                    self.instance.env._('Shopify GraphQL errors: %s') % json.dumps(errors)[:1000]
                )

            self._record_execution_log(
                query=query, status_code=response.status_code,
                duration_ms=duration_ms, actual_cost=actual_cost,
                message='OK',
            )
            return data

    def _record_execution_log(self, *, query, status_code, duration_ms,
                              message, actual_cost=0):
        """Best-effort write into luumos.shopify.execution.log. Never raises.

        Special-cases the "model has no table" path (which happens between
        a code reload and the matching schema migration on odoo.sh) by
        dropping to DEBUG. Otherwise that single condition floods the
        odoo.sh error display until the next module upgrade runs.
        """
        env = self.instance.env
        # Cheap pre-check: if the model isn't registered at all (e.g.
        # mid-upgrade or partial install), skip silently. Avoids relying
        # on catching a downstream ProgrammingError.
        if 'luumos.shopify.execution.log' not in env.registry:
            return
        # `_record_call` opens a savepoint, which flushes pending writes
        # before SAVEPOINT. Flush the caller's writes here, outside the try,
        # so their errors reach the caller instead of being swallowed.
        env.cr.flush()
        try:
            env['luumos.shopify.execution.log']._record_call(
                instance=self.instance,
                http_method='POST',
                endpoint=self.endpoint,
                status_code=status_code,
                duration_ms=duration_ms,
                message=message,
                query=query,
                actual_cost=actual_cost,
            )
        except Exception as exc:
            if _transaction_aborted(env.cr):
                raise
            # Detect the specific "model has no table" condition (model
            # class loaded, postgres table not yet created — happens
            # between a Python reload and the next --update). Log at DEBUG
            # instead of WARNING so we don't paint the odoo.sh status red.
            msg = str(exc)
            if 'has no table' in msg or 'relation "luumos_shopify_execution_log" does not exist' in msg:
                _logger.debug(
                    'shopify_connector_by_luumos: execution log table missing — '
                    'run a module upgrade. (%s)', msg,
                )
            else:
                _logger.warning(
                    'shopify_connector_by_luumos: execution log write failed: %s', exc,
                )

    def _reconcile_cost(self, extensions):
        cost = extensions.get('cost') or {}
        throttle = cost.get('throttleStatus') or {}
        if not throttle:
            return
        self._write_bookkeeping({
            'luumos_shopify_currently_available': float(throttle.get('currentlyAvailable', 0)),
            'luumos_shopify_restore_rate': float(throttle.get('restoreRate', self.instance.luumos_shopify_restore_rate)),
            'luumos_shopify_max_cost_points': float(throttle.get('maximumAvailable', self.instance.luumos_shopify_max_cost_points)),
            'luumos_shopify_last_throttle_at': fields.Datetime.now(),
        })

    def _write_bookkeeping(self, vals):
        """Write the client's own state on the instance row. Best effort.

        `cr.savepoint()` flushes pending writes BEFORE it issues SAVEPOINT. A
        write queued outside the savepoint therefore fails outside it, and a
        swallowed error leaves the caller's transaction aborted: the caller's
        next query fails with "current transaction is aborted".

        So the caller's pending writes are flushed first, outside the try, and
        their errors stay the caller's. The instance row is touched only inside
        the savepoint. When another transaction holds the row or changed it
        since our snapshot, the write is skipped: it is bookkeeping, not data,
        and waiting for the lock would hold this call until that transaction
        commits.
        """
        instance = self.instance
        cr = instance.env.cr
        cr.flush()
        try:
            with cr.savepoint():
                cr.execute(
                    'SELECT id FROM luumos_shopify_instance WHERE id = %s FOR NO KEY UPDATE NOWAIT',
                    [instance.id],
                )
                instance.sudo().write(vals)
        except Exception as exc:
            if _transaction_aborted(cr):
                raise
            if isinstance(exc, _ROW_BUSY_ERRORS):
                _logger.debug(
                    'shopify_connector_by_luumos: instance %s is busy; bookkeeping %s skipped.',
                    instance.id, sorted(vals))
            else:
                _logger.warning(
                    'shopify_connector_by_luumos: bookkeeping %s on instance %s failed: %s',
                    sorted(vals), instance.id, exc)

    def _compute_throttle_sleep(self):
        """Compute how long to wait until the bucket has enough points for an average call."""
        instance = self.instance
        deficit = max(0.0, instance.luumos_shopify_max_cost_points * 0.1 - instance.luumos_shopify_currently_available)
        rate = max(1.0, instance.luumos_shopify_restore_rate)
        return min(30.0, deficit / rate + 0.5)
