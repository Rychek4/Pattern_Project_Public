"""
Track A, Phase 2 — extraction pipeline tests
.

Covers: trigger & batch math, batch invariants (shared batch_id, source_time,
caps-before-floor slicing), the mark-processed invariant / extraction-stall
detector, decay-category inference truth tables, importance parsing (incl. the
0.5-on-garbage default), narrative buffer FIFO + persist fail-soft,
single-flight claim under _claim_lock, embedding-outage bail-out, and the
BUG-1 "NONE"-substring section-skip pin.

The LLM is never called for real: memory.extractor.get_llm_router is patched
with a scripted router (the extractor reads response.text, so the conftest
MockRouter — which only exposes .content — is not usable here).
"""

from tests.conftest import evict_core_stubs, vec_at, EMBED_DIM  # noqa: F401

evict_core_stubs()

import threading
import time
from datetime import datetime, timedelta
from types import SimpleNamespace

import numpy as np
import pytest

import config  # noqa: E402
from memory.extractor import (  # noqa: E402
    MemoryExtractor,
    infer_decay_category,
    infer_decay_category_factual,
)

BASE_TIME = datetime(2026, 7, 1, 12, 0, 0)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def onehot(dim: int) -> np.ndarray:
    v = np.zeros(EMBED_DIM, dtype=np.float32)
    v[dim % EMBED_DIM] = 1.0
    return v


def seed_turns(db, n: int, start: int = 0, base: datetime = BASE_TIME):
    """Insert n unprocessed turns with strictly increasing created_at.

    Explicit second-spaced timestamps make the created_at ordering
    deterministic (the schema default is CURRENT_TIMESTAMP with second
    granularity, which would tie inside one test run).
    """
    rows = []
    for i in range(start, start + n):
        role = "user" if i % 2 == 0 else "assistant"
        rows.append((
            1, role, f"turn {i:03d} content", "text",
            (base + timedelta(seconds=i)).isoformat(),
            "alex" if role == "user" else None,
        ))
    db.execute_many(
        "INSERT INTO conversations "
        "(session_id, role, content, input_type, created_at, from_user) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        rows,
    )


def unprocessed_count(db) -> int:
    return db.execute(
        "SELECT COUNT(*) AS c FROM conversations WHERE processed_for_memory = FALSE",
        fetch=True,
    )[0]["c"]


def processed_ids(db):
    return [
        r["id"] for r in db.execute(
            "SELECT id FROM conversations WHERE processed_for_memory = TRUE ORDER BY id",
            fetch=True,
        )
    ]


def memory_rows(db):
    return db.execute("SELECT * FROM memories ORDER BY id", fetch=True)


def narrative_rows(db):
    return db.execute("SELECT * FROM narrative_entries ORDER BY id", fetch=True)


class ScriptedRouter:
    """Router double matching the interface the extractor actually uses:
    generate(**kwargs) -> object with .success / .text / .error."""

    def __init__(self, text: str = "", delay: float = 0.0):
        self.text = text
        self.responses = []
        self.delay = delay
        self.calls = []
        self.raise_exc = None
        # Mirrors LLMResponse.stop_reason, which the extractor reads to catch
        # a response truncated at the output cap.
        self.stop_reason = None

    def generate(self, **kwargs):
        self.calls.append(kwargs)
        if self.raise_exc is not None:
            raise self.raise_exc
        if self.delay:
            time.sleep(self.delay)
        text = self.responses.pop(0) if self.responses else self.text
        return SimpleNamespace(
            success=True, text=text, error=None, stop_reason=self.stop_reason
        )


GOOD_EPISODIC = "I helped Alex debug the deployment pipeline for his side project."
GOOD_FACT = "Alex works at Northwind Labs as a platform engineer"
GOOD_NARRATIVE = "Alex and I worked through a stretch of deployment debugging together."

GOOD_RESPONSE = f"""===EPISODIC===
MEMORY: {GOOD_EPISODIC}
IMPORTANCE: 7
TYPE: event
TOPIC: Deployment debugging

===FACTUAL===
FACT: {GOOD_FACT}
IMPORTANCE: 8
TYPE: fact

===NARRATIVE===
{GOOD_NARRATIVE}
"""

NONE_RESPONSE = """===EPISODIC===
NONE

===FACTUAL===
NONE
"""


