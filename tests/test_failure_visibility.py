"""
Failure-visibility contract.

For each named swallow-site, inject the failure and assert that a
DETECTABLE signal exists: a health-ledger event, a distinguishable
return value, or a raised error.

- Where a signal exists, the test PINS it (passing).
- Sites that originally had no signal (FV-d/e/f/h and the engine-level
  half of FV-i) were specified here as strict xfails; all of those fixes
  have since landed and the xfails are flipped to permanent assertions.
  Any NEW swallow-site spec added later should follow the same pattern:
  assert the intended signal, mark strict xfail until the fix lands.

Sites (FV-a .. FV-i) follow the survey in the plan, re-verified against
HEAD. Notable drift from the survey: web_fetch_domains._load_list (FV-g)
and database.get_state (FV-b) both ledger corrupt state at HEAD, so
FV-g is a PIN here, not a specification.

No production code is modified by this module.
"""

import json
import re
import sqlite3
from datetime import datetime
from pathlib import Path

import pytest

from tests.conftest import evict_core_stubs

evict_core_stubs()

PROJECT_ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# Health-ledger capture: point HEALTH_LEDGER_PATH at tmp_path and reset the
# singleton BEFORE the code under test lazily creates it (every call site
# uses `from core.health_ledger import record_health_event` inside the
# function body, so a fresh singleton reading the patched path sees all of
# them).
# ---------------------------------------------------------------------------

