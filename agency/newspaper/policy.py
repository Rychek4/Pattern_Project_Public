"""
Pattern Project - Newspaper Policy

The authored conscience of the paper, as two kinds of TOML file under
config.NEWSPAPER_DATA_DIR:

- ``policy.toml`` — edition budget, quotas, thresholds, sections, the source
  list, standing suppressions. Created on first load with the structural
  defaults and commented examples, so there is always a file to edit. It
  ships with no sources and no sections: the paper stays dormant until the
  operator lists at least one ``[[source]]``. Every edition records the
  policy version it ran under: ``"<declared version>+<content-hash8>"`` —
  the hash changes on any edit, declared or not.
- ``interests/<username>.toml`` — per-person standing interests (the cheat
  sheet). None ship; each person writes their own. Each entry's description
  is embedded in the pinned ambient space at load (cached by content hash),
  so a synthetic centroid ranks alongside organic cluster centroids at
  scoring time. Synthetic centroids live ONLY here — they are never written
  anywhere the clustering pipeline reads. File shape::

      [[interest]]
      id = "open-source-databases"
      description = "Releases and design notes from open-source databases"
      boost = 1.2             # optional; multiplies a match's relevance
      review_at = 2030-01-01  # optional; flagged review_due from this date

Fail-soft loader contract: a syntax error in a hand-edited file must never
kill the morning edition. On parse failure the loader returns the last good
parse (or defaults) and ledgers the failure; the colophon's policy version
makes the staleness visible.
"""

import hashlib
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

try:
    import tomllib  # Python 3.11+
except ImportError:  # pragma: no cover
    import tomli as tomllib

import numpy as np

import config
from core.embeddings import get_embedding
from core.health_ledger import record_health_event
from core.logger import log_info, log_error


DEFAULT_POLICY_TOML = '''\
# Newspaper Mode — editorial policy. Hand-editable; every change shows up as
# a new content hash in the edition colophon's policy version. A syntax error
# here never blocks the paper: the pipeline falls back to its last good parse
# and reports the failure in the health ledger.
#
# This file ships EMPTY: no sources, no sections, no suppressions. Until at
# least one [[source]] is listed (see the commented example at the bottom)
# no feeds are fetched and no edition is built.

version = 1

# Case-insensitive substrings; matching items are spiked "policy:suppressed".
# Suppressions apply to the shared paper, so they are a decision for everyone
# who reads it.
# NOTE: this must stay ABOVE the [section-header] lines — TOML assigns any
# key below a header to that section.
suppressions = []

[masthead]
name = "The Record"
folio = "Composed for its readers."

[edition]
max_items = 24                 # budget ceiling; the envelope scales with it
page_one_quota = 2             # default; ceiling 4, floor 0 (rare)
page_one_ceiling = 4
corner_cap = 2                 # inside the edition budget
seam_quota = 2                 # reserved; not read by the pipeline yet
insert_cap = 3                 # per-person insert items
candidate_window_hours = 36    # how far back a pipeline run looks for items

[thresholds]
dedup_similarity = 0.85        # cosine: same story across sources collapses
delta_covered_similarity = 0.80  # cosine vs printed window: already covered
embargo_hours = 3              # breaking news younger than this is held...
embargo_min_convergence = 2    # ...unless this many wire+domain sources agree
relevance_alpha = 0.7          # composite = alpha*relevance + beta*novelty
novelty_beta = 0.3
interest_match_floor = 0.35    # min cosine for a standing-interest match
# A story must be recent to be NEWS, independent of when we happened to fetch
# it. Without this, the first fetch of any source dumps whatever archive its
# feed lists (some carry hundreds of posts) into the candidate pool as if it
# were this morning's. Items whose feed gives no date fall back to fetch time.
max_item_age_days = 7
corner_relevance_ceiling = 0.30  # Corner fallback: low-relevance flyers

[wire_room]
max_items = 60                 # enrichment cap per run (cheap-model calls)

# Sections are the paper's desks, in masthead order. Each section lists the
# affinity tags it collects; a story is filed under the first section that
# shares a tag with any source that carried it. Wire-layer items and anything
# unmapped land in default_section. The mapping is only a filing suggestion —
# the editor re-places stories at compose time. With no sections declared the
# paper has a single desk named by default_section.
[sections]
default_section = "The World"

# Example section — uncomment and edit; repeat the block for each desk.
# Once any section is declared, declare the default desk too (with empty
# affinities) so it keeps its own heading on the page:
#
# [[sections.section]]
# name = "The World"
# affinities = []
#
# [[sections.section]]
# name = "Technology"
# affinities = ["tech", "open_source"]

# The source list is the feed worker's hard allowlist: only URLs listed here
# are ever fetched, so adding a source is always an explicit edit to this
# file. Removing an entry de-registers it.
#
#   layer        "wire"       broad coverage of the world; no affinities.
#                             Feeds the convergence signal for Page One.
#                "domain"     serves specific interests; tag it with
#                             cluster_affinities so it files under a section.
#                "instrument" the system's own outputs.
#   kind         "rss" (RSS or Atom) or "arxiv".
#   trust_weight 0.0–1.0, recorded with every item the source carries.
#
# Check a list before relying on it:
#     python scripts/validate_feed_sources.py
#
# Example source — uncomment and edit; repeat the block for each feed:
#
# [[source]]
# name = "Example Tech Blog"
# url = "https://example.com/feed.xml"
# kind = "rss"
# layer = "domain"
# cluster_affinities = ["tech"]
# trust_weight = 0.8
'''