@pytest.fixture
def ext(fresh_db, fake_embeddings, monkeypatch):
    """Full extraction environment on a temp DB with all singletons rebound.

    - vector/narrative stores rebuilt at EMBED_DIM (the lazy singletons would
      otherwise be created at config's 384 dims and fail to reshape the 8-dim
      fake embeddings on dedup reads)
    - memory.extractor.is_model_loaded patched (conftest's fake_embeddings
      patches core.embeddings/is_model_loaded on the store modules, but the
      extractor binds its own module-level name at import)
    - scripted router installed at memory.extractor.get_llm_router
    - core.health_ledger.record_health_event captured into a list
    """
    import core.temporal as temporal_mod
    import memory.conversation as conv_mod
    import memory.extractor as ext_mod
    import memory.vector_store as vs_mod
    import memory.narrative_store as ns_mod
    from memory.vector_store import VectorStore
    from memory.narrative_store import NarrativeStore

    monkeypatch.setattr(temporal_mod, "_tracker", None)
    monkeypatch.setattr(conv_mod, "_conversation_manager", None)
    monkeypatch.setattr(ext_mod, "_extractor", None)
    monkeypatch.setattr(vs_mod, "_vector_store", VectorStore(embedding_dimensions=EMBED_DIM))
    monkeypatch.setattr(ns_mod, "_narrative_store", NarrativeStore(embedding_dimensions=EMBED_DIM))
    monkeypatch.setattr("memory.extractor.is_model_loaded", lambda: True)

    router = ScriptedRouter(text=GOOD_RESPONSE)
    monkeypatch.setattr("memory.extractor.get_llm_router", lambda: router)

    health_events = []
    monkeypatch.setattr(
        "core.health_ledger.record_health_event",
        lambda system, severity, message: health_events.append((system, severity, message)),
    )

    # Register embeddings for the contents the scripted response stores, on
    # distinct axes so formation-time dedup never collapses them.
    fake_embeddings[GOOD_EPISODIC] = onehot(0)
    fake_embeddings[GOOD_FACT] = onehot(1)
    fake_embeddings[GOOD_NARRATIVE] = onehot(2)

    return SimpleNamespace(
        db=fresh_db,
        registry=fake_embeddings,
        router=router,
        extractor=MemoryExtractor(),
        health_events=health_events,
    )


# ---------------------------------------------------------------------------
# Trigger & batch math
# ---------------------------------------------------------------------------


def test_extraction_requests_the_configured_output_budget(ext):
    """The output cap is the config constant, not a literal.

    It is sized for adaptive thinking (which draws from the same budget), so a
    silent drift back to a payload-sized number is the regression to catch.
    """
    seed_turns(ext.db, 40)
    ext.extractor.extract_memories(force=True)

    assert ext.router.calls, "extraction never reached the router"
    assert ext.router.calls[0]["max_tokens"] == config.MEMORY_EXTRACTION_MAX_TOKENS


def test_extraction_enables_thinking(ext, monkeypatch):
    """Ingestion must actually send a thinking block.

    router.generate() had no thinking parameter, so extraction ran with
    thinking_enabled=False for its whole life while every conversation path
    passed True — and the effort level it resolved never reached a request,
    because effort is only sent alongside thinking.
    """
    monkeypatch.setattr(config, "MEMORY_EXTRACTION_THINKING_ENABLED", True)
    seed_turns(ext.db, 40)
    ext.extractor.extract_memories(force=True)

    assert ext.router.calls, "extraction never reached the router"
    assert ext.router.calls[0]["thinking_enabled"] is True


def test_extraction_thinking_can_be_disabled_for_isolation(ext, monkeypatch):
    """The flag exists so the model swap can be run on its own; the two
    changes landed together and are otherwise confounded."""
    monkeypatch.setattr(config, "MEMORY_EXTRACTION_THINKING_ENABLED", False)
    seed_turns(ext.db, 40)
    ext.extractor.extract_memories(force=True)

    assert ext.router.calls[0]["thinking_enabled"] is False


