"""
Pattern Project - Feed Fetcher

Fetches one registered feed over plain HTTPS and normalizes its entries.

How a feed fetch works (for future readers, since this is the one place the
project speaks HTTP to news publishers):

- An RSS/Atom feed is a small static XML file the publisher regenerates when
  they post. Fetching it renders nothing and runs nothing — no scripts, no
  trackers, no ad-tech. We never fetch article pages, only the feed XML.
- **Conditional GET** is the etiquette that makes polling nearly free: the
  server may send an `ETag` (an opaque version stamp) and/or `Last-Modified`
  header with the feed. We store both and send them back on the next poll as
  `If-None-Match` / `If-Modified-Since`. If nothing changed, the server
  answers **304 Not Modified** with an empty body — one header round-trip,
  no XML transferred, no parsing.
- feedparser (the 20-year-old standard library for this, pure Python) parses
  every dialect — RSS 0.9x/1.0/2.0, Atom — into one uniform entry shape, with
  XML-bomb/external-entity attacks disabled by default. `bozo` marks a
  malformed feed; real-world feeds are often slightly malformed but still
  yield entries, so bozo alone is not an error — bozo with zero entries is.
- Each entry carries a **guid** (stable per-entry id; falls back to the link,
  then a content hash) — that's how a re-fetch of a feed that still lists
  last week's posts doesn't re-ingest them (the store dedups on it).

Safety rails: HTTPS only, bounded redirects, connect/read timeouts, a hard
byte cap enforced while streaming (a hostile or misconfigured server can't
balloon memory), entry count cap, and HTML stripped from summaries via the
stdlib parser (entities unescaped, tags dropped) with length bounds. Feed
text remains untrusted DATA — the newspaper pipeline keeps it inside
untrusted envelopes wherever a model sees it.
"""

import hashlib
import html
import time as _time
from dataclasses import dataclass, field
from datetime import datetime
from html.parser import HTMLParser
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import feedparser
import requests

import config
from core.logger import log_info, log_error


@dataclass
class FetchResult:
    """Outcome of fetching one source once.

    status: 'ok' (fresh content parsed), 'not_modified' (304 — nothing new,
    nothing transferred), or 'error'. items are normalized entry dicts ready
    for store.ingest_items(). etag/last_modified are the validators to
    persist for the next conditional GET.
    """
    status: str
    items: List[Dict[str, Any]] = field(default_factory=list)
    etag: Optional[str] = None
    last_modified: Optional[str] = None
    error: Optional[str] = None


class _TextExtractor(HTMLParser):
    """Strip tags, keep text — stdlib, no regex-over-HTML fragility."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: List[str] = []

    def handle_data(self, data):
        self.parts.append(data)


def strip_html(text: str) -> str:
    """Reduce an HTML fragment to whitespace-normalized plain text."""
    if not text:
        return ""
    if "<" in text:
        extractor = _TextExtractor()
        try:
            extractor.feed(text)
            text = "".join(extractor.parts)
        except Exception:
            # Grossly malformed markup: fall back to the raw text unescaped.
            text = html.unescape(text)
    return " ".join(text.split())


def _entry_guid(entry) -> str:
    """Stable per-entry identity: publisher guid > link > content hash."""
    guid = entry.get("id") or entry.get("link")
    if guid:
        return str(guid)[:500]
    basis = f"{entry.get('title', '')}|{entry.get('published', '')}"
    return "hash:" + hashlib.sha256(basis.encode("utf-8")).hexdigest()


def _entry_published(entry) -> Optional[str]:
    """ISO timestamp from the entry's published/updated time, if parseable."""
    parsed = entry.get("published_parsed") or entry.get("updated_parsed")
    if not parsed:
        return None
    try:
        return datetime.fromtimestamp(_time.mktime(parsed)).isoformat()
    except (ValueError, OverflowError, TypeError):
        return None


def _entry_content(entry) -> str:
    """Richest full-text body the feed ITSELF carries (content:encoded /
    atom:content). Feed XML only — article pages are never fetched; if the
    publisher didn't put the text in the feed, there is no full text."""
    best = ""
    for part in (entry.get("content") or []):
        value = part.get("value") if isinstance(part, dict) else \
            getattr(part, "value", "")
        if value and len(value) > len(best):
            best = value
    return best