@dataclass
class StandingInterest:
    """One cheat-sheet entry, tagged with the username it belongs to."""
    owner: str
    id: str
    description: str
    boost: float = 1.2
    status: str = "active"
    review_at: Optional[date] = None
    review_due: bool = False
    embedding: Optional[np.ndarray] = None  # unit vector in ambient space


@dataclass
class Policy:
    """Loaded policy with typed accessors over the raw TOML dict."""
    raw: Dict[str, Any]
    version: str
    path: str
    stale: bool = False  # True when this is a fallback (parse failed)

    def _get(self, section: str, key: str, default):
        try:
            return self.raw.get(section, {}).get(key, default)
        except AttributeError:
            return default

    # Edition shape
    @property
    def max_items(self) -> int: return int(self._get("edition", "max_items", 18))
    @property
    def page_one_quota(self) -> int: return int(self._get("edition", "page_one_quota", 2))
    @property
    def page_one_ceiling(self) -> int: return int(self._get("edition", "page_one_ceiling", 4))
    @property
    def corner_cap(self) -> int: return int(self._get("edition", "corner_cap", 2))
    @property
    def insert_cap(self) -> int:
        return int(self._get("edition", "insert_cap", 3))

    @property
    def candidate_window_hours(self) -> int:
        return int(self._get("edition", "candidate_window_hours", 36))

    # Thresholds
    @property
    def dedup_similarity(self) -> float: return float(self._get("thresholds", "dedup_similarity", 0.85))
    @property
    def delta_covered_similarity(self) -> float:
        return float(self._get("thresholds", "delta_covered_similarity", 0.80))
    @property
    def max_item_age_days(self) -> float:
        return float(self._get("thresholds", "max_item_age_days", 7))
    @property
    def embargo_hours(self) -> float: return float(self._get("thresholds", "embargo_hours", 3))
    @property
    def embargo_min_convergence(self) -> int:
        return int(self._get("thresholds", "embargo_min_convergence", 2))
    @property
    def relevance_alpha(self) -> float: return float(self._get("thresholds", "relevance_alpha", 0.7))
    @property
    def novelty_beta(self) -> float: return float(self._get("thresholds", "novelty_beta", 0.3))
    @property
    def interest_match_floor(self) -> float:
        return float(self._get("thresholds", "interest_match_floor", 0.35))
    @property
    def corner_relevance_ceiling(self) -> float:
        return float(self._get("thresholds", "corner_relevance_ceiling", 0.30))

    @property
    def wire_room_max_items(self) -> int:
        return int(self._get("wire_room", "max_items", 60))

    # Masthead + sections (the paper's editorial identity)
    @property
    def masthead_name(self) -> str:
        return str(self._get("masthead", "name", "The Record"))

    @property
    def folio_line(self) -> str:
        return str(self._get("masthead", "folio", ""))

    @property
    def default_section(self) -> str:
        return str(self._get("sections", "default_section", "The World"))

    @property
    def sections(self) -> List[Dict[str, Any]]:
        """[{name, affinities}] in masthead order. Defaults to a single
        default_section when the file declares none."""
        entries = self._get("sections", "section", None)
        out = []
        if isinstance(entries, list):
            for e in entries:
                if isinstance(e, dict) and e.get("name"):
                    out.append({"name": str(e["name"]),
                                "affinities": [str(a) for a in e.get("affinities", [])]})
        return out or [{"name": self.default_section, "affinities": []}]

    @property
    def suppressions(self) -> List[str]:
        terms = self.raw.get("suppressions", [])
        return [str(t) for t in terms] if isinstance(terms, list) else []

    @property
    def sources(self) -> Optional[List[Dict[str, Any]]]:
        """The policy's source list, or None when the file declares no
        [[source]] key at all (the shipped default) — callers must not sync
        (and thereby empty) the registry from a policy that simply doesn't
        manage sources."""
        if "source" not in self.raw:
            return None
        entries = self.raw.get("source") or []
        return [dict(e) for e in entries if isinstance(e, dict)]