def test_truncated_response_ledgers_error_but_keeps_what_parsed(ext):
    """stop_reason=max_tokens must never pass silently.

    A response cut after ===EPISODIC=== still satisfies
    _validate_response_structure, so it parses as a partial success and the
    turns get marked processed — the FACTUAL and NARRATIVE sections are gone
    for good. Keep the partial memories (they are real), but ledger the loss.
    """
    ext.router.stop_reason = "max_tokens"
    ext.router.text = f"""===EPISODIC===
MEMORY: {GOOD_EPISODIC}
IMPORTANCE: 7
TYPE: event
TOPIC: Deployment debugging
"""

    seed_turns(ext.db, 40)
    created = ext.extractor.extract_memories(force=True)

    # The episodic memory that did arrive is still stored.
    assert created == 1
    assert [r["content"] for r in memory_rows(ext.db)] == [GOOD_EPISODIC]

    # ...and the truncation is on the record as an error.
    truncation = [e for e in ext.health_events if "output cap" in e[2]]
    assert len(truncation) == 1, ext.health_events
    assert truncation[0][0] == "memory"
    assert truncation[0][1] == "error"


def test_untruncated_response_ledgers_nothing(ext):
    """The guard must not fire on an ordinary end_turn response."""
    seed_turns(ext.db, 40)
    ext.extractor.extract_memories(force=True)

    assert not [e for e in ext.health_events if "output cap" in e[2]]


def test_below_trigger_does_not_fire(ext):
    seed_turns(ext.db, 39)
    ext.extractor.check_and_extract()
    assert ext.extractor.wait_for_completion(timeout=10)
    assert ext.router.calls == []
    assert unprocessed_count(ext.db) == 39


def test_trigger_at_40_extracts_overflow_of_10(ext):
    seed_turns(ext.db, 40)
    ext.extractor.check_and_extract()
    assert ext.extractor.wait_for_completion(timeout=15)
    assert len(ext.router.calls) == 1
    assert unprocessed_count(ext.db) == 30
    # The oldest 10 turns (ids 1..10) were marked, not an arbitrary subset.
    assert processed_ids(ext.db) == list(range(1, 11))


def test_batch_math_50_turns_extracts_oldest_20(ext):
    seed_turns(ext.db, 50)
    created = ext.extractor.extract_memories()
    assert created > 0
    assert unprocessed_count(ext.db) == 30
    assert processed_ids(ext.db) == list(range(1, 21))


# ---------------------------------------------------------------------------
# Batch invariants
# ---------------------------------------------------------------------------

def test_batch_id_shared_across_episodic_factual_and_narrative(ext):
    seed_turns(ext.db, 41)
    assert ext.extractor.extract_memories() == 2

    mems = memory_rows(ext.db)
    assert {m["memory_category"] for m in mems} == {"episodic", "factual"}
    batch_ids = {m["batch_id"] for m in mems}
    assert len(batch_ids) == 1
    (batch_id,) = batch_ids
    assert batch_id  # non-null, non-empty uuid string

    narr = narrative_rows(ext.db)
    assert len(narr) == 1
    assert narr[0]["batch_id"] == batch_id
    assert narr[0]["content"] == GOOD_NARRATIVE


def test_source_time_is_newest_turn_in_batch(ext):
    from core.temporal import utc_to_local

    seed_turns(ext.db, 41)
    assert ext.extractor.extract_memories() == 2
    # Batch = oldest 11 turns (indices 0..10); newest of those is offset +10s.
    # Seeded created_at emulates CURRENT_TIMESTAMP (UTC); the extractor reads
    # it through _row_to_turn, which converts to local at the boundary, so
    # the stored source_timestamp is the LOCAL rendering of that instant.
    expected = utc_to_local(BASE_TIME + timedelta(seconds=10)).isoformat()
    for m in memory_rows(ext.db):
        assert m["source_timestamp"] == expected