def _normalize_entry(source_name: str, entry) -> Dict[str, Any]:
    summary = entry.get("summary") or entry.get("description") or ""
    summary_stripped = strip_html(summary)[:config.FEEDS_SUMMARY_MAX_CHARS]
    # content_raw is kept only when it is plausibly the WHOLE article, not a
    # teaser mirrored into the content element: meaningfully longer than the
    # summary and long enough to be a story. It feeds the reprint path — a
    # free full-text article may print under its author's byline; everything
    # else the editor writes.
    content_stripped = strip_html(_entry_content(entry))[:config.FEEDS_CONTENT_MAX_CHARS]
    is_full_text = (len(content_stripped) >= 1000
                    and len(content_stripped) > 1.5 * len(summary_stripped))
    return {
        "source_name": source_name,
        "guid": _entry_guid(entry),
        "canonical_url": (entry.get("link") or "")[:2000] or None,
        "title_raw": strip_html(entry.get("title") or "")[:config.FEEDS_TITLE_MAX_CHARS],
        "summary_raw": summary_stripped,
        "content_raw": content_stripped if is_full_text else None,
        "author": strip_html(entry.get("author") or "")[:200] or None,
        "published_at": _entry_published(entry),
    }


def fetch_feed(source) -> FetchResult:
    """Fetch one FeedSource with conditional GET; normalize its entries.

    Never raises: every failure comes back as FetchResult(status='error').
    """
    parsed_url = urlparse(source.url)
    if parsed_url.scheme != "https":
        return FetchResult(status="error",
                           error=f"refusing non-https feed URL ({parsed_url.scheme or 'no scheme'})")

    headers = {
        "User-Agent": config.FEEDS_USER_AGENT,
        "Accept": "application/rss+xml, application/atom+xml, "
                  "application/xml, text/xml;q=0.9, */*;q=0.1",
    }
    # The stored validators make an unchanged feed cost one 304 round-trip.
    if source.etag:
        headers["If-None-Match"] = source.etag
    if source.last_modified:
        headers["If-Modified-Since"] = source.last_modified

    try:
        session = requests.Session()
        session.max_redirects = 5
        resp = session.get(
            source.url, headers=headers, stream=True,
            timeout=config.FEEDS_HTTP_TIMEOUT,
        )
    except requests.RequestException as e:
        return FetchResult(status="error", error=str(e)[:300])

    try:
        if resp.status_code == 304:
            return FetchResult(status="not_modified",
                               etag=source.etag, last_modified=source.last_modified)
        if resp.status_code != 200:
            return FetchResult(status="error", error=f"HTTP {resp.status_code}")

        # Enforce the byte cap while streaming, so a runaway body is cut off
        # rather than buffered.
        chunks, total = [], 0
        for chunk in resp.iter_content(chunk_size=65536):
            total += len(chunk)
            if total > config.FEEDS_MAX_FEED_BYTES:
                return FetchResult(
                    status="error",
                    error=f"feed exceeds {config.FEEDS_MAX_FEED_BYTES} bytes")
            chunks.append(chunk)
        body = b"".join(chunks)
    except requests.RequestException as e:
        return FetchResult(status="error", error=str(e)[:300])
    finally:
        resp.close()

    parsed = feedparser.parse(body)
    entries = getattr(parsed, "entries", []) or []
    if not entries:
        bozo_err = getattr(parsed, "bozo_exception", None)
        return FetchResult(
            status="error",
            error=f"no entries parsed"
                  + (f" (malformed: {str(bozo_err)[:120]})" if bozo_err else ""))

    # Newest first is feed convention; cap, then normalize.
    items = [_normalize_entry(source.name, e)
             for e in entries[:config.FEEDS_MAX_ITEMS_PER_FETCH]]
    dropped = len(entries) - len(items)
    if dropped > 0:
        log_info(f"FEEDS: '{source.name}' returned {len(entries)} entries, "
                 f"kept newest {len(items)}", prefix="📰")

    return FetchResult(
        status="ok",
        items=items,
        etag=resp.headers.get("ETag"),
        last_modified=resp.headers.get("Last-Modified"),
    )
