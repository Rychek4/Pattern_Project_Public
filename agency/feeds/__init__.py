"""
Pattern Project - Feeds package

Direct RSS/Atom feed ingest for Newspaper Mode (and any other consumer that
wants a standing inventory of fresh external items — the curiosity engine is
a natural second reader). Knows nothing about editions: this package fetches,
normalizes, embeds, and stores items; everything editorial happens above it
in agency/newspaper/ (docs/reference/NEWSPAPER.md).

Modules:
    sources.py — registry of approved feeds; the worker's hard allowlist
    fetcher.py — conditional-GET HTTP + feedparser normalization
    store.py   — embedded item inventory (feed_items) + retention
    worker.py  — background thread driving fetch → ingest → prune
"""

from agency.feeds.worker import FeedWorker, get_feed_worker, init_feed_worker

__all__ = ["FeedWorker", "get_feed_worker", "init_feed_worker"]