def test_per_run_cap_keeps_the_most_important_not_the_first(ext):
    """The per-run cap must cost the weakest memories, never the last ones.

    This asserted the opposite until 2026-08-30. The cap was a bare list slice
    over the model's emission order, so with eight candidates whose first five
    are sub-floor, the slice kept 1-6, the floor then discarded 1-5, and only
    #6 survived — candidates 7 and 8 were dropped by the cap despite being the
    most important in the batch. Sorting by importance before the slice is what
    changed; the prompt now also states the same budget, so a well-behaved
    model drops its own weakest rather than relying on this.
    """
    entries = []
    contents = []
    for i in range(8):
        importance = 1 if i < 5 else 7  # 0.1 (sub-floor) vs 0.7
        content = f"I noticed a distinct episodic thing number {i} happening with Alex."
        contents.append(content)
        entries.append(
            f"MEMORY: {content}\nIMPORTANCE: {importance}\nTYPE: event\nTOPIC: Topic {i}\n"
        )
    ext.router.text = (
        "===EPISODIC===\n" + "\n".join(entries) + "\n===FACTUAL===\nNONE\n"
    )
    # Distinct axes so formation-time dedup cannot collapse the survivors.
    for offset, idx in enumerate((5, 6, 7)):
        ext.registry[contents[idx]] = onehot(3 + offset)

    seed_turns(ext.db, 41)
    assert ext.extractor.extract_memories() == 3
    stored = {m["content"] for m in memory_rows(ext.db)}
    assert stored == {contents[5], contents[6], contents[7]}


def test_per_run_cap_drops_the_lowest_importance_when_all_clear_the_floor(ext):
    """With more above-floor candidates than the cap allows, the cap keeps the
    top N by importance — the surplus is chosen, not truncated."""
    cap = ext.extractor.max_episodic_per_extraction
    entries = []
    contents = []
    for i in range(cap + 2):
        # Ascending importance, so emission order is the exact opposite of
        # the order the cap should keep.
        importance = 3 + i
        content = f"I noticed a distinct episodic thing number {i} happening with Alex."
        contents.append(content)
        entries.append(
            f"MEMORY: {content}\nIMPORTANCE: {importance}\nTYPE: event\nTOPIC: Topic {i}\n"
        )
        ext.registry[content] = onehot(10 + i)
    ext.router.text = (
        "===EPISODIC===\n" + "\n".join(entries) + "\n===FACTUAL===\nNONE\n"
    )

    seed_turns(ext.db, 41)
    assert ext.extractor.extract_memories() == cap
    stored = {m["content"] for m in memory_rows(ext.db)}
    assert stored == set(contents[2:]), "the two least important must be the ones dropped"


def test_prompt_states_the_same_caps_the_code_enforces(ext):
    """Prompt and code must not disagree about the budget — the model can only
    self-select sensibly if it is told the real numbers."""
    seed_turns(ext.db, 40)
    ext.extractor.extract_memories(force=True)

    sent = ext.router.calls[0]["system_prompt"]
    assert f"at most {ext.extractor.max_episodic_per_extraction} episodic" in sent
    assert f"at most {ext.extractor.max_factual_per_extraction} facts" in sent


def test_instructions_go_in_the_system_prompt_and_the_batch_in_the_user_turn(ext):
    """The split is what makes the instructions cacheable; if the transcript
    leaks back into the system prompt the prefix changes every batch and the
    cache never hits."""
    seed_turns(ext.db, 40)
    ext.extractor.extract_memories(force=True)

    call = ext.router.calls[0]
    assert "<output_format>" in call["system_prompt"]
    assert "<conversation>" in call["prompt"]
    assert "<conversation>" not in call["system_prompt"]
    assert "<output_format>" not in call["prompt"]


def test_system_prompt_has_content_after_the_cache_breakpoint(ext):
    """_apply_prompt_caching marks every segment EXCEPT the last, so a
    breakpoint at the very end of the prompt yields one segment and caches
    nothing at all — silently, with no error and no behaviour change to notice.
    The household roster is what sits after it."""
    seed_turns(ext.db, 40)
    ext.extractor.extract_memories(force=True)
    system_prompt = ext.router.calls[0]["system_prompt"]

    assert config.PROMPT_CACHE_BREAKPOINT in system_prompt

    # Mirrors _apply_prompt_caching's own segmentation rather than calling it:
    # that module is replaced with a stub by other tests in this suite, and the
    # invariant under test is a property of the prompt, not of the client.
    segments = [
        seg.strip() for seg in system_prompt.split(config.PROMPT_CACHE_BREAKPOINT)
    ]
    segments = [seg for seg in segments if seg]
    assert len(segments) >= 2, (
        "one segment means every block is the last block, which is the one case "
        "_apply_prompt_caching marks nothing — silently, with no error"
    )
    # The cached head must be the bulk of the prompt, not a scrap.
    assert len(segments[0]) > 20 * len(segments[-1])