@pytest.fixture
def health_events(tmp_path, monkeypatch):
    """Redirect the health ledger to a temp JSONL file; returns a reader.

    The reader returns the list of event dicts recorded so far.
    """
    evict_core_stubs()
    import config
    import core.health_ledger as hl

    ledger_path = tmp_path / "health_ledger.jsonl"
    monkeypatch.setattr(config, "HEALTH_LEDGER_PATH", ledger_path, raising=False)
    # Reset the singleton so the next record_health_event builds a ledger
    # bound to the patched path (monkeypatch restores the old instance).
    monkeypatch.setattr(hl, "_ledger", None)

    def read_events():
        if not ledger_path.exists():
            return []
        return [
            json.loads(line)
            for line in ledger_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    return read_events


# ===========================================================================
# FV-a: memory extractor blanket excepts (memory/extractor.py)
# ===========================================================================

class _FakeTurn:
    def __init__(self, turn_id):
        self.id = turn_id
        self.created_at = datetime.now()


class _FakeConversationMgr:
    """Minimal conversation manager double for extract_memories()."""

    def __init__(self, unprocessed=3):
        self._unprocessed = unprocessed
        self.mark_processed_calls = []

    def get_unprocessed_count(self):
        return self._unprocessed

    def get_unprocessed_turns(self, limit=None):
        return [_FakeTurn(i + 1) for i in range(min(limit or self._unprocessed,
                                                    self._unprocessed))]

    def mark_processed(self, turn_ids):
        self.mark_processed_calls.append(list(turn_ids))


def test_fv_a_check_and_extract_failure_is_ledgered(health_events, monkeypatch):
    """PIN: a crash in the overflow check is swallowed, but ledgered
    (memory/extractor.py check_and_extract, record_health_event at ~:631)."""
    evict_core_stubs()
    import memory.extractor as ext_mod

    extractor = ext_mod.MemoryExtractor()

    def boom():
        raise RuntimeError("conversation manager down")

    monkeypatch.setattr(ext_mod, "get_conversation_manager", boom)

    # Must not raise (fire-and-forget check path).
    extractor.check_and_extract()

    events = health_events()
    assert any(
        e["system"] == "memory" and "Context overflow check failed" in e["message"]
        for e in events
    ), f"expected a memory health event, got: {events}"


def test_fv_a_extraction_crash_leaves_turns_unprocessed(monkeypatch):
    """PIN: the blanket except in extract_memories (extractor.py ~:956-964)
    returns 0 and does NOT mark turns processed — the stall is detectable
    via the unprocessed count (turns are retried, never silently dropped)."""
    evict_core_stubs()
    import memory.extractor as ext_mod

    extractor = ext_mod.MemoryExtractor()
    extractor.context_window_size = 0
    extractor.overflow_trigger = 1

    fake_mgr = _FakeConversationMgr(unprocessed=3)
    monkeypatch.setattr(ext_mod, "get_conversation_manager", lambda: fake_mgr)
    monkeypatch.setattr(ext_mod, "get_vector_store", lambda: object())
    monkeypatch.setattr(ext_mod, "get_temporal_tracker",
                        lambda: type("T", (), {"current_session_id": 1})())
    monkeypatch.setattr(ext_mod, "is_model_loaded", lambda: True)

    def boom(turns):
        raise RuntimeError("unified extraction exploded")

    monkeypatch.setattr(extractor, "_extract_unified", boom)

    result = extractor.extract_memories(force=True)

    assert result == 0
    assert fake_mgr.mark_processed_calls == [], (
        "turns must stay unprocessed when extraction crashes"
    )


def test_fv_a_run_extraction_error_is_ledgered(health_events, monkeypatch):
    """PIN: an exception escaping extract_memories inside the background
    thread body is ledgered (extractor.py _run_extraction, ~:689-690) and
    the in-progress flag is cleared."""
    evict_core_stubs()
    import memory.extractor as ext_mod

    extractor = ext_mod.MemoryExtractor()
    monkeypatch.setattr(ext_mod, "is_model_loaded", lambda: True)

    def boom(*a, **k):
        raise RuntimeError("extraction thread body exploded")

    monkeypatch.setattr(extractor, "extract_memories", boom)
    extractor._extraction_in_progress.set()

    extractor._run_extraction()  # runs the thread body synchronously

    assert not extractor._extraction_in_progress.is_set()
    events = health_events()
    assert any(
        e["system"] == "memory" and "Extraction failed" in e["message"]
        for e in events
    ), f"expected a memory health event, got: {events}"


# ===========================================================================
# FV-b: core/database.py get_state corrupt JSON (~:1766-1789)
# ===========================================================================

def test_fv_b_get_state_corrupt_json_default_and_ledgered(fresh_db, health_events):
    """PIN: a corrupt JSON state row returns the caller's default AND records
    a health event — loud, not a silent default."""
    fresh_db.execute(
        "INSERT INTO state (key, value, updated_at) VALUES (?, ?, ?)",
        ("fv_corrupt_key", "{this is not json!", datetime.now().isoformat()),
    )

    sentinel = object()
    result = fresh_db.get_state("fv_corrupt_key", default=sentinel)

    assert result is sentinel
    events = health_events()
    assert any(
        e["system"] == "database"
        and e["severity"] == "error"
        and "fv_corrupt_key" in e["message"]
        for e in events
    ), f"expected a database corrupt-state health event, got: {events}"


# ===========================================================================
# FV-c: concurrency/db_retry.py retry exhaustion
# ===========================================================================
# NOTE: the two code paths raise DIFFERENT types on exhaustion — pin both:
#   - the @db_retry decorator re-raises the original sqlite3.OperationalError
#   - execute_with_retry wraps it in DatabaseRetryExhausted

def test_fv_c_decorator_exhaustion_raises_operational_error(health_events):
    """PIN: @db_retry exhaustion re-raises sqlite3.OperationalError (NOT
    DatabaseRetryExhausted) and records a health event."""
    evict_core_stubs()
    from concurrency.db_retry import db_retry, DatabaseRetryExhausted

    calls = []

    @db_retry(max_retries=2, initial_delay=0.001, max_delay=0.002)
    def always_locked():
        calls.append(1)
        raise sqlite3.OperationalError("database is locked")

    with pytest.raises(sqlite3.OperationalError) as excinfo:
        always_locked()

    assert not isinstance(excinfo.value, DatabaseRetryExhausted)
    assert len(calls) == 3  # initial + 2 retries

    events = health_events()
    assert any(
        e["system"] == "database" and "Retry exhausted" in e["message"]
        for e in events
    ), f"expected a retry-exhausted health event, got: {events}"


def test_fv_c_execute_with_retry_exhaustion_raises_dedicated_error(health_events):
    """PIN: execute_with_retry exhaustion raises DatabaseRetryExhausted and
    records a health event."""
    evict_core_stubs()
    from concurrency.db_retry import execute_with_retry, DatabaseRetryExhausted

    calls = []

    def always_locked():
        calls.append(1)
        raise sqlite3.OperationalError("database is locked")

    with pytest.raises(DatabaseRetryExhausted):
        execute_with_retry(
            always_locked, max_retries=2, initial_delay=0.001, max_delay=0.002
        )

    assert len(calls) == 3

    events = health_events()
    assert any(
        e["system"] == "database" and "Retry exhausted" in e["message"]
        for e in events
    ), f"expected a retry-exhausted health event, got: {events}"


# ===========================================================================
# FV-d: memory/vector_store.py search with model down (~:541-548)
# ===========================================================================

def test_fv_d_search_model_down_returns_empty(monkeypatch):
    """PIN (current behavior): search with the embedding model down returns
    [] — indistinguishable from a legitimate no-results answer. The
    companion xfail below specifies the intended signal."""
    evict_core_stubs()
    import memory.vector_store as vs_mod

    monkeypatch.setattr(vs_mod, "is_model_loaded", lambda: False)
    store = vs_mod.VectorStore()

    assert store.search("anything") == []


def test_fv_d_search_model_down_is_ledgered(health_events, monkeypatch):
    """SPEC: a model-down search must leave a health-ledger event so [] can
    be told apart from 'no matching memories'."""
    evict_core_stubs()
    import memory.vector_store as vs_mod

    monkeypatch.setattr(vs_mod, "is_model_loaded", lambda: False)
    store = vs_mod.VectorStore()
    store.search("anything")

    events = health_events()
    assert any(e["system"] == "memory" for e in events), (
        f"expected a memory health event for model-down search, got: {events}"
    )


# ===========================================================================
# FV-e: PromptBuilder source crash (prompt_builder/builder.py ~:139-141)
# ===========================================================================

def _make_source(name, priority, behavior):
    """Build a concrete ContextSource whose get_context runs `behavior`."""
    evict_core_stubs()
    from prompt_builder.sources.base import ContextSource

    class _Source(ContextSource):
        @property
        def source_name(self):
            return name

        @property
        def priority(self):
            return priority

        def get_context(self, user_input, session_context):
            return behavior(user_input, session_context)

    return _Source()


def test_fv_e_source_crash_build_survives(monkeypatch):
    """PIN: one crashing source does not break build(); other blocks render."""
    evict_core_stubs()
    from prompt_builder.builder import PromptBuilder
    from prompt_builder.sources.base import ContextBlock

    builder = PromptBuilder()

    def good(user_input, session_context):
        return ContextBlock(source_name="good", content="GOOD BLOCK", priority=10)

    def crashy(user_input, session_context):
        raise RuntimeError("source exploded")

    assert builder.register_source(_make_source("good", 10, good))
    assert builder.register_source(_make_source("crashy", 20, crashy))

    assembled = builder.build("hello", system_prompt="SYS")

    names = [b.source_name for b in assembled.context_blocks]
    assert names == ["good"]
    assert "GOOD BLOCK" in assembled.full_system_prompt


def test_fv_e_source_crash_is_recorded_in_metadata():
    """SPEC: the assembled prompt must carry WHICH sources failed, so a
    silently thinner prompt is detectable downstream."""
    evict_core_stubs()
    from prompt_builder.builder import PromptBuilder
    from prompt_builder.sources.base import ContextBlock

    builder = PromptBuilder()

    def good(user_input, session_context):
        return ContextBlock(source_name="good", content="GOOD BLOCK", priority=10)

    def crashy(user_input, session_context):
        raise RuntimeError("source exploded")

    builder.register_source(_make_source("good", 10, good))
    builder.register_source(_make_source("crashy", 20, crashy))

    assembled = builder.build("hello")

    failed = assembled.session_context.get("sources_failed")
    assert failed and "crashy" in failed, (
        "expected session_context['sources_failed'] to name the crashed source"
    )


# ===========================================================================
# FV-f: SystemPulseSource swallow (prompt_builder/sources/system_pulse.py
# ~:52-60 — except → None with NO log at all)
# ===========================================================================

def test_fv_f_system_pulse_manager_crash_returns_none(monkeypatch):
    """PIN: a crash in the pulse-schedule read never breaks prompt assembly —
    get_context returns None (the schedule block just vanishes)."""
    evict_core_stubs()
    import config
    import agency.pulse_schedule as ps_mod
    from prompt_builder.sources.system_pulse import SystemPulseSource

    monkeypatch.setattr(config, "SYSTEM_PULSE_ENABLED", True, raising=False)

    def boom():
        raise RuntimeError("schedule manager down")

    monkeypatch.setattr(ps_mod, "get_pulse_schedule_manager", boom)

    result = SystemPulseSource().get_context("hello", {})
    assert result is None


def test_fv_f_system_pulse_crash_is_ledgered(health_events, monkeypatch):
    """SPEC: the swallowed schedule-read failure must leave a ledger signal."""
    evict_core_stubs()
    import config
    import agency.pulse_schedule as ps_mod
    from prompt_builder.sources.system_pulse import SystemPulseSource

    monkeypatch.setattr(config, "SYSTEM_PULSE_ENABLED", True, raising=False)

    def boom():
        raise RuntimeError("schedule manager down")

    monkeypatch.setattr(ps_mod, "get_pulse_schedule_manager", boom)
    SystemPulseSource().get_context("hello", {})

    events = health_events()
    assert events, "expected a health event for the swallowed schedule read"


# ===========================================================================
# FV-g: agency/web_fetch_domains.py _load_list corrupt state (~:46-67)
# ===========================================================================
# Survey called this a silent fallback; at HEAD both corruption layers are
# ledgered (get_state ledgers raw corruption under "database"; _load_list
# ledgers double-decode corruption under "web_fetch"). PIN both.

def test_fv_g_raw_corrupt_state_falls_back_to_defaults_and_ledgers(
    fresh_db, health_events
):
    """PIN: raw garbage in the state row → get_state ledgers ('database')
    and the effective policy falls back to config defaults."""
    evict_core_stubs()
    import config
    from agency.web_fetch_domains import (
        WebFetchDomainManager,
        STATE_KEY_ADDED_BLOCKED,
    )

    fresh_db.execute(
        "INSERT INTO state (key, value, updated_at) VALUES (?, ?, ?)",
        (STATE_KEY_ADDED_BLOCKED, "{corrupt!!", datetime.now().isoformat()),
    )

    mgr = WebFetchDomainManager()
    blocked = mgr.get_effective_blocked()

    assert blocked == sorted(set(config.WEB_FETCH_BLOCKED_DOMAINS))
    events = health_events()
    assert any(
        e["system"] == "database" and STATE_KEY_ADDED_BLOCKED in e["message"]
        for e in events
    ), f"expected a database corrupt-state health event, got: {events}"


def test_fv_g_double_decode_corrupt_state_ledgered_as_web_fetch(
    fresh_db, health_events
):
    """PIN: a state value that parses at the DB layer but is not valid JSON
    at the _load_list layer is ledgered under 'web_fetch' and treated as
    empty (policy reverts to config defaults)."""
    evict_core_stubs()
    import config
    from agency.web_fetch_domains import (
        WebFetchDomainManager,
        STATE_KEY_ADDED_BLOCKED,
    )

    # set_state double-encodes; store a JSON string whose *contents* are not
    # JSON, so get_state returns the str 'not json' and _load_list's own
    # json.loads raises.
    fresh_db.set_state(STATE_KEY_ADDED_BLOCKED, "not json")

    mgr = WebFetchDomainManager()
    blocked = mgr.get_effective_blocked()

    assert blocked == sorted(set(config.WEB_FETCH_BLOCKED_DOMAINS))
    events = health_events()
    assert any(
        e["system"] == "web_fetch" and STATE_KEY_ADDED_BLOCKED in e["message"]
        for e in events
    ), f"expected a web_fetch corrupt-list health event, got: {events}"


# ===========================================================================
# FV-h: agency/web_search_limiter.py fail-to-zero
# ===========================================================================

class _BrokenDB:
    """DB double whose every access raises (simulates DB layer down)."""

    def get_state(self, *a, **k):
        raise RuntimeError("db down")

    def set_state(self, *a, **k):
        raise RuntimeError("db down")

    def execute(self, *a, **k):
        raise RuntimeError("db down")


def test_fv_h_limiter_fails_to_zero_without_raising(monkeypatch):
    """PIN (current behavior): with the DB down the limiter fails CLOSED —
    get_remaining() → 0, record_usage() → 0, is_available() → False — and
    never raises. Fail-closed is the chosen policy (no free searches on
    error), but note the caller cannot distinguish 'budget exhausted' from
    'limiter broken'. The companion xfail specifies the visibility fix."""
    evict_core_stubs()
    import config
    from agency.web_search_limiter import WebSearchLimiter

    monkeypatch.setattr(config, "WEB_SEARCH_ENABLED", True, raising=False)

    limiter = WebSearchLimiter()
    limiter._db = _BrokenDB()  # lazy _get_db() returns this, never reconnects

    assert limiter.get_remaining() == 0
    assert limiter.record_usage() == 0
    assert limiter.is_available() is False
    assert limiter.get_max_for_request() == 0


def test_fv_h_limiter_db_failure_is_ledgered(health_events, monkeypatch):
    """SPEC: limiter DB failures must be ledgered, not just logged."""
    evict_core_stubs()
    import config
    from agency.web_search_limiter import WebSearchLimiter

    monkeypatch.setattr(config, "WEB_SEARCH_ENABLED", True, raising=False)

    limiter = WebSearchLimiter()
    limiter._db = _BrokenDB()
    limiter.get_remaining()
    limiter.record_usage()

    events = health_events()
    assert events, "expected a health event for limiter DB failure"


# ===========================================================================
# FV-i: watch mark_events_delivered failure → repeat delivery
# (swallow lives in engine/briefing.py WatchBriefingProvider.mark_delivered)
# ===========================================================================

def test_fv_i_mark_events_delivered_failure_reaches_caller(monkeypatch):
    """PIN (manager level): WatchManager.mark_events_delivered PROPAGATES a
    DB failure to its caller — the swallow lives solely in the watch briefing
    provider's ledgered except (engine/briefing.py, WatchBriefingProvider.
    mark_delivered; moved from chat_engine when the briefing seam was
    extracted). A non-OperationalError passes straight through @db_retry
    with no retries."""
    evict_core_stubs()
    import agency.watches.manager as wm_mod

    monkeypatch.setattr(wm_mod, "get_database", lambda: _BrokenDB())
    mgr = wm_mod.WatchManager()

    with pytest.raises(RuntimeError):
        mgr.mark_events_delivered([1, 2])


@pytest.mark.skip(
    reason="FV-i (engine level): the fix landed — the swallow now lives in "
    "engine/briefing.py (WatchBriefingProvider.mark_delivered), which calls "
    "record_health_event('watches', 'error', ...) before continuing (events "
    "re-delivered next pulse), and is directly unit-tested in "
    "tests/test_briefing.py. The manager-level PIN above covers the "
    "propagation contract."
)
def test_fv_i_engine_swallow_is_ledgered():
    raise AssertionError("unreachable — skipped")


# ===========================================================================
# Meta: swallow-count ratchet
# ===========================================================================

# Count of `except Exception: pass` (bare swallow, including the
# newline-separated form) across agency/, prompt_builder/, memory/ at the
# time this contract was written (2026-07-29). Raising this number means
# adding a NEW silent swallow — that must be a conscious, reviewed decision:
# update this constant only alongside a justification in the commit message.
SWALLOW_COUNT_AT_CONTRACT_TIME = 16

_SWALLOW_RE = re.compile(r"except Exception:\s*\n\s*pass|except Exception:\s*pass")


def test_meta_silent_swallow_ratchet():
    total = 0
    per_file = {}
    for subdir in ("agency", "prompt_builder", "memory"):
        for path in sorted((PROJECT_ROOT / subdir).rglob("*.py")):
            n = len(_SWALLOW_RE.findall(path.read_text(encoding="utf-8")))
            if n:
                per_file[str(path.relative_to(PROJECT_ROOT))] = n
            total += n
    assert total <= SWALLOW_COUNT_AT_CONTRACT_TIME, (
        f"silent `except Exception: pass` count grew to {total} "
        f"(ratchet: {SWALLOW_COUNT_AT_CONTRACT_TIME}). Per-file: {per_file}. "
        "Adding a new silent swallow requires a conscious decision — prefer "
        "a ledgered/logged handler; if truly intended, bump the ratchet "
        "constant in the same commit with justification."
    )
