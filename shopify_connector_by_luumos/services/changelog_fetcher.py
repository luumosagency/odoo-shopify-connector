# -*- coding: utf-8 -*-
"""Shopify changelog RSS fetcher.

Pulls https://shopify.dev/changelog/feed.xml (overridable via
`shopify_connector_by_luumos.changelog_feed_url` ir.config_parameter) and upserts
entries into luumos.shopify.changelog.entry. Handles both RSS 2.0 and Atom feeds
with stdlib xml parsing — no extra dependency beyond httpx (already used
for the GraphQL client).
"""
import logging
from datetime import datetime
from email.utils import parsedate_to_datetime
from xml.etree import ElementTree as ET

from odoo import fields

_logger = logging.getLogger(__name__)

DEFAULT_FEED_URL = 'https://shopify.dev/changelog/feed.xml'

# Namespace map for Atom feeds. RSS 2.0 doesn't need a namespace.
ATOM_NS = 'http://www.w3.org/2005/Atom'


def _parse_datetime(raw):
    """Parse RFC 822 (RSS) or ISO 8601 (Atom) timestamps; return naive UTC."""
    if not raw:
        return False
    raw = raw.strip()
    # Try RFC 822 first (RSS 2.0 default)
    try:
        dt = parsedate_to_datetime(raw)
        if dt:
            return dt.replace(tzinfo=None)
    except (TypeError, ValueError):
        pass
    # Try ISO 8601 (Atom)
    try:
        # Atom often emits "2026-05-09T12:34:56Z" or with offset.
        if raw.endswith('Z'):
            raw = raw[:-1] + '+00:00'
        dt = datetime.fromisoformat(raw)
        return dt.replace(tzinfo=None)
    except ValueError:
        return False


def _extract_rss_items(root):
    """Extract entries from an RSS 2.0 feed root element."""
    items = []
    channel = root.find('channel')
    if channel is None:
        return items
    for item in channel.findall('item'):
        title = (item.findtext('title') or '').strip()
        link = (item.findtext('link') or '').strip()
        guid = (item.findtext('guid') or link or title).strip()
        description = (item.findtext('description') or '').strip()
        pub_date = (item.findtext('pubDate') or '').strip()
        categories = [
            c.text.strip()
            for c in item.findall('category')
            if c.text and c.text.strip()
        ]
        items.append({
            'guid': guid,
            'title': title,
            'url': link,
            'summary': description,
            'published_at': _parse_datetime(pub_date),
            'categories': ', '.join(categories) if categories else False,
        })
    return items


def _extract_atom_items(root):
    """Extract entries from an Atom feed root element."""
    items = []
    for entry in root.findall(f'{{{ATOM_NS}}}entry'):
        title_el = entry.find(f'{{{ATOM_NS}}}title')
        title = (title_el.text or '').strip() if title_el is not None else ''
        guid_el = entry.find(f'{{{ATOM_NS}}}id')
        guid = (guid_el.text or '').strip() if guid_el is not None else ''
        # Atom <link> has href attribute, not text content.
        link = ''
        for link_el in entry.findall(f'{{{ATOM_NS}}}link'):
            rel = link_el.get('rel') or 'alternate'
            if rel == 'alternate':
                link = link_el.get('href') or ''
                break
        if not link:
            link_el = entry.find(f'{{{ATOM_NS}}}link')
            if link_el is not None:
                link = link_el.get('href') or ''
        # Summary or content for the body.
        summary_el = (entry.find(f'{{{ATOM_NS}}}summary')
                      or entry.find(f'{{{ATOM_NS}}}content'))
        summary = (summary_el.text or '').strip() if summary_el is not None else ''
        published_el = (entry.find(f'{{{ATOM_NS}}}published')
                        or entry.find(f'{{{ATOM_NS}}}updated'))
        published_at = _parse_datetime(published_el.text) if published_el is not None else False
        categories = [
            c.get('term') or c.get('label')
            for c in entry.findall(f'{{{ATOM_NS}}}category')
        ]
        categories = [c for c in categories if c]
        items.append({
            'guid': guid or link or title,
            'title': title,
            'url': link,
            'summary': summary,
            'published_at': published_at,
            'categories': ', '.join(categories) if categories else False,
        })
    return items


def fetch_feed(url, timeout=30.0):
    """Fetch the feed and return a list of normalized item dicts.

    Raises ImportError if httpx isn't available, or various network
    exceptions which the caller should catch and log.
    """
    import httpx
    headers = {
        'User-Agent': 'odoo-shopify-connector/18.0 (changelog-fetcher)',
        'Accept': 'application/rss+xml, application/atom+xml, application/xml, text/xml',
    }
    with httpx.Client(timeout=timeout, follow_redirects=True) as client:
        response = client.get(url, headers=headers)
    response.raise_for_status()

    # Some feeds include a BOM or whitespace — fromstring is tolerant of
    # both, but bytes is preferred to avoid encoding ambiguity.
    root = ET.fromstring(response.content)
    tag = root.tag.lower()
    # RSS 2.0: <rss>; Atom: <{http://www.w3.org/2005/Atom}feed>
    if 'feed' in tag:
        return _extract_atom_items(root)
    return _extract_rss_items(root)


def fetch_and_store_changelog(env):
    """Fetch the configured feed and upsert entries into luumos.shopify.changelog.entry.

    Idempotent: existing entries are matched by guid and refreshed only if
    their feed-side title/summary/url/published_at changed. Returns the
    number of newly created entries.
    """
    Param = env['ir.config_parameter'].sudo()
    url = Param.get_param('shopify_connector_by_luumos.changelog_feed_url', default=DEFAULT_FEED_URL)
    Entry = env['luumos.shopify.changelog.entry'].sudo()
    Log = env['luumos.shopify.log'].sudo()

    try:
        items = fetch_feed(url)
    except Exception as exc:
        _logger.exception('shopify_connector_by_luumos: changelog fetch failed: %s', exc)
        # Log via luumos.shopify.log only if at least one instance exists, since
        # the log model requires luumos_shopify_instance_id. Otherwise just rely
        # on the _logger output above.
        any_instance = env['luumos.shopify.instance'].sudo().search([], limit=1)
        if any_instance:
            Log._luumos_shopify_log(
                any_instance,
                summary=f'Changelog fetch failed: {url}',
                level='warning', direction='inbound', message=str(exc),
            )
        return 0

    created = 0
    updated = 0
    for item in items:
        if not item.get('guid'):
            continue
        existing = Entry.search([('guid', '=', item['guid'])], limit=1)
        if existing:
            changes = {}
            for f in ('title', 'url', 'summary', 'categories', 'published_at'):
                new_val = item.get(f) or False
                if (existing[f] or False) != new_val:
                    changes[f] = new_val
            if changes:
                existing.write(changes)
                updated += 1
        else:
            Entry.create({
                'guid': item['guid'],
                'title': item['title'] or '(untitled)',
                'url': item.get('url') or False,
                'summary': item.get('summary') or False,
                'categories': item.get('categories') or False,
                'published_at': item.get('published_at') or fields.Datetime.now(),
            })
            created += 1

    _logger.info(
        'shopify_connector_by_luumos: changelog fetch — %d new, %d updated (feed: %s)',
        created, updated, url,
    )
    return created