def test_floor_filters_without_stalling_when_one_survives(ext):
    survivor = "I talked with Alex about his upcoming trip to the coast."
    ext.router.text = (
        "===EPISODIC===\n"
        "MEMORY: I registered a trivial aside in passing today somehow.\n"
        "IMPORTANCE: 1\nTYPE: observation\nTOPIC: Trivia\n\n"
        f"MEMORY: {survivor}\nIMPORTANCE: 6\nTYPE: event\nTOPIC: Trip\n"
        "===FACTUAL===\nNONE\n"
    )
    ext.registry[survivor] = onehot(4)

    seed_turns(ext.db, 41)
    assert ext.extractor.extract_memories() == 1
    # One memory was enough: the ENTIRE batch is marked processed.
    assert processed_ids(ext.db) == list(range(1, 12))
    assert unprocessed_count(ext.db) == 30


# ---------------------------------------------------------------------------
# Mark-processed invariant (the stall detector)
# ---------------------------------------------------------------------------

def test_memories_created_marks_entire_batch(ext):
    seed_turns(ext.db, 43)
    assert ext.extractor.extract_memories() == 2
    # All 13 overflow turns marked, even though only 2 memories were formed.
    assert processed_ids(ext.db) == list(range(1, 14))


def test_zero_memories_marks_nothing_and_batch_growth_resets_guard(ext):
    """A clean zero-yield leaves turns unprocessed (retried later), and a
    batch that CHANGES between attempts resets the stall-guard counter — the
    guard only ever evicts a batch that failed identically
    EXTRACTION_STALL_LIMIT times (see the eviction test below)."""
    ext.router.text = NONE_RESPONSE
    seed_turns(ext.db, 41)

    # Two zero-yield attempts on the 11-turn batch: counter at 2, no action.
    assert ext.extractor.extract_memories() == 0
    assert ext.extractor.extract_memories() == 0
    assert processed_ids(ext.db) == []
    assert unprocessed_count(ext.db) == 41
    assert memory_rows(ext.db) == []
    assert ext.health_events == []

    # Conversation continues → the batch grows to 14 turns → new signature
    # resets the counter. Two more attempts must NOT fire the guard (that
    # would be the third call overall but only the second on this batch).
    seed_turns(ext.db, 3, start=41)
    assert unprocessed_count(ext.db) == 44
    assert ext.extractor.extract_memories() == 0
    assert ext.extractor.extract_memories() == 0
    assert processed_ids(ext.db) == []
    assert unprocessed_count(ext.db) == 44
    assert ext.health_events == []


def test_stall_guard_evicts_identical_batch_after_limit(ext):
    """EXTRACTION_STALL_LIMIT (3) consecutive clean zero-yields on the
    IDENTICAL batch: the batch is marked processed (no memories), an error
    reaches the health ledger, and extraction is unblocked."""
    ext.router.text = NONE_RESPONSE
    seed_turns(ext.db, 41)

    assert ext.extractor.extract_memories() == 0
    assert ext.extractor.extract_memories() == 0
    assert processed_ids(ext.db) == []

    # Third identical attempt: guard fires.
    assert ext.extractor.extract_memories() == 0
    assert processed_ids(ext.db) == list(range(1, 12))
    assert unprocessed_count(ext.db) == 30
    assert memory_rows(ext.db) == []
    assert any(
        sys_ == "memory" and sev == "error" and "stall guard" in msg
        for (sys_, sev, msg) in ext.health_events
    ), f"expected a stall-guard health event, got: {ext.health_events}"

    # Guard state is reset: the next window's batch starts a fresh count.
    seed_turns(ext.db, 11, start=41)
    assert ext.extractor.extract_memories() == 0
    assert unprocessed_count(ext.db) == 41  # 30 kept + 11 new, none evicted
    assert len(ext.health_events) == 1