# Last good parses, so a bad edit degrades instead of failing (per file path).
_last_good_policy: Optional[Policy] = None
_interest_embedding_cache: Dict[str, np.ndarray] = {}


def _policy_path() -> Path:
    return Path(config.NEWSPAPER_DATA_DIR) / "policy.toml"


def _interests_dir() -> Path:
    return Path(config.NEWSPAPER_DATA_DIR) / "interests"


def ensure_policy_file() -> Path:
    """Create policy.toml (structural defaults, no sources, commented
    examples) if absent; return its path."""
    path = _policy_path()
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(DEFAULT_POLICY_TOML, encoding="utf-8")
        log_info(f"NEWSPAPER: created default policy file at {path}", prefix="📰")
    return path


def load_policy() -> Policy:
    """Load policy.toml (creating defaults first if absent). Fail-soft: on a
    parse error, return the last good parse — or the built-in defaults —
    with .stale=True, and ledger the failure."""
    global _last_good_policy
    path = ensure_policy_file()
    try:
        text = path.read_text(encoding="utf-8")
        raw = tomllib.loads(text)
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]
        version = f"{raw.get('version', 0)}+{digest}"
        policy = Policy(raw=raw, version=version, path=str(path))
        _last_good_policy = policy
        return policy
    except Exception as e:
        log_error(f"NEWSPAPER: policy parse failed ({e}) — using last good parse")
        record_health_event(
            "newspaper", "error",
            f"policy.toml failed to parse ({str(e)[:200]}) — running on the "
            f"last good policy; fix the file to pick up your edits"
        )
        if _last_good_policy is not None:
            return Policy(raw=_last_good_policy.raw,
                          version=_last_good_policy.version + "-stale",
                          path=str(path), stale=True)
        raw = tomllib.loads(DEFAULT_POLICY_TOML)
        return Policy(raw=raw, version="defaults-stale", path=str(path), stale=True)


def _coerce_review_date(value) -> Optional[date]:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value)
        except ValueError:
            return None
    return None


def _interest_embedding(description: str) -> Optional[np.ndarray]:
    """Ambient-space unit vector for a description, cached by content hash.
    The synthetic centroid IS this embedding."""
    key = hashlib.sha256(description.encode("utf-8")).hexdigest()
    if key in _interest_embedding_cache:
        return _interest_embedding_cache[key]
    try:
        vec = get_embedding(description)
    except Exception:
        vec = None
    if vec is None:
        return None
    norm = np.linalg.norm(vec)
    if norm > 0:
        vec = (vec / norm).astype(np.float32)
    _interest_embedding_cache[key] = vec
    return vec


def load_interests(today: Optional[date] = None) -> List[StandingInterest]:
    """Load every interests/<owner>.toml. There are no built-in interests:
    an absent or empty directory yields an empty list. Per-file fail-soft: a
    bad file is skipped with a health event, never fatal to the others.
    Entries past their review_at stay active but are flagged review_due (the
    review date is the safety net; nothing retires an interest
    automatically)."""
    today = today or date.today()
    interests: List[StandingInterest] = []
    directory = _interests_dir()
    if not directory.exists():
        directory.mkdir(parents=True, exist_ok=True)
        return interests

    for path in sorted(directory.glob("*.toml")):
        owner = path.stem
        try:
            raw = tomllib.loads(path.read_text(encoding="utf-8"))
        except Exception as e:
            record_health_event(
                "newspaper", "warning",
                f"interests/{path.name} failed to parse ({str(e)[:150]}) — "
                f"skipped this run"
            )
            continue
        for entry in raw.get("interest", []) or []:
            if not isinstance(entry, dict):
                continue
            description = str(entry.get("description", "")).strip()
            interest_id = str(entry.get("id", "")).strip()
            status = str(entry.get("status", "active"))
            if not description or not interest_id or status != "active":
                continue
            review_at = _coerce_review_date(entry.get("review_at"))
            interests.append(StandingInterest(
                owner=owner,
                id=interest_id,
                description=description,
                boost=float(entry.get("boost", 1.2)),
                status=status,
                review_at=review_at,
                review_due=bool(review_at and review_at <= today),
                embedding=_interest_embedding(description),
            ))
    return interests


def apply_policy_sources(policy: Policy) -> Optional[Dict[str, int]]:
    """Sync the feed-source registry from the policy's [[source]] list.

    Returns the sync summary, or None when the policy declares no source key
    (registry left untouched — see Policy.sources). added_by is stamped
    'policy' so provenance is inspectable."""
    sources = policy.sources
    if sources is None:
        return None
    from agency.feeds.sources import sync_sources
    for s in sources:
        s.setdefault("added_by", "policy")
    return sync_sources(sources)