def test_stall_guard_exception_attempts_do_not_count(ext):
    """An exception is not a zero-yield: a transient LLM outage between
    clean zero-yields neither advances nor resets the guard counter, so
    turns are never evicted because of an outage."""
    ext.router.text = NONE_RESPONSE
    seed_turns(ext.db, 41)

    assert ext.extractor.extract_memories() == 0  # clean zero-yield (1)
    ext.router.raise_exc = RuntimeError("transient outage")
    assert ext.extractor.extract_memories() == 0  # exception — not counted
    assert processed_ids(ext.db) == []
    ext.router.raise_exc = None
    assert ext.extractor.extract_memories() == 0  # clean zero-yield (2)
    assert processed_ids(ext.db) == []            # guard must NOT have fired
    assert ext.health_events == []
    assert ext.extractor.extract_memories() == 0  # clean zero-yield (3)
    assert processed_ids(ext.db) == list(range(1, 12))


def test_extraction_exception_returns_zero_marks_nothing_no_ledger(ext):
    """The blanket except in extract_memories (:956-964) swallows everything,
    returns 0, and — documented current behavior — records NO health event:
    the record_health_event in _run_extraction's handler is unreachable for
    extraction errors because extract_memories never re-raises."""
    ext.router.raise_exc = RuntimeError("simulated router explosion")
    seed_turns(ext.db, 41)
    assert ext.extractor.extract_memories() == 0
    assert processed_ids(ext.db) == []
    assert unprocessed_count(ext.db) == 41
    assert ext.health_events == []


# ---------------------------------------------------------------------------
# Decay-category inference truth tables
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("mtype,importance,expected", [
    ("fact", 0.8, "permanent"),        # boundary: >= 0.8
    ("preference", 0.95, "permanent"),
    ("fact", 0.79, "standard"),        # just below the permanent boundary
    ("event", 0.9, "standard"),        # high importance but wrong type
    ("reflection", 0.85, "standard"),
    ("observation", 0.49, "ephemeral"),  # observation below 0.5
    ("observation", 0.5, "standard"),    # boundary: 0.5 is NOT ephemeral
    ("observation", 0.8, "standard"),
    ("event", 0.1, "standard"),
])
def test_infer_decay_category_truth_table(mtype, importance, expected):
    assert infer_decay_category(mtype, importance) == expected


@pytest.mark.parametrize("mtype,importance,expected", [
    ("fact", 0.75, "permanent"),   # boundary: >= 0.75
    ("preference", 0.9, "permanent"),
    ("fact", 0.74, "standard"),
    ("preference", 0.3, "standard"),
    ("fact", 0.05, "standard"),    # never ephemeral, no matter how low
])
def test_infer_decay_category_factual_truth_table(mtype, importance, expected):
    assert infer_decay_category_factual(mtype, importance) == expected


# ---------------------------------------------------------------------------
# Importance parsing
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("raw,expected", [
    ("7", 0.7),           # int 1-10 scale, /10
    ("1", 0.1),
    ("10", 1.0),
    ("0.45", 0.45),       # already-normalized decimal passthrough
    ("0.0", 0.0),
    ("HIGH", 0.85),       # legacy categorical
    ("Medium", 0.55),
    ("low", 0.25),
    ("12", 0.5),          # out-of-range int falls through to the default
    ("garbage nonsense", 0.5),  # HAZARD (documented): garbled response
    # defaults to 0.5 and silently clears the 0.3 importance floor — a
    # broken extraction prompt would store every candidate at mid-range.
])
def test_parse_importance_response_table(ext, raw, expected):
    assert ext.extractor._parse_importance_response(raw) == pytest.approx(expected)


# ---------------------------------------------------------------------------
# Narrative buffer + timeline persist
# ---------------------------------------------------------------------------

def test_narrative_buffer_fifo_evicts_to_six(ext):
    prefill = [f"Old narrative stretch number {i} about earlier days." for i in range(6)]
    ext.db.set_state("narrative_buffer", prefill)

    seed_turns(ext.db, 41)
    assert ext.extractor.extract_memories() == 2

    buffer = ext.db.get_state("narrative_buffer")
    assert len(buffer) == 6  # NARRATIVE_BUFFER_SIZE
    assert buffer[-1] == GOOD_NARRATIVE
    assert buffer[0] == prefill[1]        # oldest evicted (FIFO)
    assert prefill[0] not in buffer


def test_narrative_persist_failure_does_not_block_extraction(ext, monkeypatch):
    """Fail-soft, asserted: narrative-store persist raising leaves extraction
    successful (memories stored, batch marked) but the batch has NO narrative
    timeline entry — and a health event IS recorded for this path."""
    class ExplodingStore:
        def add_entry(self, **kwargs):
            raise RuntimeError("narrative disk on fire")

    monkeypatch.setattr(
        "memory.narrative_store.get_narrative_store", lambda: ExplodingStore()
    )

    seed_turns(ext.db, 41)
    assert ext.extractor.extract_memories() == 2
    assert processed_ids(ext.db) == list(range(1, 12))
    assert narrative_rows(ext.db) == []   # batch orphaned from the timeline
    # The FIFO buffer update happens before persist and still went through.
    assert ext.db.get_state("narrative_buffer")[-1] == GOOD_NARRATIVE
    assert any(
        "Narrative timeline persist failed" in msg
        for (_sys, _sev, msg) in ext.health_events
    )


# ---------------------------------------------------------------------------
# Single-flight
# ---------------------------------------------------------------------------

def test_single_flight_five_concurrent_triggers_one_extraction(ext):
    seed_turns(ext.db, 41)
    ext.router.delay = 0.25  # hold the in-progress flag long enough to observe

    barrier = threading.Barrier(5)
    errors = []

    def worker():
        try:
            barrier.wait(timeout=5)
            ext.extractor.check_and_extract()
        except Exception as e:  # pragma: no cover - diagnostic
            errors.append(e)

    threads = [threading.Thread(target=worker) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    assert ext.extractor.wait_for_completion(timeout=15)
    assert errors == []
    assert len(ext.router.calls) == 1     # exactly one extraction ran
    assert unprocessed_count(ext.db) == 30
    assert processed_ids(ext.db) == list(range(1, 12))


# ---------------------------------------------------------------------------
# Embedding outage
# ---------------------------------------------------------------------------

def test_embedding_model_down_returns_zero_before_api_call(ext, monkeypatch):
    monkeypatch.setattr("memory.extractor.is_model_loaded", lambda: False)
    seed_turns(ext.db, 41)
    assert ext.extractor.extract_memories() == 0
    assert ext.router.calls == []          # bailed BEFORE the LLM call
    assert processed_ids(ext.db) == []     # turns left for retry-when-loaded
    assert unprocessed_count(ext.db) == 41


# ---------------------------------------------------------------------------
# BUG-1 pin: "NONE"-substring section skip (extractor.py :1455 / :1463)
# ---------------------------------------------------------------------------

BUG1_RESPONSE = """===EPISODIC===
MEMORY: Alex said none of the overnight backups had failed this week.
IMPORTANCE: 7
TYPE: event
TOPIC: Backup check

===FACTUAL===
FACT: Jordan insisted that none of the plants need daily watering.
IMPORTANCE: 6
TYPE: fact
"""


def test_none_substring_in_real_content_must_still_parse():
    extractor = MemoryExtractor()
    episodic, factual = extractor._parse_unified_response(BUG1_RESPONSE, [])
    assert len(episodic) == 1
    assert "none of the overnight backups" in episodic[0].content
    assert len(factual) == 1
    assert "none of the plants" in factual[0].content


def test_phone_does_not_trigger_none_skip_and_late_none_is_safe():
    """Refutes the survey's specific trigger example: 'phone' upper-cases to
    'PHONE', which does NOT contain the substring 'NONE' — a first line like
    "Alex's phone..." parses fine on current code. Also documents that the
    skip window is only the first 50 chars: 'none' appearing later in the
    section does not discard it. (The real BUG-1 trigger needs a literal
    'none' substring in the first 50 chars — see the xfail above.)"""
    response = """===EPISODIC===
MEMORY: Alex's phone kept dropping our call during the walk.
IMPORTANCE: 6
TYPE: event
TOPIC: Phone trouble

MEMORY: I reflected that none of my earlier suggestions had landed well.
IMPORTANCE: 5
TYPE: reflection
TOPIC: Self-review

===FACTUAL===
NONE
"""
    extractor = MemoryExtractor()
    episodic, factual = extractor._parse_unified_response(response, [])
    assert len(episodic) == 2
    assert episodic[0].content.startswith("Alex's phone")
    # Second memory contains 'none' but sits past the 50-char skip window.
    assert "none of my earlier suggestions" in episodic[1].content
    assert factual == []  # literal NONE sentinel works as intended
